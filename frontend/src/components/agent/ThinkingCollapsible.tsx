import { BrainCircuit, ChevronDown, ChevronUp, Loader2 } from "lucide-react";
import { useId, useState } from "react";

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
  const panelId = useId();
  const trimmed = text.trim();
  if (!trimmed && !isStreaming) return null;

  return (
    <div className="mb-2.5">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((prev) => !prev)}
        className="inline-flex items-center gap-1.5 rounded-xs py-1 text-xs font-medium text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:text-[var(--md-sys-color-on-surface)]"
      >
        {isStreaming ? (
          <Loader2
            className="h-3.5 w-3.5 shrink-0 animate-spin text-[var(--md-sys-color-primary)]"
            aria-hidden="true"
          />
        ) : (
          <BrainCircuit
            className="h-3.5 w-3.5 shrink-0 text-[var(--md-sys-color-on-surface-variant)]"
            aria-hidden="true"
          />
        )}
        <span>{isStreaming ? "正在思考" : "思考过程"}</span>
        {open ? (
          <ChevronUp className="h-3.5 w-3.5 shrink-0 opacity-70" aria-hidden="true" />
        ) : (
          <ChevronDown className="h-3.5 w-3.5 shrink-0 opacity-70" aria-hidden="true" />
        )}
      </button>
      {open && (
        <div
          id={panelId}
          className="mt-1 border-l-2 border-[var(--md-sys-color-outline-variant)] pl-3 py-0.5 text-xs leading-relaxed text-[var(--md-sys-color-on-surface-variant)] whitespace-pre-wrap break-words"
        >
          {trimmed || "正在整理思路"}
        </div>
      )}
    </div>
  );
}
