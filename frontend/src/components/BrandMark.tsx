import { useId } from "react";

export function BrandMark({
  size = "md",
  showWordmark = false,
}: {
  size?: "sm" | "md" | "lg";
  showWordmark?: boolean;
}) {
  const gradId = useId();
  const iconBox =
    size === "lg"
      ? "h-10 w-10"
      : size === "sm"
        ? "h-7 w-7"
        : "h-8 w-8";

  const wordmarkSize =
    size === "lg"
      ? "text-lg"
      : size === "sm"
        ? "text-sm"
        : "text-[15px]";

  return (
    <span className="inline-flex items-center gap-2.5 select-none min-w-0">
      <svg
        viewBox="0 0 36 36"
        fill="none"
        xmlns="http://www.w3.org/2000/svg"
        className={`${iconBox} shrink-0 drop-shadow-[0_1px_2px_rgba(15,23,42,0.18)]`}
        aria-hidden="true"
      >
        <defs>
          <linearGradient id={gradId} x1="4" y1="2" x2="32" y2="34" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stopColor="#1e4688" />
            <stop offset="100%" stopColor="#102954" />
          </linearGradient>
        </defs>
        <rect x="1" y="1" width="34" height="34" rx="10" fill={`url(#${gradId})`} />
        <rect
          x="1.5"
          y="1.5"
          width="33"
          height="33"
          rx="9.5"
          stroke="white"
          strokeOpacity="0.14"
        />
        {/* Architectural pillar + precision balance beam */}
        <path
          d="M18 8.5V26.5"
          stroke="white"
          strokeWidth="2"
          strokeLinecap="round"
        />
        <path
          d="M12.5 26.5H23.5"
          stroke="white"
          strokeWidth="2"
          strokeLinecap="round"
        />
        <path
          d="M10 13.5H26"
          stroke="white"
          strokeWidth="1.75"
          strokeLinecap="round"
        />
        {/* Left & right geometric pan arcs */}
        <path
          d="M10 13.5L7.8 19.2C8.4 20.5 11.6 20.5 12.2 19.2L10 13.5Z"
          fill="white"
          fillOpacity="0.18"
          stroke="white"
          strokeWidth="1.4"
          strokeLinejoin="round"
        />
        <path
          d="M26 13.5L23.8 19.2C24.4 20.5 27.6 20.5 28.2 19.2L26 13.5Z"
          fill="white"
          fillOpacity="0.18"
          stroke="white"
          strokeWidth="1.4"
          strokeLinejoin="round"
        />
        {/* Legal brass-gold fulcrum diamond */}
        <path d="M18 10.6L20.4 13.5L18 16.4L15.6 13.5L18 10.6Z" fill="#d9ad52" />
      </svg>

      {showWordmark && (
        <span className={`inline-flex items-baseline gap-1 truncate tracking-[-0.025em] ${wordmarkSize}`}>
          <span className="font-semibold text-[var(--md-sys-color-on-surface)]">LawTeam</span>
          <span className="rounded-xs bg-[var(--md-sys-color-primary-container)] px-1.5 py-0.5 text-[10px] font-bold leading-none tracking-[0.04em] text-[var(--md-sys-color-primary)]">
            OS
          </span>
        </span>
      )}
    </span>
  );
}
