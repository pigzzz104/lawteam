import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { NavLink, useLocation } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  Briefcase,
  CalendarDays,
  Inbox,
  LogOut,
  Menu,
  PanelLeftClose,
  PanelLeftOpen,
  Scale,
  SlidersHorizontal,
  Sparkles,
  Users,
  X,
} from "lucide-react";
import { agentApi, inboxApi } from "@/api/client";
import { BrandMark } from "@/components/BrandMark";
import { useAuth } from "@/context/AuthContext";
import { SYSTEM_ROLE_LABELS, getTonalColorTokens } from "@/lib/domain";
import { closeDialogWithExitAnimation } from "@/lib/topLayer";
import type { InboxTriageRead } from "@/types/api";

const SIDEBAR_COLLAPSED_KEY = "lawteam_sidebar_collapsed";

function getRoutePageTitle(pathname: string): string {
  if (pathname.startsWith("/calendar")) return "日程日历";
  if (pathname.startsWith("/cases/")) return "案件详情";
  if (pathname.startsWith("/cases")) return "案件管理";
  if (pathname.startsWith("/inbox")) return "收件箱";
  if (pathname.startsWith("/assistant")) return "AI 助手";
  if (pathname.startsWith("/rules")) return "期限规则";
  if (pathname.startsWith("/settings")) return "个人设置";
  if (pathname.startsWith("/team")) return "团队成员";
  return "律所协同工作台";
}

export function AppShell({ children }: { children: ReactNode }) {
  const { user, logout } = useAuth();
  const { pathname } = useLocation();
  const [mobileNavOpen, setMobileNavOpen] = useState(false);

  useEffect(() => {
    document.title = `${getRoutePageTitle(pathname)} | LawTeam-OS`;
  }, [pathname]);
  const [desktopCollapsed, setDesktopCollapsed] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "1";
    } catch {
      return false;
    }
  });

  const mobileDrawerRef = useRef<HTMLDialogElement>(null);
  const mobileSheetRef = useRef<HTMLDivElement>(null);
  const mobileCloseBtnRef = useRef<HTMLButtonElement>(null);
  const mobileDrawerId = useId();

  useEffect(() => {
    try {
      window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, desktopCollapsed ? "1" : "0");
    } catch {
      // ignore storage failure
    }
  }, [desktopCollapsed]);

  useEffect(() => {
    const drawer = mobileDrawerRef.current;
    if (!drawer) return;

    if (mobileNavOpen) {
      drawer.removeAttribute("data-closing");
      if (!drawer.open) {
        drawer.showModal();
      }
      window.requestAnimationFrame(() => mobileCloseBtnRef.current?.focus());
    } else if (drawer.open) {
      void closeDialogWithExitAnimation(drawer);
    }
  }, [mobileNavOpen]);

  const pendingInboxQuery = useQuery({
    queryKey: ["inbox", "needs-action"],
    queryFn: async () => {
      const [pending, manual] = await Promise.all([
        inboxApi.list({ status: "pending", limit: 500 }),
        inboxApi.list({ status: "manual", limit: 500 }),
      ]);
      const byId = new Map<number, InboxTriageRead>();
      for (const item of [...pending, ...manual]) {
        byId.set(item.id, item);
      }
      return Array.from(byId.values()).sort((a, b) => b.id - a.id);
    },
    refetchInterval: 30_000,
    enabled: Boolean(user),
  });

  const pendingCount = (pendingInboxQuery.data ?? []).length;

  const agentStatusQuery = useQuery({
    queryKey: ["agent", "status"],
    queryFn: agentApi.status,
    staleTime: 30_000,
    retry: false,
    enabled: Boolean(user),
  });

  const primaryNavItems = [
    { to: "/calendar", label: "日程日历", icon: CalendarDays },
    { to: "/cases", label: "案件管理", icon: Briefcase },
    { to: "/inbox", label: "收件箱", icon: Inbox, badge: pendingCount },
    ...(agentStatusQuery.data?.assistant_enabled === true
      ? [{ to: "/assistant", label: "AI 助手", icon: Sparkles }]
      : []),
  ];

  const secondaryNavItems = [
    { to: "/rules", label: "期限规则", icon: Scale },
    { to: "/settings", label: "个人设置", icon: SlidersHorizontal },
    ...(user?.system_role === "admin"
      ? [{ to: "/team", label: "团队成员", icon: Users }]
      : []),
  ];

  const userAvatarTone = getTonalColorTokens(user?.calendar_color);

  const renderNavLink = (
    item: { to: string; label: string; icon: typeof CalendarDays; badge?: number },
    compact: boolean,
    isMobile: boolean
  ) => {
    const Icon = item.icon;
    return (
      <NavLink
        key={item.to}
        to={item.to}
        title={compact ? item.label : undefined}
        onClick={() => {
          if (isMobile) setMobileNavOpen(false);
        }}
        className={({ isActive }) =>
          compact
            ? `group relative flex flex-col items-center justify-center gap-1 rounded-[12px] px-1 py-1.5 text-[11px] transition-colors ${
                isActive
                  ? "text-[var(--md-sys-color-primary)] font-semibold"
                  : "text-[var(--md-sys-color-on-surface-variant)] font-medium hover:text-[var(--md-sys-color-on-surface)]"
              }`
            : `group relative flex items-center justify-between rounded-[12px] pl-3.5 pr-3 py-2.5 text-[13.5px] transition-[background-color,color,box-shadow] ${
                isActive
                  ? "bg-[var(--md-sys-color-surface-container-lowest)] text-[var(--md-sys-color-on-surface)] font-semibold shadow-[0_1px_2px_rgba(15,23,42,0.06),0_0_0_1px_rgba(15,23,42,0.05)]"
                  : "text-[var(--md-sys-color-on-surface-variant)] font-medium hover:bg-black/[0.04] hover:text-[var(--md-sys-color-on-surface)]"
              }`
        }
      >
        {({ isActive }) => (
          <>
            {compact ? (
              <>
                <span
                  className={`relative flex h-9 w-12 items-center justify-center rounded-[12px] transition-[background-color,color,box-shadow] ${
                    isActive
                      ? "bg-[var(--md-sys-color-surface-container-lowest)] text-[var(--md-sys-color-primary)] shadow-[0_1px_2px_rgba(15,23,42,0.06),0_0_0_1px_rgba(15,23,42,0.05)]"
                      : "group-hover:bg-black/[0.04]"
                  }`}
                >
                  <Icon className="h-[18px] w-[18px] shrink-0" aria-hidden="true" />
                  {typeof item.badge === "number" && item.badge > 0 && (
                    <span className="absolute -top-0.5 right-1 rounded-full bg-[var(--md-sys-color-error)] px-1.5 py-0 text-[10px] font-bold leading-4 text-[var(--md-sys-color-on-error)] tabular-nums">
                      {item.badge}
                    </span>
                  )}
                </span>
                <span className="max-w-full truncate text-[11px] leading-tight">
                  {item.label}
                </span>
              </>
            ) : (
              <>
                {isActive && (
                  <span
                    aria-hidden="true"
                    className="absolute left-1.5 top-1/2 h-4 w-[3px] -translate-y-1/2 rounded-full bg-[var(--md-sys-color-primary)]"
                  />
                )}
                <span className="flex min-w-0 items-center gap-2.5">
                  <Icon
                    className={`h-[17px] w-[17px] shrink-0 transition-colors ${
                      isActive
                        ? "text-[var(--md-sys-color-primary)]"
                        : "text-[var(--md-sys-color-on-surface-variant)] group-hover:text-[var(--md-sys-color-on-surface)]"
                    }`}
                    aria-hidden="true"
                  />
                  <span className="truncate lt-sidebar-label">{item.label}</span>
                </span>
                {typeof item.badge === "number" && item.badge > 0 && (
                  <span className="rounded-full bg-[var(--md-sys-color-error)] px-2 py-0.5 text-[11px] font-semibold leading-none text-[var(--md-sys-color-on-error)] tabular-nums">
                    {item.badge}
                  </span>
                )}
              </>
            )}
          </>
        )}
      </NavLink>
    );
  };

  const renderSidebarInner = (compact: boolean, isMobile: boolean) => (
    <div
      className={`flex h-full flex-col overflow-hidden backdrop-blur-xl text-[var(--md-sys-color-on-surface)] ${
        isMobile
          ? "bg-[#f8f9fc]/95 shadow-[8px_0_32px_rgb(15_23_42/0.16)]"
          : "bg-[#f8f9fc]/85"
      }`}
    >
      {/* Brand Header aligned to exact h-16 (64px) with PageHeader */}
      <div
        className={`flex h-16 shrink-0 items-center ${
          compact ? "justify-center px-2" : "justify-between px-4"
        }`}
      >
        <BrandMark size="md" showWordmark={!compact} />

        {isMobile ? (
          <button
            ref={mobileCloseBtnRef}
            type="button"
            className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-[var(--md-sys-color-on-surface-variant)] hover:bg-black/[0.05] hover:text-[var(--md-sys-color-on-surface)]"
            onClick={() => setMobileNavOpen(false)}
            aria-label="关闭侧边导航"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        ) : (
          !compact && (
            <button
              type="button"
              onClick={() => setDesktopCollapsed(true)}
              aria-label="收起侧边栏"
              title="收起侧边栏"
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-black/[0.05] hover:text-[var(--md-sys-color-on-surface)]"
            >
              <PanelLeftClose className="h-4 w-4" aria-hidden="true" />
            </button>
          )
        )}
      </div>

      {/* Expand Trigger in Collapsed Rail */}
      {compact && !isMobile && (
        <div className="flex justify-center pt-3">
          <button
            type="button"
            onClick={() => setDesktopCollapsed(false)}
            aria-label="展开侧边栏"
            title="展开侧边栏"
            className="inline-flex h-8 w-12 items-center justify-center rounded-xl text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-black/[0.05] hover:text-[var(--md-sys-color-on-surface)]"
          >
            <PanelLeftOpen className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Navigation Destinations (2 clean architectural groups) */}
      <nav
        className={`flex-1 overflow-y-auto py-4 ${compact ? "px-2" : "px-3"}`}
        aria-label="主导航"
      >
        <div className="space-y-1">
          {primaryNavItems.map((item) => renderNavLink(item, compact, isMobile))}
        </div>

        <div className="mt-5 space-y-1">
          {secondaryNavItems.map((item) => renderNavLink(item, compact, isMobile))}
        </div>
      </nav>

      {/* Account Footer */}
      {user && (
        <div className={compact ? "p-2.5" : "p-3"}>
          <div
            className={`rounded-[12px] border border-black/[0.06] bg-white/80 backdrop-blur-sm ${
              compact
                ? "p-2 flex flex-col items-center gap-2"
                : "px-2.5 py-2 flex items-center gap-2.5"
            }`}
          >
            <span
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full border text-xs font-semibold"
              style={{
                backgroundColor: userAvatarTone.softBg,
                borderColor: userAvatarTone.border,
                color: userAvatarTone.ink,
              }}
              title={compact ? `${user.full_name}（${SYSTEM_ROLE_LABELS[user.system_role]}）` : undefined}
            >
              {user.full_name.slice(0, 1)}
            </span>
            {!compact && (
              <div className="min-w-0 flex-1 lt-sidebar-label">
                <p className="truncate text-[13px] font-semibold text-[var(--md-sys-color-on-surface)]">
                  {user.full_name}
                </p>
                <p className="truncate text-[11px] text-[var(--md-sys-color-on-surface-variant)]">
                  {SYSTEM_ROLE_LABELS[user.system_role]}
                </p>
              </div>
            )}
            <button
              type="button"
              onClick={logout}
              title="退出登录"
              aria-label="退出登录"
              className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-black/[0.06] hover:text-[var(--md-sys-color-on-surface)]"
            >
              <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        </div>
      )}
    </div>
  );

  return (
    <div className="h-dvh overflow-hidden bg-[var(--md-sys-color-surface)] flex">
      {/* Desktop Animated Sidebar / Rail */}
      <aside
        className={`lt-sidebar hidden lg:block shrink-0 z-30 h-full shadow-[2px_0_20px_rgb(15_23_42/0.055),1px_0_4px_rgb(15_23_42/0.03)] ${
          desktopCollapsed ? "w-[4.5rem]" : "w-60"
        }`}
      >
        {renderSidebarInner(desktopCollapsed, false)}
      </aside>

      {/* Mobile Top-Layer Navigation Drawer */}
      <dialog
        ref={mobileDrawerRef}
        id={mobileDrawerId}
        aria-label="主导航抽屉"
        className="lt-drawer lg:hidden"
        onCancel={(e) => {
          e.preventDefault();
          setMobileNavOpen(false);
        }}
        onClick={(e) => {
          if (mobileSheetRef.current && !mobileSheetRef.current.contains(e.target as Node)) {
            setMobileNavOpen(false);
          }
        }}
      >
        <div ref={mobileSheetRef} className="lt-drawer-sheet">
          {renderSidebarInner(false, true)}
        </div>
      </dialog>

      {/* Content Area */}
      <div className="flex min-w-0 min-h-0 flex-1 flex-col overflow-hidden">
        <header className="relative z-30 flex h-14 shrink-0 items-center justify-between bg-[#f8f9fc]/90 backdrop-blur-xl shadow-[0_2px_14px_rgb(15_23_42/0.05),0_1px_3px_rgb(15_23_42/0.025)] px-3 lg:hidden">
          <button
            type="button"
            aria-expanded={mobileNavOpen}
            aria-controls={mobileDrawerId}
            aria-label="打开导航菜单"
            onClick={() => setMobileNavOpen(true)}
            className="inline-flex h-9 w-9 items-center justify-center rounded-lg text-[var(--md-sys-color-on-surface)] transition-colors hover:bg-black/[0.05]"
          >
            <Menu className="h-5 w-5" aria-hidden="true" />
          </button>
          <BrandMark size="sm" showWordmark />
          <div className="flex items-center gap-1.5 pr-1">
            {user && (
              <span
                className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border text-xs font-semibold"
                style={{
                  backgroundColor: userAvatarTone.softBg,
                  borderColor: userAvatarTone.border,
                  color: userAvatarTone.ink,
                }}
                aria-hidden="true"
              >
                {user.full_name.slice(0, 1)}
              </span>
            )}
          </div>
        </header>

        <main className="lt-main flex-1 flex flex-col min-w-0 min-h-0 overflow-hidden">{children}</main>
      </div>
    </div>
  );
}
