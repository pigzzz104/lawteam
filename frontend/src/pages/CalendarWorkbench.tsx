import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import FullCalendar from "@fullcalendar/react";
import dayGridPlugin from "@fullcalendar/daygrid";
import timeGridPlugin from "@fullcalendar/timegrid";
import listPlugin from "@fullcalendar/list";
import interactionPlugin, { type DateClickArg } from "@fullcalendar/interaction";
import zhCnLocale from "@fullcalendar/core/locales/zh-cn";
import type { DatesSetArg, EventClickArg, EventContentArg, EventMountArg } from "@fullcalendar/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Ban,
  CalendarPlus,
  Check,
  CheckCircle2,
  ChevronDown,
  Copy,
  ExternalLink,
  Link2,
  MapPin,
  RefreshCw,
  RotateCcw,
  Trash2,
  X,
} from "lucide-react";
import { authApi, calendarApi, casesApi, inboxApi, usersApi } from "@/api/client";
import { ModalDialog } from "@/components/ModalDialog";
import { PageHeader } from "@/components/PageHeader";
import { CategoryBadge, RiskBadge } from "@/components/StatusBadges";
import {
  ConfirmDialog,
  MdCheckbox,
  MdSegmentedButton,
  MdSelect,
  ReminderOffsetsEditor,
} from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import {
  CASE_CATEGORY_META,
  DEFAULT_UNIFIED_REMINDER_RULES,
  HOLIDAY_ROLL_LABELS,
  NOTIFY_TARGET_LABELS,
  RISK_LEVEL_DEADLINE_PRESETS,
  RISK_LEVEL_OPTIONS,
  SCHEDULE_CATEGORY_LABELS,
  copyTextSafely,
  diffShanghaiDays,
  formatReminderRulesSummary,
  formatShanghaiDateTime,
  formatShanghaiTimeRange,
  getDeadlineCountdownMeta,
  getScheduleCountdownMeta,
  getTonalColorTokens,
  normalizeBrandHex,
  toShanghaiDateTimeLocal,
  toShanghaiIsoWithOffset,
  todayShanghaiIso,
} from "@/lib/domain";
import type {
  CalendarEventItem,
  CaseCategory,
  InboxTriageRead,
  NotifyTargetType,
  ReminderRule,
  RiskLevel,
  ScheduleConflictItem,
  ScheduleItem,
} from "@/types/api";

function formatConflictGapLabel(c: ScheduleConflictItem): string {
  if (c.overlap_type === "overlap" || c.gap_minutes <= 0) {
    return "时间重叠";
  }
  if (c.gap_minutes < 60) {
    return `间隔 ${c.gap_minutes} 分钟`;
  }
  const hours = Math.floor(c.gap_minutes / 60);
  const mins = c.gap_minutes % 60;
  return mins > 0 ? `间隔 ${hours} 小时 ${mins} 分钟` : `间隔 ${hours} 小时`;
}

function stripCaseNumberPrefix(text: string | null | undefined, caseNumber?: string | null): string {
  let cleaned = (text || "").trim();
  if (!cleaned) return "";
  if (caseNumber) {
    const escaped = caseNumber.trim().replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    cleaned = cleaned.replace(new RegExp(`^${escaped}[\\s\\-—:：/]*`), "").trim();
  }
  cleaned = cleaned
    .replace(/^[（(〔\[]\s*\d{4}\s*[）)\]〕]\s*[\u4e00-\u9fa5A-Za-z0-9]{1,16}第?\d+号[\s\-—:：/]*/, "")
    .trim();
  return cleaned;
}

function getCalendarDisplayParts(ev: CalendarEventItem): {
  caseDisplayName: string;
  eventLabel: string;
  location: string;
  caseNumber: string;
} {
  const caseNumber = (ev.case_number || "").trim();
  const rawClient = (ev.client_name || "").trim();
  const validClient = rawClient && rawClient !== "待补充委托人" ? rawClient : "";
  const strippedCaseTitle = stripCaseNumberPrefix(ev.case_title, caseNumber);
  const caseDisplayName =
    strippedCaseTitle && strippedCaseTitle !== "待补充案件"
      ? strippedCaseTitle
      : validClient || strippedCaseTitle || "";

  const isTentativePrefix = ev.title.startsWith("[待确认]");
  const rawEventTitle = ev.title.replace(/^\[待确认\]\s*/, "").trim();
  const strippedEvent = stripCaseNumberPrefix(rawEventTitle, caseNumber) || rawEventTitle;
  const eventLabel = isTentativePrefix ? `[待确认] ${strippedEvent}` : strippedEvent;

  return {
    caseDisplayName,
    eventLabel,
    location: (ev.location || "").trim(),
    caseNumber,
  };
}

export function CalendarWorkbench() {
  const { user, refreshUser } = useAuth();
  const queryClient = useQueryClient();
  const detailAsideRef = useRef<HTMLElement>(null);
  const calendarWrapperRef = useRef<HTMLDivElement>(null);
  const calendarRef = useRef<FullCalendar>(null);

  useEffect(() => {
    const el = calendarWrapperRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    let rafId = 0;
    const observer = new ResizeObserver(() => {
      if (rafId) window.cancelAnimationFrame(rafId);
      rafId = window.requestAnimationFrame(() => {
        calendarRef.current?.getApi().updateSize();
      });
    });
    observer.observe(el);
    return () => {
      if (rafId) window.cancelAnimationFrame(rafId);
      observer.disconnect();
    };
  }, []);

  const [scope, setScope] = useState<"my" | "team">("my");
  const [icsScope, setIcsScope] = useState<"my" | "team">("my");
  const [categoryFilter, setCategoryFilter] = useState<CaseCategory | "">("");
  const [lawyerFilterId, setLawyerFilterId] = useState<number | null>(null);
  const [includeCompleted, setIncludeCompleted] = useState(false);
  const [includeTentative, setIncludeTentative] = useState(true);
  const [visibleRange, setVisibleRange] = useState<{ start: string; end: string } | null>(null);

  const [selectedEvent, setSelectedEvent] = useState<CalendarEventItem | null>(null);
  const [icsModalOpen, setIcsModalOpen] = useState(false);
  const [icsMsg, setIcsMsg] = useState<string | null>(null);
  const [icsErr, setIcsErr] = useState<string | null>(null);
  const [createModalOpen, setCreateModalOpen] = useState(false);
  const [createKind, setCreateKind] = useState<"schedule" | "deadline">("schedule");
  const [copiedIcs, setCopiedIcs] = useState(false);
  const [rotateIcsConfirmOpen, setRotateIcsConfirmOpen] = useState(false);
  const [deleteScheduleTarget, setDeleteScheduleTarget] = useState<CalendarEventItem | null>(null);

  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [createError, setCreateError] = useState<string | null>(null);

  const [overrideDate, setOverrideDate] = useState("");
  const [overrideReason, setOverrideReason] = useState("");
  const [notifyTargetType, setNotifyTargetType] = useState<NotifyTargetType>("case_team");

  const [newCaseId, setNewCaseId] = useState<string>("");
  const [newTitle, setNewTitle] = useState("");
  const [newSchedCat, setNewSchedCat] = useState("hearing");
  const [newStartDt, setNewStartDt] = useState(`${todayShanghaiIso()}T09:30`);
  const [newEndDt, setNewEndDt] = useState(`${todayShanghaiIso()}T11:00`);
  const [newLocation, setNewLocation] = useState("");
  const [newDueDate, setNewDueDate] = useState(todayShanghaiIso());
  const [newRiskLevel, setNewRiskLevel] = useState<RiskLevel>("normal");
  const [newDlRules, setNewDlRules] = useState<ReminderRule[]>(() =>
    RISK_LEVEL_DEADLINE_PRESETS.high.offsets.map((d) => ({
      unit: "day",
      value: d,
      at_time: "09:00",
    }))
  );
  const [newSchedRules, setNewSchedRules] = useState<ReminderRule[]>(
    DEFAULT_UNIFIED_REMINDER_RULES
  );
  const [newExactAlerts, setNewExactAlerts] = useState<string[]>([]);
  const [newLegalBasis, setNewLegalBasis] = useState("");
  const [newApplyRoll, setNewApplyRoll] = useState(true);

  const defaultDeadlineRulesForRisk = (risk: RiskLevel): ReminderRule[] => {
    const userDayRules = (user?.default_reminder_rules ?? []).filter(
      (r) => r.unit === "day" || r.unit === "week"
    );
    if (userDayRules.length > 0) return userDayRules.map((r) => ({ ...r }));
    const atTime = user?.deadline_notify_time || "09:00";
    return RISK_LEVEL_DEADLINE_PRESETS[risk].offsets.map((d) => ({
      unit: "day" as const,
      value: d,
      at_time: atTime,
    }));
  };

  const defaultScheduleRules = (): ReminderRule[] => {
    const userRules = user?.default_reminder_rules ?? [];
    if (userRules.length > 0) return userRules.map((r) => ({ ...r }));
    return DEFAULT_UNIFIED_REMINDER_RULES.map((r) => ({ ...r }));
  };

  const calendarQuery = useQuery({
    queryKey: [
      "calendar",
      scope,
      categoryFilter,
      includeCompleted,
      includeTentative,
      visibleRange?.start ?? "",
      visibleRange?.end ?? "",
    ],
    queryFn: () =>
      calendarApi.events({
        scope,
        start: visibleRange?.start,
        end: visibleRange?.end,
        case_category: categoryFilter || undefined,
        include_completed: includeCompleted,
        include_tentative: includeTentative,
      }),
    placeholderData: (prev) => prev,
  });

  const casesQuery = useQuery({
    queryKey: ["cases", "compact-for-calendar"],
    queryFn: () => casesApi.list({ is_archived: false }),
  });

  const usersQuery = useQuery({
    queryKey: ["users", "all"],
    queryFn: usersApi.list,
  });

  const deadlineDetailQuery = useQuery({
    queryKey: ["case-detail-for-cal", selectedEvent?.case_id],
    queryFn: () => casesApi.detail(selectedEvent!.case_id!),
    enabled: Boolean(selectedEvent?.source_type === "deadline" && selectedEvent?.case_id),
  });

  const activeDeadline = useMemo(() => {
    if (!selectedEvent || selectedEvent.source_type !== "deadline") return null;
    return deadlineDetailQuery.data?.deadlines.find((d) => d.id === selectedEvent.record_id) ?? null;
  }, [deadlineDetailQuery.data, selectedEvent]);

  const isPrivateDeadlineCase = useMemo(() => {
    if (!selectedEvent || selectedEvent.source_type !== "deadline") return false;
    const visibility =
      deadlineDetailQuery.data?.case.visibility ??
      (selectedEvent.case_id
        ? (casesQuery.data ?? []).find((c) => c.id === selectedEvent.case_id)?.visibility
        : undefined);
    return visibility === "private";
  }, [selectedEvent, deadlineDetailQuery.data, casesQuery.data]);

  const activeUsers = useMemo(
    () => (usersQuery.data ?? []).filter((u) => u.is_active),
    [usersQuery.data]
  );

  useEffect(() => {
    if (!activeDeadline) return;
    setNotifyTargetType(activeDeadline.notify_target_type);
    setOverrideDate(activeDeadline.due_date);
  }, [activeDeadline]);

  useEffect(() => {
    if (!selectedEvent) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (
        e.key === "Escape" &&
        !createModalOpen &&
        !icsModalOpen &&
        !deleteScheduleTarget &&
        !rotateIcsConfirmOpen
      ) {
        setSelectedEvent(null);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [selectedEvent, createModalOpen, icsModalOpen, deleteScheduleTarget, rotateIcsConfirmOpen]);

  const ownerPills = useMemo(() => {
    if (scope !== "team") return [];
    const map = new Map<number, { id: number; name: string; color: string }>();
    for (const u of usersQuery.data ?? []) {
      if (!u.is_active) continue;
      map.set(u.id, { id: u.id, name: u.full_name, color: normalizeBrandHex(u.calendar_color) });
    }
    for (const ev of calendarQuery.data?.items ?? []) {
      if (ev.owner_id && ev.owner_name && !map.has(ev.owner_id)) {
        map.set(ev.owner_id, {
          id: ev.owner_id,
          name: ev.owner_name,
          color: normalizeBrandHex(ev.color),
        });
      }
    }
    return Array.from(map.values());
  }, [scope, usersQuery.data, calendarQuery.data?.items]);

  const filteredItems = useMemo(() => {
    const items = calendarQuery.data?.items ?? [];
    if (lawyerFilterId === null) return items;
    return items.filter((item) => item.owner_id === lawyerFilterId);
  }, [calendarQuery.data?.items, lawyerFilterId]);

  const fcEvents = useMemo(
    () =>
      filteredItems.map((ev) => {
        const tone = getTonalColorTokens(ev.color);
        const parts = getCalendarDisplayParts(ev);
        const compactTitle = parts.caseDisplayName
          ? `${parts.caseDisplayName} ${parts.eventLabel}`
          : parts.eventLabel;
        const isSelected = selectedEvent?.id === ev.id;
        const deadlineDays =
          ev.source_type === "deadline" && !ev.is_completed
            ? diffShanghaiDays(ev.due_date || ev.start)
            : null;
        const isUrgentDeadline = deadlineDays !== null && deadlineDays <= 0;

        const bgColor = ev.is_tentative
          ? "var(--md-sys-color-surface-container-low)"
          : isUrgentDeadline
            ? "var(--md-sys-color-error-container)"
            : tone.softBg;
        const borderColor = ev.is_tentative
          ? "var(--md-sys-color-outline)"
          : isUrgentDeadline
            ? "var(--md-sys-color-error-outline)"
            : tone.border;
        const textColor = ev.is_tentative
          ? "var(--md-sys-color-on-surface-variant)"
          : isUrgentDeadline
            ? "var(--md-sys-color-on-error-container)"
            : tone.ink;
        const accentHex = isUrgentDeadline ? "var(--md-sys-color-error)" : tone.accent;

        return {
          id: ev.id,
          title: compactTitle,
          start: ev.start,
          end: ev.end,
          allDay: ev.all_day,
          backgroundColor: bgColor,
          borderColor,
          textColor,
          classNames: [
            ev.is_tentative ? "fc-event-tentative" : "",
            ev.is_completed ? "fc-event-completed" : "",
            isUrgentDeadline ? "fc-event-deadline-urgent" : "",
            isSelected ? "fc-event-selected" : "",
          ].filter(Boolean),
          extendedProps: { ...ev, _accentHex: accentHex },
        };
      }),
    [filteredItems, selectedEvent?.id]
  );

  const renderCalendarEventContent = (arg: EventContentArg) => {
    const ev = arg.event.extendedProps as CalendarEventItem;
    const parts = getCalendarDisplayParts(ev);
    const isList = arg.view.type.startsWith("list");
    const isDeadline = ev.source_type === "deadline";
    const dlCountdown = isDeadline ? getDeadlineCountdownMeta(ev.due_date || ev.start, ev.is_completed) : null;
    const schedCountdown = !isDeadline && !ev.is_completed ? getScheduleCountdownMeta(ev.start) : null;

    if (isList) {
      return (
        <div className="min-w-0 space-y-0.5 py-0.5">
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-[13px] leading-snug">
            {parts.caseDisplayName && (
              <span className="font-semibold text-[var(--md-sys-color-on-surface)]">
                {parts.caseDisplayName}
              </span>
            )}
            <span className="font-medium text-[var(--md-sys-color-primary)]">
              {parts.eventLabel}
            </span>
            {parts.location && (
              <span className="inline-flex items-center gap-1 text-xs text-[var(--md-sys-color-on-surface)]">
                <MapPin className="h-3 w-3 shrink-0 text-[var(--md-sys-color-primary)]" aria-hidden="true" />
                <span>{parts.location}</span>
              </span>
            )}
            {dlCountdown && !ev.is_completed && (
              <span className={`text-xs tabular-nums ${dlCountdown.textClass}`}>
                {dlCountdown.label}
              </span>
            )}
            {schedCountdown && (
              <span className={`text-xs tabular-nums ${schedCountdown.textClass}`}>
                {schedCountdown.label}
              </span>
            )}
            {!isDeadline && !ev.is_completed && (ev.conflicts?.length ?? 0) > 0 && (
              <span className="inline-flex items-center gap-1 text-xs font-medium text-[var(--md-sys-color-on-warning-container)]">
                <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
                <span>撞期</span>
              </span>
            )}
          </div>
          {(parts.caseNumber || (scope === "team" && ev.owner_name)) && (
            <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] text-[var(--md-sys-color-on-surface-variant)]">
              {parts.caseNumber && <span className="tabular-nums">{parts.caseNumber}</span>}
              {parts.caseNumber && scope === "team" && ev.owner_name && (
                <span aria-hidden="true" className="lt-vsep" />
              )}
              {scope === "team" && ev.owner_name && <span>{ev.owner_name}</span>}
            </div>
          )}
        </div>
      );
    }

    return (
      <div className="w-full min-w-0 space-y-0.5 overflow-hidden">
        <div className="flex items-baseline gap-1 min-w-0 truncate">
          {arg.timeText && (
            <span className="shrink-0 text-[10px] font-semibold opacity-80 tabular-nums">
              {arg.timeText}
            </span>
          )}
          {parts.caseDisplayName && (
            <span className="shrink-0 font-bold">{parts.caseDisplayName}</span>
          )}
          <span className="min-w-0 truncate font-medium opacity-95">{parts.eventLabel}</span>
          {!isDeadline && !ev.is_completed && (ev.conflicts?.length ?? 0) > 0 && (
            <span className="ml-auto inline-flex shrink-0 items-center text-[var(--md-sys-color-on-warning-container)]">
              <AlertTriangle className="h-3 w-3" aria-hidden="true" />
              <span className="sr-only">日程撞期</span>
            </span>
          )}
        </div>
        {parts.location && (
          <div className="flex items-center gap-1 min-w-0 text-[10.5px] opacity-85">
            <MapPin className="h-2.5 w-2.5 shrink-0" aria-hidden="true" />
            <span className="truncate">{parts.location}</span>
          </div>
        )}
      </div>
    );
  };

  const handleEventDidMount = (info: EventMountArg) => {
    const props = info.event.extendedProps as CalendarEventItem & { _accentHex?: string };
    if (!info.el.classList.contains("fc-list-event") && !props.is_tentative && props._accentHex) {
      info.el.style.borderLeftColor = props._accentHex;
    }
    const parts = getCalendarDisplayParts(props);
    const timePart = props.all_day
      ? props.due_date || props.start.slice(0, 10)
      : formatShanghaiTimeRange(props.start, props.end);
    const tooltip = [
      parts.caseDisplayName,
      parts.eventLabel,
      timePart,
      parts.location ? `地点 ${parts.location}` : "",
      parts.caseNumber,
      !props.is_completed && (props.conflicts?.length ?? 0) > 0
        ? `撞期 ${props.conflicts!.map((c) => `${c.title} ${formatConflictGapLabel(c)}`).join("、")}`
        : "",
    ]
      .filter(Boolean)
      .join(" ");
    info.el.title = tooltip;
  };

  const invalidateAllCalendar = () => {
    queryClient.invalidateQueries({ queryKey: ["calendar"] });
    queryClient.invalidateQueries({ queryKey: ["case-detail-for-cal"] });
    queryClient.invalidateQueries({ queryKey: ["case-detail"] });
    queryClient.invalidateQueries({ queryKey: ["case-schedules"] });
    queryClient.invalidateQueries({ queryKey: ["case-audit-logs"] });
    queryClient.invalidateQueries({ queryKey: ["cases"] });
    queryClient.invalidateQueries({ queryKey: ["inbox"] });
  };

  const quickConfirmTriageMut = useMutation({
    mutationFn: async (ev: CalendarEventItem) => {
      if (!ev.case_id) throw new Error("未关联案件，请前往收件箱选择案件后确认");
      let triage: InboxTriageRead;
      try {
        triage = await inboxApi.get(ev.record_id);
      } catch (err) {
        const msg = err instanceof Error ? err.message : "无法获取待确认记录详情";
        throw new Error(`无法获取待确认记录详情，已中止确认：${msg}`);
      }
      if (!triage) {
        throw new Error("未找到对应的收件箱记录，请刷新日历后重试");
      }
      const p = triage.extracted_payload ?? {};
      const cleanTitle = ev.title.replace(/^\[待确认\]\s*/, "").trim() || "开庭审理";
      const extractedEventType =
        typeof p.event_type_guess === "string" && p.event_type_guess.trim()
          ? p.event_type_guess.trim()
          : null;
      const extractedEventDate =
        typeof p.event_date === "string" && /^\d{4}-\d{2}-\d{2}/.test(p.event_date)
          ? p.event_date.slice(0, 10)
          : extractedEventType
            ? ev.start.slice(0, 10)
            : null;
      const hasHearing = !ev.all_day && ev.end > ev.start;

      return inboxApi.confirm(ev.record_id, {
        case_id: ev.case_id,
        event_type: extractedEventType,
        event_date: extractedEventDate,
        authority_specified_days:
          typeof p.authority_specified_days === "number" ? p.authority_specified_days : null,
        new_stage: null,
        create_hearing: hasHearing
          ? {
              category: "hearing",
              title: cleanTitle,
              start_time: ev.start,
              end_time: ev.end,
              location:
                (typeof p.hearing_location === "string" && p.hearing_location) ||
                ev.location ||
                null,
              risk_level: ev.risk_level,
            }
          : null,
      });
    },
    onSuccess: (res) => {
      invalidateAllCalendar();
      setSelectedEvent(null);
      setErrorMsg(null);
      setActionMsg(`已确认入案（生成 ${res.generated_deadline_count} 条期限），并同步日历`);
    },
    onError: (err: Error) => {
      setActionMsg(null);
      setErrorMsg(err.message);
    },
  });

  const quickIgnoreTriageMut = useMutation({
    mutationFn: (triageId: number) => inboxApi.ignore(triageId),
    onSuccess: () => {
      invalidateAllCalendar();
      setSelectedEvent(null);
      setErrorMsg(null);
      setActionMsg("已忽略该待确认预览日程");
    },
    onError: (err: Error) => {
      setActionMsg(null);
      setErrorMsg(err.message);
    },
  });

  const updateDeadlineMut = useMutation({
    mutationFn: ({
      deadlineId,
      payload,
    }: {
      deadlineId: number;
      payload: Parameters<typeof calendarApi.updateDeadline>[1];
    }) => calendarApi.updateDeadline(deadlineId, payload),
    onSuccess: (updated) => {
      invalidateAllCalendar();
      setErrorMsg(null);
      setActionMsg("期限已更新并同步日历");
      if (selectedEvent) {
        setSelectedEvent({
          ...selectedEvent,
          is_completed: updated.is_completed,
          risk_level: updated.risk_level,
          due_date: updated.due_date,
          raw_due_date: updated.raw_due_date,
          roll_reason: updated.roll_reason,
          legal_basis: updated.legal_basis,
          start: updated.due_date,
          end: updated.due_date,
          is_manual_override: updated.is_manual_override,
          notify_target_type: updated.notify_target_type,
          custom_notify_user_ids: updated.custom_notify_user_ids,
          reminder_offsets_days: updated.reminder_offsets_days,
          reminder_rules: updated.reminder_rules,
          personal_custom_alerts: user
            ? (updated.personal_custom_alerts ?? []).filter((a) => a.user_id === user.id)
            : [],
        });
      }
    },
    onError: (err: Error) => {
      setActionMsg(null);
      setErrorMsg(err.message);
    },
  });

  const updateScheduleMut = useMutation({
    mutationFn: ({
      scheduleId,
      payload,
    }: {
      scheduleId: number;
      payload: Parameters<typeof calendarApi.updateSchedule>[1];
    }) => calendarApi.updateSchedule(scheduleId, payload),
    onSuccess: (updated) => {
      invalidateAllCalendar();
      setErrorMsg(null);
      const conflictNote =
        !updated.is_completed && (updated.conflicts?.length ?? 0) > 0
          ? `，与「${updated.conflicts![0].title}」${formatConflictGapLabel(updated.conflicts![0])}`
          : "";
      setActionMsg(`日程已更新${conflictNote}`);
      if (selectedEvent) {
        setSelectedEvent({
          ...selectedEvent,
          is_completed: updated.is_completed,
          risk_level: updated.risk_level,
          notify_target_type: updated.notify_target_type,
          custom_notify_user_ids: updated.custom_notify_user_ids,
          reminder_offsets_minutes: updated.reminder_offsets_minutes,
          reminder_rules: updated.reminder_rules,
          conflicts: updated.conflicts ?? [],
          personal_custom_alerts: user
            ? (updated.personal_custom_alerts ?? []).filter((a) => a.user_id === user.id)
            : [],
        });
      }
    },
    onError: (err: Error) => {
      setActionMsg(null);
      setErrorMsg(err.message);
    },
  });

  const deleteScheduleMut = useMutation({
    mutationFn: (scheduleId: number) => calendarApi.deleteSchedule(scheduleId),
    onSuccess: () => {
      invalidateAllCalendar();
      setDeleteScheduleTarget(null);
      setSelectedEvent(null);
      setErrorMsg(null);
      setActionMsg("日程已删除");
    },
    onError: (err: Error) => {
      setDeleteScheduleTarget(null);
      setActionMsg(null);
      setErrorMsg(err.message);
    },
  });

  const createItemMut = useMutation({
    mutationFn: async () => {
      const exactAlertPayload =
        user && newExactAlerts.length > 0
          ? newExactAlerts
              .map((dt) => toShanghaiIsoWithOffset(dt))
              .filter(Boolean)
              .map((fire_at) => ({ user_id: user.id, fire_at }))
          : [];
      if (createKind === "schedule") {
        const startIso = toShanghaiIsoWithOffset(newStartDt);
        const endIso = toShanghaiIsoWithOffset(newEndDt);
        const startMs = new Date(startIso).getTime();
        const endMs = new Date(endIso).getTime();
        if (Number.isNaN(startMs) || Number.isNaN(endMs) || endMs <= startMs) {
          throw new Error("日程结束时间必须晚于开始时间");
        }
        return calendarApi.createSchedule({
          case_id: newCaseId ? Number(newCaseId) : null,
          category: newSchedCat,
          title: newTitle.trim(),
          start_time: startIso,
          end_time: endIso,
          location: newLocation.trim() || null,
          risk_level: newRiskLevel,
          reminder_rules: newSchedRules,
          personal_custom_alerts: exactAlertPayload,
        });
      }
      if (!newCaseId) {
        throw new Error("创建自定义期限必须关联一个案件");
      }
      const selectedCaseObj = (casesQuery.data ?? []).find((c) => String(c.id) === newCaseId);
      const isPrivateSelectedCase = selectedCaseObj?.visibility === "private";
      return calendarApi.createDeadline({
        case_id: Number(newCaseId),
        title: newTitle.trim(),
        due_date: newDueDate,
        legal_basis: newLegalBasis.trim() || null,
        apply_holiday_roll: newApplyRoll,
        risk_level: newRiskLevel,
        reminder_rules: newDlRules,
        personal_custom_alerts: exactAlertPayload,
        ...(isPrivateSelectedCase
          ? {
              notify_target_type: "self" as NotifyTargetType,
              notify_owner_id: selectedCaseObj.owner_id,
            }
          : {}),
      });
    },
    onSuccess: (created) => {
      invalidateAllCalendar();
      setCreateModalOpen(false);
      setCreateError(null);
      setNewTitle("");
      setNewLocation("");
      setNewLegalBasis("");
      setErrorMsg(null);
      const createdSched = created as Partial<ScheduleItem> | undefined;
      const firstConflict = createdSched?.conflicts?.[0];
      setActionMsg(
        firstConflict
          ? `已新增日程，与「${firstConflict.title}」${formatConflictGapLabel(firstConflict)}`
          : "已新增到协同日历"
      );
    },
    onError: (err: Error) => setCreateError(err.message),
  });

  const rotateIcsMut = useMutation({
    mutationFn: () => authApi.updateMe({ rotate_ics_token: true }),
    onSuccess: async () => {
      await refreshUser();
      setRotateIcsConfirmOpen(false);
      setIcsErr(null);
      setIcsMsg("已更换订阅链接，请重新复制并添加到日历订阅");
    },
    onError: (err: Error) => {
      setRotateIcsConfirmOpen(false);
      setIcsMsg(null);
      setIcsErr(err.message);
    },
  });

  const handleEventClick = (arg: EventClickArg) => {
    const ev = arg.event.extendedProps as CalendarEventItem;
    setSelectedEvent(ev);
    setActionMsg(null);
    setErrorMsg(null);
    setOverrideDate(ev.due_date || ev.start.slice(0, 10));
    setOverrideReason("");
    if (window.innerWidth < 1280) {
      window.setTimeout(() => {
        detailAsideRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }, 60);
    }
  };

  const handleDatesSet = (arg: DatesSetArg) => {
    const start = arg.startStr.slice(0, 10);
    const end = arg.endStr.slice(0, 10);
    setVisibleRange((prev) => (prev?.start === start && prev?.end === end ? prev : { start, end }));
  };

  const openCreateModal = (presetDate?: string, presetStartTime?: string) => {
    const targetDate = presetDate || todayShanghaiIso();
    const startClock = presetStartTime || "09:30";
    const [sh, sm] = startClock.split(":").map(Number);
    const endHour = Math.min(23, (Number.isFinite(sh) ? sh : 9) + 1);
    const endClock = `${String(endHour).padStart(2, "0")}:${String(Number.isFinite(sm) ? sm : 30).padStart(2, "0")}`;

    setCreateKind("schedule");
    setNewCaseId(casesQuery.data?.[0] ? String(casesQuery.data[0].id) : "");
    setNewTitle("");
    setNewSchedCat("hearing");
    setNewStartDt(`${targetDate}T${startClock}`);
    setNewEndDt(`${targetDate}T${endClock}`);
    setNewLocation("");
    setNewDueDate(targetDate);
    setNewRiskLevel("normal");
    setNewDlRules(defaultDeadlineRulesForRisk("high"));
    setNewSchedRules(defaultScheduleRules());
    setNewExactAlerts([]);
    setNewLegalBasis("");
    setNewApplyRoll(true);
    setCreateError(null);
    setCreateModalOpen(true);
  };

  const handleDateClick = (arg: DateClickArg) => {
    const datePart = arg.dateStr.slice(0, 10);
    const timeMatch = !arg.allDay ? arg.dateStr.match(/T(\d{2}:\d{2})/) : null;
    openCreateModal(datePart, timeMatch ? timeMatch[1] : undefined);
  };

  const icsUrl = user
    ? `${window.location.origin}/api/calendar/ics/${user.ics_feed_token}.ics?scope=${icsScope}`
    : "";

  const copyIcsUrl = async () => {
    if (!icsUrl) return;
    const ok = await copyTextSafely(icsUrl);
    if (!ok) {
      setIcsMsg(null);
      setIcsErr("剪贴板权限受限，请手动选中复制");
      return;
    }
    setIcsErr(null);
    setCopiedIcs(true);
    window.setTimeout(() => setCopiedIcs(false), 2000);
  };

  const ownPersonalAlerts = useMemo(() => {
    if (!user) return [];
    const list =
      selectedEvent?.source_type === "deadline"
        ? (activeDeadline?.personal_custom_alerts ?? selectedEvent.personal_custom_alerts ?? [])
        : (selectedEvent?.personal_custom_alerts ?? []);
    return list.filter((a) => a.user_id === user.id);
  }, [activeDeadline, selectedEvent, user]);

  const ownExactLocalTimes = useMemo(
    () => ownPersonalAlerts.map((a) => toShanghaiDateTimeLocal(a.fire_at)).filter(Boolean),
    [ownPersonalAlerts]
  );

  const initialCalView =
    typeof window !== "undefined" && window.innerWidth < 768 ? "listMonth" : "dayGridMonth";

  return (
    <div>
      <PageHeader
        title="日程日历"
        actions={
          <>
            <MdSegmentedButton<"my" | "team">
              value={scope}
              onChange={(next) => {
                setScope(next);
                if (next === "my") setLawyerFilterId(null);
              }}
              ariaLabel="日历视图视角"
              options={[
                { value: "my", label: "我的日程" },
                { value: "team", label: "团队总览" },
              ]}
            />
            <span aria-hidden="true" className="hidden sm:inline-block h-5 w-px bg-[var(--md-sys-color-outline-variant)]" />
            <button
              type="button"
              onClick={() => {
                setIcsScope(scope);
                setIcsMsg(null);
                setIcsErr(null);
                setIcsModalOpen(true);
              }}
              className="lt-btn-secondary"
            >
              <Link2 className="h-3.5 w-3.5" aria-hidden="true" />
              <span>日历订阅</span>
            </button>
            <button type="button" onClick={() => openCreateModal()} className="lt-btn-primary">
              <CalendarPlus className="h-3.5 w-3.5" aria-hidden="true" />
              <span>新建日程</span>
            </button>
          </>
        }
      />

      <div className="lt-page-body">

      {actionMsg && !selectedEvent && (
        <div role="status" className="lt-alert-success">
          {actionMsg}
        </div>
      )}
      {errorMsg && !selectedEvent && (
        <div role="alert" className="lt-alert-error">
          {errorMsg}
        </div>
      )}

      {(calendarQuery.data?.conflicts.length ?? 0) > 0 && (
        <div role="alert" className="lt-alert-error space-y-1.5">
          <div className="flex items-center gap-2 font-semibold text-sm tabular-nums">
            <AlertTriangle className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>检测到 {calendarQuery.data!.conflicts.length} 项同律师时间冲突：</span>
          </div>
          <ul className="list-disc pl-6 text-xs space-y-1">
            {calendarQuery.data!.conflicts.map((c, idx) => (
              <li key={`${c.schedule_id_a}-${c.schedule_id_b}-${idx}`}>
                <span className="font-semibold">{c.user_name}</span>：{c.message}（
                <span className="tabular-nums">
                  {formatShanghaiDateTime(c.overlap_start)} - {formatShanghaiDateTime(c.overlap_end)}
                </span>
                ）
              </li>
            ))}
          </ul>
        </div>
      )}

      <search aria-label="日历筛选" className="lt-card p-3.5 sm:px-4 space-y-2.5">
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
          <div className="lt-scroll-strip">
            <button
              type="button"
              aria-pressed={categoryFilter === ""}
              onClick={() => setCategoryFilter("")}
              className={`lt-chip ${categoryFilter === "" ? "lt-chip-active" : ""}`}
            >
              全部
            </button>
            {(Object.keys(CASE_CATEGORY_META) as CaseCategory[]).map((cat) => (
              <button
                key={cat}
                type="button"
                aria-pressed={categoryFilter === cat}
                title={CASE_CATEGORY_META[cat].label}
                onClick={() => setCategoryFilter(cat)}
                className={`lt-chip ${categoryFilter === cat ? "lt-chip-active" : ""}`}
              >
                {CASE_CATEGORY_META[cat].shortLabel}
              </button>
            ))}
          </div>

          <div className="flex flex-wrap items-center gap-4">
            <MdCheckbox
              checked={includeTentative}
              onChange={setIncludeTentative}
              label={<span className="text-[13px] font-medium">待确认</span>}
            />
            <MdCheckbox
              checked={includeCompleted}
              onChange={setIncludeCompleted}
              label={<span className="text-[13px] font-medium">已办结</span>}
            />
          </div>
        </div>

        {ownerPills.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
            <button
              type="button"
              aria-pressed={lawyerFilterId === null}
              onClick={() => setLawyerFilterId(null)}
              className={`lt-chip ${lawyerFilterId === null ? "lt-chip-active" : ""}`}
            >
              全部成员
            </button>
            {ownerPills.map((p) => (
              <button
                key={p.id}
                type="button"
                aria-pressed={lawyerFilterId === p.id}
                onClick={() => setLawyerFilterId(lawyerFilterId === p.id ? null : p.id)}
                className={`lt-chip ${lawyerFilterId === p.id ? "lt-chip-active" : ""}`}
              >
                <span aria-hidden="true" className="h-2 w-2 rounded-full" style={{ backgroundColor: p.color }} />
                <span>{p.name}</span>
              </button>
            ))}
          </div>
        )}
      </search>

      <div className="grid grid-cols-1 xl:grid-cols-12 gap-5 items-start">
        <div
          ref={calendarWrapperRef}
          className={`${selectedEvent ? "xl:col-span-8" : "xl:col-span-12"} lt-card p-4 overflow-x-auto`}
        >
          {calendarQuery.isError ? (
            <div role="alert" className="lt-alert-error flex items-center justify-between gap-3">
              <span>日历数据加载失败，请重试。</span>
              <button type="button" onClick={() => calendarQuery.refetch()} className="lt-btn-secondary lt-btn-sm">
                重新加载
              </button>
            </div>
          ) : calendarQuery.isLoading && !calendarQuery.data ? (
            <p className="py-16 text-center text-sm text-[var(--md-sys-color-on-surface-variant)]">
              正在加载协同日历...
            </p>
          ) : (
            <FullCalendar
              ref={calendarRef}
              plugins={[dayGridPlugin, timeGridPlugin, listPlugin, interactionPlugin]}
              initialView={initialCalView}
              locale={zhCnLocale}
              headerToolbar={{
                left: "prev,next today",
                center: "title",
                right: "dayGridMonth,timeGridWeek,listMonth",
              }}
              datesSet={handleDatesSet}
              events={fcEvents}
              eventContent={renderCalendarEventContent}
              eventDidMount={handleEventDidMount}
              eventClick={handleEventClick}
              dateClick={handleDateClick}
              height="auto"
              dayMaxEvents={4}
            />
          )}
        </div>

        {selectedEvent && (
          <aside
            ref={detailAsideRef}
            aria-label="日程与期限详情"
            className="xl:col-span-4 lt-card p-5 space-y-4 xl:sticky xl:top-2"
          >
            {(() => {
              const parts = getCalendarDisplayParts(selectedEvent);
              const isDeadline = selectedEvent.source_type === "deadline";
              const dlCountdown = isDeadline
                ? getDeadlineCountdownMeta(selectedEvent.due_date || selectedEvent.start, selectedEvent.is_completed)
                : null;
              const schedCountdown = !isDeadline
                ? getScheduleCountdownMeta(selectedEvent.start)
                : null;

              return (
                <>
                  <div className="space-y-2">
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                        <RiskBadge risk={selectedEvent.risk_level} />
                        {selectedEvent.case_category && <CategoryBadge category={selectedEvent.case_category} />}
                        {selectedEvent.is_tentative && (
                          <span className="rounded-full bg-[var(--md-sys-color-surface-container-high)] px-2 py-0.5 text-xs font-medium text-[var(--md-sys-color-on-surface-variant)]">
                            待确认
                          </span>
                        )}
                        {selectedEvent.is_manual_override && (
                          <span className="rounded-full bg-[var(--md-sys-color-warning-container)] px-2 py-0.5 text-xs font-medium text-[var(--md-sys-color-on-warning-container)]">
                            手动调整
                          </span>
                        )}
                      </div>
                      <button
                        type="button"
                        onClick={() => setSelectedEvent(null)}
                        aria-label="收起详情"
                        title="收起详情 (Esc)"
                        className="lt-icon-btn"
                      >
                        <X className="h-4 w-4" aria-hidden="true" />
                      </button>
                    </div>
                    <h2 className="text-base font-semibold text-[var(--md-sys-color-on-surface)] leading-snug break-words [text-wrap:pretty]">
                      {parts.caseDisplayName ? (
                        <>
                          <span>{parts.caseDisplayName}</span>
                          <span className="mx-1.5 font-normal text-[var(--md-sys-color-outline)]">/</span>
                          <span>{parts.eventLabel}</span>
                        </>
                      ) : (
                        parts.eventLabel
                      )}
                    </h2>
                    {parts.location && (
                      <p className="flex items-center gap-1.5 text-[13px] font-medium text-[var(--md-sys-color-primary)]">
                        <MapPin className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                        <span>{parts.location}</span>
                      </p>
                    )}
                    {parts.caseNumber && (
                      <p className="text-xs text-[var(--md-sys-color-on-surface-variant)] tabular-nums">
                        {parts.caseNumber}
                      </p>
                    )}
                  </div>

                  {actionMsg && (
                    <div role="status" className="lt-alert-success">
                      {actionMsg}
                    </div>
                  )}
                  {errorMsg && (
                    <div role="alert" className="lt-alert-error">
                      {errorMsg}
                    </div>
                  )}

                  {/* Concise Metadata */}
                  <dl className="lt-section-divider space-y-2.5 text-[13px]">
                    <div className="flex items-baseline justify-between gap-3">
                      <dt className="text-[var(--md-sys-color-on-surface-variant)] shrink-0">
                        {isDeadline
                          ? "到期日"
                          : SCHEDULE_CATEGORY_LABELS[selectedEvent.category || ""] || "时间"}
                      </dt>
                      <dd className="text-right tabular-nums">
                        <span className="font-semibold text-[var(--md-sys-color-on-surface)]">
                          {selectedEvent.all_day
                            ? selectedEvent.due_date || selectedEvent.start
                            : formatShanghaiTimeRange(selectedEvent.start, selectedEvent.end)}
                        </span>
                        {dlCountdown && (
                          <span className={`ml-2 text-xs tabular-nums ${dlCountdown.textClass}`}>
                            {dlCountdown.label}
                          </span>
                        )}
                        {!dlCountdown && schedCountdown && (
                          <span className={`ml-2 text-xs tabular-nums ${schedCountdown.textClass}`}>
                            {schedCountdown.label}
                          </span>
                        )}
                      </dd>
                    </div>
                    {selectedEvent.raw_due_date && selectedEvent.raw_due_date !== selectedEvent.start && (
                      <div className="flex justify-between gap-3">
                        <dt className="text-[var(--md-sys-color-on-surface-variant)] shrink-0">顺延前原日</dt>
                        <dd className="tabular-nums">{selectedEvent.raw_due_date}</dd>
                      </div>
                    )}
                    {selectedEvent.holiday_roll_mode && (
                      <div className="flex justify-between gap-3">
                        <dt className="text-[var(--md-sys-color-on-surface-variant)] shrink-0">顺延规则</dt>
                        <dd className="text-right">{HOLIDAY_ROLL_LABELS[selectedEvent.holiday_roll_mode]}</dd>
                      </div>
                    )}
                    {selectedEvent.roll_reason && (
                      <div className="flex justify-between gap-3">
                        <dt className="text-[var(--md-sys-color-on-surface-variant)] shrink-0">顺延说明</dt>
                        <dd className="text-right text-[var(--md-sys-color-on-surface)]">{selectedEvent.roll_reason}</dd>
                      </div>
                    )}
                    {selectedEvent.owner_name && (
                      <div className="flex justify-between gap-3">
                        <dt className="text-[var(--md-sys-color-on-surface-variant)] shrink-0">负责人</dt>
                        <dd className="text-right font-medium">{selectedEvent.owner_name}</dd>
                      </div>
                    )}
                    {selectedEvent.source_type === "schedule" &&
                      !selectedEvent.is_completed &&
                      (selectedEvent.conflicts?.length ?? 0) > 0 && (
                        <div className="flex items-baseline justify-between gap-3">
                          <dt className="text-[var(--md-sys-color-on-surface-variant)] shrink-0">
                            撞期日程
                          </dt>
                          <dd className="text-right space-y-1.5">
                            {selectedEvent.conflicts!.map((c) => (
                              <div key={c.schedule_id} className="leading-snug">
                                <div className="font-medium text-[var(--md-sys-color-on-warning-container)]">
                                  <span className="tabular-nums mr-1.5">
                                    {formatShanghaiTimeRange(c.start_time, c.end_time)}
                                  </span>
                                  <span>{c.title}</span>
                                </div>
                                <div className="text-xs text-[var(--md-sys-color-on-surface-variant)] tabular-nums">
                                  {formatConflictGapLabel(c)}
                                </div>
                              </div>
                            ))}
                          </dd>
                        </div>
                      )}
                  </dl>

                  {/* Primary Action Row */}
                  {isDeadline && (
                    <div className={`grid gap-2 pt-1 ${selectedEvent.case_id ? "grid-cols-2" : "grid-cols-1"}`}>
                      <button
                        type="button"
                        disabled={updateDeadlineMut.isPending}
                        onClick={() =>
                          updateDeadlineMut.mutate({
                            deadlineId: selectedEvent.record_id,
                            payload: { is_completed: !selectedEvent.is_completed },
                          })
                        }
                        className={selectedEvent.is_completed ? "lt-btn-secondary w-full" : "lt-btn-primary w-full"}
                      >
                        {selectedEvent.is_completed ? (
                          <>
                            <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>重新打开</span>
                          </>
                        ) : (
                          <>
                            <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>标记办结</span>
                          </>
                        )}
                      </button>
                      {selectedEvent.case_id && (
                        <Link to={`/cases/${selectedEvent.case_id}`} className="lt-btn-secondary w-full">
                          <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
                          <span>案件详情</span>
                        </Link>
                      )}
                    </div>
                  )}

                  {selectedEvent.source_type === "schedule" && (
                    <div className="space-y-2 pt-1">
                      <div className={`grid gap-2 ${selectedEvent.case_id ? "grid-cols-2" : "grid-cols-1"}`}>
                        <button
                          type="button"
                          disabled={updateScheduleMut.isPending}
                          onClick={() =>
                            updateScheduleMut.mutate({
                              scheduleId: selectedEvent.record_id,
                              payload: { is_completed: !selectedEvent.is_completed },
                            })
                          }
                          className={selectedEvent.is_completed ? "lt-btn-secondary w-full" : "lt-btn-primary w-full"}
                        >
                          <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                          <span>{selectedEvent.is_completed ? "重新打开" : "标记完成"}</span>
                        </button>
                        {selectedEvent.case_id && (
                          <Link
                            to={`/cases/${selectedEvent.case_id}?tab=schedules`}
                            className="lt-btn-secondary w-full"
                          >
                            <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>案件详情</span>
                          </Link>
                        )}
                      </div>
                      <button
                        type="button"
                        disabled={deleteScheduleMut.isPending}
                        onClick={() => setDeleteScheduleTarget(selectedEvent)}
                        className="lt-btn-danger w-full"
                      >
                        <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>删除此日程</span>
                      </button>

                      <div className="pt-1">
                        <details className="lt-disclosure">
                          <summary>
                            <span>提醒设置</span>
                            <span className="flex items-center gap-1.5 text-xs font-normal text-[var(--md-sys-color-on-surface-variant)]">
                              <span className="truncate max-w-[10.5rem] tabular-nums">
                                {formatReminderRulesSummary(
                                  selectedEvent.reminder_rules ?? [],
                                  ownExactLocalTimes.length
                                )}
                              </span>
                              <ChevronDown className="h-4 w-4 shrink-0 lt-disclosure-chevron" aria-hidden="true" />
                            </span>
                          </summary>
                          <div className="lt-disclosure-body space-y-3">
                            <div className="space-y-1.5">
                              <div className="flex items-center justify-between gap-2">
                                <span className="text-xs text-[var(--md-sys-color-on-surface-variant)]">
                                  提醒时间
                                </span>
                                <Link
                                  to="/settings?tab=offsets"
                                  className="text-xs font-medium text-[var(--md-sys-color-primary)] hover:underline"
                                >
                                  默认设置 →
                                </Link>
                              </div>
                              <ReminderOffsetsEditor
                                rules={selectedEvent.reminder_rules ?? []}
                                onChangeRules={(nextRules) =>
                                  updateScheduleMut.mutate({
                                    scheduleId: selectedEvent.record_id,
                                    payload: { reminder_rules: nextRules },
                                  })
                                }
                                exactAlerts={ownExactLocalTimes}
                                onChangeExactAlerts={(nextLocals) => {
                                  if (!user) return;
                                  updateScheduleMut.mutate({
                                    scheduleId: selectedEvent.record_id,
                                    payload: {
                                      personal_custom_alerts: nextLocals
                                        .map((dt) => toShanghaiIsoWithOffset(dt))
                                        .filter(Boolean)
                                        .map((fire_at) => ({ user_id: user.id, fire_at })),
                                    },
                                  });
                                }}
                                allowSubDay
                                defaultExactDateTime={toShanghaiDateTimeLocal(selectedEvent.start)}
                                defaultAtTime={user?.deadline_notify_time || "09:00"}
                                compact
                                layout="stack"
                                disabled={updateScheduleMut.isPending}
                              />
                            </div>

                            {selectedEvent.case_id && (
                              <div className="space-y-1.5 pt-1">
                                <label
                                  htmlFor="sched-notify-type"
                                  className="block text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
                                >
                                  接收范围
                                </label>
                                <MdSelect
                                  id="sched-notify-type"
                                  disabled={updateScheduleMut.isPending}
                                  value={selectedEvent.notify_target_type ?? "case_team"}
                                  onChange={(e) => {
                                    const val = e.target.value as NotifyTargetType;
                                    updateScheduleMut.mutate({
                                      scheduleId: selectedEvent.record_id,
                                      payload: { notify_target_type: val },
                                    });
                                  }}
                                  className="py-1.5"
                                >
                                  {(Object.keys(NOTIFY_TARGET_LABELS) as NotifyTargetType[]).map(
                                    (k) => (
                                      <option key={k} value={k}>
                                        {NOTIFY_TARGET_LABELS[k]}
                                      </option>
                                    )
                                  )}
                                </MdSelect>
                              </div>
                            )}
                          </div>
                        </details>
                      </div>
                    </div>
                  )}

                  {selectedEvent.source_type === "triage_tentative" && (
                    <div className="space-y-2.5 pt-1">
                      <div className="flex flex-wrap items-center gap-2">
                        {selectedEvent.case_id && (
                          <button
                            type="button"
                            disabled={quickConfirmTriageMut.isPending}
                            onClick={() => quickConfirmTriageMut.mutate(selectedEvent)}
                            className="lt-btn-primary flex-1"
                          >
                            <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>{quickConfirmTriageMut.isPending ? "确认中..." : "一键确认入案"}</span>
                          </button>
                        )}
                        <button
                          type="button"
                          disabled={quickIgnoreTriageMut.isPending}
                          onClick={() => quickIgnoreTriageMut.mutate(selectedEvent.record_id)}
                          className="lt-btn-secondary"
                        >
                          <Ban className="h-3.5 w-3.5" aria-hidden="true" />
                          <span>忽略</span>
                        </button>
                      </div>
                      <div className="flex items-center justify-between gap-2 text-xs">
                        <Link
                          to={`/inbox?id=${selectedEvent.record_id}`}
                          className="font-medium text-[var(--md-sys-color-primary)] hover:underline"
                        >
                          前往收件箱核对 →
                        </Link>
                        {selectedEvent.case_id && (
                          <Link
                            to={`/cases/${selectedEvent.case_id}`}
                            className="font-medium text-[var(--md-sys-color-on-surface-variant)] hover:text-[var(--md-sys-color-on-surface)]"
                          >
                            打开案件详情
                          </Link>
                        )}
                      </div>
                    </div>
                  )}

                  {/* Progressive Disclosure for Deadline Controls (frameless hairline rows) */}
                  {isDeadline && (
                    <div>
                      <details className="lt-disclosure">
                        <summary>
                          <span>手动调整到期日</span>
                          <span className="flex items-center gap-1.5 text-xs font-normal text-[var(--md-sys-color-on-surface-variant)]">
                            <span>{selectedEvent.is_manual_override ? "已锁定" : "按规则"}</span>
                            <ChevronDown className="h-4 w-4 lt-disclosure-chevron" aria-hidden="true" />
                          </span>
                        </summary>
                        <form
                          onSubmit={(e) => {
                            e.preventDefault();
                            updateDeadlineMut.mutate({
                              deadlineId: selectedEvent.record_id,
                              payload: {
                                due_date: overrideDate,
                                override_reason: overrideReason.trim() || "日历侧边栏手动调整到期日",
                                is_manual_override: true,
                              },
                            });
                          }}
                          className="lt-disclosure-body space-y-2.5"
                        >
                          <div>
                            <label htmlFor="override-due-date" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                              新到期日
                            </label>
                            <input
                              id="override-due-date"
                              type="date"
                              required
                              value={overrideDate}
                              onChange={(e) => setOverrideDate(e.target.value)}
                              className="lt-input py-1.5"
                            />
                          </div>
                          <div>
                            <label htmlFor="override-reason" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                              调整原因
                            </label>
                            <input
                              id="override-reason"
                              type="text"
                              value={overrideReason}
                              onChange={(e) => setOverrideReason(e.target.value)}
                              className="lt-input py-1.5"
                            />
                          </div>
                          <button type="submit" disabled={updateDeadlineMut.isPending} className="lt-btn-accent w-full">
                            保存手动调整
                          </button>
                        </form>
                      </details>

                      <details className="lt-disclosure">
                        <summary>
                          <span>提醒设置</span>
                          <span className="flex items-center gap-1.5 text-xs font-normal text-[var(--md-sys-color-on-surface-variant)]">
                            <span className="tabular-nums">
                              {isPrivateDeadlineCase
                                ? "仅本人"
                                : NOTIFY_TARGET_LABELS[activeDeadline?.notify_target_type ?? notifyTargetType]}
                              {ownPersonalAlerts.length > 0 ? ` 定点 ${ownPersonalAlerts.length}` : ""}
                            </span>
                            <ChevronDown className="h-4 w-4 lt-disclosure-chevron" aria-hidden="true" />
                          </span>
                        </summary>
                        <div className="lt-disclosure-body space-y-3">
                          {isPrivateDeadlineCase ? (
                            <p className="text-xs text-[var(--md-sys-color-on-surface-variant)]">
                              接收范围：<strong className="text-[var(--md-sys-color-on-surface)]">仅本人（私密案件）</strong>
                            </p>
                          ) : (
                            <div>
                              <label htmlFor="dl-notify-type" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                                接收范围
                              </label>
                              <MdSelect
                                id="dl-notify-type"
                                value={activeDeadline?.notify_target_type ?? notifyTargetType}
                                onChange={(e) => {
                                  const val = e.target.value as NotifyTargetType;
                                  setNotifyTargetType(val);
                                  updateDeadlineMut.mutate({
                                    deadlineId: selectedEvent.record_id,
                                    payload: { notify_target_type: val },
                                  });
                                }}
                                className="py-1.5"
                              >
                                {(Object.keys(NOTIFY_TARGET_LABELS) as NotifyTargetType[]).map((k) => (
                                  <option key={k} value={k}>
                                    {NOTIFY_TARGET_LABELS[k]}
                                  </option>
                                ))}
                              </MdSelect>

                              {(activeDeadline?.notify_target_type ?? notifyTargetType) === "custom" &&
                                activeUsers.length > 0 && (
                                  <div className="pt-2 flex flex-wrap gap-1.5">
                                    {activeUsers.map((u) => {
                                      const currentCustomIds = activeDeadline?.custom_notify_user_ids ?? [];
                                      const checked = currentCustomIds.includes(u.id);
                                      return (
                                          <button
                                            key={u.id}
                                            type="button"
                                            aria-pressed={checked}
                                            disabled={updateDeadlineMut.isPending}
                                            onClick={() => {
                                              const nextIds = checked
                                                ? currentCustomIds.filter((id) => id !== u.id)
                                                : [...currentCustomIds, u.id];
                                              updateDeadlineMut.mutate({
                                                deadlineId: selectedEvent.record_id,
                                                payload: {
                                                  notify_target_type: "custom",
                                                  custom_notify_user_ids: nextIds,
                                                },
                                              });
                                            }}
                                            className={`lt-chip ${checked ? "lt-chip-active" : ""}`}
                                          >
                                            {u.full_name}
                                          </button>
                                      );
                                    })}
                                  </div>
                                )}
                            </div>
                          )}

                          <div className="space-y-1.5">
                            <span className="block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">重要程度</span>
                            <MdSegmentedButton<RiskLevel>
                              value={activeDeadline?.risk_level ?? selectedEvent.risk_level}
                              onChange={(nextRisk) => {
                                updateDeadlineMut.mutate({
                                  deadlineId: selectedEvent.record_id,
                                  payload: { risk_level: nextRisk },
                                });
                              }}
                              fullWidth
                              ariaLabel="调整期限重要程度"
                              options={RISK_LEVEL_OPTIONS}
                            />
                          </div>

                          <div className="space-y-1.5 pt-1">
                            <div className="flex items-center justify-between gap-2">
                              <span className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                                提醒时间
                              </span>
                              <Link
                                to="/settings?tab=offsets"
                                className="text-xs font-medium text-[var(--md-sys-color-primary)] hover:underline"
                              >
                                默认设置 →
                              </Link>
                            </div>
                            <ReminderOffsetsEditor
                              rules={
                                activeDeadline?.reminder_rules && activeDeadline.reminder_rules.length > 0
                                  ? activeDeadline.reminder_rules
                                  : (selectedEvent.reminder_rules ?? [])
                              }
                              onChangeRules={(nextRules) =>
                                updateDeadlineMut.mutate({
                                  deadlineId: selectedEvent.record_id,
                                  payload: { reminder_rules: nextRules },
                                })
                              }
                              exactAlerts={ownExactLocalTimes}
                              onChangeExactAlerts={(nextLocals) => {
                                if (!user) return;
                                updateDeadlineMut.mutate({
                                  deadlineId: selectedEvent.record_id,
                                  payload: {
                                    personal_custom_alerts: nextLocals
                                      .map((dt) => toShanghaiIsoWithOffset(dt))
                                      .filter(Boolean)
                                      .map((fire_at) => ({ user_id: user.id, fire_at })),
                                  },
                                });
                              }}
                              allowSubDay={false}
                              defaultExactDateTime={
                                selectedEvent.due_date
                                  ? `${selectedEvent.due_date}T${user?.deadline_notify_time || "09:00"}`
                                  : ""
                              }
                              defaultAtTime={user?.deadline_notify_time || "09:00"}
                              compact
                              layout="stack"
                              disabled={updateDeadlineMut.isPending}
                            />
                          </div>
                        </div>
                      </details>
                    </div>
                  )}
                </>
              );
            })()}
          </aside>
        )}
      </div>

      {/* ICS Subscription Modal */}
      <ModalDialog
        open={icsModalOpen}
        onClose={() => setIcsModalOpen(false)}
        title="日历订阅"
        lightDismiss
      >
        <div className="space-y-4 text-sm">
          {icsMsg && (
            <div role="status" className="lt-alert-success">
              {icsMsg}
            </div>
          )}
          {icsErr && (
            <div role="alert" className="lt-alert-error">
              {icsErr}
            </div>
          )}

          <MdSegmentedButton<"my" | "team">
            value={icsScope}
            onChange={setIcsScope}
            ariaLabel="日历订阅范围"
            options={[
              { value: "my", label: "我的日程" },
              { value: "team", label: "团队可访问" },
            ]}
          />

          <div className="space-y-2.5">
            <div className="flex items-center gap-2">
              <input
                type="text"
                readOnly
                aria-label="日历订阅链接"
                value={icsUrl}
                className="lt-input flex-1 py-1.5 text-xs font-mono"
              />
              <button type="button" onClick={copyIcsUrl} className="lt-btn-primary shrink-0">
                {copiedIcs ? (
                  <Check className="h-3.5 w-3.5" aria-hidden="true" />
                ) : (
                  <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                )}
                <span>{copiedIcs ? "已复制" : "复制"}</span>
              </button>
            </div>
            <p className="text-xs text-[var(--md-sys-color-on-surface-variant)]">
              链接含个人凭证，泄露请重置。
            </p>
          </div>

          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              disabled={rotateIcsMut.isPending}
              onClick={() => setRotateIcsConfirmOpen(true)}
              className="lt-btn-secondary"
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{rotateIcsMut.isPending ? "重置中..." : "重置链接"}</span>
            </button>
            <button type="button" onClick={() => setIcsModalOpen(false)} className="lt-btn-secondary">
              完成
            </button>
          </div>
        </div>
      </ModalDialog>

      {/* Create Schedule / Custom Deadline Modal */}
      <ModalDialog
        open={createModalOpen}
        onClose={() => setCreateModalOpen(false)}
        title="新建事项"
      >
        <form
          onSubmit={(e: FormEvent) => {
            e.preventDefault();
            createItemMut.mutate();
          }}
          className="space-y-4"
        >
          {createError && (
            <div role="alert" className="lt-alert-error">
              {createError}
            </div>
          )}

          <MdSegmentedButton<"schedule" | "deadline">
            value={createKind}
            onChange={(next) => {
              setCreateKind(next);
              if (next === "deadline") {
                setNewRiskLevel("high");
                setNewDlRules(defaultDeadlineRulesForRisk("high"));
                if (!newCaseId && casesQuery.data?.[0]) {
                  setNewCaseId(String(casesQuery.data[0].id));
                }
              } else {
                setNewRiskLevel("normal");
                setNewSchedRules(defaultScheduleRules());
              }
            }}
            ariaLabel="新建事项类型"
            options={[
              { value: "schedule", label: "日程安排" },
              { value: "deadline", label: "自定义期限" },
            ]}
          />

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label htmlFor="cal-create-case" className="block text-xs font-semibold mb-1">
                关联案件{createKind === "deadline" ? " *" : ""}
              </label>
              <MdSelect
                id="cal-create-case"
                value={newCaseId}
                required={createKind === "deadline"}
                onChange={(e) => setNewCaseId(e.target.value)}
              >
                {createKind === "schedule" ? (
                  <option value="">不关联案件</option>
                ) : (
                  <option value="">请选择案件</option>
                )}
                {(casesQuery.data ?? []).map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.case_title} {c.case_number ? `(${c.case_number})` : ""}
                  </option>
                ))}
              </MdSelect>
            </div>

            <div>
              <span className="block text-xs font-semibold mb-1">重要程度</span>
              <MdSegmentedButton<RiskLevel>
                value={newRiskLevel}
                onChange={(nextRisk) => {
                  setNewRiskLevel(nextRisk);
                  if (createKind === "deadline") {
                    setNewDlRules(defaultDeadlineRulesForRisk(nextRisk));
                  }
                }}
                fullWidth
                ariaLabel="重要程度"
                options={RISK_LEVEL_OPTIONS}
              />
            </div>
          </div>

          <div>
            <label htmlFor="cal-create-title" className="block text-xs font-semibold mb-1">
              标题 *
            </label>
            <input
              id="cal-create-title"
              type="text"
              required
              value={newTitle}
              onChange={(e) => setNewTitle(e.target.value)}
              className="lt-input"
            />
          </div>

          {createKind === "schedule" ? (
            <>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label htmlFor="cal-sched-cat" className="block text-xs font-semibold mb-1">
                    日程类型
                  </label>
                  <MdSelect
                    id="cal-sched-cat"
                    value={newSchedCat}
                    onChange={(e) => setNewSchedCat(e.target.value)}
                  >
                    {Object.entries(SCHEDULE_CATEGORY_LABELS).map(([k, v]) => (
                      <option key={k} value={k}>
                        {v}
                      </option>
                    ))}
                  </MdSelect>
                </div>
                <div>
                  <label htmlFor="cal-sched-loc" className="block text-xs font-semibold mb-1">
                    地点
                  </label>
                  <input
                    id="cal-sched-loc"
                    type="text"
                    value={newLocation}
                    onChange={(e) => setNewLocation(e.target.value)}
                    className="lt-input"
                  />
                </div>
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label htmlFor="cal-sched-start" className="block text-xs font-semibold mb-1">
                    开始时间 *
                  </label>
                  <input
                    id="cal-sched-start"
                    type="datetime-local"
                    required
                    value={newStartDt}
                    onChange={(e) => setNewStartDt(e.target.value)}
                    className="lt-input"
                  />
                </div>
                <div>
                  <label htmlFor="cal-sched-end" className="block text-xs font-semibold mb-1">
                    结束时间 *
                  </label>
                  <input
                    id="cal-sched-end"
                    type="datetime-local"
                    required
                    value={newEndDt}
                    onChange={(e) => setNewEndDt(e.target.value)}
                    className="lt-input"
                  />
                </div>
              </div>
            </>
          ) : (
            <div className="space-y-3">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label htmlFor="cal-dl-date" className="block text-xs font-semibold mb-1">
                    到期日 *
                  </label>
                  <input
                    id="cal-dl-date"
                    type="date"
                    required
                    value={newDueDate}
                    onChange={(e) => setNewDueDate(e.target.value)}
                    className="lt-input"
                  />
                </div>
                <div>
                  <label htmlFor="cal-dl-basis" className="block text-xs font-semibold mb-1">
                    依据
                  </label>
                  <input
                    id="cal-dl-basis"
                    type="text"
                    value={newLegalBasis}
                    onChange={(e) => setNewLegalBasis(e.target.value)}
                    className="lt-input"
                  />
                </div>
              </div>
              <div className="pt-0.5">
                <MdCheckbox
                  checked={newApplyRoll}
                  onChange={setNewApplyRoll}
                  label="遇节假日顺延至工作日"
                />
              </div>
            </div>
          )}

          <div className="lt-section-divider space-y-2">
            <div className="flex items-center justify-between gap-2">
              <span className="block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">提醒</span>
              <Link
                to="/settings?tab=offsets"
                onClick={() => setCreateModalOpen(false)}
                className="text-xs text-[var(--md-sys-color-on-surface-variant)] hover:text-[var(--md-sys-color-primary)] hover:underline"
              >
                默认设置
              </Link>
            </div>
            <ReminderOffsetsEditor
              rules={createKind === "schedule" ? newSchedRules : newDlRules}
              onChangeRules={createKind === "schedule" ? setNewSchedRules : setNewDlRules}
              exactAlerts={newExactAlerts}
              onChangeExactAlerts={setNewExactAlerts}
              allowSubDay={createKind === "schedule"}
              defaultExactDateTime={
                createKind === "schedule"
                  ? newStartDt
                  : `${newDueDate}T${user?.deadline_notify_time || "09:00"}`
              }
              defaultAtTime={user?.deadline_notify_time || "09:00"}
              layout="stack"
            />
          </div>

          <div className="flex justify-end gap-2 pt-2">
            <button type="button" onClick={() => setCreateModalOpen(false)} className="lt-btn-text">
              取消
            </button>
            <button type="submit" disabled={createItemMut.isPending} className="lt-btn-primary">
              {createItemMut.isPending ? "保存中..." : "确认创建"}
            </button>
          </div>
        </form>
      </ModalDialog>

      <ConfirmDialog
        open={rotateIcsConfirmOpen}
        onClose={() => setRotateIcsConfirmOpen(false)}
        onConfirm={() => rotateIcsMut.mutate()}
        loading={rotateIcsMut.isPending}
        title="重置日历订阅链接"
        description="重置后旧的订阅链接将立即失效，外部日历客户端已订阅的日历需重新添加新链接。确定继续吗？"
        confirmLabel="确认重置"
        tone="danger"
      />

      <ConfirmDialog
        open={Boolean(deleteScheduleTarget)}
        onClose={() => setDeleteScheduleTarget(null)}
        onConfirm={() => {
          if (deleteScheduleTarget) deleteScheduleMut.mutate(deleteScheduleTarget.record_id);
        }}
        loading={deleteScheduleMut.isPending}
        title="删除日程安排"
        description={`确定删除日程「${deleteScheduleTarget?.title ?? ""}」吗？删除后不可撤销。`}
        confirmLabel="确认删除"
        tone="danger"
      />
      </div>
    </div>
  );
}
