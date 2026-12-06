import { Check, Minus } from "lucide-react";
import { useEffect, useRef, type ReactNode } from "react";

interface MdCheckboxProps {
  checked: boolean;
  onChange: (checked: boolean) => void;
  label?: ReactNode;
  description?: string;
  indeterminate?: boolean;
  disabled?: boolean;
  id?: string;
  name?: string;
  className?: string;
  ariaLabel?: string;
}

export function MdCheckbox({
  checked,
  onChange,
  label,
  description,
  indeterminate = false,
  disabled = false,
  id,
  name,
  className = "",
  ariaLabel,
}: MdCheckboxProps) {
  const inputRef = useRef<HTMLInputElement | null>(null);
  const active = checked || indeterminate;
  const hasText = Boolean(label || description);

  useEffect(() => {
    if (inputRef.current) {
      inputRef.current.indeterminate = Boolean(indeterminate);
    }
  }, [indeterminate]);

  return (
    <label
      className={`inline-flex cursor-pointer select-none ${
        hasText ? "items-start gap-2.5" : "min-h-7 min-w-7 items-center justify-center"
      } ${disabled ? "cursor-not-allowed opacity-55" : ""} ${className}`}
    >
      <span
        className={`relative inline-flex h-[18px] w-[18px] shrink-0 items-center justify-center ${
          hasText ? "mt-0.5" : ""
        }`}
      >
        <input
          ref={inputRef}
          id={id}
          name={name}
          type="checkbox"
          checked={checked}
          disabled={disabled}
          aria-label={ariaLabel}
          onChange={(e) => onChange(e.target.checked)}
          className="peer sr-only"
        />
        <span
          aria-hidden="true"
          className={`flex h-[18px] w-[18px] items-center justify-center rounded-xs border-2 transition-colors peer-focus-visible:outline peer-focus-visible:outline-2 peer-focus-visible:outline-offset-2 peer-focus-visible:outline-[var(--md-sys-color-primary)] ${
            active
              ? "border-[var(--md-sys-color-primary)] bg-[var(--md-sys-color-primary)] text-[var(--md-sys-color-on-primary)]"
              : "border-[var(--md-sys-color-outline)] bg-[var(--md-sys-color-surface-container-lowest)] text-transparent"
          }`}
        >
          {indeterminate ? (
            <Minus className="h-3.5 w-3.5 stroke-[2.6]" />
          ) : checked ? (
            <Check className="h-3.5 w-3.5 stroke-[2.6]" />
          ) : null}
        </span>
      </span>
      {(label || description) && (
        <span className="min-w-0 flex-1">
          {label && (
            <span className="block text-sm text-[var(--md-sys-color-on-surface)]">{label}</span>
          )}
          {description && (
            <span className="mt-0.5 block text-xs text-[var(--md-sys-color-on-surface-variant)]">
              {description}
            </span>
          )}
        </span>
      )}
    </label>
  );
}
