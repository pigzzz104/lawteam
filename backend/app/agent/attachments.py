"""Session-scoped temporary PDF/image attachment storage, validation, and paged text/OCR extraction."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import secrets
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pdfplumber
from PIL import Image
from pydantic import BaseModel

from app.services import file_bridge, ocr_service

AGENT_UPLOADS_DIR = "_agent_uploads"
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # 20 MiB
MAX_PAGES_PER_READ = 10
DEFAULT_PAGES_PER_READ = 5
MAX_CHARS_PER_PAGE = 4000

_ALLOWED_EXTENSIONS: dict[str, str] = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

_ATTACHMENT_ID_RE = re.compile(r"^[a-f0-9]{16,32}$")


class AttachmentError(ValueError):
    """Raised when attachment validation, isolation, or lookup fails."""


class AttachmentRecord(BaseModel):
    attachment_id: str
    session_id: int
    user_id: int
    file_name: str
    content_type: str
    size_bytes: int
    rel_path: str
    is_image: bool
    page_count: Optional[int] = None
    created_at: str


class AttachmentPublicInfo(BaseModel):
    attachment_id: str
    file_name: str
    content_type: str
    size_bytes: int
    is_image: bool
    page_count: Optional[int] = None
    created_at: str


class DocumentPageSlice(BaseModel):
    page_number: int
    text: str
    source: str  # pdf_text | mac_vision | rapidocr | pytesseract | vlm | plain_text | none
    truncated: bool = False


class DocumentPagesResult(BaseModel):
    file_name: str
    total_pages: int
    start_page: int
    end_page: int
    has_more: bool
    pages: list[DocumentPageSlice]


def _validate_attachment_id(attachment_id: str) -> str:
    clean = (attachment_id or "").strip().lower()
    if not _ATTACHMENT_ID_RE.fullmatch(clean):
        raise AttachmentError("无效的附件编号")
    return clean


def _session_dir_rel(user_id: int, session_id: int) -> str:
    return f"{AGENT_UPLOADS_DIR}/u_{int(user_id)}/s_{int(session_id)}"


def _attachment_dir_rel(user_id: int, session_id: int, attachment_id: str) -> str:
    clean_id = _validate_attachment_id(attachment_id)
    return f"{_session_dir_rel(user_id, session_id)}/{clean_id}"


def _detect_and_validate_bytes(filename: str, data: bytes) -> tuple[str, str, bool, Optional[int]]:
    if not data:
        raise AttachmentError("上传文件为空")
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise AttachmentError("单个附件大小不能超过 20MB")

    clean_name = file_bridge.sanitize_filename(filename or "upload.pdf", fallback="upload.pdf")
    suffix = Path(clean_name).suffix.lower()
    if suffix not in _ALLOWED_EXTENSIONS:
        raise AttachmentError("仅支持上传 PDF 或 PNG/JPG/WEBP 图片文件")

    content_type = _ALLOWED_EXTENSIONS[suffix]
    if suffix == ".pdf":
        if b"%PDF" not in data[:1024]:
            raise AttachmentError("文件不是有效的 PDF 文档")
        page_count: Optional[int] = None
        try:
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                page_count = len(pdf.pages)
        except Exception as exc:  # noqa: BLE001
            raise AttachmentError(f"PDF 文件解析失败：{exc}") from exc
        return clean_name, content_type, False, page_count

    # Image validation
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
    except Exception as exc:  # noqa: BLE001
        raise AttachmentError(f"图片文件格式无效或已损坏：{exc}") from exc
    return clean_name, content_type, True, 1


def save_session_attachment(
    *,
    user_id: int,
    session_id: int,
    filename: str,
    data: bytes,
) -> AttachmentRecord:
    """Validate and atomically store a temporary session attachment scoped to (user_id, session_id)."""
    clean_name, content_type, is_image, page_count = _detect_and_validate_bytes(filename, data)
    attachment_id = secrets.token_hex(12)
    dir_rel = _attachment_dir_rel(user_id, session_id, attachment_id)
    target_dir = file_bridge.resolve_safe_path(dir_rel, must_exist=False)
    target_dir.mkdir(parents=True, exist_ok=True)

    dest = file_bridge.save_bytes_atomically(target_dir, clean_name, data)
    rel_path = dest.relative_to(file_bridge.get_cases_root()).as_posix()

    record = AttachmentRecord(
        attachment_id=attachment_id,
        session_id=session_id,
        user_id=user_id,
        file_name=dest.name,
        content_type=content_type,
        size_bytes=len(data),
        rel_path=rel_path,
        is_image=is_image,
        page_count=page_count,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    meta_path = target_dir / "meta.json"
    meta_path.write_text(
        json.dumps(record.model_dump(), ensure_ascii=False),
        encoding="utf-8",
    )
    return record


def to_public_info(record: AttachmentRecord) -> AttachmentPublicInfo:
    return AttachmentPublicInfo(
        attachment_id=record.attachment_id,
        file_name=record.file_name,
        content_type=record.content_type,
        size_bytes=record.size_bytes,
        is_image=record.is_image,
        page_count=record.page_count,
        created_at=record.created_at,
    )


def get_session_attachment(
    *,
    user_id: int,
    session_id: int,
    attachment_id: str,
) -> AttachmentRecord:
    """Load and verify ownership of a temporary session attachment."""
    dir_rel = _attachment_dir_rel(user_id, session_id, attachment_id)
    try:
        target_dir = file_bridge.resolve_safe_path(dir_rel, must_exist=True)
    except (file_bridge.PathSecurityError, FileNotFoundError) as exc:
        raise AttachmentError("附件不存在或无权访问") from exc

    meta_path = target_dir / "meta.json"
    if not meta_path.is_file():
        raise AttachmentError("附件元数据缺失")
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        record = AttachmentRecord.model_validate(raw)
    except Exception as exc:  # noqa: BLE001
        raise AttachmentError("附件元数据损坏") from exc

    if record.user_id != user_id or record.session_id != session_id:
        raise AttachmentError("无权访问其他用户或会话的附件")

    # Verify target file still exists safely within CASES_ROOT
    try:
        resolved_file = file_bridge.resolve_safe_path(record.rel_path, must_exist=True)
    except (file_bridge.PathSecurityError, FileNotFoundError) as exc:
        raise AttachmentError("附件文件已不存在") from exc
    if not resolved_file.is_file():
        raise AttachmentError("附件路径不是有效文件")
    return record


def list_session_attachments(*, user_id: int, session_id: int) -> list[AttachmentRecord]:
    """List all temporary attachments belonging to a specific (user_id, session_id)."""
    dir_rel = _session_dir_rel(user_id, session_id)
    try:
        sess_dir = file_bridge.resolve_safe_path(dir_rel, must_exist=True)
    except (file_bridge.PathSecurityError, FileNotFoundError):
        return []

    records: list[AttachmentRecord] = []
    if not sess_dir.is_dir():
        return records
    for child in sorted(sess_dir.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.is_symlink():
            continue
        meta_path = child / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            rec = AttachmentRecord.model_validate(json.loads(meta_path.read_text(encoding="utf-8")))
            if rec.user_id == user_id and rec.session_id == session_id:
                file_bridge.resolve_safe_path(rec.rel_path, must_exist=True)
                records.append(rec)
        except Exception:  # noqa: BLE001
            continue
    records.sort(key=lambda r: r.created_at)
    return records


def cleanup_session_attachments(*, user_id: int, session_id: int) -> None:
    """Safely remove all temporary attachments belonging to a deleted session."""
    dir_rel = _session_dir_rel(user_id, session_id)
    try:
        sess_dir = file_bridge.resolve_safe_path(dir_rel, must_exist=True)
    except (file_bridge.PathSecurityError, FileNotFoundError):
        return
    if sess_dir.is_dir():
        shutil.rmtree(sess_dir, ignore_errors=True)


def read_image_as_base64(record: AttachmentRecord) -> tuple[str, str]:
    """Return (media_type, base64_data) for an image attachment (resized if overly large)."""
    if not record.is_image:
        raise AttachmentError("该附件不是图片文件")
    path = file_bridge.resolve_safe_path(record.rel_path, must_exist=True)
    raw = path.read_bytes()
    with Image.open(io.BytesIO(raw)) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        longest = max(w, h)
        if longest > ocr_service.MAX_EDGE_PX:
            ratio = ocr_service.MAX_EDGE_PX / float(longest)
            rgb = rgb.resize(
                (max(1, int(w * ratio)), max(1, int(h * ratio))),
                Image.Resampling.LANCZOS,
            )
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=85)
        encoded = base64.b64encode(buf.getvalue()).decode("ascii")
        return "image/jpeg", encoded


def _render_single_pdf_page_png(data: bytes, page_index: int, dpi: int = 150) -> Optional[bytes]:
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return None
    doc = None
    try:
        doc = pdfium.PdfDocument(io.BytesIO(data))
        if page_index < 0 or page_index >= len(doc):
            return None
        page = doc[page_index]
        scale = max(72, dpi) / 72.0
        bitmap = page.render(scale=scale)
        pil_img = bitmap.to_pil().convert("RGB")
        w, h = pil_img.size
        longest = max(w, h)
        if longest > ocr_service.MAX_EDGE_PX:
            ratio = ocr_service.MAX_EDGE_PX / float(longest)
            pil_img = pil_img.resize(
                (max(1, int(w * ratio)), max(1, int(h * ratio))),
                Image.Resampling.LANCZOS,
            )
        buf = io.BytesIO()
        pil_img.save(buf, format="PNG")
        page.close()
        return buf.getvalue()
    except Exception:  # noqa: BLE001
        return None
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:  # noqa: BLE001
                pass


def _prepare_pdf_pages_sync(
    file_path: Path,
    *,
    start_page: int,
    capped_pages: int,
) -> tuple[int, int, int, list[tuple[int, str, Optional[bytes]]]]:
    """Extract PDF text layers and rasterize scanned pages needing OCR (sync, thread-safe)."""
    data = file_path.read_bytes()
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        total_pages = len(pdf.pages)
        if total_pages == 0:
            return 0, 1, 0, []
        actual_start = min(start_page, total_pages)
        actual_end = min(total_pages, actual_start + capped_pages - 1)
        prepared: list[tuple[int, str, Optional[bytes]]] = []
        for pno in range(actual_start, actual_end + 1):
            raw_text = (pdf.pages[pno - 1].extract_text() or "").strip()
            png_bytes: Optional[bytes] = None
            if len(re.sub(r"\s+", "", raw_text)) < ocr_service.MIN_TEXT_CHARS:
                png_bytes = _render_single_pdf_page_png(data, pno - 1)
            prepared.append((pno, raw_text, png_bytes))
        return total_pages, actual_start, actual_end, prepared


def _load_image_as_png_bytes(file_path: Path) -> bytes:
    with Image.open(file_path) as img:
        rgb = img.convert("RGB")
        buf = io.BytesIO()
        rgb.save(buf, format="PNG")
        return buf.getvalue()


def _extract_plain_text_pages_sync(
    file_path: Path,
    *,
    start_page: int,
    capped_pages: int,
    max_chars_per_page: int,
) -> DocumentPagesResult:
    raw_text = file_path.read_text(encoding="utf-8", errors="replace")
    chunk_size = max_chars_per_page
    chunks = [raw_text[i : i + chunk_size] for i in range(0, max(1, len(raw_text)), chunk_size)]
    total_pages = len(chunks)
    actual_start = min(start_page, total_pages)
    actual_end = min(total_pages, actual_start + capped_pages - 1)
    slices = [
        DocumentPageSlice(
            page_number=pno,
            text=chunks[pno - 1],
            source="plain_text",
            truncated=False,
        )
        for pno in range(actual_start, actual_end + 1)
    ]
    return DocumentPagesResult(
        file_name=file_path.name,
        total_pages=total_pages,
        start_page=actual_start,
        end_page=actual_end,
        has_more=actual_end < total_pages,
        pages=slices,
    )


async def extract_file_pages(
    file_path: Path,
    *,
    start_page: int = 1,
    max_pages: int = DEFAULT_PAGES_PER_READ,
    max_chars_per_page: int = MAX_CHARS_PER_PAGE,
) -> DocumentPagesResult:
    """Extract paged text from a PDF, image, or text file with local-first OCR + vision-LLM fallback."""
    suffix = file_path.suffix.lower()
    capped_pages = max(1, min(max_pages, MAX_PAGES_PER_READ))
    safe_start = max(1, start_page)

    if suffix == ".pdf":
        total_pages, actual_start, actual_end, prepared = await asyncio.to_thread(
            _prepare_pdf_pages_sync,
            file_path,
            start_page=safe_start,
            capped_pages=capped_pages,
        )
        if total_pages == 0:
            return DocumentPagesResult(
                file_name=file_path.name,
                total_pages=0,
                start_page=1,
                end_page=0,
                has_more=False,
                pages=[],
            )
        slices: list[DocumentPageSlice] = []
        for pno, raw_text, png_bytes in prepared:
            source = "pdf_text"
            if png_bytes is not None:
                ocr_txt, ocr_src = await ocr_service.ocr_images_local_first([png_bytes])
                if ocr_txt and len(re.sub(r"\s+", "", ocr_txt)) > len(
                    re.sub(r"\s+", "", raw_text)
                ):
                    raw_text = ocr_txt.strip()
                    source = ocr_src
            if not raw_text:
                source = "none"
            truncated = len(raw_text) > max_chars_per_page
            text_out = raw_text[:max_chars_per_page] if truncated else raw_text
            slices.append(
                DocumentPageSlice(
                    page_number=pno,
                    text=text_out,
                    source=source,
                    truncated=truncated,
                )
            )
        return DocumentPagesResult(
            file_name=file_path.name,
            total_pages=total_pages,
            start_page=actual_start,
            end_page=actual_end,
            has_more=actual_end < total_pages,
            pages=slices,
        )

    if suffix in (".png", ".jpg", ".jpeg", ".webp"):
        png_bytes = await asyncio.to_thread(_load_image_as_png_bytes, file_path)
        ocr_txt, ocr_src = await ocr_service.ocr_images_local_first([png_bytes])
        truncated = len(ocr_txt) > max_chars_per_page
        text_out = ocr_txt[:max_chars_per_page] if truncated else ocr_txt
        return DocumentPagesResult(
            file_name=file_path.name,
            total_pages=1,
            start_page=1,
            end_page=1,
            has_more=False,
            pages=[
                DocumentPageSlice(
                    page_number=1,
                    text=text_out,
                    source=ocr_src,
                    truncated=truncated,
                )
            ],
        )

    if suffix in (".txt", ".md", ".csv", ".json", ".xml"):
        return await asyncio.to_thread(
            _extract_plain_text_pages_sync,
            file_path,
            start_page=safe_start,
            capped_pages=capped_pages,
            max_chars_per_page=max_chars_per_page,
        )

    raise AttachmentError(f"暂不支持在线提取该文件类型的正文：{suffix or '未知类型'}")


def summarize_attachment_for_context(record: AttachmentRecord) -> dict[str, Any]:
    return {
        "attachment_id": record.attachment_id,
        "file_name": record.file_name,
        "content_type": record.content_type,
        "size_bytes": record.size_bytes,
        "is_image": record.is_image,
        "page_count": record.page_count,
    }
