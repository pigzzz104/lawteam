import type { ReactNode } from "react";

interface PageHeaderProps {
  title: ReactNode;
  leading?: ReactNode;
  actions?: ReactNode;
}

export function PageHeader({ title, leading, actions }: PageHeaderProps) {
  return (
    <header className="sticky top-14 lg:top-0 z-20 bg-white/80 backdrop-blur-xl shadow-[0_2px_16px_rgb(15_23_42/0.045),0_1px_3px_rgb(15_23_42/0.025)]">
      <div className="mx-auto flex min-h-14 lg:min-h-[63px] max-w-[1600px] flex-wrap items-center justify-between gap-x-4 gap-y-2.5 px-4 py-2.5 sm:px-6 lg:px-8">
        <div className="flex min-w-0 items-center gap-2.5">
          {leading}
          <h1 className="truncate text-[18px] sm:text-[20px] font-semibold tracking-[-0.025em] text-[var(--md-sys-color-on-surface)]">
            {title}
          </h1>
        </div>
        {actions && (
          <div className="flex flex-wrap items-center gap-2 sm:gap-2.5">{actions}</div>
        )}
      </div>
    </header>
  );
}
