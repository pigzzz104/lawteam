import { Check } from "lucide-react";
import { useRef, type KeyboardEvent, type ReactNode } from "react";

export interface MdSegmentOption<T extends string> {
  value: T;
  label: string;
  count?: number;
  icon?: ReactNode;
}

interface MdSegmentedButtonProps<T extends string> {
  value: T;
  onChange: (value: T) => void;
  options: Array<MdSegmentOption<T>>;
  ariaLabel?: string;
  mode?: "radio" | "tabs";
  showCheckIcon?: boolean;
  fullWidth?: boolean;
  className?: string;
}

export function MdSegmentedButton<T extends string>({
  value,
  onChange,
  options,
  ariaLabel,
  mode = "radio",
  showCheckIcon = false,
  fullWidth = false,
  className = "",
}: MdSegmentedButtonProps<T>) {
  const btnRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const isTabs = mode === "tabs";

  const handleKeyDown = (e: KeyboardEvent<HTMLButtonElement>, idx: number) => {
    let nextIdx = -1;
    if (e.key === "ArrowRight") nextIdx = (idx + 1) % options.length;
    else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + options.length) % options.length;
    else if (e.key === "Home") nextIdx = 0;
    else if (e.key === "End") nextIdx = options.length - 1;
    if (nextIdx < 0) return;
    e.preventDefault();
    const target = options[nextIdx];
    if (target) {
      onChange(target.value);
      btnRefs.current[nextIdx]?.focus();
      btnRefs.current[nextIdx]?.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  };

  return (
    <div
      role={isTabs ? "tablist" : "radiogroup"}
      aria-label={ariaLabel}
      className={`lt-segmented ${fullWidth ? "w-full justify-between" : ""} ${className}`}
    >
      {options.map((opt, idx) => {
        const active = opt.value === value;
        return (
          <button
            key={opt.value}
            ref={(el) => {
              btnRefs.current[idx] = el;
            }}
            type="button"
            role={isTabs ? "tab" : "radio"}
            aria-selected={isTabs ? active : undefined}
            aria-checked={isTabs ? undefined : active}
            tabIndex={active ? 0 : -1}
            onKeyDown={(e) => handleKeyDown(e, idx)}
            onClick={() => onChange(opt.value)}
            className={`inline-flex min-h-7 shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-full px-3.5 py-1 text-[13px] transition-colors ${
              fullWidth ? "flex-1" : ""
            } ${
              active
                ? "bg-[var(--md-sys-color-primary)] text-[var(--md-sys-color-on-primary)] font-semibold shadow-sm"
                : "text-[var(--md-sys-color-on-surface-variant)] font-medium hover:bg-surface-lowest/75 hover:text-[var(--md-sys-color-on-surface)]"
            }`}
          >
            {active && showCheckIcon ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : opt.icon}
            <span>{opt.label}</span>
            {opt.count !== undefined && (
              <span
                className={`rounded-full px-1.5 py-0.5 text-[11px] font-semibold leading-none tabular-nums ${
                  active
                    ? "bg-white/20 text-[var(--md-sys-color-on-primary)]"
                    : "bg-[var(--md-sys-color-surface-container-high)] text-[var(--md-sys-color-on-surface-variant)]"
                }`}
              >
                {opt.count}
              </span>
            )}
          </button>
        );
      })}
    </div>
  );
}
