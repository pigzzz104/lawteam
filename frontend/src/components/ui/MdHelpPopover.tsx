import { useId } from "react";
import { CircleHelp, X } from "lucide-react";

interface MdHelpPopoverProps {
  triggerLabel: string;
  title: string;
  items: readonly string[];
}

export function MdHelpPopover({ triggerLabel, title, items }: MdHelpPopoverProps) {
  const rawId = useId().replace(/:/g, "");
  const popoverId = `lt-help-popover-${rawId}`;
  const titleId = `lt-help-title-${rawId}`;

  return (
    <>
      <button
        type="button"
        aria-label={triggerLabel}
        title={triggerLabel}
        className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-[var(--md-sys-color-surface-container)] hover:text-[var(--md-sys-color-primary)]"
        {...({ popovertarget: popoverId } as Record<string, string>)}
      >
        <CircleHelp className="h-3.5 w-3.5" aria-hidden="true" />
      </button>

      <div
        id={popoverId}
        aria-labelledby={titleId}
        className="lt-help-popover"
        {...({ popover: "auto" } as Record<string, string>)}
      >
        <div className="flex items-center justify-between gap-3 border-b border-border/70 pb-2.5">
          <h3
            id={titleId}
            className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
          >
            {title}
          </h3>
          <button
            type="button"
            aria-label="关闭说明"
            className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-[var(--md-sys-color-surface-container)] hover:text-[var(--md-sys-color-on-surface)]"
            {...({
              popovertarget: popoverId,
              popovertargetaction: "hide",
            } as Record<string, string>)}
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>

        <ol className="mt-2.5 list-decimal space-y-1.5 pl-4 text-xs leading-relaxed text-[var(--md-sys-color-on-surface-variant)]">
          {items.map((item, idx) => (
            <li key={idx}>{item}</li>
          ))}
        </ol>
      </div>
    </>
  );
}
