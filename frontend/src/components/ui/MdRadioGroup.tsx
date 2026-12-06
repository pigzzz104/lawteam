import { Check } from "lucide-react";
import { useRef, type KeyboardEvent } from "react";

export interface MdRadioOption<T extends string> {
  value: T;
  label: string;
  description?: string;
  badge?: string;
}

interface MdRadioGroupProps<T extends string> {
  value: T;
  onChange: (value: T) => void;
  options: Array<MdRadioOption<T>>;
  ariaLabel?: string;
  columns?: 1 | 2 | 3;
  variant?: "card" | "list";
  disabled?: boolean;
  className?: string;
}

export function MdRadioGroup<T extends string>({
  value,
  onChange,
  options,
  ariaLabel,
  columns = 1,
  variant = "card",
  disabled = false,
  className = "",
}: MdRadioGroupProps<T>) {
  const btnRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const selectedIdx = options.findIndex((o) => o.value === value);
  const focusableIdx = selectedIdx >= 0 ? selectedIdx : 0;
  const gridClass =
    columns === 3
      ? "grid-cols-1 sm:grid-cols-3"
      : columns === 2
        ? "grid-cols-1 sm:grid-cols-2"
        : "grid-cols-1";

  const handleKeyDown = (e: KeyboardEvent<HTMLButtonElement>, idx: number) => {
    if (disabled || options.length === 0) return;
    let nextIdx = -1;
    if (e.key === "ArrowRight" || e.key === "ArrowDown") {
      nextIdx = (idx + 1) % options.length;
    } else if (e.key === "ArrowLeft" || e.key === "ArrowUp") {
      nextIdx = (idx - 1 + options.length) % options.length;
    } else if (e.key === "Home") {
      nextIdx = 0;
    } else if (e.key === "End") {
      nextIdx = options.length - 1;
    }
    if (nextIdx < 0) return;
    e.preventDefault();
    const target = options[nextIdx];
    if (target) {
      onChange(target.value);
      btnRefs.current[nextIdx]?.focus();
    }
  };

  return (
    <div
      role="radiogroup"
      aria-label={ariaLabel}
      className={
        variant === "list"
          ? `grid gap-1 ${gridClass} ${className}`
          : `grid gap-2.5 ${gridClass} ${className}`
      }
    >
      {options.map((opt, idx) => {
        const selected = opt.value === value;
        const itemClass =
          variant === "list"
            ? `flex items-start gap-3 rounded-md px-2 py-2.5 text-left transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--md-sys-color-primary)] disabled:cursor-not-allowed disabled:opacity-55 ${
                selected
                  ? "bg-primary-container/25"
                  : "hover:bg-[var(--md-sys-color-surface-container-low)]"
              }`
            : `flex items-start gap-3 rounded-[var(--md-sys-shape-corner-md)] border px-3.5 py-3 text-left transition-[border-color,background-color,box-shadow] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--md-sys-color-primary)] disabled:cursor-not-allowed disabled:opacity-55 ${
                selected
                  ? "border-[var(--md-sys-color-primary)] bg-primary-container/65 shadow-sm ring-1 ring-primary/25"
                  : "border-[var(--md-sys-color-outline-variant)] bg-[var(--md-sys-color-surface-container-lowest)] hover:border-outline/50 hover:bg-[var(--md-sys-color-surface-container-low)]"
              }`;
        return (
          <button
            key={opt.value}
            ref={(el) => {
              btnRefs.current[idx] = el;
            }}
            type="button"
            role="radio"
            aria-checked={selected}
            tabIndex={disabled ? -1 : idx === focusableIdx ? 0 : -1}
            disabled={disabled}
            onKeyDown={(e) => handleKeyDown(e, idx)}
            onClick={() => onChange(opt.value)}
            className={itemClass}
          >
            <span
              aria-hidden="true"
              className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded-full border-2 transition-colors ${
                selected
                  ? "border-[var(--md-sys-color-primary)] bg-[var(--md-sys-color-primary)] text-[var(--md-sys-color-on-primary)]"
                  : "border-[var(--md-sys-color-outline)] bg-transparent"
              }`}
            >
              {selected && <Check className="h-2.5 w-2.5 stroke-[3]" />}
            </span>
            <span className="min-w-0 flex-1">
              <span className="flex flex-wrap items-center gap-2">
                <span className="text-sm font-semibold text-[var(--md-sys-color-on-surface)]">
                  {opt.label}
                </span>
                {opt.badge && (
                  <span className="rounded-full bg-[var(--md-sys-color-secondary-container)] px-2 py-0.5 text-[10px] font-semibold text-[var(--md-sys-color-on-secondary-container)]">
                    {opt.badge}
                  </span>
                )}
              </span>
              {opt.description && (
                <span className="mt-0.5 block text-xs text-[var(--md-sys-color-on-surface-variant)]">
                  {opt.description}
                </span>
              )}
            </span>
          </button>
        );
      })}
    </div>
  );
}
