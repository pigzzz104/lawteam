import { useEffect, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  BellRing,
  Check,
  CheckCircle2,
  ChevronRight,
  Copy,
  History,
  KeyRound,
  RefreshCw,
  Save,
  Send,
  SlidersHorizontal,
  Smartphone,
  Sparkles,
  Trash2,
} from "lucide-react";
import { Link, useSearchParams } from "react-router-dom";
import { authApi, remindersApi } from "@/api/client";
import { PageHeader } from "@/components/PageHeader";
import { AdminAIConfigPanel } from "@/components/agent";
import {
  ConfirmDialog,
  MdColorSwatches,
  MdHelpPopover,
  MdRadioGroup,
  MdSegmentedButton,
  MdSelect,
  MdSwitch,
  ReminderOffsetsEditor,
} from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import {
  DEFAULT_CUSTOM_BODY_TEMPLATE,
  DEFAULT_CUSTOM_TITLE_TEMPLATE,
  DELIVERY_STATUS_META,
  NOTIFY_CHANNEL_META,
  NOTIFY_TEMPLATE_TOKENS,
  SOURCE_TYPE_LABELS,
  copyTextSafely,
  formatShanghaiDateTime,
  normalizeBrandHex,
  normalizeNotifyPreferences,
  renderNotificationPreview,
} from "@/lib/domain";
import type {
  CourtAutoFetchMode,
  NotifyChannel,
  NotifyEventToggles,
  NotifyFormatStyle,
  NotifyPreferences,
  ReminderRule,
  TestPushResponse,
} from "@/types/api";

type SettingsTab = "channel" | "offsets" | "sms" | "deliveries" | "ai";

const COURT_FETCH_MODE_OPTIONS: Array<{
  value: CourtAutoFetchMode;
  label: string;
  description: string;
  badge?: string;
}> = [
  {
    value: "auto_non_judgment",
    label: "仅程序性文书自动签收",
    badge: "推荐",
    description: "传票等自动取回归档，判决与裁定签收前确认",
  },
  {
    value: "auto_all",
    label: "全部司法送达自动取回",
    description: "官方送达链接自动填尾号取回并归档",
  },
  {
    value: "confirm_before_sign",
    label: "签收前一律人工确认",
    description: "所有需核验链接均先进入收件箱待确认",
  },
];


const NOTIFY_EVENT_ITEMS: Array<{
  key: keyof NotifyEventToggles;
  label: string;
}> = [
  { key: "deadline_reminder", label: "法定期限提醒" },
  { key: "deadline_overdue", label: "逾期未办结告警" },
  { key: "schedule_reminder", label: "日程安排提醒" },
  { key: "personal_alert", label: "指定时间闹钟" },
  { key: "triage_manual_fetch", label: "需人工核验取件" },
  { key: "triage_pending_confirm", label: "待人工确认归档" },
  { key: "triage_auto_archived", label: "自动归档完成回执" },
];

export function PersonalSettings() {
  const { user, refreshUser } = useAuth();
  const isAdmin = user?.system_role === "admin";
  const [searchParams, setSearchParams] = useSearchParams();
  const initialTabParam = searchParams.get("tab");
  const initialTab: SettingsTab =
    initialTabParam === "offsets" ||
    initialTabParam === "sms" ||
    initialTabParam === "deliveries" ||
    (initialTabParam === "ai" && isAdmin)
      ? initialTabParam
      : "channel";
  const [activeTab, setActiveTab] = useState<SettingsTab>(initialTab);

  useEffect(() => {
    const p = searchParams.get("tab");
    if (p === "channel" || p === "offsets" || p === "sms" || p === "deliveries") {
      setActiveTab(p);
    } else if (p === "ai") {
      if (isAdmin) {
        setActiveTab("ai");
      } else {
        setActiveTab("channel");
        setSearchParams({}, { replace: true });
      }
    }
  }, [searchParams, isAdmin, setSearchParams]);

  const switchTab = (tab: SettingsTab) => {
    setActiveTab(tab);
    setSearchParams(tab === "channel" ? {} : { tab }, { replace: true });
  };

  const resolveChannel = (raw?: string | null): NotifyChannel =>
    raw && raw in NOTIFY_CHANNEL_META ? (raw as NotifyChannel) : "wecom";

  const extractChannelTargets = (
    u?: {
      notify_channel?: string | null;
      wecom_userid?: string | null;
      notify_target?: string | null;
      notify_targets?: Partial<Record<NotifyChannel, string>> | null;
    } | null
  ): Record<NotifyChannel, string> => {
    const ch = resolveChannel(u?.notify_channel);
    const map = u?.notify_targets ?? {};
    return {
      wecom: map.wecom ?? u?.wecom_userid ?? "",
      wxpusher: map.wxpusher ?? (ch === "wxpusher" ? (u?.notify_target ?? "") : ""),
      pushplus: map.pushplus ?? (ch === "pushplus" ? (u?.notify_target ?? "") : ""),
      webhook: map.webhook ?? (ch === "webhook" ? (u?.notify_target ?? "") : ""),
    };
  };

  // Tab 1: channel & auto-fetch profile
  const [notifyChannel, setNotifyChannel] = useState<NotifyChannel>(
    resolveChannel(user?.notify_channel)
  );
  const [notifyTargets, setNotifyTargets] = useState<Record<NotifyChannel, string>>(() =>
    extractChannelTargets(user)
  );
  const [phoneOs, setPhoneOs] = useState(user?.phone_os || "ios");
  const [phoneLast4, setPhoneLast4] = useState(user?.phone_last4 || "");
  const [idCardLast4, setIdCardLast4] = useState(user?.id_card_last4 || "");
  const [courtFetchMode, setCourtFetchMode] = useState<CourtAutoFetchMode>(
    user?.court_auto_fetch_mode || "confirm_before_sign"
  );
  const [calendarColor, setCalendarColor] = useState(normalizeBrandHex(user?.calendar_color));

  // Tab 2: unified default reminder rules, event toggles, daily digest & message format
  const [reminderRules, setReminderRules] = useState<ReminderRule[]>(
    () => user?.default_reminder_rules ?? []
  );
  const [notifyPrefs, setNotifyPrefs] = useState<NotifyPreferences>(() =>
    normalizeNotifyPreferences(user?.notify_preferences)
  );
  const [activeTemplateField, setActiveTemplateField] = useState<"title" | "body">("body");

  // Tab 3: SMS webhook setup
  const [smsPlatformTab, setSmsPlatformTab] = useState<"ios" | "android" | "mac">(
    user?.phone_os === "android" ? "android" : "ios"
  );
  const [hmacSecret, setHmacSecret] = useState("");
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [rotateConfirmOpen, setRotateConfirmOpen] = useState(false);
  const [clearSecretConfirmOpen, setClearSecretConfirmOpen] = useState(false);

  // Tab 4: delivery ledger
  const [statusFilter, setStatusFilter] = useState<string>("");

  const [feedback, setFeedback] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [testResult, setTestResult] = useState<TestPushResponse | null>(null);

  useEffect(() => {
    if (!user) return;
    setNotifyChannel(resolveChannel(user.notify_channel));
    setNotifyTargets(extractChannelTargets(user));
    setPhoneOs(user.phone_os || "ios");
    setPhoneLast4(user.phone_last4 || "");
    setIdCardLast4(user.id_card_last4 || "");
    setCourtFetchMode(user.court_auto_fetch_mode || "confirm_before_sign");
    setCalendarColor(normalizeBrandHex(user.calendar_color));
    setReminderRules(user.default_reminder_rules ?? []);
    setNotifyPrefs(normalizeNotifyPreferences(user.notify_preferences));
  }, [user]);

  const savedTargets = extractChannelTargets(user);
  const isTargetsDirty = (Object.keys(NOTIFY_CHANNEL_META) as NotifyChannel[]).some(
    (ch) => notifyTargets[ch].trim() !== savedTargets[ch].trim()
  );

  const isProfileDirty = Boolean(
    user &&
      (notifyChannel !== resolveChannel(user.notify_channel) ||
        isTargetsDirty ||
        phoneOs !== (user.phone_os || "ios") ||
        phoneLast4.trim() !== (user.phone_last4 || "") ||
        idCardLast4.trim() !== (user.id_card_last4 || "") ||
        courtFetchMode !== (user.court_auto_fetch_mode || "confirm_before_sign") ||
        calendarColor.toLowerCase() !== normalizeBrandHex(user.calendar_color).toLowerCase())
  );

  const buildProfilePayload = () => {
    const cleanedTargets: Partial<Record<NotifyChannel, string | null>> = {
      wecom: notifyTargets.wecom.trim() || null,
      wxpusher: notifyTargets.wxpusher.trim() || null,
      pushplus: notifyTargets.pushplus.trim() || null,
      webhook: notifyTargets.webhook.trim() || null,
    };
    return {
      notify_channel: notifyChannel,
      notify_targets: cleanedTargets,
      notify_target:
        notifyChannel === "wecom" ? null : (cleanedTargets[notifyChannel] ?? null),
      wecom_userid: cleanedTargets.wecom ?? null,
      phone_os: phoneOs,
      phone_last4: phoneLast4.trim() || null,
      id_card_last4: idCardLast4.trim() || null,
      court_auto_fetch_mode: courtFetchMode,
      calendar_color: calendarColor,
    };
  };

  const queryClient = useQueryClient();

  const saveProfileMut = useMutation({
    mutationFn: () => authApi.updateMe(buildProfilePayload()),
    onSuccess: async () => {
      await refreshUser();
      queryClient.invalidateQueries({ queryKey: ["calendar"] });
      queryClient.invalidateQueries({ queryKey: ["users"] });
      setErrorMsg(null);
      setFeedback("通知通道与核验参数已保存");
    },
    onError: (err: Error) => {
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  const testPushMut = useMutation({
    mutationFn: async () => {
      const wasDirty = isProfileDirty;
      if (wasDirty) {
        await authApi.updateMe(buildProfilePayload());
        await refreshUser();
        queryClient.invalidateQueries({ queryKey: ["calendar"] });
        queryClient.invalidateQueries({ queryKey: ["users"] });
      }
      const res = await remindersApi.testPush();
      return { res, wasDirty };
    },
    onSuccess: ({ res, wasDirty }) => {
      setTestResult(res);
      setErrorMsg(null);
      if (wasDirty) {
        setFeedback("已保存配置并完成测试推送");
      }
    },
    onError: (err: Error) => {
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  const saveOffsetsMut = useMutation({
    mutationFn: () =>
      authApi.updateMe({
        default_reminder_rules: reminderRules,
        notify_preferences: notifyPrefs,
      }),
    onSuccess: async () => {
      await refreshUser();
      setErrorMsg(null);
      setFeedback("提醒规则与推送偏好已保存");
    },
    onError: (err: Error) => {
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  const testFormatPushMut = useMutation({
    mutationFn: async () => {
      await authApi.updateMe({
        default_reminder_rules: reminderRules,
        notify_preferences: notifyPrefs,
      });
      await refreshUser();
      return remindersApi.testPush();
    },
    onSuccess: (res) => {
      setTestResult(res);
      setErrorMsg(null);
      setFeedback("已保存格式偏好并发送测试通知");
    },
    onError: (err: Error) => {
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  const updateEventToggle = (key: keyof NotifyEventToggles, checked: boolean) => {
    setNotifyPrefs((prev) => ({
      ...prev,
      events: { ...prev.events, [key]: checked },
    }));
  };

  const updateFormatField = <K extends keyof NotifyPreferences["message_format"]>(
    key: K,
    value: NotifyPreferences["message_format"][K]
  ) => {
    setNotifyPrefs((prev) => ({
      ...prev,
      message_format: { ...prev.message_format, [key]: value },
    }));
  };

  const insertTemplateToken = (token: string) => {
    setNotifyPrefs((prev) => {
      const fmt = prev.message_format;
      if (activeTemplateField === "title") {
        const cur = fmt.custom_title_template ?? DEFAULT_CUSTOM_TITLE_TEMPLATE;
        return {
          ...prev,
          message_format: { ...fmt, custom_title_template: `${cur}${token}` },
        };
      }
      const cur = fmt.custom_body_template ?? DEFAULT_CUSTOM_BODY_TEMPLATE;
      return {
        ...prev,
        message_format: { ...fmt, custom_body_template: `${cur}${token}` },
      };
    });
  };

  const formatPreview = renderNotificationPreview(notifyPrefs);

  const rotateTokenMut = useMutation({
    mutationFn: () => authApi.updateMe({ rotate_sms_token: true }),
    onSuccess: async () => {
      await refreshUser();
      setRotateConfirmOpen(false);
      setErrorMsg(null);
      setFeedback("已更换专属短信接收地址，请同步更新手机端设置");
    },
    onError: (err: Error) => {
      setRotateConfirmOpen(false);
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  const saveSecretMut = useMutation({
    mutationFn: (secret: string | null) =>
      authApi.updateMe({ sms_webhook_secret: secret }),
    onSuccess: async (_data, secret) => {
      await refreshUser();
      setHmacSecret("");
      setClearSecretConfirmOpen(false);
      setErrorMsg(null);
      setFeedback(secret ? "已设置短信转发安全签名密钥" : "已清除签名密钥，恢复普通模式接收");
    },
    onError: (err: Error) => {
      setClearSecretConfirmOpen(false);
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  const deliveriesQuery = useQuery({
    queryKey: ["reminder-deliveries", statusFilter],
    queryFn: () =>
      remindersApi.deliveries({
        status: statusFilter || undefined,
        limit: 100,
      }),
    enabled: activeTab === "deliveries",
  });

  const isLoopbackHost = /^(127\.0\.0\.1|localhost|\[::1\])$/i.test(window.location.hostname);
  const webhookOrigin =
    isLoopbackHost && user?.sms_webhook_base_url
      ? user.sms_webhook_base_url.replace(/\/+$/, "")
      : window.location.origin;
  const webhookUrl = user
    ? `${webhookOrigin}/api/webhooks/sms/${user.sms_webhook_token}`
    : "";

  const copyText = async (key: string, text: string) => {
    const ok = await copyTextSafely(text);
    if (!ok) {
      setErrorMsg("剪贴板访问受限，请手动选中复制");
      return;
    }
    setErrorMsg(null);
    setCopiedKey(key);
    window.setTimeout(() => setCopiedKey(null), 2000);
  };

  const channelMeta = NOTIFY_CHANNEL_META[notifyChannel];

  const smsFilterRegex = user?.sms_filter_regex || "";

  const curlSample = `curl -X POST "${webhookUrl}" \\
  -H "Content-Type: text/plain; charset=utf-8" \\
  --data-raw '【上海法院】请查收（2026）沪01民终6604号送达文书'`;

  return (
    <div>
      <PageHeader title="个人设置" />

      <div className="lt-page-body">

      <div className="-mx-4 px-4 sm:mx-0 sm:px-0 overflow-x-auto [scrollbar-width:none]">
        <MdSegmentedButton<SettingsTab>
          mode="tabs"
          value={activeTab}
          onChange={switchTab}
          ariaLabel="个人设置分类"
          className="w-max max-w-none sm:w-auto sm:max-w-full"
          options={[
          {
            value: "channel",
            label: "通知与签收策略",
            icon: <SlidersHorizontal className="h-3.5 w-3.5" aria-hidden="true" />,
          },
          {
            value: "offsets",
            label: "提醒规则与格式",
            icon: <BellRing className="h-3.5 w-3.5" aria-hidden="true" />,
          },
          {
            value: "sms",
            label: "手机短信转发",
            icon: <Smartphone className="h-3.5 w-3.5" aria-hidden="true" />,
          },
          {
            value: "deliveries",
            label: "推送记录",
            icon: <History className="h-3.5 w-3.5" aria-hidden="true" />,
          },
          ...(isAdmin
            ? [
                {
                  value: "ai" as const,
                  label: "AI 模型",
                  icon: <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />,
                },
              ]
            : []),
        ]}
        />
      </div>

      {feedback && (
        <div role="status" className="lt-alert-success">
          {feedback}
        </div>
      )}
      {errorMsg && (
        <div role="alert" className="lt-alert-error">
          {errorMsg}
        </div>
      )}

      {(activeTab === "channel" || activeTab === "offsets") && testResult && (
        <div
          role="status"
          className={`flex items-center gap-2 text-xs font-medium px-1 ${
            testResult.ok
              ? "text-[var(--md-sys-color-tertiary)]"
              : "text-[var(--md-sys-color-error)]"
          }`}
        >
          {testResult.ok ? (
            <CheckCircle2 className="h-4 w-4 shrink-0" aria-hidden="true" />
          ) : (
            <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
          )}
          <span>
            {testResult.summary}
            {testResult.dry_run ? "（试运行模拟模式）" : ""}
            {testResult.error_msg ? ` ${testResult.error_msg}` : ""}
          </span>
        </div>
      )}

      {/* Tab 1: 通知与签收策略 */}
      {activeTab === "channel" && (
        <form
          onSubmit={(e: FormEvent) => {
            e.preventDefault();
            saveProfileMut.mutate();
          }}
          className="lt-card p-5 sm:p-6 space-y-5"
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2.5">
              <span className="inline-flex h-9 w-9 items-center justify-center rounded-full bg-[var(--md-sys-color-primary-container)] text-[var(--md-sys-color-on-primary-container)]">
                <SlidersHorizontal className="h-4 w-4" aria-hidden="true" />
              </span>
              <h2 className="text-base font-semibold text-[var(--md-sys-color-on-surface)]">
                通知与签收策略
              </h2>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                disabled={testPushMut.isPending}
                onClick={() => testPushMut.mutate()}
                className="lt-btn-secondary"
              >
                <Send className="h-3.5 w-3.5" aria-hidden="true" />
                <span>
                  {testPushMut.isPending
                    ? "推送中..."
                    : isProfileDirty
                      ? "保存并测试"
                      : "测试推送"}
                </span>
              </button>
              <button
                type="submit"
                disabled={saveProfileMut.isPending}
                className="lt-btn-primary"
              >
                <Save className="h-4 w-4" aria-hidden="true" />
                <span>{saveProfileMut.isPending ? "保存中..." : "保存配置"}</span>
              </button>
            </div>
          </div>

          <div className="lt-surface-tonal p-4 space-y-3.5">
            <h3 className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
              提醒推送
            </h3>
            <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 items-start">
              <div>
                <div className="mb-1 flex min-h-5 items-center gap-1">
                  <label
                    htmlFor="settings-notify-channel"
                    className="block text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
                  >
                    提醒通道
                  </label>
                  {channelMeta?.notes && (
                    <MdHelpPopover
                      triggerLabel={`${channelMeta.shortLabel} 注意事项`}
                      title={channelMeta.notes.title}
                      items={channelMeta.notes.items}
                      qrCode={channelMeta.notes.qrCode}
                    />
                  )}
                </div>
                <MdSelect
                  id="settings-notify-channel"
                  value={notifyChannel}
                  onChange={(e) => setNotifyChannel(e.target.value as NotifyChannel)}
                >
                  {Object.entries(NOTIFY_CHANNEL_META).map(([key, meta]) => (
                    <option key={key} value={key}>
                      {meta.label}
                    </option>
                  ))}
                </MdSelect>
              </div>

              <div>
                <div className="mb-1 flex min-h-5 items-center">
                  <label
                    htmlFor="settings-notify-target"
                    className="block text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
                  >
                    {channelMeta?.targetLabel || "接收账号/密钥"}
                  </label>
                </div>
                <input
                  id="settings-notify-target"
                  value={notifyTargets[notifyChannel]}
                  onChange={(e) => {
                    const nextVal = e.target.value;
                    setNotifyTargets((prev) => ({ ...prev, [notifyChannel]: nextVal }));
                  }}
                  placeholder={channelMeta?.targetPlaceholder}
                  className="lt-input"
                />
              </div>
            </div>
          </div>

          <div className="lt-surface-tonal p-4 space-y-3.5">
            <h3 className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
              核验与日历标识
            </h3>
            <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 items-start">
              <div>
                <label
                  htmlFor="settings-phone-last4"
                  className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
                >
                  手机号后 4 位
                </label>
                <input
                  id="settings-phone-last4"
                  maxLength={4}
                  value={phoneLast4}
                  onChange={(e) => setPhoneLast4(e.target.value.replace(/\D/g, ""))}
                  className="lt-input"
                />
              </div>

              <div>
                <label
                  htmlFor="settings-id-last4"
                  className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
                >
                  身份证后 4 位
                </label>
                <input
                  id="settings-id-last4"
                  maxLength={4}
                  value={idCardLast4}
                  onChange={(e) => setIdCardLast4(e.target.value.trim().toUpperCase())}
                  className="lt-input"
                />
              </div>

              <div>
                <span className="mb-1.5 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                  常用设备
                </span>
                <MdSegmentedButton<"ios" | "android">
                  value={phoneOs === "android" ? "android" : "ios"}
                  onChange={(v) => setPhoneOs(v)}
                  ariaLabel="选择常用手机系统"
                  options={[
                    { value: "ios", label: "iPhone / iOS" },
                    { value: "android", label: "Android" },
                  ]}
                />
              </div>

              <div>
                <span className="mb-2 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                  日历标识色
                </span>
                <MdColorSwatches value={calendarColor} onChange={setCalendarColor} />
              </div>
            </div>
          </div>

          <div className="lt-surface-tonal p-4 space-y-3">
            <h3 className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
              文书签收策略
            </h3>
            <MdRadioGroup<CourtAutoFetchMode>
              value={courtFetchMode}
              onChange={setCourtFetchMode}
              options={COURT_FETCH_MODE_OPTIONS}
              ariaLabel="法院电子送达文书签收策略"
            />
          </div>
        </form>
      )}

      {/* Tab 2: 提醒规则与格式（统一默认规则、推送开关、每日晨报、消息格式） */}
      {activeTab === "offsets" && (
        <section className="lt-card p-5 sm:p-6 space-y-5">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2.5">
              <span className="inline-flex h-9 w-9 items-center justify-center rounded-full bg-[var(--md-sys-color-primary-container)] text-[var(--md-sys-color-on-primary-container)]">
                <BellRing className="h-4 w-4" aria-hidden="true" />
              </span>
              <h2 className="text-base font-semibold text-[var(--md-sys-color-on-surface)]">
                提醒规则与格式
              </h2>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                disabled={testFormatPushMut.isPending}
                onClick={() => testFormatPushMut.mutate()}
                className="lt-btn-secondary"
              >
                <Send className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{testFormatPushMut.isPending ? "推送中..." : "保存并测试"}</span>
              </button>
              <button
                type="button"
                disabled={saveOffsetsMut.isPending}
                onClick={() => saveOffsetsMut.mutate()}
                className="lt-btn-primary"
              >
                <Save className="h-4 w-4" aria-hidden="true" />
                <span>{saveOffsetsMut.isPending ? "保存中..." : "保存偏好"}</span>
              </button>
            </div>
          </div>

          {/* 1. 默认提醒规则 */}
          <div className="lt-surface-tonal p-4 space-y-3">
            <div className="flex items-center gap-1.5">
              <h3 className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                默认提醒规则
              </h3>
              <MdHelpPopover
                triggerLabel="默认提醒规则说明"
                title="统一默认提醒说明"
                items={[
                  "法定期限视为全天日程，此处统一作为新建日程与期限的默认模板。",
                  "按「天 / 周」设置的规则可独立指定每日推送钟点；按「分钟 / 小时」设置的规则按日程开始时间倒推。",
                  "单条事项单独修改或清空提醒后，严格以单条设置为准，不再重复叠加个人默认提醒。",
                ]}
              />
            </div>

            <ReminderOffsetsEditor
              rules={reminderRules}
              onChangeRules={setReminderRules}
              allowSubDay
              defaultAtTime={user?.deadline_notify_time || "09:00"}
              layout="inline"
            />
          </div>

          {/* 2. 推送事项与每日晨报 */}
          <div className="lt-surface-tonal p-4 space-y-3">
            <div className="flex items-center gap-1.5">
              <h3 className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                推送事项
              </h3>
              <MdHelpPopover
                triggerLabel="推送事项开关说明"
                title="通知范围说明"
                items={[
                  "可按事项类型自由开启或关闭本人接收的推送通知，不影响同案其他成员。",
                  "紧急与重要法定期限若到期未办结，次日会自动触发逾期未办结告警。",
                ]}
              />
            </div>

            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              {NOTIFY_EVENT_ITEMS.map((item) => (
                <div
                  key={item.key}
                  className="rounded-[var(--md-sys-shape-corner-sm)] bg-[var(--md-sys-color-surface-container-lowest)] px-3.5 py-2.5 shadow-[0_1px_2px_rgb(15_23_42/0.025)]"
                >
                  <MdSwitch
                    checked={notifyPrefs.events[item.key]}
                    onChange={(checked) => updateEventToggle(item.key, checked)}
                    label={item.label}
                  />
                </div>
              ))}

              <div className="flex items-center justify-between gap-3 rounded-[var(--md-sys-shape-corner-sm)] bg-[var(--md-sys-color-surface-container-lowest)] px-3.5 py-2.5 shadow-[0_1px_2px_rgb(15_23_42/0.025)]">
                <div className="flex items-center gap-1.5 min-w-0">
                  <span className="text-sm font-medium text-[var(--md-sys-color-on-surface)]">
                    每日晨报汇总
                  </span>
                  <MdHelpPopover
                    triggerLabel="每日晨报说明"
                    title="每日晨报汇总"
                    items={[
                      "每天在设定时刻汇总：已逾期未办结、今日到期与未来 3 日临近期限、今日日程及待处理收件箱。",
                      "当日无任何待办事项时不发送，避免无效打扰。",
                    ]}
                  />
                </div>
                <div className="flex items-center gap-2 shrink-0">
                  {notifyPrefs.daily_digest_enabled && (
                    <input
                      type="time"
                      aria-label="每日晨报推送时刻"
                      value={notifyPrefs.daily_digest_time}
                      onChange={(e) =>
                        setNotifyPrefs((prev) => ({
                          ...prev,
                          daily_digest_time: e.target.value || "08:30",
                        }))
                      }
                      className="lt-input !w-24 !py-1 !text-xs"
                    />
                  )}
                  <MdSwitch
                    checked={notifyPrefs.daily_digest_enabled}
                    onChange={(checked) =>
                      setNotifyPrefs((prev) => ({ ...prev, daily_digest_enabled: checked }))
                    }
                    ariaLabel="开启每日晨报汇总"
                  />
                </div>
              </div>
            </div>
          </div>

          {/* 3. 消息格式 */}
          <div className="lt-surface-tonal p-4 space-y-4">
            <div className="flex items-center gap-1.5">
              <h3 className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                消息格式
              </h3>
              <MdHelpPopover
                triggerLabel="消息格式说明"
                title="自定义消息格式"
                items={[
                  "标准详情展示完整业务字段；极简摘要浓缩为一行，便于手机通知栏快速浏览。",
                  "选择自定义模板后，可点击下方中文占位标签自由编排标题与正文。",
                ]}
              />
            </div>

            <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 items-start">
              <div>
                <span className="mb-1.5 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                  展示风格
                </span>
                <MdSegmentedButton<NotifyFormatStyle>
                  value={notifyPrefs.message_format.style}
                  onChange={(nextStyle) => {
                    setNotifyPrefs((prev) => ({
                      ...prev,
                      message_format: {
                        ...prev.message_format,
                        style: nextStyle,
                        custom_title_template:
                          nextStyle === "custom"
                            ? (prev.message_format.custom_title_template ??
                              DEFAULT_CUSTOM_TITLE_TEMPLATE)
                            : prev.message_format.custom_title_template,
                        custom_body_template:
                          nextStyle === "custom"
                            ? (prev.message_format.custom_body_template ??
                              DEFAULT_CUSTOM_BODY_TEMPLATE)
                            : prev.message_format.custom_body_template,
                      },
                    }));
                  }}
                  ariaLabel="选择通知消息展示风格"
                  options={[
                    { value: "standard", label: "标准详情" },
                    { value: "compact", label: "极简摘要" },
                    { value: "custom", label: "自定义模板" },
                  ]}
                />
              </div>

              <div>
                <label
                  htmlFor="settings-title-prefix"
                  className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
                >
                  标题前缀
                </label>
                <input
                  id="settings-title-prefix"
                  maxLength={24}
                  value={notifyPrefs.message_format.title_prefix}
                  onChange={(e) => updateFormatField("title_prefix", e.target.value)}
                  placeholder="默认 LawTeam，留空则不加前缀"
                  className="lt-input"
                />
              </div>
            </div>

            {notifyPrefs.message_format.style !== "custom" ? (
              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                <div className="rounded-[var(--md-sys-shape-corner-sm)] bg-[var(--md-sys-color-surface-container-lowest)] px-3.5 py-2.5 shadow-[0_1px_2px_rgb(15_23_42/0.025)]">
                  <MdSwitch
                    checked={notifyPrefs.message_format.include_case_info}
                    onChange={(checked) => updateFormatField("include_case_info", checked)}
                    label="显示关联案件与案号"
                  />
                </div>
                <div className="rounded-[var(--md-sys-shape-corner-sm)] bg-[var(--md-sys-color-surface-container-lowest)] px-3.5 py-2.5 shadow-[0_1px_2px_rgb(15_23_42/0.025)]">
                  <MdSwitch
                    checked={notifyPrefs.message_format.include_detail_link}
                    onChange={(checked) => updateFormatField("include_detail_link", checked)}
                    label="附带详情跳转链接"
                  />
                </div>
              </div>
            ) : (
              <div className="space-y-3.5">
                <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 items-end">
                  <div>
                    <label
                      htmlFor="settings-custom-title-tpl"
                      className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
                    >
                      标题模板
                    </label>
                    <input
                      id="settings-custom-title-tpl"
                      maxLength={120}
                      value={
                        notifyPrefs.message_format.custom_title_template ??
                        DEFAULT_CUSTOM_TITLE_TEMPLATE
                      }
                      onFocus={() => setActiveTemplateField("title")}
                      onChange={(e) => updateFormatField("custom_title_template", e.target.value)}
                      className="lt-input"
                    />
                  </div>
                  <div className="rounded-[var(--md-sys-shape-corner-sm)] bg-[var(--md-sys-color-surface-container-lowest)] px-3.5 py-2.5 shadow-[0_1px_2px_rgb(15_23_42/0.025)]">
                    <MdSwitch
                      checked={notifyPrefs.message_format.include_detail_link}
                      onChange={(checked) => updateFormatField("include_detail_link", checked)}
                      label="附带详情跳转链接"
                    />
                  </div>
                </div>

                <div>
                  <div className="mb-1 flex items-center justify-between gap-2">
                    <label
                      htmlFor="settings-custom-body-tpl"
                      className="block text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
                    >
                      正文模板
                    </label>
                    <button
                      type="button"
                      onClick={() => {
                        updateFormatField("custom_title_template", DEFAULT_CUSTOM_TITLE_TEMPLATE);
                        updateFormatField("custom_body_template", DEFAULT_CUSTOM_BODY_TEMPLATE);
                      }}
                      className="text-xs font-medium text-[var(--md-sys-color-primary)] hover:underline"
                    >
                      恢复默认
                    </button>
                  </div>
                  <textarea
                    id="settings-custom-body-tpl"
                    rows={3}
                    maxLength={600}
                    value={
                      notifyPrefs.message_format.custom_body_template ??
                      DEFAULT_CUSTOM_BODY_TEMPLATE
                    }
                    onFocus={() => setActiveTemplateField("body")}
                    onChange={(e) => updateFormatField("custom_body_template", e.target.value)}
                    className="lt-input resize-y"
                  />
                  <div className="mt-2 flex flex-wrap items-center gap-1">
                    <span className="mr-1 text-xs text-[var(--md-sys-color-on-surface-variant)]">
                      插入字段
                    </span>
                    {NOTIFY_TEMPLATE_TOKENS.map((item) => (
                      <button
                        key={item.token}
                        type="button"
                        onClick={() => insertTemplateToken(item.token)}
                        className="rounded-full px-2.5 py-0.5 text-xs font-medium text-[var(--md-sys-color-primary)] transition-colors hover:bg-primary-container/60"
                      >
                        +{item.label}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            )}

            <div className="rounded-[var(--md-sys-shape-corner-sm)] bg-[var(--md-sys-color-surface-container-lowest)] p-3.5 shadow-[0_1px_2px_rgb(15_23_42/0.025)] space-y-1.5">
              <span className="block text-xs font-medium text-[var(--md-sys-color-on-surface-variant)]">
                效果预览
              </span>
              <div className="space-y-1 text-sm">
                <p className="font-semibold text-[var(--md-sys-color-on-surface)]">
                  {formatPreview.title}
                </p>
                {formatPreview.lines.map((line, idx) => (
                  <p
                    key={idx}
                    className="text-xs text-[var(--md-sys-color-on-surface-variant)] leading-relaxed"
                  >
                    {line}
                  </p>
                ))}
                {formatPreview.linkText && (
                  <p className="text-xs font-medium text-[var(--md-sys-color-primary)]">查看详情</p>
                )}
              </div>
            </div>
          </div>
        </section>
      )}

      {/* Tab 3: 手机短信转发 */}
      {activeTab === "sms" && (
        <section className="lt-card p-5 sm:p-6 space-y-5">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2.5">
              <span className="inline-flex h-9 w-9 items-center justify-center rounded-full bg-[var(--md-sys-color-primary-container)] text-[var(--md-sys-color-on-primary-container)]">
                <Smartphone className="h-4 w-4" aria-hidden="true" />
              </span>
              <h2 className="text-base font-semibold text-[var(--md-sys-color-on-surface)]">
                手机短信转发
              </h2>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={() => setRotateConfirmOpen(true)}
                className="lt-btn-secondary"
              >
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                <span>重置地址</span>
              </button>
              <button
                type="button"
                onClick={() => copyText("webhookUrl", webhookUrl)}
                className="lt-btn-primary"
              >
                {copiedKey === "webhookUrl" ? (
                  <>
                    <Check className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>已复制</span>
                  </>
                ) : (
                  <>
                    <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>复制地址</span>
                  </>
                )}
              </button>
            </div>
          </div>

          <div className="lt-surface-tonal p-4 space-y-2.5">
            <h3 className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
              专属短信接收地址
            </h3>
            <div className="rounded-[var(--md-sys-shape-corner-sm)] bg-[var(--md-sys-color-surface-container-lowest)] px-3.5 py-2.5 shadow-[0_1px_2px_rgb(15_23_42/0.025)]">
              <code className="block break-all text-xs font-mono text-[var(--md-sys-color-on-surface)]">
                {webhookUrl}
              </code>
            </div>
          </div>

          <div className="lt-surface-tonal p-4 space-y-2.5">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                本地过滤正则
              </h3>
              <button
                type="button"
                disabled={!smsFilterRegex}
                onClick={() => copyText("filterRegex", smsFilterRegex)}
                className="lt-btn-text min-h-7 px-2 text-xs font-semibold text-[var(--md-sys-color-primary)]"
              >
                {copiedKey === "filterRegex" ? "已复制" : "复制正则"}
              </button>
            </div>
            <div className="rounded-[var(--md-sys-shape-corner-sm)] bg-[var(--md-sys-color-surface-container-lowest)] px-3.5 py-2.5 shadow-[0_1px_2px_rgb(15_23_42/0.025)]">
              <code className="block break-all text-xs font-mono text-[var(--md-sys-color-on-surface-variant)]">
                {smsFilterRegex}
              </code>
            </div>
          </div>

          <div className="lt-surface-tonal p-4">
            <details className="group">
              <summary className="flex cursor-pointer list-none items-center justify-between gap-2 text-xs font-semibold text-[var(--md-sys-color-on-surface)] [&::-webkit-details-marker]:hidden">
                <span className="inline-flex items-center gap-2">
                  <ChevronRight className="h-4 w-4 text-[var(--md-sys-color-on-surface-variant)] transition-transform group-open:rotate-90" aria-hidden="true" />
                  <KeyRound className="h-3.5 w-3.5 text-[var(--md-sys-color-primary)]" aria-hidden="true" />
                  <span>高级安全（签名密钥）</span>
                </span>
                <span
                  className={`text-xs font-medium ${
                    user?.has_sms_webhook_secret
                      ? "text-[var(--md-sys-color-tertiary)]"
                      : "text-[var(--md-sys-color-on-surface-variant)]"
                  }`}
                >
                  {user?.has_sms_webhook_secret ? "已启用" : "未启用"}
                </span>
              </summary>
              <div className="mt-3 space-y-2.5 pl-6">
                <p className="text-xs text-[var(--md-sys-color-on-surface-variant)]">
                  启用后需在转发请求标头附带 <code className="font-mono text-[var(--md-sys-color-on-surface)]">X-Webhook-Secret</code>（兼容 HMAC 签名）。
                </p>
                <div className="flex flex-wrap items-center gap-2">
                  <input
                    type="password"
                    value={hmacSecret}
                    onChange={(e) => setHmacSecret(e.target.value)}
                    placeholder="至少 6 位密钥"
                    aria-label="转发签名验证密钥"
                    className="lt-input max-w-sm"
                  />
                  <button
                    type="button"
                    disabled={!hmacSecret.trim() || saveSecretMut.isPending}
                    onClick={() => saveSecretMut.mutate(hmacSecret.trim())}
                    className="lt-btn-primary"
                  >
                    保存密钥
                  </button>
                  {user?.has_sms_webhook_secret && (
                    <button
                      type="button"
                      disabled={saveSecretMut.isPending}
                      onClick={() => setClearSecretConfirmOpen(true)}
                      className="lt-btn-danger"
                    >
                      <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>清除</span>
                    </button>
                  )}
                </div>
              </div>
            </details>
          </div>

          <div className="lt-surface-tonal p-4 space-y-3.5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <h3 className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                设备配置指南
              </h3>
              <MdSegmentedButton<"ios" | "android" | "mac">
                mode="tabs"
                value={smsPlatformTab}
                onChange={setSmsPlatformTab}
                ariaLabel="手机短信转发指南"
                options={[
                  { value: "ios", label: "iPhone 快捷指令" },
                  { value: "android", label: "Android 转发器" },
                  { value: "mac", label: "Mac 转发" },
                ]}
              />
            </div>

            <div className="rounded-[var(--md-sys-shape-corner-sm)] bg-[var(--md-sys-color-surface-container-lowest)] p-3.5 shadow-[0_1px_2px_rgb(15_23_42/0.025)]">
              {smsPlatformTab === "ios" && (
                <details className="group">
                  <summary className="flex cursor-pointer list-none items-center gap-1.5 text-xs font-semibold text-[var(--md-sys-color-on-surface)] [&::-webkit-details-marker]:hidden">
                    <ChevronRight className="h-4 w-4 text-[var(--md-sys-color-on-surface-variant)] transition-transform group-open:rotate-90" aria-hidden="true" />
                    <span>配置步骤（本地筛选后直发）</span>
                  </summary>
                  <ol className="mt-3 list-decimal pl-5 space-y-1.5 text-xs text-[var(--md-sys-color-on-surface-variant)] leading-relaxed">
                    <li>
                      新建快捷指令：添加「匹配文本」（模式粘贴上方本地过滤正则，文本选“快捷指令输入”），再添加「如果」（条件为“匹配文本”有值）。
                    </li>
                    <li>
                      在「如果」内添加「获取 URL 内容」：填入专属地址，方法选 <code className="font-mono text-[var(--md-sys-color-on-surface)]">POST</code>，请求体选 <strong>文件</strong>，直接选择 <strong>快捷指令输入</strong>。
                    </li>
                    <li>
                      切到「自动化」新建 2 条「信息」触发器：信息包含分别填 <code className="font-mono text-[var(--md-sys-color-on-surface)]">【</code> 和 <code className="font-mono text-[var(--md-sys-color-on-surface)]">http</code>（捕获法院单独下发的裸链接），均选「立即运行」并运行上述快捷指令（将传入作为输入）。
                    </li>
                  </ol>
                </details>
              )}

              {smsPlatformTab === "android" && (
                <details className="group">
                  <summary className="flex cursor-pointer list-none items-center gap-1.5 text-xs font-semibold text-[var(--md-sys-color-on-surface)] [&::-webkit-details-marker]:hidden">
                    <ChevronRight className="h-4 w-4 text-[var(--md-sys-color-on-surface-variant)] transition-transform group-open:rotate-90" aria-hidden="true" />
                    <span>配置步骤（MIT 开源免费）</span>
                  </summary>
                  <ol className="mt-3 list-decimal pl-5 space-y-1.5 text-xs text-[var(--md-sys-color-on-surface-variant)] leading-relaxed">
                    <li>
                      从 GitHub 或 F-Droid 安装免费开源应用{" "}
                      <a
                        href="https://github.com/bogkonstantin/android_income_sms_gateway_webhook"
                        target="_blank"
                        rel="noreferrer"
                        className="font-medium text-[var(--md-sys-color-primary)] hover:underline"
                      >
                        SMS to URL Forwarder
                      </a>
                      （MIT 协议，免费可商用）。
                    </li>
                    <li>
                      新建转发规则：发件人填 <code className="font-mono text-[var(--md-sys-color-on-surface)]">*</code>，正文正则粘贴上方本地过滤正则，URL 填入专属地址，默认模板无需改动即可使用。
                    </li>
                  </ol>
                </details>
              )}

              {smsPlatformTab === "mac" && (
                <details className="group">
                  <summary className="flex cursor-pointer list-none items-center gap-1.5 text-xs font-semibold text-[var(--md-sys-color-on-surface)] [&::-webkit-details-marker]:hidden">
                    <ChevronRight className="h-4 w-4 text-[var(--md-sys-color-on-surface-variant)] transition-transform group-open:rotate-90" aria-hidden="true" />
                    <span>命令行推送示例</span>
                  </summary>
                  <div className="mt-3 space-y-2.5 text-xs text-[var(--md-sys-color-on-surface-variant)]">
                    <button
                      type="button"
                      onClick={() => copyText("mac", curlSample)}
                      className="lt-btn-secondary py-1 px-3"
                    >
                      {copiedKey === "mac" ? "已复制" : "复制命令"}
                    </button>
                    <pre className="overflow-x-auto rounded-lg bg-[var(--md-sys-color-surface-container-low)] p-3 font-mono text-xs text-[var(--md-sys-color-on-surface)]">
                      {curlSample}
                    </pre>
                  </div>
                </details>
              )}
            </div>
          </div>
        </section>
      )}

      {/* Tab 4: 推送记录 */}
      {activeTab === "deliveries" && (
        <section className="lt-card p-5 sm:p-6 space-y-5">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2.5">
              <span className="inline-flex h-9 w-9 items-center justify-center rounded-full bg-[var(--md-sys-color-primary-container)] text-[var(--md-sys-color-on-primary-container)]">
                <History className="h-4 w-4" aria-hidden="true" />
              </span>
              <h2 className="text-base font-semibold text-[var(--md-sys-color-on-surface)]">
                推送记录
              </h2>
            </div>

            <button
              type="button"
              onClick={() => deliveriesQuery.refetch()}
              className="lt-btn-secondary"
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              <span>刷新</span>
            </button>
          </div>

          <MdSegmentedButton<string>
            value={statusFilter}
            onChange={setStatusFilter}
            ariaLabel="推送状态筛选"
            options={[
              { value: "", label: "全部" },
              { value: "sent", label: "已推送" },
              { value: "failed", label: "投递失败" },
              { value: "skipped_completed", label: "已办结跳过" },
            ]}
          />

          {deliveriesQuery.isLoading ? (
            <p className="py-10 text-center text-xs text-[var(--md-sys-color-on-surface-variant)]">
              正在加载推送记录...
            </p>
          ) : deliveriesQuery.isError ? (
            <div role="alert" className="lt-alert-error">
              推送记录加载失败：{(deliveriesQuery.error as Error)?.message || "请刷新重试"}
            </div>
          ) : (deliveriesQuery.data ?? []).length === 0 ? (
            <div className="lt-surface-tonal py-10 text-center text-sm text-[var(--md-sys-color-on-surface-variant)]">
              暂无推送记录
            </div>
          ) : (
            <div
              tabIndex={0}
              role="region"
              aria-label="提醒推送记录表"
              className="table-wrapper max-h-[560px] rounded-[var(--md-sys-shape-corner-md)] border border-border/60"
            >
              <table className="text-left text-sm">
                <caption className="sr-only">提醒推送记录表</caption>
                <thead className="bg-[var(--md-sys-color-surface-container-low)] text-xs text-[var(--md-sys-color-on-surface-variant)]">
                  <tr>
                    <th scope="col" className="border-b border-border/60 px-4 py-3 font-semibold">
                      事项与关联案件
                    </th>
                    <th scope="col" className="border-b border-border/60 px-4 py-3 font-semibold whitespace-nowrap">
                      类型
                    </th>
                    <th scope="col" className="border-b border-border/60 px-4 py-3 font-semibold">
                      接收人
                    </th>
                    <th scope="col" className="border-b border-border/60 px-4 py-3 font-semibold whitespace-nowrap">
                      状态
                    </th>
                    <th scope="col" className="border-b border-border/60 px-4 py-3 font-semibold whitespace-nowrap">
                      触发 / 投递时间
                    </th>
                    <th scope="col" className="border-b border-border/60 px-4 py-3 font-semibold">
                      说明
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border/50">
                  {(deliveriesQuery.data ?? []).map((row) => {
                    const stMeta = DELIVERY_STATUS_META[row.status] ?? {
                      label: row.status,
                      badgeClass: "",
                    };
                    const statusTextClass =
                      row.status === "sent"
                        ? "text-[var(--md-sys-color-tertiary)]"
                        : row.status === "failed"
                          ? "text-[var(--md-sys-color-error)]"
                          : "text-[var(--md-sys-color-on-surface-variant)]";
                    return (
                      <tr key={row.id} className="align-top hover:bg-surface-low/50">
                        <td className="px-4 py-3">
                          <div className="font-semibold text-[var(--md-sys-color-on-surface)]">
                            {row.source_title || `#${row.source_id}`}
                          </div>
                          {row.case_id && (
                            <Link
                              to={
                                row.source_type === "schedule"
                                  ? `/cases/${row.case_id}?tab=schedules`
                                  : `/cases/${row.case_id}`
                              }
                              className="mt-0.5 inline-block text-xs font-medium text-[var(--md-sys-color-primary)] hover:underline"
                            >
                              {row.case_title || "查看案件"}
                              {row.case_number ? `（${row.case_number}）` : ""}
                            </Link>
                          )}
                        </td>
                        <td className="px-4 py-3 whitespace-nowrap text-xs text-[var(--md-sys-color-on-surface-variant)]">
                          {SOURCE_TYPE_LABELS[row.source_type] ?? row.source_type}
                        </td>
                        <td className="px-4 py-3 text-[var(--md-sys-color-on-surface)]">
                          {row.recipient_names.length > 0
                            ? row.recipient_names.join("、")
                            : `${row.recipient_user_ids.length} 人`}
                        </td>
                        <td className="px-4 py-3 whitespace-nowrap">
                          <span className={`text-xs font-semibold ${statusTextClass}`}>
                            {stMeta.label}
                          </span>
                        </td>
                        <td className="px-4 py-3 whitespace-nowrap text-xs text-[var(--md-sys-color-on-surface-variant)] tabular-nums">
                          <div>{formatShanghaiDateTime(row.sent_at || row.scheduled_at)}</div>
                          {row.retry_count > 0 && (
                            <div className="mt-0.5">已重试 {row.retry_count} 次</div>
                          )}
                        </td>
                        <td className="px-4 py-3 text-xs text-[var(--md-sys-color-on-surface-variant)]">
                          {row.error_msg ? (
                            <span className="text-[var(--md-sys-color-error)]">{row.error_msg}</span>
                          ) : (
                            "—"
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {activeTab === "ai" && isAdmin && <AdminAIConfigPanel />}

      <ConfirmDialog
        open={rotateConfirmOpen}
        onClose={() => setRotateConfirmOpen(false)}
        onConfirm={() => rotateTokenMut.mutate()}
        loading={rotateTokenMut.isPending}
        title="更换专属短信接收地址"
        description="更换后，旧的接收地址将立即失效。您需要将新地址重新复制到手机快捷指令或短信转发器中。"
        confirmLabel="确认更换"
        tone="danger"
      />

      <ConfirmDialog
        open={clearSecretConfirmOpen}
        onClose={() => setClearSecretConfirmOpen(false)}
        onConfirm={() => saveSecretMut.mutate(null)}
        loading={saveSecretMut.isPending}
        title="清除转发签名密钥"
        description="清除后将关闭该接收地址的签名校验，改为普通模式接收短信。确定继续吗？"
        confirmLabel="确认清除"
        tone="danger"
      />
      </div>
    </div>
  );
}
