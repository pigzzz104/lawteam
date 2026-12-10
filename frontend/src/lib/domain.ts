import type { components } from "@/types/openapi.generated";

type AuditAction = components["schemas"]["AuditAction"];

import type {
  CaseCategory,
  CaseMemberRole,
  HolidayRollMode,
  NotifyChannel,
  NotifyPreferences,
  NotifyTargetType,
  ReminderRule,
  RiskLevel,
  SystemRole,
  TriageStatus,
} from "@/types/api";

const LEGACY_COLOR_MAP: Record<string, string> = {
  "#dc2626": "#b42318",
  "#ef4444": "#b42318",
  "#b3261e": "#b42318",
  "#2563eb": "#183d7a",
  "#3b82f6": "#183d7a",
  "#1b56b3": "#183d7a",
  "#16a34a": "#0f6254",
  "#0b6b5c": "#0f6254",
  "#6d28d9": "#5b3b9c",
  "#b45309": "#a15807",
  "#0369a1": "#0e5a8a",
  "#0f766e": "#136f63",
};

const COLOR_TONAL_PRESETS = {
  "#183d7a": { name: "靛青", accent: "#183d7a", softBg: "#ebf1fc", border: "#c7d8f6", ink: "#102a56" },
  "#0f6254": { name: "松绿", accent: "#0f6254", softBg: "#e8f5f1", border: "#bde2d7", ink: "#083c33" },
  "#5b3b9c": { name: "绛紫", accent: "#5b3b9c", softBg: "#f2edfb", border: "#d8c8f5", ink: "#3a216b" },
  "#a15807": { name: "琥珀", accent: "#a15807", softBg: "#fdf3e2", border: "#f2d6a7", ink: "#6c3904" },
  "#b42318": { name: "朱砂", accent: "#b42318", softBg: "#fdf0ef", border: "#f3c7c3", ink: "#7a1811" },
  "#0e5a8a": { name: "海蓝", accent: "#0e5a8a", softBg: "#e9f3fa", border: "#bfdcf0", ink: "#093c5d" },
  "#136f63": { name: "青瓷", accent: "#136f63", softBg: "#e8f5f3", border: "#bce2dc", ink: "#0b463e" },
  "#374151": { name: "玄铁", accent: "#374151", softBg: "#eef0f4", border: "#cfd5df", ink: "#1f2937" },
} as const;

export const CALENDAR_PALETTE: ReadonlyArray<{ readonly hex: string; readonly name: string }> =
  Object.entries(COLOR_TONAL_PRESETS).map(([hex, preset]) => ({
    hex,
    name: preset.name,
  }));

export function normalizeBrandHex(raw?: string | null): string {
  const key = (raw || "#183d7a").trim().toLowerCase();
  return LEGACY_COLOR_MAP[key] ?? key;
}

export function getTonalColorTokens(raw?: string | null): {
  accent: string;
  softBg: string;
  border: string;
  ink: string;
} {
  const hex = normalizeBrandHex(raw);
  const preset = (
    COLOR_TONAL_PRESETS as Record<
      string,
      { name: string; accent: string; softBg: string; border: string; ink: string }
    >
  )[hex];
  if (preset) {
    return {
      accent: preset.accent,
      softBg: preset.softBg,
      border: preset.border,
      ink: preset.ink,
    };
  }
  return {
    accent: hex,
    softBg: `color-mix(in oklab, ${hex} 11%, #ffffff)`,
    border: `color-mix(in oklab, ${hex} 26%, #ffffff)`,
    ink: `color-mix(in oklab, ${hex} 78%, #111827)`,
  };
}

export const STANDARD_CASE_SUBFOLDERS = [
  "01_司法与程序文书",
  "02_诉讼文书与法律意见",
  "03_证据与阅卷材料",
  "04_会见与庭审记录",
  "05_财务与发票",
] as const;

export const CASE_CATEGORY_META: Record<
  CaseCategory,
  { label: string; badgeClass: string; shortLabel: string }
> = {
  civil: {
    label: "民事诉讼",
    shortLabel: "民事",
    badgeClass: "bg-[#e3edff] text-[#0b3b8c] border-[#c4d8ff]",
  },
  criminal: {
    label: "刑事案件",
    shortLabel: "刑事",
    badgeClass: "bg-[#fde7e9] text-[#8c1d27] border-[#f8c4c9]",
  },
  administrative: {
    label: "行政诉讼与复议",
    shortLabel: "行政",
    badgeClass: "bg-[#f1e8ff] text-[#4e218a] border-[#dec9ff]",
  },
  labor_arbitration: {
    label: "劳动争议仲裁",
    shortLabel: "劳仲",
    badgeClass: "bg-[#fef1d6] text-[#7a4b00] border-[#f9dc9c]",
  },
  commercial_arb: {
    label: "商事仲裁",
    shortLabel: "商仲",
    badgeClass: "bg-[#e6e9ff] text-[#283593] border-[#c7cffc]",
  },
  enforcement: {
    label: "强制执行",
    shortLabel: "执行",
    badgeClass: "bg-[#dcf5ec] text-[#0b5742] border-[#b3e6d3]",
  },
  non_litigation: {
    label: "非诉专项/法顾",
    shortLabel: "非诉",
    badgeClass: "bg-[#eceff5] text-[#3a4252] border-[#d3dae6]",
  },
};

export const RISK_LEVEL_META: Record<
  RiskLevel,
  { label: string; badgeClass: string }
> = {
  critical: {
    label: "紧急",
    badgeClass: "bg-error-container text-error-on-container border-error/25",
  },
  high: {
    label: "重要",
    badgeClass: "bg-warning-container text-warning-on-container border-warning-outline",
  },
  normal: {
    label: "常规",
    badgeClass: "bg-primary-container text-primary-on-container border-primary/20",
  },
  low: {
    label: "备忘",
    badgeClass: "bg-surface-container text-muted-foreground border-border",
  },
};

export const RISK_LEVEL_OPTIONS: Array<{ value: RiskLevel; label: string }> = [
  { value: "critical", label: "紧急" },
  { value: "high", label: "重要" },
  { value: "normal", label: "常规" },
  { value: "low", label: "备忘" },
];

export const RISK_LEVEL_DEADLINE_PRESETS: Record<
  RiskLevel,
  { offsets: number[] }
> = {
  critical: { offsets: [7, 3, 1, 0] },
  high: { offsets: [3, 1, 0] },
  normal: { offsets: [1, 0] },
  low: { offsets: [0] },
};

export const DEFAULT_SCHEDULE_OFFSETS_MINUTES: number[] = [1440, 120];

export const DEFAULT_UNIFIED_REMINDER_RULES: ReminderRule[] = [
  { unit: "day", value: 1, at_time: "09:00" },
  { unit: "hour", value: 2, at_time: null },
];

export function formatReminderRuleLabel(rule: ReminderRule): string {
  const at = rule.at_time ? ` ${rule.at_time}` : "";
  if (rule.unit === "day") {
    return rule.value <= 0 ? `当天${at}` : `提前 ${rule.value} 天${at}`;
  }
  if (rule.unit === "week") {
    return rule.value <= 0 ? `当天${at}` : `提前 ${rule.value} 周${at}`;
  }
  if (rule.unit === "hour") {
    return rule.value <= 0 ? "活动开始时" : `提前 ${rule.value} 小时`;
  }
  return rule.value <= 0 ? "活动开始时" : `提前 ${rule.value} 分钟`;
}

export function formatReminderRulesSummary(
  rules: ReminderRule[],
  exactCount = 0
): string {
  const parts = rules.map(formatReminderRuleLabel);
  if (exactCount > 0) parts.push(`定点 ${exactCount} 条`);
  return parts.length > 0 ? parts.join("、") : "不提醒";
}

export function formatDeadlineOffsetLabel(day: number, notifyTime?: string): string {
  if (day <= 0) {
    return notifyTime ? `到期当天 (${notifyTime})` : "到期当天";
  }
  return `提前 ${day} 天`;
}

export function formatScheduleOffsetLabel(minutes: number): string {
  if (minutes <= 0) return "开始时准点";
  const days = Math.floor(minutes / 1440);
  const remAfterDays = minutes % 1440;
  const hours = Math.floor(remAfterDays / 60);
  const mins = remAfterDays % 60;
  const parts: string[] = [];
  if (days > 0) parts.push(`${days} 天`);
  if (hours > 0) parts.push(`${hours} 小时`);
  if (mins > 0) parts.push(`${mins} 分钟`);
  return `提前 ${parts.join(" ")}`;
}

export function formatDeadlineOffsetsSummary(days: number[], notifyTime?: string): string {
  const sorted = Array.from(new Set(days)).sort((a, b) => b - a);
  if (sorted.length === 0) return "不提醒";
  const list = sorted.map((d) => (d <= 0 ? "当天" : `${d}天`)).join("、");
  return notifyTime ? `提前 ${list}（${notifyTime}）` : `提前 ${list}`;
}

export function formatScheduleOffsetsSummary(minutes: number[]): string {
  const sorted = Array.from(new Set(minutes)).sort((a, b) => b - a);
  if (sorted.length === 0) return "不提醒";
  return sorted.map((m) => formatScheduleOffsetLabel(m)).join("、");
}

export const HOLIDAY_ROLL_LABELS: Record<HolidayRollMode, string> = {
  roll_workday: "遇节假日顺延至首个工作日",
  no_roll_custody: "刑事在押期间不因节假日顺延",
  calendar_exact: "自然日精确到期（不顺延）",
};

export const NOTIFY_TARGET_LABELS: Record<NotifyTargetType, string> = {
  self: "仅提醒自己",
  case_team: "办案组全体",
  custom: "指定人员",
};

export const NOTIFY_CHANNEL_META: Record<
  NotifyChannel,
  {
    label: string;
    shortLabel: string;
    badge: string;
    targetLabel: string;
    targetPlaceholder: string;
    hint: string;
    notes?: {
      title: string;
      items: string[];
      qrCode?: {
        src: string;
        alt: string;
        caption: string;
      };
    };
  }
> = {
  wecom: {
    label: "企业微信",
    shortLabel: "企业微信",
    badge: "企业微信",
    targetLabel: "企业微信 UserID",
    targetPlaceholder: "如 zhang_lawyer",
    hint: "开启微信插件可同步至普通微信",
  },
  wxpusher: {
    label: "WxPusher",
    shortLabel: "WxPusher",
    badge: "客户端推送",
    targetLabel: "WxPusher SPT",
    targetPlaceholder: "如 SPT_xxxxxxxx",
    hint: "需下载 WxPusher 客户端接收，扫码获取 SPT",
    notes: {
      title: "WxPusher 极简推送说明",
      qrCode: {
        src: "https://wxpusher.zjiecode.com/api/qrcode/RwjGLMOPTYp35zSYQr0HxbCPrV9eU0wKVBXU1D5VVtya0cQXEJWPjqBdW3gKLifS.jpg",
        alt: "WxPusher 获取极简推送 SPT 二维码",
        caption: "扫码直接获取您的个人 SPT（免注册、免建应用）",
      },
      items: [
        "需下载客户端接收：WxPusher 微信公众号已无法直接推送消息，请下载安装 WxPusher 客户端（支持 iOS / Android / 鸿蒙 / 桌面端，官网：wxpusher.zjiecode.com/download/）并登录后接收提醒。",
        "两步完成接入：扫描上方二维码获取以 SPT_ 开头的极简推送令牌，填入右侧输入框保存即可使用，无需注册后台或创建应用。",
        "安全提醒：请勿泄漏您的 SPT，SPT 泄漏后任意用户都可以直接向您发送推送消息。",
        "限制说明：历史消息保留 7 天，单条正文上限 40,000 字，接口默认限流约每 10 秒 20 次。",
      ],
    },
  },
  pushplus: {
    label: "PushPlus",
    shortLabel: "PushPlus",
    badge: "个人微信",
    targetLabel: "PushPlus Token",
    targetPlaceholder: "32 位个人 Token",
    hint: "关注 PushPlus 公众号获取 Token",
    notes: {
      title: "PushPlus 使用注意事项",
      items: [
        "前置条件：需先在 PushPlus 官网完成实名认证，并关注「pushplus 推送加」微信服务号，将 32 位个人 Token 填入右侧。",
        "避免被微信折叠：在微信中进入「pushplus 推送加」服务号主页 → 点击右上角人像图标 → 右上角「...」→ 开启「置顶公众号」，并确认关闭「消息免打扰」。置顶后消息会脱离「服务号」折叠夹，常驻聊天列表顶部并正常弹窗提醒。",
        "通知权限检查：若新版微信中「服务号」本身被静音，请同时确认手机系统与微信的通知权限已开启。",
        "频控限制：实名免费账号 1 分钟最多 5 条、相同内容 1 小时内最多 3 条、微信渠道每日上限 200 条。",
      ],
    },
  },
  webhook: {
    label: "自定义 Webhook",
    shortLabel: "Webhook",
    badge: "通用回调",
    targetLabel: "Webhook URL",
    targetPlaceholder: "https://...",
    hint: "以 JSON POST 推送提醒消息",
  },
};

export const SYSTEM_ROLE_LABELS: Record<SystemRole, string> = {
  admin: "管理员",
  lawyer: "执业律师",
  assistant: "律师助理",
};

export const CASE_MEMBER_ROLE_LABELS: Record<CaseMemberRole, string> = {
  lead: "主办律师",
  co: "协办律师/助理",
};

export const TRIAGE_STATUS_META: Record<
  TriageStatus,
  { label: string; badgeClass: string }
> = {
  pending: {
    label: "待分拣确认",
    badgeClass:
      "bg-[var(--md-sys-color-warning-container)] text-[var(--md-sys-color-on-warning-container)] border-[var(--md-sys-color-warning-outline)]",
  },
  manual: {
    label: "需验证/人工取回",
    badgeClass: "bg-[var(--md-sys-color-error-container)] text-[var(--md-sys-color-on-error-container)] border-error/30",
  },
  confirmed: {
    label: "已确认入案",
    badgeClass: "bg-[var(--md-sys-color-tertiary-container)] text-[var(--md-sys-color-on-tertiary-container)] border-tertiary/30",
  },
  ignored: {
    label: "已忽略",
    badgeClass: "bg-[var(--md-sys-color-surface-container-high)] text-[var(--md-sys-color-on-surface-variant)] border-[var(--md-sys-color-outline-variant)]",
  },
};

export const EVENT_TYPE_PRESETS: Array<{ value: string; label: string; categories?: CaseCategory[] }> = [
  { value: "judgment_served", label: "判决书送达", categories: ["civil", "criminal", "administrative"] },
  { value: "ruling_served", label: "可上诉裁定送达", categories: ["civil", "criminal", "administrative", "enforcement"] },
  { value: "pleading_served", label: "起诉状/仲裁申请书副本送达", categories: ["civil", "administrative", "labor_arbitration"] },
  { value: "evidence_notice_served", label: "举证通知书送达", categories: ["civil"] },
  { value: "pre_litigation_preservation_done", label: "诉前保全完成", categories: ["civil"] },
  { value: "judgment_effective", label: "终审判决生效（含小额终审）", categories: ["civil", "administrative"] },
  { value: "mediation_served", label: "调解书送达/生效", categories: ["civil", "administrative", "labor_arbitration", "commercial_arb"] },
  { value: "performance_expired", label: "履行期限届满", categories: ["civil", "enforcement", "administrative", "commercial_arb"] },
  { value: "preservation_bank_done", label: "银行存款冻结完成", categories: ["civil", "enforcement"] },
  { value: "preservation_movable_done", label: "动产查封扣押完成", categories: ["civil", "enforcement"] },
  { value: "preservation_real_estate_done", label: "不动产/股权查封完成", categories: ["civil", "enforcement"] },
  { value: "preservation_lifted", label: "解除保全", categories: ["civil", "enforcement"] },
  { value: "detention_notified", label: "刑事拘留起始", categories: ["criminal"] },
  { value: "case_transferred_arrest", label: "公安提请批准逮捕", categories: ["criminal"] },
  { value: "arrest_executed", label: "逮捕执行", categories: ["criminal"] },
  { value: "bail_granted", label: "取保候审决定", categories: ["criminal"] },
  { value: "residential_surveillance_granted", label: "监视居住决定", categories: ["criminal"] },
  { value: "prosecution_review_started", label: "移送审查起诉", categories: ["criminal"] },
  { value: "admin_act_known", label: "知道/应当知道行政行为", categories: ["administrative"] },
  { value: "reconsideration_decision_served", label: "行政复议决定书送达", categories: ["administrative"] },
  { value: "arbitration_award_served", label: "仲裁裁决书送达（非终局/商事）", categories: ["labor_arbitration", "commercial_arb"] },
  { value: "labor_final_award_served", label: "劳动仲裁一裁终局裁决送达", categories: ["labor_arbitration"] },
  { value: "enforcement_notice_served", label: "执行通知书/报告财产令送达", categories: ["enforcement"] },
  { value: "enforcement_objection_served", label: "执行异议裁定书送达", categories: ["enforcement"] },
  { value: "enforcement_settlement_signed", label: "执行和解协议签署", categories: ["enforcement"] },
  { value: "enforcement_terminated", label: "终结执行 / 终结本次执行", categories: ["enforcement"] },
  { value: "case_filed", label: "立案受理 / 执行立案", categories: ["civil", "administrative", "labor_arbitration", "commercial_arb", "enforcement"] },
  { value: "case_progress_notified", label: "程序进度 / 承办法官告知", categories: ["civil", "criminal", "administrative", "labor_arbitration", "commercial_arb", "enforcement"] },
  { value: "retainer_started", label: "常年法律顾问服务起算", categories: ["non_litigation"] },
  { value: "project_milestone_started", label: "非诉尽调/专项成果节点起算", categories: ["non_litigation"] },
  { value: "payment_notice_issued", label: "非诉项目阶段请款单发出", categories: ["non_litigation"] },
  { value: "contract_review_requested", label: "法顾日常合同审查收件", categories: ["non_litigation"] },
];

export const EVENT_TYPE_LABELS: Record<string, string> = {
  hearing_scheduled: "开庭 / 传唤",
  document_served: "程序文书送达",
  case_filed: "立案受理 / 执行立案",
  case_progress_notified: "程序进度 / 承办法官告知",
  judgment_served: "判决书送达",
  ruling_served: "可上诉裁定送达",
  pleading_served: "起诉状/申请书副本送达",
  evidence_notice_served: "举证通知书送达",
  pre_litigation_preservation_done: "诉前保全完成",
  judgment_effective: "终审判决生效",
  mediation_served: "调解书送达/生效",
  performance_expired: "履行期限届满",
  preservation_bank_done: "银行存款冻结完成",
  preservation_movable_done: "动产查封扣押完成",
  preservation_real_estate_done: "不动产/股权查封完成",
  preservation_lifted: "解除保全",
  detention_notified: "刑事拘留起始",
  case_transferred_arrest: "提请批准逮捕",
  arrest_executed: "执行逮捕",
  bail_granted: "取保候审决定",
  residential_surveillance_granted: "监视居住决定",
  prosecution_review_started: "移送审查起诉",
  admin_act_known: "知道行政行为",
  reconsideration_decision_served: "行政复议决定书送达",
  arbitration_award_served: "仲裁裁决书送达",
  labor_final_award_served: "劳动仲裁终局裁决书送达",
  enforcement_notice_served: "执行通知书/报告财产令送达",
  enforcement_objection_served: "执行异议裁定书送达",
  enforcement_settlement_signed: "执行和解协议签署",
  enforcement_terminated: "终结执行 / 终本裁定",
  retainer_started: "常年法顾服务起算",
  project_milestone_started: "非诉项目交付节点起算",
  payment_notice_issued: "非诉阶段请款单发出",
  contract_review_requested: "法顾合同审查收件",
};

export function getEventTypeLabel(eventType: string): string {
  return EVENT_TYPE_LABELS[eventType] ?? eventType;
}

export const LABOR_CASE_SIDE_OPTIONS = [
  { value: "", label: "未指定（按15日与30日双兜底）" },
  { value: "劳动者", label: "劳动者（一裁终局适用15日起诉期）" },
  { value: "用人单位", label: "用人单位（一裁终局适用30日撤裁期）" },
];

export const SERVICE_METHOD_OPTIONS = [
  { value: "electronic", label: "电子送达（即日生效）" },
  { value: "direct", label: "直接送达" },
  { value: "mail", label: "邮寄送达" },
  { value: "announcement_30", label: "公告送达（30日满生效）" },
  { value: "announcement_60", label: "涉外公告送达（60日满生效）" },
] as const;

export function getServiceMethodLabel(method: string): string {
  return SERVICE_METHOD_OPTIONS.find((m) => m.value === method)?.label ?? method;
}

export const DELIVERY_STATUS_META: Record<string, { label: string; badgeClass: string }> = {
  sent: {
    label: "已推送",
    badgeClass: "bg-[var(--md-sys-color-tertiary-container)] text-[var(--md-sys-color-on-tertiary-container)] border-tertiary/30",
  },
  skipped_completed: {
    label: "已办结跳过",
    badgeClass: "bg-[var(--md-sys-color-surface-container-high)] text-[var(--md-sys-color-on-surface-variant)] border-[var(--md-sys-color-outline-variant)]",
  },
  pending: {
    label: "待投递",
    badgeClass:
      "bg-[var(--md-sys-color-warning-container)] text-[var(--md-sys-color-on-warning-container)] border-[var(--md-sys-color-warning-outline)]",
  },
  failed: {
    label: "投递失败",
    badgeClass: "bg-[var(--md-sys-color-error-container)] text-[var(--md-sys-color-on-error-container)] border-error/30",
  },
};

export const CRIME_TYPE_OPTIONS = [
  { value: "一般犯罪", label: "一般犯罪" },
  { value: "流窜/多次/结伙作案", label: "流窜/多次/结伙作案" },
] as const;

export const CUSTODY_STATUS_OPTIONS = [
  { value: "", label: "未填写" },
  { value: "在押", label: "在押" },
  { value: "取保候审", label: "取保候审" },
  { value: "监视居住", label: "监视居住" },
  { value: "未羁押", label: "未羁押" },
] as const;

export const CASE_AUDIT_ACTION_LABELS: Record<AuditAction, string> = {
  "case.create": "新建案件",
  "case.auto_create": "自动建案",
  "case.update": "更新案件信息",
  "case.delete": "删除案件",
  "case.stage_change": "推进案件阶段",
  "case.members_replace": "调整办案成员",
  "case.event_create": "记录程序节点",
  "case.event_recalculate": "重算程序期限",
  "case.file_upload": "上传案件卷宗",
  "deadline.create": "创建自定义期限",
  "deadline.override": "手动调整到期日",
  "deadline.complete": "标记期限办结",
  "deadline.reopen": "恢复未办结期限",
  "deadline.delete": "删除期限",
  "schedule.create": "创建日程安排",
  "schedule.update": "更新日程安排",
  "schedule.delete": "删除日程",
  "inbox.auto_archive": "自动识别归档入案",
  "inbox.confirm": "人工确认归档入案",
  "inbox.reopen": "撤销归档回退",
  "inbox.ignore": "忽略短信/通知",
  "inbox.auto_ignore": "自动忽略非涉案短信",
  "rule.create": "新建期限规则",
  "rule.update": "调整期限规则",
  "rule.delete": "删除期限规则",
  "rule.recalculate": "期限规则重算",
  "triage_policy.update": "调整自动分拣策略",
  "user.create": "新建团队成员",
  "user.update": "更新成员配置",
};

const LEGACY_AUDIT_ACTION_LABELS: Record<string, string> = {
  "case.file_delete": "删除案件文件",
  "deadline.update": "更新法定期限",
  create_case: "新建案件",
  update_case: "更新案件信息",
  replace_members: "调整办案成员",
  create_event: "记录程序节点",
  recalculate_event: "重算程序期限",
  upload_file: "上传案件卷宗",
  delete_file: "删除案件文件",
  create_deadline: "创建自定义期限",
  update_deadline: "修改法定期限",
  delete_deadline: "删除期限",
  create_schedule: "创建日程安排",
  update_schedule: "更新日程安排",
  delete_schedule: "删除日程",
  auto_archive_triage: "自动识别归档入案",
  confirm_triage: "人工确认归档入案",
  reopen_triage: "撤销归档回退",
  rule_recalculate: "期限规则重算",
};

export function getCaseAuditActionLabel(action: string): string {
  return (
    (CASE_AUDIT_ACTION_LABELS as Record<string, string>)[action] ??
    LEGACY_AUDIT_ACTION_LABELS[action] ??
    action
  );
}

export function toShanghaiIsoWithOffset(localDateTime: string): string {
  const clean = localDateTime.trim();
  if (!clean) return "";
  if (clean.endsWith("Z") || /[+-]\d{2}:\d{2}$/.test(clean)) {
    return clean;
  }
  const normalized = clean.length === 16 ? `${clean}:00` : clean;
  return `${normalized}+08:00`;
}

export function toShanghaiDateTimeLocal(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).formatToParts(d);
  const map: Record<string, string> = {};
  for (const p of parts) map[p.type] = p.value;
  const hh = map.hour === "24" ? "00" : map.hour;
  return `${map.year}-${map.month}-${map.day}T${hh}:${map.minute}`;
}

export const SOURCE_TYPE_LABELS: Record<string, string> = {
  deadline: "法定期限",
  schedule: "日程安排",
  triage_alert: "分拣预警",
  daily_digest: "每日晨报",
};

export const DEFAULT_CUSTOM_TITLE_TEMPLATE = "【类型】 - 【标题】";
export const DEFAULT_CUSTOM_BODY_TEMPLATE =
  "案件：【案件】【案号】\n时间：【时间】\n说明：【说明】";

export const NOTIFY_TEMPLATE_TOKENS: Array<{ token: string; label: string }> = [
  { token: "【类型】", label: "类型" },
  { token: "【标题】", label: "标题" },
  { token: "【案件】", label: "案件" },
  { token: "【案号】", label: "案号" },
  { token: "【时间】", label: "时间" },
  { token: "【重要程度】", label: "重要程度" },
  { token: "【说明】", label: "说明" },
  { token: "【链接】", label: "链接" },
];

export const DEFAULT_NOTIFY_PREFERENCES: NotifyPreferences = {
  events: {
    deadline_reminder: true,
    deadline_overdue: true,
    schedule_reminder: true,
    personal_alert: true,
    triage_manual_fetch: true,
    triage_pending_confirm: true,
    triage_auto_archived: false,
  },
  daily_digest_enabled: false,
  daily_digest_time: "08:30",
  message_format: {
    style: "standard",
    title_prefix: "LawTeam",
    include_case_info: true,
    include_detail_link: true,
    custom_title_template: null,
    custom_body_template: null,
  },
};

export function normalizeNotifyPreferences(raw?: Partial<NotifyPreferences> | null): NotifyPreferences {
  const ev = raw?.events;
  const fmt = raw?.message_format;
  return {
    events: {
      deadline_reminder: ev?.deadline_reminder ?? DEFAULT_NOTIFY_PREFERENCES.events.deadline_reminder,
      deadline_overdue: ev?.deadline_overdue ?? DEFAULT_NOTIFY_PREFERENCES.events.deadline_overdue,
      schedule_reminder: ev?.schedule_reminder ?? DEFAULT_NOTIFY_PREFERENCES.events.schedule_reminder,
      personal_alert: ev?.personal_alert ?? DEFAULT_NOTIFY_PREFERENCES.events.personal_alert,
      triage_manual_fetch:
        ev?.triage_manual_fetch ?? DEFAULT_NOTIFY_PREFERENCES.events.triage_manual_fetch,
      triage_pending_confirm:
        ev?.triage_pending_confirm ?? DEFAULT_NOTIFY_PREFERENCES.events.triage_pending_confirm,
      triage_auto_archived:
        ev?.triage_auto_archived ?? DEFAULT_NOTIFY_PREFERENCES.events.triage_auto_archived,
    },
    daily_digest_enabled:
      raw?.daily_digest_enabled ?? DEFAULT_NOTIFY_PREFERENCES.daily_digest_enabled,
    daily_digest_time: raw?.daily_digest_time || DEFAULT_NOTIFY_PREFERENCES.daily_digest_time,
    message_format: {
      style: fmt?.style ?? DEFAULT_NOTIFY_PREFERENCES.message_format.style,
      title_prefix:
        fmt?.title_prefix !== undefined
          ? fmt.title_prefix
          : DEFAULT_NOTIFY_PREFERENCES.message_format.title_prefix,
      include_case_info:
        fmt?.include_case_info ?? DEFAULT_NOTIFY_PREFERENCES.message_format.include_case_info,
      include_detail_link:
        fmt?.include_detail_link ?? DEFAULT_NOTIFY_PREFERENCES.message_format.include_detail_link,
      custom_title_template: fmt?.custom_title_template ?? null,
      custom_body_template: fmt?.custom_body_template ?? null,
    },
  };
}

export function renderNotificationPreview(prefs: NotifyPreferences): {
  title: string;
  lines: string[];
  linkText: string | null;
} {
  const fmt = prefs.message_format;
  const prefix = fmt.title_prefix.trim();
  const typeLabel = "期限提醒";
  const itemTitle = "一审判决上诉期届满";
  const caseTitle = "张某诉某科技公司买卖合同纠纷案";
  const caseNo = "（2026）沪01民初1288号";
  const timeText = "2026-12-20（剩余 3 天）";
  const riskLabel = "紧急";
  const detailText = "民事诉讼法第171条（十五日上诉期）";
  const sampleUrl = "https://lawteam.example/cases/12";
  const effUrl = fmt.include_detail_link ? sampleUrl : null;
  const tag = prefix ? `${prefix} ${typeLabel}` : typeLabel;

  if (fmt.style === "custom") {
    const titleTpl = fmt.custom_title_template?.trim() || DEFAULT_CUSTOM_TITLE_TEMPLATE;
    const bodyTpl = fmt.custom_body_template?.trim() || DEFAULT_CUSTOM_BODY_TEMPLATE;
    const map: Record<string, string> = {
      "【类型】": tag,
      "【标题】": itemTitle,
      "【案件】": caseTitle,
      "【案号】": caseNo,
      "【时间】": timeText,
      "【重要程度】": riskLabel,
      "【说明】": detailText,
      "【链接】": effUrl || "",
    };
    let title = titleTpl;
    let body = bodyTpl;
    for (const [k, v] of Object.entries(map)) {
      title = title.split(k).join(v);
      body = body.split(k).join(v);
    }
    const lines = body
      .split("\n")
      .map((l) => l.trimEnd())
      .filter((l) => l.trim().length > 0);
    return {
      title: title.trim() || `【${tag}】${itemTitle}`,
      lines: lines.length > 0 ? lines : [`事项：${itemTitle}`],
      linkText: effUrl && !bodyTpl.includes("【链接】") ? effUrl : null,
    };
  }

  if (fmt.style === "compact") {
    const parts: string[] = [`[${riskLabel}]`];
    if (fmt.include_case_info) parts.push(`${caseTitle}${caseNo}`);
    parts.push(timeText, detailText);
    return {
      title: `【${tag}】${itemTitle}`,
      lines: [parts.join("｜")],
      linkText: effUrl,
    };
  }

  const lines: string[] = [];
  if (fmt.include_case_info) lines.push(`案件：${caseTitle}${caseNo}`);
  lines.push(`事项：${itemTitle}（${riskLabel}）`);
  lines.push(`时间：${timeText}`);
  lines.push(`说明：${detailText}`);
  return {
    title: `【${tag}】${itemTitle}`,
    lines,
    linkText: effUrl,
  };
}

export const SCHEDULE_CATEGORY_LABELS: Record<string, string> = {
  hearing: "开庭/听证",
  detention_meet: "看守所会见",
  file_review: "检察院/法院阅卷",
  meeting: "客户/内部会议",
  task: "待办事项",
};

export function formatShanghaiDateTime(iso: string | null | undefined): string {
  if (!iso) return "-";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(d);
}

export function formatShanghaiDate(iso: string | null | undefined): string {
  if (!iso) return "-";
  if (/^\d{4}-\d{2}-\d{2}$/.test(iso)) return iso;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(d);
}

export function todayShanghaiIso(): string {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date());
  return parts;
}

export function diffShanghaiDays(targetIso: string | null | undefined): number | null {
  if (!targetIso) return null;
  const datePart = targetIso.slice(0, 10);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(datePart)) return null;
  const [ty, tm, td] = datePart.split("-").map(Number);
  const [cy, cm, cd] = todayShanghaiIso().split("-").map(Number);
  const targetUtc = Date.UTC(ty, tm - 1, td);
  const todayUtc = Date.UTC(cy, cm - 1, cd);
  return Math.round((targetUtc - todayUtc) / 86_400_000);
}

export function getDeadlineCountdownMeta(
  dueDate: string | null | undefined,
  isCompleted: boolean
): {
  days: number | null;
  label: string;
  tone: "completed" | "overdue" | "today" | "soon" | "upcoming";
  textClass: string;
  badgeClass: string;
} {
  if (isCompleted) {
    return {
      days: diffShanghaiDays(dueDate),
      label: "已办结",
      tone: "completed",
      textClass: "font-medium text-[var(--md-sys-color-tertiary)]",
      badgeClass:
        "bg-[var(--md-sys-color-tertiary-container)] text-[var(--md-sys-color-on-tertiary-container)] border-tertiary/30",
    };
  }
  const days = diffShanghaiDays(dueDate);
  if (days === null) {
    return {
      days: null,
      label: "—",
      tone: "upcoming",
      textClass: "font-medium text-[var(--md-sys-color-on-surface-variant)]",
      badgeClass:
        "bg-[var(--md-sys-color-surface-container)] text-[var(--md-sys-color-on-surface-variant)] border-[var(--md-sys-color-outline-variant)]",
    };
  }
  if (days < 0) {
    return {
      days,
      label: `已逾期${Math.abs(days)}天`,
      tone: "overdue",
      textClass: "font-semibold text-[var(--md-sys-color-error)]",
      badgeClass:
        "bg-[var(--md-sys-color-error)] text-[var(--md-sys-color-on-error)] border-transparent",
    };
  }
  if (days === 0) {
    return {
      days: 0,
      label: "今天到期",
      tone: "today",
      textClass: "font-semibold text-[var(--md-sys-color-error)]",
      badgeClass:
        "bg-[var(--md-sys-color-error-container)] text-[var(--md-sys-color-on-error-container)] border-error/30",
    };
  }
  if (days <= 3) {
    return {
      days,
      label: days === 1 ? "明天" : `${days}天后`,
      tone: "soon",
      textClass: "font-semibold text-[var(--md-sys-color-on-warning-container)]",
      badgeClass:
        "bg-[var(--md-sys-color-warning-container)] text-[var(--md-sys-color-on-warning-container)] border-[var(--md-sys-color-warning-outline)]",
    };
  }
  return {
    days,
    label: `${days}天后`,
    tone: "upcoming",
    textClass: "font-medium text-[var(--md-sys-color-primary)]",
    badgeClass:
      "bg-[var(--md-sys-color-primary-container)] text-[var(--md-sys-color-on-primary-container)] border-transparent",
  };
}

export function getScheduleCountdownMeta(startIso: string | null | undefined): {
  days: number;
  label: string;
  textClass: string;
} | null {
  const days = diffShanghaiDays(startIso);
  if (days === null) return null;
  if (days < 0) {
    return {
      days,
      label: `${Math.abs(days)}天前`,
      textClass: "font-medium text-[var(--md-sys-color-on-surface-variant)]",
    };
  }
  if (days === 0) {
    return {
      days: 0,
      label: "今天",
      textClass: "font-semibold text-[var(--md-sys-color-error)]",
    };
  }
  if (days <= 3) {
    return {
      days,
      label: days === 1 ? "明天" : `${days}天后`,
      textClass: "font-semibold text-[var(--md-sys-color-on-warning-container)]",
    };
  }
  return {
    days,
    label: `${days}天后`,
    textClass: "font-medium text-[var(--md-sys-color-primary)]",
  };
}

export function formatShanghaiTimeRange(
  startIso: string | null | undefined,
  endIso: string | null | undefined
): string {
  if (!startIso) return "-";
  const s = new Date(startIso);
  if (Number.isNaN(s.getTime())) return startIso;
  const dateFmt = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  });
  const timeFmt = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
  const startDate = dateFmt.format(s);
  const startTime = timeFmt.format(s);
  if (!endIso) return `${startDate} ${startTime}`;
  const e = new Date(endIso);
  if (Number.isNaN(e.getTime())) return `${startDate} ${startTime}`;
  const endDate = dateFmt.format(e);
  const endTime = timeFmt.format(e);
  if (startDate === endDate) {
    return `${startDate} ${startTime}–${endTime}`;
  }
  return `${startDate} ${startTime} ~ ${endDate} ${endTime}`;
}

export async function copyTextSafely(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback below
  }
  try {
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    document.body.appendChild(textarea);
    textarea.select();
    const ok = document.execCommand("copy");
    textarea.remove();
    return ok;
  } catch {
    return false;
  }
}
