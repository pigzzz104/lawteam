import { Check } from "lucide-react";
import { useRef, type KeyboardEvent } from "react";
import { CALENDAR_PALETTE, normalizeBrandHex } from "@/lib/domain";

export { CALENDAR_PALETTE } from "@/lib/domain";

function getContrastInk(hex: string): string {
  const clean = hex.replace("#", "");
  if (clean.length !== 6) return "var(--md-sys-color-on-primary)";
  const r = Number.parseInt(clean.slice(0, 2), 16);
  const g = Number.parseInt(clean.slice(2, 4), 16);
  const b = Number.parseInt(clean.slice(4, 6), 16);
  const lum = (0.299 * r + 0.587 * g + 0.114 * b) / 255;
  return lum > 0.62 ? "var(--md-sys-color-on-surface)" : "var(--md-sys-color-on-primary)";
}

interface MdColorSwatchesProps {
  value: string;
  onChange: (hex: string) => void;
  ariaLabel?: string;
}

export function MdColorSwatches({
  value,
  onChange,
  ariaLabel = "选择日历标识色",
}: MdColorSwatchesProps) {
  const btnRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const normalized = normalizeBrandHex(value);
  const inPalette = CALENDAR_PALETTE.some((c) => c.hex.toLowerCase() === normalized);
  const swatches = inPalette
    ? CALENDAR_PALETTE
    : [...CALENDAR_PALETTE, { hex: normalized, name: "当前颜色" }];
  const selectedIdx = swatches.findIndex((s) => s.hex.toLowerCase() === normalized);
  const focusableIdx = selectedIdx >= 0 ? selectedIdx : 0;

  const handleKeyDown = (e: KeyboardEvent<HTMLButtonElement>, idx: number) => {
    if (swatches.length === 0) return;
    let nextIdx = -1;
    if (e.key === "ArrowRight" || e.key === "ArrowDown") {
      nextIdx = (idx + 1) % swatches.length;
    } else if (e.key === "ArrowLeft" || e.key === "ArrowUp") {
      nextIdx = (idx - 1 + swatches.length) % swatches.length;
    } else if (e.key === "Home") {
      nextIdx = 0;
    } else if (e.key === "End") {
      nextIdx = swatches.length - 1;
    }
    if (nextIdx < 0) return;
    e.preventDefault();
    const target = swatches[nextIdx];
    if (target) {
      onChange(target.hex);
      btnRefs.current[nextIdx]?.focus();
    }
  };

  return (
    <div role="radiogroup" aria-label={ariaLabel} className="flex flex-wrap items-center gap-2.5">
      {swatches.map((swatch, idx) => {
        const selected = swatch.hex.toLowerCase() === normalized;
        return (
          <button
            key={swatch.hex}
            ref={(el) => {
              btnRefs.current[idx] = el;
            }}
            type="button"
            role="radio"
            aria-checked={selected}
            aria-label={`${swatch.name} (${swatch.hex})`}
            title={swatch.name}
            tabIndex={idx === focusableIdx ? 0 : -1}
            onKeyDown={(e) => handleKeyDown(e, idx)}
            onClick={() => onChange(swatch.hex)}
            style={{ backgroundColor: swatch.hex, color: getContrastInk(swatch.hex) }}
            className={`inline-flex h-8 w-8 items-center justify-center rounded-full border-2 transition-transform hover:scale-105 motion-reduce:transition-none motion-reduce:hover:scale-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--md-sys-color-primary)] ${
              selected
                ? "border-[var(--md-sys-color-on-surface)] ring-2 ring-primary/35 scale-105 motion-reduce:scale-100"
                : "border-surface-lowest/80 shadow-sm"
            }`}
          >
            {selected && <Check className="h-4 w-4 stroke-[2.8]" aria-hidden="true" />}
          </button>
        );
      })}
    </div>
  );
}
