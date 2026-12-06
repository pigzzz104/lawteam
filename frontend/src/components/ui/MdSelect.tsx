import { ChevronDown } from "lucide-react";
import type { SelectHTMLAttributes } from "react";

interface MdSelectProps extends SelectHTMLAttributes<HTMLSelectElement> {
  wrapperClassName?: string;
  selectSize?: "sm" | "md";
}

export function MdSelect({
  wrapperClassName = "",
  selectSize = "md",
  className = "",
  children,
  ...props
}: MdSelectProps) {
  return (
    <div className={`relative ${wrapperClassName}`}>
      <select
        {...props}
        className={`lt-input ${selectSize === "sm" ? "lt-input-sm" : ""} appearance-none pr-9 ${className}`}
      >
        {children}
      </select>
      <ChevronDown
        aria-hidden="true"
        className={`pointer-events-none absolute right-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--md-sys-color-on-surface-variant)] ${
          props.disabled ? "opacity-45" : ""
        }`}
      />
    </div>
  );
}
