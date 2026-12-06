"""Scanned PDF rendering and local-first OCR service with vision-LLM fallback.

Pipeline order:
1. Local OCR first (zero token cost): PyObjC macOS Vision -> RapidOCR -> Tesseract -> Swift Vision.
2. Quality check (`is_local_ocr_usable`): if local text is clear and sufficient, return immediately.
3. Vision LLM fallback: only when local OCR is empty, too short, or garbled (e.g. blurry handwriting),
   fall back to a configured vision-enabled model (`supports_vision=True`).

Iron Rule #1: OCR only transcribes printed/handwritten text from scanned documents; it NEVER computes
statutory deadlines. All date calculations remain deterministic in `deadline_engine.py`.
"""

from __future__ import annotations

import asyncio
import importlib
import io
import logging
import platform
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PIL import Image
from sqlmodel import Session

from app.agent.config_service import resolve_vision_model
from app.agent.schemas import ResolvedModel
from app.database import engine
from app.services.llm_client import UniversalLLMClient

logger = logging.getLogger(__name__)

MIN_TEXT_CHARS = 30
MIN_LOCAL_OCR_VALID_CHARS = 15
MIN_LOCAL_OCR_VALID_RATIO = 0.45
RENDER_DPI = 150
MAX_OCR_PAGES = 2
MAX_EDGE_PX = 1600
_VALID_OCR_CHAR_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")

_OCR_SYSTEM_PROMPT = (
    "你是严谨的法律文书与电子发票文字转录助手。"
    "你只做逐字转录，严禁总结、改写、补充原文没有的信息，也严禁推算任何截止日期。"
)
_OCR_USER_PROMPT = (
    "请逐字转录以下扫描页图片中的全部文字（尤其是标题、案号、法院/机关名称、"
    "举证期限天数、开庭时间与地点、购买方/销售方/发票号码/价税合计），保持原文顺序，输出纯文本。"
)

_SWIFT_VISION_SCRIPT = r"""
import Foundation
import Vision

let args = Array(CommandLine.arguments.dropFirst())
var outputs: [String] = []
for path in args {
    let url = URL(fileURLWithPath: path)
    let handler = VNImageRequestHandler(url: url, options: [:])
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = true
    req.recognitionLanguages = ["zh-Hans", "en-US"]
    do {
        try handler.perform([req])
        let lines = (req.results ?? []).compactMap { $0.topCandidates(1).first?.string }
        outputs.append(lines.joined(separator: "\n"))
    } catch {
        continue
    }
}
print(outputs.joined(separator: "\n"))
"""


@dataclass
class OcrExtractionResult:
    text: str
    source: str  # vlm | mac_vision | rapidocr | pytesseract | none

    @property
    def has_meaningful_text(self) -> bool:
        return len(re.sub(r"\s+", "", self.text or "")) >= 15


def render_pdf_pages_to_png_bytes(
    data: bytes,
    *,
    max_pages: int = MAX_OCR_PAGES,
    dpi: int = RENDER_DPI,
    include_last_page: bool = True,
) -> list[bytes]:
    """Render up to `max_pages` pages of a PDF into PNG byte buffers via pypdfium2.

    When `include_last_page` is True and the PDF has more pages than `max_pages` (>=2),
    keeps the leading `max_pages - 1` pages plus the final page so appeal clauses and
    signatures on multi-page scanned rulings/judgments are not missed.
    """
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return []

    scale = max(72, dpi) / 72.0
    images: list[bytes] = []
    doc = None
    try:
        doc = pdfium.PdfDocument(io.BytesIO(data))
        total_pages = len(doc)
        cap = max(1, max_pages)
        if total_pages <= cap:
            page_indices = list(range(total_pages))
        elif include_last_page and cap >= 2:
            page_indices = list(range(cap - 1)) + [total_pages - 1]
        else:
            page_indices = list(range(cap))
        for idx in page_indices:
            page = doc[idx]
            bitmap = page.render(scale=scale)
            pil_img = bitmap.to_pil().convert("RGB")
            w, h = pil_img.size
            longest = max(w, h)
            if longest > MAX_EDGE_PX:
                ratio = MAX_EDGE_PX / float(longest)
                pil_img = pil_img.resize(
                    (max(1, int(w * ratio)), max(1, int(h * ratio))),
                    Image.Resampling.LANCZOS,
                )
            buf = io.BytesIO()
            pil_img.save(buf, format="PNG")
            images.append(buf.getvalue())
            page.close()
    except Exception as exc:  # noqa: BLE001
        logger.debug("PDF rasterization failed: %s", exc)
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:  # noqa: BLE001
                pass
    return images


def _run_pyobjc_mac_vision(image_paths: list[str]) -> tuple[str, str] | None:
    if platform.system() != "Darwin":
        return None
    try:
        Vision = importlib.import_module("Vision")
        Foundation = importlib.import_module("Foundation")
    except Exception:  # noqa: BLE001
        return None

    chunks: list[str] = []
    for img_path in image_paths:
        url = Foundation.NSURL.fileURLWithPath_(img_path)
        handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(url, None)
        req = Vision.VNRecognizeTextRequest.alloc().init()
        # 0 = accurate (must be accurate for zh-Hans; 1 = fast outputs garbled CJK)
        req.setRecognitionLevel_(0)
        req.setUsesLanguageCorrection_(True)
        req.setRecognitionLanguages_(["zh-Hans", "en-US"])
        ok, _err = handler.performRequests_error_([req], None)
        if not ok:
            continue
        for obs in req.results() or []:
            cands = obs.topCandidates_(1)
            if cands:
                chunks.append(str(cands[0].string()))
    text = "\n".join(chunks).strip()
    return (text, "mac_vision") if text else None


def _run_rapidocr(image_paths: list[str]) -> tuple[str, str] | None:
    engine = None
    for mod_name in ("rapidocr_onnxruntime", "rapidocr"):
        try:
            mod = importlib.import_module(mod_name)
            engine = mod.RapidOCR()
            break
        except Exception:  # noqa: BLE001
            continue
    if engine is None:
        return None

    chunks: list[str] = []
    for img_path in image_paths:
        try:
            res, _ = engine(img_path)
            if res:
                for row in res:
                    if isinstance(row, (list, tuple)) and len(row) >= 2 and row[1]:
                        chunks.append(str(row[1]))
        except Exception:  # noqa: BLE001
            continue
    text = "\n".join(chunks).strip()
    return (text, "rapidocr") if text else None


def _run_pytesseract(image_paths: list[str]) -> tuple[str, str] | None:
    try:
        pytesseract = importlib.import_module("pytesseract")
    except Exception:  # noqa: BLE001
        return None

    chunks: list[str] = []
    for img_path in image_paths:
        try:
            with Image.open(img_path) as img:
                txt = pytesseract.image_to_string(img, lang="chi_sim+eng", config="--psm 4")
                if txt and txt.strip():
                    chunks.append(txt.strip())
        except Exception:  # noqa: BLE001
            continue
    text = "\n".join(chunks).strip()
    return (text, "pytesseract") if text else None


def _run_swift_mac_vision(image_paths: list[str]) -> tuple[str, str] | None:
    if platform.system() != "Darwin" or not image_paths:
        return None
    swift_bin = shutil.which("swift")
    if not swift_bin:
        return None
    try:
        proc = subprocess.run(
            [swift_bin, "-", *image_paths],
            input=_SWIFT_VISION_SCRIPT,
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip(), "mac_vision"
    except Exception as exc:  # noqa: BLE001
        logger.debug("macOS Swift Vision OCR fallback skipped: %s", exc)
    return None


def _run_local_ocr_on_images(images_png: list[bytes]) -> tuple[str, str]:
    """Run local OCR ladder across PNG pages (PyObjC Vision -> RapidOCR -> Tesseract -> Swift Vision)."""
    if not images_png:
        return "", "none"

    temp_dir = Path(tempfile.mkdtemp(prefix="lawteam_ocr_"))
    image_paths: list[str] = []
    try:
        for idx, raw in enumerate(images_png):
            p = temp_dir / f"page_{idx}.png"
            p.write_bytes(raw)
            image_paths.append(str(p))

        for runner in (
            _run_pyobjc_mac_vision,
            _run_rapidocr,
            _run_pytesseract,
            _run_swift_mac_vision,
        ):
            res = runner(image_paths)
            if res is not None and res[0]:
                return res
        return "", "none"
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def is_local_ocr_usable(text: str) -> bool:
    """Return True if local OCR output has enough valid CJK/alphanumeric characters and low noise."""
    compact = re.sub(r"\s+", "", text or "")
    if not compact:
        return False
    valid_count = len(_VALID_OCR_CHAR_RE.findall(compact))
    if valid_count < MIN_LOCAL_OCR_VALID_CHARS:
        return False
    return (valid_count / len(compact)) >= MIN_LOCAL_OCR_VALID_RATIO


def _load_db_vision_model() -> Optional[ResolvedModel]:
    try:
        with Session(engine) as session:
            return resolve_vision_model(session, require_ai_enabled=True)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Skipping DB vision model lookup for OCR fallback: %s", exc)
        return None


async def _ocr_with_vlm(
    images_png: list[bytes],
    *,
    resolved_model: Optional[ResolvedModel] = None,
    allow_db_vlm: bool = True,
) -> str | None:
    if not images_png:
        return None

    client: Optional[UniversalLLMClient] = None
    if resolved_model is not None:
        if not resolved_model.supports_vision or not resolved_model.api_key:
            return None
        client = UniversalLLMClient(resolved_model=resolved_model)
    else:
        db_model = _load_db_vision_model() if allow_db_vlm else None
        if db_model is not None:
            client = UniversalLLMClient(resolved_model=db_model)
        else:
            env_client = UniversalLLMClient()
            if env_client.is_enabled:
                client = env_client

    if client is None or not client.is_enabled:
        return None

    try:
        text = await client.transcribe_images(
            images_png,
            system_prompt=_OCR_SYSTEM_PROMPT,
            user_prompt=_OCR_USER_PROMPT,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Vision LLM OCR fallback failed cleanly: %s", exc)
        return None
    return text.strip() if text and text.strip() else None


async def ocr_images_local_first(
    images_png: list[bytes],
    *,
    resolved_model: Optional[ResolvedModel] = None,
    allow_db_vlm: bool = True,
) -> tuple[str, str]:
    """Run local OCR first (zero token cost) and fall back to vision LLM only when quality is poor."""
    if not images_png:
        return "", "none"

    local_text, local_source = await asyncio.to_thread(_run_local_ocr_on_images, images_png)
    if is_local_ocr_usable(local_text):
        return local_text, local_source

    vlm_text = await _ocr_with_vlm(
        images_png,
        resolved_model=resolved_model,
        allow_db_vlm=allow_db_vlm,
    )
    if vlm_text and (
        is_local_ocr_usable(vlm_text)
        or len(re.sub(r"\s+", "", vlm_text)) > len(re.sub(r"\s+", "", local_text))
    ):
        return vlm_text, "vlm"

    if local_text:
        return local_text, local_source
    return "", "none"


async def extract_image_text(
    data: bytes,
    *,
    resolved_model: Optional[ResolvedModel] = None,
    allow_db_vlm: bool = True,
) -> OcrExtractionResult:
    """Extract text from a single JPG/PNG/WebP image via local OCR with Vision LLM fallback."""
    if not data:
        return OcrExtractionResult(text="", source="none")
    try:
        with Image.open(io.BytesIO(data)) as img:
            rgb = img.convert("RGB")
            w, h = rgb.size
            longest = max(w, h)
            if longest > MAX_EDGE_PX:
                ratio = MAX_EDGE_PX / float(longest)
                rgb = rgb.resize(
                    (max(1, int(w * ratio)), max(1, int(h * ratio))),
                    Image.Resampling.LANCZOS,
                )
            buf = io.BytesIO()
            rgb.save(buf, format="PNG")
            png_bytes = buf.getvalue()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Image decode failed for OCR: %s", exc)
        return OcrExtractionResult(text="", source="none")

    text, source = await ocr_images_local_first(
        [png_bytes],
        resolved_model=resolved_model,
        allow_db_vlm=allow_db_vlm,
    )
    return OcrExtractionResult(text=text, source=source)


async def extract_scanned_pdf_text(
    data: bytes,
    *,
    max_pages: int = MAX_OCR_PAGES,
    dpi: int = RENDER_DPI,
    include_last_page: bool = True,
    resolved_model: Optional[ResolvedModel] = None,
    allow_db_vlm: bool = True,
) -> OcrExtractionResult:
    """Extract text from a scanned PDF using local OCR first, falling back to Vision LLM."""
    images = render_pdf_pages_to_png_bytes(
        data, max_pages=max_pages, dpi=dpi, include_last_page=include_last_page
    )
    if not images:
        return OcrExtractionResult(text="", source="none")

    text, source = await ocr_images_local_first(
        images,
        resolved_model=resolved_model,
        allow_db_vlm=allow_db_vlm,
    )
    return OcrExtractionResult(text=text, source=source)
