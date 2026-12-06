import { AlertCircle, CheckCircle2, ChevronDown, ChevronUp, Loader2 } from "lucide-react";
import { useState } from "react";

export interface ToolCallDisplayItem {
  id: string;
  toolName?: string;
  label?: string;
  summary?: string;
  status: "running" | "done" | "error";
}

const TOOL_FRIENDLY_LABELS: Record<string, string> = {
  search_cases: "检索案件",
  get_case_detail: "查看案件详情",
  query_calendar_and_deadlines: "查询日程与期限",
  list_inbox_triage: "查询收件箱",
  read_document_pages: "阅读文书内容",
  get_my_settings: "读取当前设置",
  create_schedule: "创建日程",
  mark_item_completed: "更新办结状态",
  propose_create_or_update_case: "起草案件变更确认单",
  propose_delete_case: "起草删除案件确认单",
  propose_update_or_delete_schedule: "起草日程变更确认单",
  propose_record_event_or_deadline: "起草节点与期限确认单",
  propose_confirm_triage_or_attach_file: "起草收件箱归档确认单",
  propose_update_settings: "起草设置变更确认单",
};

function isTechnicalText(val: string): boolean {
  const s = val.trim();
  if (!s) return true;
  if (/^[a-z0-9_.-]+$/i.test(s) && s.includes("_")) return true;
  if ((s.startsWith("{") && s.endsWith("}")) || (s.startsWith("[") && s.endsWith("]"))) {
    return true;
  }
  return false;
}

export function resolveToolLabel(item: ToolCallDisplayItem): string {
  if (item.label && !isTechnicalText(item.label)) {
    return item.label;
  }
  if (item.toolName && TOOL_FRIENDLY_LABELS[item.toolName]) {
    return TOOL_FRIENDLY_LABELS[item.toolName];
  }
  return "查询工作台数据";
}

function sanitizeSummary(summary?: string): string | null {
  if (!summary) return null;
  const trimmed = summary.trim();
  if (!trimmed || isTechnicalText(trimmed)) return null;
  return trimmed;
}

interface ToolCallStripProps {
  items: ToolCallDisplayItem[];
}

export function ToolCallStrip({ items }: ToolCallStripProps) {
  const [expanded, setExpanded] = useState(false);

  if (items.length === 0) return null;

  const runningItem = items.find((i) => i.status === "running");
  const hasError = items.some((i) => i.status === "error");

  const headline = (() => {
    if (runningItem) {
      return `正在${resolveToolLabel(runningItem)}`;
    }
    if (items.length === 1) {
      const only = items[0];
      const cleanSummary = sanitizeSummary(only.summary);
      if (cleanSummary) return cleanSummary;
      return `已${resolveToolLabel(only)}`;
    }
    const doneCount = items.filter((i) => i.status === "done").length;
    if (hasError) {
      return `已执行 ${items.length} 项操作，部分未完成`;
    }
    return `已完成 ${doneCount} 项查询`;
  })();

  return (
    <div className="mb-2.5">
      <button
        type="button"
        aria-expanded={expanded}
        onClick={() => setExpanded((prev) => !prev)}
        className="inline-flex max-w-full items-center gap-1.5 py-1 text-left text-xs font-medium text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:text-[var(--md-sys-color-on-surface)]"
      >
        {runningItem ? (
          <Loader2
            className="h-3.5 w-3.5 shrink-0 animate-spin text-[var(--md-sys-color-primary)]"
            aria-hidden="true"
          />
        ) : hasError ? (
          <AlertCircle
            className="h-3.5 w-3.5 shrink-0 text-[var(--md-sys-color-error)]"
            aria-hidden="true"
          />
        ) : (
          <CheckCircle2
            className="h-3.5 w-3.5 shrink-0 text-[var(--md-sys-color-on-surface-variant)]"
            aria-hidden="true"
          />
        )}
        <span className="truncate">{headline}</span>
        {items.length > 1 &&
          (expanded ? (
            <ChevronUp className="h-3.5 w-3.5 shrink-0 opacity-70" aria-hidden="true" />
          ) : (
            <ChevronDown className="h-3.5 w-3.5 shrink-0 opacity-70" aria-hidden="true" />
          ))}
      </button>

      {expanded && (
        <ul className="mt-1 space-y-1 border-l-2 border-[var(--md-sys-color-outline-variant)] pl-3 py-0.5">
          {items.map((item) => {
            const label = resolveToolLabel(item);
            const cleanSummary = sanitizeSummary(item.summary);
            return (
              <li
                key={item.id}
                className="flex items-baseline gap-2 text-xs text-[var(--md-sys-color-on-surface-variant)]"
              >
                <span className="shrink-0 font-medium text-[var(--md-sys-color-on-surface)]">
                  {label}
                </span>
                {cleanSummary && cleanSummary !== label && (
                  <span className="min-w-0 break-words">{cleanSummary}</span>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
