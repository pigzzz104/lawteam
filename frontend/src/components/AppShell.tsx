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
  Users,
  X,
} from "lucide-react";
import { inboxApi } from "@/api/client";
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
    document.title = `${getRoutePageTitle(pathname)} · LawTeam-OS`;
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

  const navItems = [
    { to: "/calendar", label: "日程日历", icon: CalendarDays },
    { to: "/cases", label: "案件管理", icon: Briefcase },
    { to: "/inbox", label: "收件箱", icon: Inbox, badge: pendingCount },
    { to: "/rules", label: "期限规则", icon: Scale },
    { to: "/settings", label: "个人设置", icon: SlidersHorizontal },
    ...(user?.system_role === "admin"
      ? [{ to: "/team", label: "团队成员", icon: Users }]
      : []),
  ];

  const userAvatarTone = getTonalColorTokens(user?.calendar_color);

  const renderSidebarInner = (compact: boolean, isMobile: boolean) => (
    <div className="flex h-full flex-col bg-[var(--md-sys-color-surface-container-lowest)] text-[var(--md-sys-color-on-surface)] border-r border-border">
      {/* Brand Header */}
      <div
        className={`flex items-center border-b border-border/75 py-4 ${
          compact ? "justify-center px-2.5" : "justify-between px-4"
        }`}
      >
        <div className="flex items-center gap-2.5 min-w-0">
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[var(--md-sys-color-primary)] text-[var(--md-sys-color-on-primary)] shadow-sm">
            <Scale className="h-[18px] w-[18px]" aria-hidden="true" />
          </div>
          {!compact && (
            <p className="truncate text-[15px] font-semibold tracking-tight text-[var(--md-sys-color-on-surface)] lt-sidebar-label">
              LawTeam-OS
            </p>
          )}
        </div>

        {isMobile ? (
          <button
            ref={mobileCloseBtnRef}
            type="button"
            className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] hover:bg-[var(--md-sys-color-surface-container-high)] hover:text-[var(--md-sys-color-on-surface)]"
            onClick={() => setMobileNavOpen(false)}
            aria-label="关闭侧边导航"
          >
            <X className="h-5 w-5" aria-hidden="true" />
          </button>
        ) : (
          !compact && (
            <button
              type="button"
              onClick={() => setDesktopCollapsed(true)}
              aria-label="收起侧边栏"
              title="收起侧边栏"
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-[var(--md-sys-color-surface-container-high)] hover:text-[var(--md-sys-color-on-surface)]"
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
            className="inline-flex h-9 w-12 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-[var(--md-sys-color-surface-container-high)] hover:text-[var(--md-sys-color-on-surface)]"
          >
            <PanelLeftOpen className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Navigation Destinations */}
      <nav
        className={`flex-1 space-y-1.5 overflow-y-auto py-4 ${
          compact ? "px-2" : "px-3"
        }`}
        aria-label="主导航"
      >
        {navItems.map((item) => {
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
                  ? `group relative flex flex-col items-center justify-center gap-1 rounded-2xl px-1 py-1.5 text-[11px] font-medium transition-colors ${
                      isActive
                        ? "text-[var(--md-sys-color-primary)] font-semibold"
                        : "text-[var(--md-sys-color-on-surface-variant)] hover:text-[var(--md-sys-color-on-surface)]"
                    }`
                  : `group relative flex items-center justify-between rounded-full px-3.5 py-2.5 text-sm transition-colors ${
                      isActive
                        ? "bg-[var(--md-sys-color-primary-container)] text-[var(--md-sys-color-primary)] font-semibold ring-1 ring-primary/15"
                        : "text-[var(--md-sys-color-on-surface-variant)] font-medium hover:bg-[var(--md-sys-color-surface-container-low)] hover:text-[var(--md-sys-color-on-surface)]"
                    }`
              }
            >
              {({ isActive }) => (
                <>
                  {compact ? (
                    <>
                      <span
                        className={`relative flex h-8 w-14 items-center justify-center rounded-full transition-colors ${
                          isActive
                            ? "bg-[var(--md-sys-color-primary-container)] text-[var(--md-sys-color-primary)] ring-1 ring-primary/15"
                            : "group-hover:bg-[var(--md-sys-color-surface-container-low)]"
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
                      <span className="flex min-w-0 items-center gap-3">
                        <Icon className="h-[18px] w-[18px] shrink-0" aria-hidden="true" />
                        <span className="truncate lt-sidebar-label">{item.label}</span>
                      </span>
                      {typeof item.badge === "number" && item.badge > 0 && (
                        <span className="rounded-full bg-[var(--md-sys-color-error)] px-2 py-0.5 text-[11px] font-bold text-[var(--md-sys-color-on-error)] tabular-nums">
                          {item.badge}
                        </span>
                      )}
                    </>
                  )}
                </>
              )}
            </NavLink>
          );
        })}
      </nav>

      {/* Account Footer */}
      {user && (
        <div
          className={`border-t border-border/75 ${
            compact ? "p-2.5 flex flex-col items-center gap-2" : "px-3.5 py-3 flex items-center gap-2.5"
          }`}
        >
          <span
            className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full border text-sm font-semibold"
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
              <p className="truncate text-sm font-semibold text-[var(--md-sys-color-on-surface)]">
                {user.full_name}
              </p>
              <p className="truncate text-xs text-[var(--md-sys-color-on-surface-variant)]">
                {SYSTEM_ROLE_LABELS[user.system_role]}
              </p>
            </div>
          )}
          <button
            type="button"
            onClick={logout}
            title="退出登录"
            aria-label="退出登录"
            className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-[var(--md-sys-color-surface-container)] hover:text-[var(--md-sys-color-on-surface)]"
          >
            <LogOut className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      )}
    </div>
  );

  return (
    <div className="min-h-screen bg-[var(--md-sys-color-surface)] flex">
      {/* Desktop Sticky Animated Sidebar / Rail */}
      <aside
        className={`lt-sidebar hidden lg:block shrink-0 sticky top-0 h-screen overflow-hidden ${
          desktopCollapsed ? "w-[4.75rem]" : "w-64"
        }`}
      >
        {renderSidebarInner(desktopCollapsed, false)}
      </aside>

      {/* Mobile Top-Layer Navigation Drawer (<dialog> with smooth slide-in/out + scrim fade) */}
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
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-20 flex items-center justify-between border-b border-border bg-surface-lowest/95 backdrop-blur px-3 py-2 lg:hidden">
          <button
            type="button"
            aria-expanded={mobileNavOpen}
            aria-controls={mobileDrawerId}
            aria-label="打开导航菜单"
            onClick={() => setMobileNavOpen(true)}
            className="inline-flex h-10 w-10 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface)] transition-colors hover:bg-[var(--md-sys-color-surface-container)]"
          >
            <Menu className="h-5 w-5" aria-hidden="true" />
          </button>
          <span className="text-sm font-semibold tracking-tight text-[var(--md-sys-color-on-surface)]">
            LawTeam-OS
          </span>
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
            <span className="text-xs font-medium text-[var(--md-sys-color-on-surface-variant)] max-w-[72px] truncate">
              {user?.full_name}
            </span>
          </div>
        </header>

        <main className="flex-1 p-4 sm:p-6 lg:p-8 max-w-[1600px] w-full mx-auto">
          {children}
        </main>
      </div>
    </div>
  );
}
