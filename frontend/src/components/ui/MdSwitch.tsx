import { useId, type ReactNode } from "react";

interface MdSwitchProps {
  checked: boolean;
  onChange: (checked: boolean) => void;
  label?: ReactNode;
  description?: string;
  disabled?: boolean;
  id?: string;
  ariaLabel?: string;
  className?: string;
}

export function MdSwitch({
  checked,
  onChange,
  label,
  description,
  disabled = false,
  id,
  ariaLabel,
  className = "",
}: MdSwitchProps) {
  const autoSwitchId = useId();
  const switchId = id ?? autoSwitchId;
  const descId = useId();

  const toggleButton = (
    <button
      id={switchId}
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={ariaLabel}
      aria-describedby={description ? descId : undefined}
      disabled={disabled}
      onClick={() => {
        if (!disabled) onChange(!checked);
      }}
      className={`relative inline-flex h-7 w-12 shrink-0 items-center rounded-full border-2 transition-colors duration-200 motion-reduce:transition-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--md-sys-color-primary)] disabled:cursor-not-allowed disabled:opacity-50 ${
        checked
          ? "border-[var(--md-sys-color-primary)] bg-[var(--md-sys-color-primary)]"
          : "border-[var(--md-sys-color-outline)] bg-[var(--md-sys-color-surface-container-highest)]"
      }`}
    >
      <span
        aria-hidden="true"
        className={`pointer-events-none inline-block h-5 w-5 rounded-full transition-[transform,background-color] duration-200 motion-reduce:transition-none ${
          checked
            ? "translate-x-[22px] bg-[var(--md-sys-color-on-primary)] shadow-sm"
            : "translate-x-0.5 bg-[var(--md-sys-color-outline)]"
        }`}
      />
    </button>
  );

  if (!label && !description) {
    return <span className={`inline-flex items-center ${className}`}>{toggleButton}</span>;
  }

  return (
    <div className={`flex items-center justify-between gap-3 ${className}`}>
      <div className={`min-w-0 flex-1 select-none ${disabled ? "opacity-60" : ""}`}>
        {label && (
          <label
            htmlFor={switchId}
            className={`block text-sm font-medium text-[var(--md-sys-color-on-surface)] ${
              disabled ? "cursor-not-allowed" : "cursor-pointer"
            }`}
          >
            {label}
          </label>
        )}
        {description && (
          <p
            id={descId}
            className="mt-0.5 text-xs text-[var(--md-sys-color-on-surface-variant)]"
          >
            {description}
          </p>
        )}
      </div>
      {toggleButton}
    </div>
  );
}
