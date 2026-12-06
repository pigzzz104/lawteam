import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  Clock,
  Quote,
  ShieldAlert,
  XCircle,
} from "lucide-react";
import type { AgentProposalRead } from "@/types/api";

interface ProposalCardProps {
  proposal: AgentProposalRead;
  onConfirm: (proposalId: number) => void;
  onCancel: (proposalId: number) => void;
  busy?: boolean;
}

const FIELD_LABELS: Record<string, string> = {
  case_title: "案件名称",
  case_number: "案号",
  case_category: "案件类别",
  procedure_subtype: "程序类型",
  current_stage: "当前阶段",
  visibility: "可见范围",
  client_name: "委托人",
  opponent_name: "对方当事人",
  handling_agency: "办案机关",
  judge_or_officer_name: "承办法官/办案人",
  judge_or_officer_phone: "联系电话",
  charge_name: "罪名",
  custody_status: "羁押状态",
  custody_place: "羁押场所",
  is_archived: "归档状态",
  title: "标题",
  category: "类型",
  start_time: "开始时间",
  end_time: "结束时间",
  location: "地点",
  hearing_location: "开庭地点",
  due_date: "到期日期",
  event_date: "发生日期",
  event_type: "程序节点",
  holiday_note: "节假日顺延说明",
  roll_note: "顺延说明",
  roll_reason: "节假日顺延说明",
  legal_basis: "法律依据",
  subfolder: "归档目录",
  file_name: "文件名称",
  daily_digest_time: "晨报时间",
  phone_last4: "手机号后 4 位",
  court_auto_fetch_mode: "文书签收策略",
  notes: "备注",
};

const IMPACT_LABELS: Record<string, string> = {
  deadlines_count: "关联期限",
  schedules_count: "关联日程",
  events_count: "程序节点",
  documents_count: "卷宗记录",
  disk_files_count: "磁盘文件",
  members_count: "办案成员",
  deadlines: "关联期限",
  schedules: "关联日程",
  events: "程序节点",
  documents: "卷宗记录",
  disk_files: "磁盘文件",
};

const VALUE_LABELS: Record<string, string> = {
  private: "仅本人可见",
  team: "团队协作可见",
  civil: "民事",
  criminal: "刑事",
  administrative: "行政",
  labor_arbitration: "劳动仲裁",
  commercial_arb: "商事仲裁",
  enforcement: "执行",
  non_litigation: "非诉",
  confirm_before_sign: "签收前人工确认",
  auto_non_judgment: "仅程序性文书自动签收",
  auto_all: "全部自动取回",
  auto_archive: "自动归档",
  require_confirm: "人工确认",
  manual: "人工确认",
  auto: "自动处理",
  hearing: "开庭",
  meeting: "会见/约谈",
  deadline: "法定期限",
  reminder: "办案提醒",
  personal: "私人日程",
  filing: "立案/提交",
  other: "其他",
  electronic: "电子送达",
  mail: "邮寄送达",
  direct: "直接送达",
  announcement: "公告送达",
  high: "高风险",
  medium: "中风险",
  low: "常规",
  pending: "待处理",
  confirmed: "已确认",
  ignored: "已忽略",
  detained: "羁押中",
  bail: "取保候审",
  residential_surveillance: "监视居住",
  not_detained: "未羁押",
};

function formatDisplayValue(val: unknown): string {
  if (val === null || val === undefined || val === "") return "空";
  if (typeof val === "boolean") return val ? "是" : "否";
  if (typeof val === "number") return String(val);
  if (typeof val === "string") {
    return VALUE_LABELS[val] ?? val;
  }
  if (Array.isArray(val)) {
    return val.map((item) => formatDisplayValue(item)).join("、") || "空";
  }
  return "已设置";
}

interface ChangeRow {
  label: string;
  oldVal?: string;
  newVal: string;
  hasOld: boolean;
}

interface StatItem {
  label: string;
  value: string;
}

function extractProposalDetails(proposal: AgentProposalRead): {
  changes: ChangeRow[];
  stats: StatItem[];
  notes: Array<{ label: string; value: string }>;
} {
  const changes: ChangeRow[] = [];
  const stats: StatItem[] = [];
  const notes: Array<{ label: string; value: string }> = [];

  if (Array.isArray(proposal.changes) && proposal.changes.length > 0) {
    for (const item of proposal.changes) {
      const oldTrimmed = (item.old_value ?? "").trim();
      const newTrimmed = (item.new_value ?? "").trim();
      const hasOld = Boolean(
        oldTrimmed &&
          oldTrimmed !== "—" &&
          oldTrimmed !== "-" &&
          oldTrimmed !== newTrimmed
      );
      changes.push({
        label: item.label || "变更项",
        oldVal: hasOld ? (VALUE_LABELS[oldTrimmed] ?? oldTrimmed) : undefined,
        newVal: (newTrimmed ? (VALUE_LABELS[newTrimmed] ?? newTrimmed) : "") || "空",
        hasOld,
      });
    }
  }

  if (proposal.impact_stats && typeof proposal.impact_stats === "object") {
    for (const [k, v] of Object.entries(proposal.impact_stats)) {
      if (v === null || v === undefined || typeof v !== "number") continue;
      const label = IMPACT_LABELS[k];
      if (label) {
        stats.push({ label, value: String(v) });
      }
    }
  }

  const preview = proposal.preview ?? {};
  const noteKeys = [
    "due_date",
    "roll_reason",
    "holiday_note",
    "roll_note",
    "legal_basis",
    "subfolder",
    "file_name",
  ];
  const changeValues = new Set(changes.map((c) => c.newVal.trim()));
  const changeLabelsJoined = changes.map((c) => c.label).join(" ");
  for (const k of noteKeys) {
    const val = preview[k];
    if (typeof val !== "string" || !val.trim()) continue;
    const trimmed = val.trim();
    if (changeValues.has(trimmed)) continue;
    if (
      changes.length > 0 &&
      ((k === "due_date" && changeLabelsJoined.includes("到期日")) ||
        ((k === "roll_reason" || k === "holiday_note" || k === "roll_note") &&
          changeLabelsJoined.includes("顺延")))
    ) {
      continue;
    }
    notes.push({ label: FIELD_LABELS[k] ?? k, value: trimmed });
  }

  if (changes.length === 0) {
    for (const [key, val] of Object.entries(preview)) {
      if (noteKeys.includes(key)) continue;
      const label = FIELD_LABELS[key];
      if (!label) continue;
      if (val === undefined || val === null || val === "") continue;
      if (typeof val === "object" && !Array.isArray(val)) continue;
      changes.push({
        label,
        newVal: formatDisplayValue(val),
        hasOld: false,
      });
    }
  }

  return { changes, stats, notes };
}

export function ProposalCard({
  proposal,
  onConfirm,
  onCancel,
  busy = false,
}: ProposalCardProps) {
  const isDestructive = proposal.risk_level === "destructive";
  const isDeleteCase =
    proposal.action_type === "delete_case" ||
    proposal.action_type === "propose_delete_case";
  const isExpired = proposal.status === "expired" || Boolean(proposal.is_expired);
  const isPending = proposal.status === "pending" && !isExpired;
  const { changes, stats, notes } = extractProposalDetails(proposal);

  const resultMessage =
    proposal.result && typeof proposal.result.message === "string"
      ? proposal.result.message
      : proposal.result && typeof proposal.result.summary === "string"
        ? proposal.result.summary
        : null;

  const summaryTrimmed = (proposal.summary ?? "").trim();
  const showSummary =
    Boolean(summaryTrimmed) &&
    (isDestructive || changes.length === 0 || summaryTrimmed.length <= 70);

  return (
    <div
      className={`w-full overflow-hidden rounded-lg border bg-[var(--md-sys-color-surface-container-lowest)] shadow-[0_1px_3px_rgb(15_23_42/0.03)] ${
        isDestructive
          ? "border-error/40"
          : "border-border/60"
      }`}
    >
      {isDestructive && (
        <div className="flex items-center gap-2 border-b border-error/25 bg-[var(--md-sys-color-error-container)] px-4 py-2 text-xs font-semibold text-[var(--md-sys-color-on-error-container)]">
          <ShieldAlert className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>
            {isDeleteCase
              ? "将永久删除案件及关联卷宗，无法恢复"
              : "此操作不可恢复，请核对后确认"}
          </span>
        </div>
      )}

      <div className="p-4 space-y-3">
        {/* Header */}
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <h3 className="text-sm font-semibold text-[var(--md-sys-color-on-surface)]">
              {proposal.title}
            </h3>
            {showSummary && (
              <p className="mt-1 text-xs leading-relaxed text-[var(--md-sys-color-on-surface-variant)]">
                {summaryTrimmed}
              </p>
            )}
          </div>

          <span
            className={`shrink-0 inline-flex items-center gap-1 text-xs font-medium ${
              proposal.status === "confirmed"
                ? "text-[var(--md-sys-color-tertiary)]"
                : proposal.status === "cancelled"
                  ? "text-[var(--md-sys-color-on-surface-variant)]"
                  : isExpired
                    ? "text-[var(--md-sys-color-on-warning-container)]"
                    : isDestructive
                      ? "text-[var(--md-sys-color-error)]"
                      : "text-[var(--md-sys-color-primary)]"
            }`}
          >
            {proposal.status === "confirmed" && (
              <>
                <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                <span>已完成</span>
              </>
            )}
            {proposal.status === "cancelled" && (
              <>
                <XCircle className="h-3.5 w-3.5" aria-hidden="true" />
                <span>已取消</span>
              </>
            )}
            {proposal.status !== "confirmed" && proposal.status !== "cancelled" && isExpired && (
              <>
                <Clock className="h-3.5 w-3.5" aria-hidden="true" />
                <span>已过期</span>
              </>
            )}
            {isPending && (
              <>
                <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />
                <span>待确认</span>
              </>
            )}
          </span>
        </div>

        {/* Impact stats */}
        {stats.length > 0 && (
          <dl className="flex flex-wrap gap-x-5 gap-y-1.5 border-t border-border/50 pt-2.5 text-xs">
            {stats.map((st) => (
              <div key={st.label} className="flex items-baseline gap-1.5">
                <dt className="text-[var(--md-sys-color-on-surface-variant)]">{st.label}</dt>
                <dd
                  className={`font-semibold tabular-nums ${
                    isDestructive
                      ? "text-[var(--md-sys-color-error)]"
                      : "text-[var(--md-sys-color-on-surface)]"
                  }`}
                >
                  {st.value}
                </dd>
              </div>
            ))}
          </dl>
        )}

        {/* Field diff / details */}
        {(changes.length > 0 || notes.length > 0) && (
          <dl className="space-y-1.5 border-t border-border/50 pt-2.5 text-xs">
            {changes.map((row, idx) => (
              <div
                key={`${row.label}-${idx}`}
                className="flex items-baseline justify-between gap-4"
              >
                <dt className="shrink-0 text-[var(--md-sys-color-on-surface-variant)]">
                  {row.label}
                </dt>
                <dd className="min-w-0 text-right tabular-nums">
                  {row.hasOld ? (
                    <span className="inline-flex flex-wrap items-center justify-end gap-1.5 text-[var(--md-sys-color-on-surface)]">
                      <span className="line-through opacity-60">{row.oldVal}</span>
                      <ArrowRight
                        className="h-3 w-3 shrink-0 text-[var(--md-sys-color-primary)]"
                        aria-hidden="true"
                      />
                      <span className="font-semibold">{row.newVal}</span>
                    </span>
                  ) : (
                    <span className="font-medium text-[var(--md-sys-color-on-surface)]">
                      {row.newVal}
                    </span>
                  )}
                </dd>
              </div>
            ))}
            {notes.map((n, idx) => (
              <div
                key={`${n.label}-${idx}`}
                className="flex items-baseline justify-between gap-4"
              >
                <dt className="shrink-0 text-[var(--md-sys-color-on-surface-variant)]">
                  {n.label}
                </dt>
                <dd className="min-w-0 text-right font-medium text-[var(--md-sys-color-on-surface)] tabular-nums">
                  {n.value}
                </dd>
              </div>
            ))}
          </dl>
        )}

        {/* Evidence quote */}
        {proposal.evidence_quote && (
          <div className="flex items-start gap-2 border-l-2 border-[var(--md-sys-color-outline-variant)] pl-3 py-0.5 text-xs text-[var(--md-sys-color-on-surface-variant)]">
            <Quote className="mt-0.5 h-3.5 w-3.5 shrink-0 opacity-60" aria-hidden="true" />
            <p className="leading-relaxed whitespace-pre-wrap break-words">
              {proposal.evidence_quote}
            </p>
          </div>
        )}

        {/* Result message */}
        {proposal.status === "confirmed" && resultMessage && (
          <p className="text-xs font-medium text-[var(--md-sys-color-tertiary)]">
            {resultMessage}
          </p>
        )}

        {/* Actions */}
        {isPending && (
          <div className="flex items-center justify-end gap-2 pt-2 border-t border-border/50">
            <button
              type="button"
              disabled={busy}
              onClick={() => onCancel(proposal.id)}
              className="lt-btn-text lt-btn-sm"
            >
              取消
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => onConfirm(proposal.id)}
              className={
                isDestructive
                  ? "lt-btn-danger-solid lt-btn-sm"
                  : "lt-btn-primary lt-btn-sm"
              }
            >
              {busy
                ? "处理中..."
                : isDestructive
                  ? "永久删除"
                  : "确认"}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
