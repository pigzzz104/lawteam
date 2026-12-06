import {
  ArrowRight,
  Briefcase,
  CalendarClock,
  CheckCircle2,
  Clock,
  Files,
  Quote,
  Sparkles,
} from "lucide-react";
import { formatShanghaiDateTime } from "@/lib/domain";
import type { InboxAdoptAiRequest, InboxAiEnrichment } from "@/types/api";

interface InboxAiSuggestionCardProps {
  enrichment: InboxAiEnrichment | null | undefined;
  selectedCaseId?: string;
  busyAction?: string | null;
  disabled?: boolean;
  onAdopt: (req: InboxAdoptAiRequest) => void;
}

const SUGGESTED_FIELD_LABELS: Record<string, string> = {
  case_number: "案号",
  doc_title_hint: "文书名称",
  hearing_time: "开庭时间",
  hearing_location: "开庭地点",
  court_name: "法院/机构",
  agency: "办案机构",
  parties: "当事人",
  client_hint: "委托人",
  client_name: "委托人",
  opponent_name: "对方当事人",
  judge_name: "承办法官",
  judge_phone: "法官电话",
  cause_of_action: "案由",
  event_date: "发生日期",
  suggested_stage: "建议阶段",
};

function formatFieldValue(key: string, val: unknown): string | null {
  if (val === null || val === undefined || val === "") return null;
  if (typeof val === "string") {
    const trimmed = val.trim();
    if (!trimmed) return null;
    if (key === "hearing_time") {
      return formatShanghaiDateTime(trimmed) || trimmed;
    }
    return trimmed;
  }
  if (Array.isArray(val)) {
    const joined = val
      .map((item) => (typeof item === "string" ? item.trim() : ""))
      .filter(Boolean)
      .join("、");
    return joined || null;
  }
  if (typeof val === "number") return String(val);
  return null;
}

export function InboxAiSuggestionCard({
  enrichment,
  selectedCaseId,
  busyAction = null,
  disabled = false,
  onAdopt,
}: InboxAiSuggestionCardProps) {
  if (!enrichment) return null;

  const fieldEntries = Object.entries(enrichment.suggested_fields ?? {})
    .map(([k, v]) => {
      const label = SUGGESTED_FIELD_LABELS[k];
      if (!label) return null;
      const display = formatFieldValue(k, v);
      if (!display) return null;
      return { key: k, label, value: display };
    })
    .filter((x): x is { key: string; label: string; value: string } => x !== null);

  const candidateCases = enrichment.candidate_cases ?? [];
  const multiDocHints = enrichment.multi_doc_hints ?? [];
  const rescheduleHint = enrichment.reschedule_hint ?? null;
  const customDeadlines = enrichment.custom_deadline_hints ?? [];

  const hasAny =
    fieldEntries.length > 0 ||
    candidateCases.length > 0 ||
    multiDocHints.length > 0 ||
    Boolean(rescheduleHint) ||
    customDeadlines.length > 0;

  if (!hasAny) return null;

  const adoptedSet = new Set(enrichment.adopted_actions ?? []);
  const fieldsAdopted = adoptedSet.has("apply_fields");
  const rescheduleAdopted = Boolean(
    rescheduleHint?.schedule_id &&
      adoptedSet.has(`apply_reschedule:${rescheduleHint.schedule_id}`)
  );

  return (
    <section
      aria-label="智能补全建议"
      className="rounded-[var(--md-sys-shape-corner-md)] border border-primary/20 bg-primary-container/25 p-4 space-y-3.5"
    >
      <div className="flex items-center gap-2 text-xs font-semibold text-[var(--md-sys-color-on-primary-container)]">
        <Sparkles className="h-3.5 w-3.5 shrink-0 text-[var(--md-sys-color-primary)]" aria-hidden="true" />
        <span>智能补全建议</span>
      </div>

      {/* 1. Missing field suggestions */}
      {fieldEntries.length > 0 && (
        <div className="rounded-[var(--md-sys-shape-corner-sm)] border border-[var(--md-sys-color-outline-variant)] bg-[var(--md-sys-color-surface-container-lowest)] p-3 space-y-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
              识别到可补全字段
            </span>
            {fieldsAdopted ? (
              <span className="inline-flex items-center gap-1 rounded-full bg-[var(--md-sys-color-tertiary-container)] px-2.5 py-0.5 text-[11px] font-semibold text-[var(--md-sys-color-on-tertiary-container)]">
                <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
                <span>已采纳</span>
              </span>
            ) : (
              <button
                type="button"
                disabled={disabled || busyAction !== null}
                onClick={() => onAdopt({ action: "apply_fields" })}
                className="lt-btn-accent min-h-7 px-3 py-0.5 text-xs"
              >
                {busyAction === "apply_fields" ? "采纳中..." : "一键采纳补全"}
              </button>
            )}
          </div>
          <dl className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-1.5 text-xs">
            {fieldEntries.map((item) => (
              <div key={item.key} className="flex items-baseline gap-1.5 min-w-0">
                <dt className="shrink-0 text-[var(--md-sys-color-on-surface-variant)]">
                  {item.label}：
                </dt>
                <dd className="min-w-0 break-words font-medium text-[var(--md-sys-color-on-surface)]">
                  {item.value}
                </dd>
              </div>
            ))}
          </dl>
        </div>
      )}

      {/* 2. Candidate cases */}
      {candidateCases.length > 0 && (
        <div className="rounded-[var(--md-sys-shape-corner-sm)] border border-[var(--md-sys-color-outline-variant)] bg-[var(--md-sys-color-surface-container-lowest)] p-3 space-y-2">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
            <Briefcase className="h-3.5 w-3.5 text-[var(--md-sys-color-primary)]" aria-hidden="true" />
            <span>推荐关联案件</span>
          </div>
          <div className="space-y-2">
            {candidateCases.map((c) => {
              const adoptKey = `select_candidate_case:${c.case_id}`;
              const isAdopted = adoptedSet.has(adoptKey);
              const isSelected = selectedCaseId === String(c.case_id) || isAdopted;
              return (
                <div
                  key={c.case_id}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-[var(--md-sys-shape-corner-sm)] border border-border/70 bg-[var(--md-sys-color-surface-container-low)] px-3 py-2 text-xs"
                >
                  <div className="min-w-0 flex-1 space-y-0.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-semibold text-[var(--md-sys-color-on-surface)]">
                        {c.case_title}
                      </span>
                      {c.case_number && (
                        <span className="text-[11px] text-[var(--md-sys-color-on-surface-variant)] tabular-nums">
                          {c.case_number}
                        </span>
                      )}
                    </div>
                    {c.reason && (
                      <p className="text-[11px] text-[var(--md-sys-color-on-surface-variant)]">
                        {c.reason}
                      </p>
                    )}
                  </div>
                  {isAdopted ? (
                    <span className="inline-flex items-center gap-1 rounded-full bg-[var(--md-sys-color-tertiary-container)] px-2.5 py-0.5 text-[11px] font-semibold text-[var(--md-sys-color-on-tertiary-container)]">
                      <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
                      <span>已采纳</span>
                    </span>
                  ) : (
                    <button
                      type="button"
                      disabled={disabled || busyAction !== null}
                      onClick={() =>
                        onAdopt({
                          action: "select_candidate_case",
                          case_id: c.case_id,
                          confirm_archive: false,
                        })
                      }
                      className={
                        isSelected
                          ? "lt-btn-secondary min-h-7 px-3 py-0.5 text-xs"
                          : "lt-btn-accent min-h-7 px-3 py-0.5 text-xs"
                      }
                    >
                      {busyAction === adoptKey
                        ? "选中中..."
                        : isSelected
                          ? "已选中"
                          : "采纳并选中此案"}
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* 3. Multi-document hints */}
      {multiDocHints.length > 0 && (
        <div className="rounded-[var(--md-sys-shape-corner-sm)] border border-[var(--md-sys-color-outline-variant)] bg-[var(--md-sys-color-surface-container-lowest)] p-3 space-y-2">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
            <Files className="h-3.5 w-3.5 text-[var(--md-sys-color-primary)]" aria-hidden="true" />
            <span>识别到打包多份文书</span>
          </div>
          <ul className="space-y-1.5 text-xs">
            {multiDocHints.map((doc, idx) => (
              <li
                key={`${doc.doc_title}-${idx}`}
                className="flex flex-wrap items-center justify-between gap-2 rounded-[var(--md-sys-shape-corner-sm)] bg-[var(--md-sys-color-surface-container-low)] px-2.5 py-1.5"
              >
                <div className="min-w-0">
                  <span className="font-medium text-[var(--md-sys-color-on-surface)]">
                    {doc.doc_title}
                  </span>
                  {doc.summary && (
                    <span className="ml-1.5 text-[11px] text-[var(--md-sys-color-on-surface-variant)]">
                      · {doc.summary}
                    </span>
                  )}
                </div>
                {doc.suggested_folder && (
                  <span className="shrink-0 rounded-full bg-[var(--md-sys-color-surface-container-high)] px-2 py-0.5 text-[11px] text-[var(--md-sys-color-on-surface-variant)]">
                    {doc.suggested_folder}
                  </span>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* 4. Reschedule hint */}
      {rescheduleHint && (
        <div className="rounded-[var(--md-sys-shape-corner-sm)] border border-[var(--md-sys-color-warning-outline)] bg-[var(--md-sys-color-surface-container-lowest)] p-3 space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="flex items-center gap-1.5 text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
              <CalendarClock className="h-3.5 w-3.5 text-[var(--md-sys-color-on-warning-container)]" aria-hidden="true" />
              <span>开庭/日程改期提示</span>
            </span>
            {rescheduleAdopted ? (
              <span className="inline-flex items-center gap-1 rounded-full bg-[var(--md-sys-color-tertiary-container)] px-2.5 py-0.5 text-[11px] font-semibold text-[var(--md-sys-color-on-tertiary-container)]">
                <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
                <span>已采纳</span>
              </span>
            ) : (
              rescheduleHint.schedule_id && (
                <button
                  type="button"
                  disabled={disabled || busyAction !== null}
                  onClick={() =>
                    onAdopt({
                      action: "apply_reschedule",
                      schedule_id: rescheduleHint.schedule_id,
                    })
                  }
                  className="lt-btn-primary min-h-7 px-3 py-0.5 text-xs"
                >
                  {busyAction === "apply_reschedule" ? "更新中..." : "一键更新日程"}
                </button>
              )
            )}
          </div>
          {rescheduleHint.title && (
            <p className="text-xs font-medium text-[var(--md-sys-color-on-surface)]">
              {rescheduleHint.title}
            </p>
          )}
          <div className="flex flex-wrap items-center gap-1.5 text-xs text-[var(--md-sys-color-on-surface)]">
            {rescheduleHint.old_start_time && (
              <span className="line-through opacity-65 tabular-nums">
                {formatShanghaiDateTime(rescheduleHint.old_start_time)}
                {rescheduleHint.old_location ? ` · ${rescheduleHint.old_location}` : ""}
              </span>
            )}
            {rescheduleHint.old_start_time && rescheduleHint.new_start_time && (
              <ArrowRight className="h-3 w-3 shrink-0 text-[var(--md-sys-color-primary)]" aria-hidden="true" />
            )}
            {rescheduleHint.new_start_time && (
              <span className="font-semibold tabular-nums">
                {formatShanghaiDateTime(rescheduleHint.new_start_time)}
                {rescheduleHint.new_location ? ` · ${rescheduleHint.new_location}` : ""}
              </span>
            )}
          </div>
          {rescheduleHint.reason && (
            <p className="text-[11px] text-[var(--md-sys-color-on-surface-variant)]">
              {rescheduleHint.reason}
            </p>
          )}
          {rescheduleHint.evidence_quote && (
            <div className="flex items-start gap-1.5 border-l-2 border-[var(--md-sys-color-warning-outline)] bg-[var(--md-sys-color-surface-container-low)] px-2.5 py-1.5 text-[11px] text-[var(--md-sys-color-on-surface-variant)]">
              <Quote className="mt-0.5 h-3 w-3 shrink-0 opacity-70" aria-hidden="true" />
              <span className="leading-relaxed">{rescheduleHint.evidence_quote}</span>
            </div>
          )}
        </div>
      )}

      {/* 5. Custom deadline hints (calculated deterministically by deadline_engine) */}
      {customDeadlines.length > 0 && (
        <div className="space-y-2">
          {customDeadlines.map((dl, idx) => {
            const actionKey = `create_custom_deadline:${idx}`;
            const dlAdopted = adoptedSet.has(actionKey);

            return (
              <div
                key={`${dl.title}-${dl.due_date}-${idx}`}
                className="rounded-[var(--md-sys-shape-corner-sm)] border border-[var(--md-sys-color-outline-variant)] bg-[var(--md-sys-color-surface-container-lowest)] p-3 space-y-2"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="flex items-center gap-1.5 text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                    <Clock className="h-3.5 w-3.5 text-[var(--md-sys-color-primary)]" aria-hidden="true" />
                    <span>{dl.title}</span>
                  </span>
                  {dlAdopted ? (
                    <span className="inline-flex items-center gap-1 rounded-full bg-[var(--md-sys-color-tertiary-container)] px-2.5 py-0.5 text-[11px] font-semibold text-[var(--md-sys-color-on-tertiary-container)]">
                      <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
                      <span>已采纳</span>
                    </span>
                  ) : (
                    <button
                      type="button"
                      disabled={disabled || busyAction !== null}
                      onClick={() =>
                        onAdopt({
                          action: "create_custom_deadline",
                          hint_index: idx,
                          target_case_id: selectedCaseId ? Number(selectedCaseId) : undefined,
                        })
                      }
                      className="lt-btn-accent min-h-7 px-3 py-0.5 text-xs"
                    >
                      {busyAction === actionKey ? "录入中..." : "一键录入期限"}
                    </button>
                  )}
                </div>

                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <span className="font-semibold text-[var(--md-sys-color-primary)] tabular-nums">
                    到期日：{dl.due_date}
                  </span>
                  {dl.roll_reason && (
                    <span className="rounded-full bg-[var(--md-sys-color-warning-container)] px-2 py-0.5 text-[11px] font-medium text-[var(--md-sys-color-on-warning-container)]">
                      {dl.roll_reason}
                    </span>
                  )}
                </div>

                {dl.evidence_quote && (
                  <div className="flex items-start gap-1.5 border-l-2 border-[var(--md-sys-color-primary)] bg-[var(--md-sys-color-surface-container-low)] px-2.5 py-1.5 text-[11px] text-[var(--md-sys-color-on-surface-variant)]">
                    <Quote className="mt-0.5 h-3 w-3 shrink-0 opacity-70" aria-hidden="true" />
                    <span className="leading-relaxed">{dl.evidence_quote}</span>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
