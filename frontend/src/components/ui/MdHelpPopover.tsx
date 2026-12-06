import { useId } from "react";
import { CircleHelp, X } from "lucide-react";

interface MdHelpPopoverQrCode {
  src: string;
  alt: string;
  caption: string;
}

interface MdHelpPopoverProps {
  triggerLabel: string;
  title: string;
  items: readonly string[];
  qrCode?: MdHelpPopoverQrCode;
}

export function MdHelpPopover({
  triggerLabel,
  title,
  items,
  qrCode,
}: MdHelpPopoverProps) {
  const rawId = useId().replace(/:/g, "");
  const popoverId = `lt-help-popover-${rawId}`;
  const titleId = `lt-help-title-${rawId}`;

  return (
    <>
      <button
        type="button"
        aria-label={triggerLabel}
        title={triggerLabel}
        className="lt-icon-btn h-7 w-7 hover:text-[var(--md-sys-color-primary)]"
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
        <div className="flex items-center justify-between gap-3 pb-2.5">
          <h3
            id={titleId}
            className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
          >
            {title}
          </h3>
          <button
            type="button"
            aria-label="关闭说明"
            className="lt-icon-btn h-7 w-7"
            {...({
              popovertarget: popoverId,
              popovertargetaction: "hide",
            } as Record<string, string>)}
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>

        {qrCode && (
          <div className="flex flex-col items-center gap-1.5 border-t border-border/60 py-3">
            <img
              src={qrCode.src}
              alt={qrCode.alt}
              loading="lazy"
              className="h-36 w-36 rounded-xs border border-border/60 bg-surface-lowest object-contain p-1.5"
            />
            <p className="text-center text-xs font-medium text-[var(--md-sys-color-on-surface-variant)]">
              {qrCode.caption}
            </p>
          </div>
        )}

        <ol className="list-decimal space-y-1.5 border-t border-border/60 pt-2.5 pl-4 text-xs leading-relaxed text-[var(--md-sys-color-on-surface-variant)]">
          {items.map((item, idx) => (
            <li key={idx}>{item}</li>
          ))}
        </ol>
      </div>
    </>
  );
}
