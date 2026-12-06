import { BrainCircuit, ChevronDown, ChevronUp, Loader2 } from "lucide-react";
import { useState } from "react";

interface ThinkingCollapsibleProps {
  text: string;
  isStreaming?: boolean;
  defaultOpen?: boolean;
}

export function ThinkingCollapsible({
  text,
  isStreaming = false,
  defaultOpen = false,
}: ThinkingCollapsibleProps) {
  const [open, setOpen] = useState(defaultOpen);
  const trimmed = text.trim();
  if (!trimmed && !isStreaming) return null;

  return (
    <div className="mb-2.5 rounded-[var(--md-sys-shape-corner-md)] border border-[var(--md-sys-color-outline-variant)] bg-[var(--md-sys-color-surface-container-low)]">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((prev) => !prev)}
        className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left text-xs font-medium text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:text-[var(--md-sys-color-on-surface)]"
      >
        <span className="flex min-w-0 items-center gap-1.5">
          {isStreaming ? (
            <Loader2
              className="h-3.5 w-3.5 shrink-0 animate-spin text-[var(--md-sys-color-primary)]"
              aria-hidden="true"
            />
          ) : (
            <BrainCircuit
              className="h-3.5 w-3.5 shrink-0 text-[var(--md-sys-color-primary)]"
              aria-hidden="true"
            />
          )}
          <span className="truncate">
            {isStreaming
              ? open
                ? "正在思考 · 收起"
                : "正在思考 · 展开查看"
              : open
                ? "已思考 · 收起"
                : "已思考 · 展开查看"}
          </span>
        </span>
        {open ? (
          <ChevronUp className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        ) : (
          <ChevronDown className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        )}
      </button>
      {open && (
        <div className="border-t border-[var(--md-sys-color-outline-variant)] px-3 py-2.5 text-xs leading-relaxed text-[var(--md-sys-color-on-surface-variant)] whitespace-pre-wrap break-words">
          {trimmed || "正在整理思路…"}
        </div>
      )}
    </div>
  );
}
