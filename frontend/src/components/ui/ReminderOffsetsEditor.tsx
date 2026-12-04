import { useEffect, useRef, useState } from "react";
import { CalendarClock, Plus, X } from "lucide-react";
import { MdSelect } from "./MdSelect";
import type { ReminderRule, ReminderRuleUnit } from "@/types/api";

interface RuleRow {
  kind: "rule";
  uid: string;
  unit: ReminderRuleUnit;
  value: number;
  atTime: string;
  isCustom: boolean;
  amount: string;
}

interface ExactRow {
  kind: "exact";
  uid: string;
  fireAtLocal: string; // YYYY-MM-DDTHH:MM (Asia/Shanghai)
}

type EditorRow = RuleRow | ExactRow;

interface PresetOption {
  key: string;
  unit: ReminderRuleUnit;
  value: number;
  label: string;
}

const SUB_DAY_PRESETS: PresetOption[] = [
  { key: "minute:0", unit: "minute", value: 0, label: "活动开始时" },
  { key: "minute:5", unit: "minute", value: 5, label: "提前 5 分钟" },
  { key: "minute:15", unit: "minute", value: 15, label: "提前 15 分钟" },
  { key: "minute:30", unit: "minute", value: 30, label: "提前 30 分钟" },
  { key: "hour:1", unit: "hour", value: 1, label: "提前 1 小时" },
  { key: "hour:2", unit: "hour", value: 2, label: "提前 2 小时" },
];

const DAY_WEEK_PRESETS: PresetOption[] = [
  { key: "day:0", unit: "day", value: 0, label: "当天" },
  { key: "day:1", unit: "day", value: 1, label: "提前 1 天" },
  { key: "day:2", unit: "day", value: 2, label: "提前 2 天" },
  { key: "day:3", unit: "day", value: 3, label: "提前 3 天" },
  { key: "week:1", unit: "week", value: 1, label: "提前 1 周" },
  { key: "week:2", unit: "week", value: 2, label: "提前 2 周" },
  { key: "day:30", unit: "day", value: 30, label: "提前 30 天" },
];

const MAX_TOTAL_ROWS = 10;

function isDayOrWeek(unit: ReminderRuleUnit): boolean {
  return unit === "day" || unit === "week";
}

function clampRuleValue(unit: ReminderRuleUnit, raw: string): number {
  const n = Number.parseInt(raw.trim(), 10);
  const safe = Number.isNaN(n) || n < 0 ? 0 : n;
  if (unit === "week") return Math.min(52, safe);
  if (unit === "day") return Math.min(365, safe);
  if (unit === "hour") return Math.min(720, safe);
  return Math.min(43200, safe);
}

function ruleSignature(r: ReminderRule): string {
  const at = isDayOrWeek(r.unit) ? r.at_time || "09:00" : "";
  return `${r.unit}:${r.value}:${at}`;
}

function rulesEqual(a: ReminderRule[], b: ReminderRule[]): boolean {
  const sa = Array.from(new Set(a.map(ruleSignature))).sort();
  const sb = Array.from(new Set(b.map(ruleSignature))).sort();
  return sa.length === sb.length && sa.every((v, i) => v === sb[i]);
}

function exactsEqual(a: string[], b: string[]): boolean {
  const sa = Array.from(new Set(a.filter(Boolean))).sort();
  const sb = Array.from(new Set(b.filter(Boolean))).sort();
  return sa.length === sb.length && sa.every((v, i) => v === sb[i]);
}

interface ReminderOffsetsEditorProps {
  rules: ReminderRule[];
  onChangeRules: (next: ReminderRule[]) => void;
  exactAlerts?: string[];
  onChangeExactAlerts?: (next: string[]) => void;
  allowSubDay?: boolean;
  defaultExactDateTime?: string;
  defaultAtTime?: string;
  disabled?: boolean;
  compact?: boolean;
  layout?: "inline" | "stack";
}

export function ReminderOffsetsEditor({
  rules,
  onChangeRules,
  exactAlerts,
  onChangeExactAlerts,
  allowSubDay = true,
  defaultExactDateTime = "",
  defaultAtTime = "09:00",
  disabled = false,
  compact = false,
  layout = "inline",
}: ReminderOffsetsEditorProps) {
  const presets = allowSubDay ? [...SUB_DAY_PRESETS, ...DAY_WEEK_PRESETS] : DAY_WEEK_PRESETS;
  const presetKeySet = new Set(presets.map((p) => p.key));
  const allowExact = Boolean(onChangeExactAlerts);
  const idCounterRef = useRef(0);

  const buildRows = (nextRules: ReminderRule[], nextExacts: string[]): EditorRow[] => {
    const out: EditorRow[] = [];
    for (const r of nextRules) {
      if (!allowSubDay && !isDayOrWeek(r.unit)) continue;
      idCounterRef.current += 1;
      const key = `${r.unit}:${r.value}`;
      out.push({
        kind: "rule",
        uid: `rem-${idCounterRef.current}`,
        unit: r.unit,
        value: r.value,
        atTime: isDayOrWeek(r.unit) ? r.at_time || defaultAtTime : defaultAtTime,
        isCustom: !presetKeySet.has(key),
        amount: String(r.value),
      });
    }
    if (allowExact) {
      for (const dt of nextExacts) {
        if (!dt) continue;
        idCounterRef.current += 1;
        out.push({
          kind: "exact",
          uid: `rem-exact-${idCounterRef.current}`,
          fireAtLocal: dt,
        });
      }
    }
    return out;
  };

  const [rows, setRows] = useState<EditorRow[]>(() =>
    buildRows(rules, exactAlerts ?? [])
  );

  useEffect(() => {
    setRows((prev) => {
      const prevRules: ReminderRule[] = prev
        .filter((r): r is RuleRow => r.kind === "rule")
        .map((r) => ({
          unit: r.unit,
          value: r.value,
          at_time: isDayOrWeek(r.unit) ? r.atTime : null,
        }));
      const prevExacts = prev
        .filter((r): r is ExactRow => r.kind === "exact")
        .map((r) => r.fireAtLocal);
      const nextExacts = exactAlerts ?? [];
      if (rulesEqual(prevRules, rules) && exactsEqual(prevExacts, nextExacts)) {
        return prev;
      }
      return buildRows(rules, nextExacts);
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rules, exactAlerts, allowSubDay]);

  const emit = (nextRows: EditorRow[], opts?: { emitRules?: boolean; emitExact?: boolean }) => {
    setRows(nextRows);
    const shouldRules = opts?.emitRules ?? true;
    const shouldExact = opts?.emitExact ?? allowExact;

    if (shouldRules) {
      const seen = new Set<string>();
      const outRules: ReminderRule[] = [];
      for (const r of nextRows) {
        if (r.kind !== "rule") continue;
        const item: ReminderRule = {
          unit: r.unit,
          value: r.value,
          at_time: isDayOrWeek(r.unit) ? r.atTime || defaultAtTime : null,
        };
        const sig = ruleSignature(item);
        if (!seen.has(sig)) {
          seen.add(sig);
          outRules.push(item);
        }
      }
      onChangeRules(outRules);
    }

    if (shouldExact && onChangeExactAlerts) {
      const uniqueExacts = Array.from(
        new Set(
          nextRows
            .filter((r): r is ExactRow => r.kind === "exact")
            .map((r) => r.fireAtLocal.trim())
            .filter(Boolean)
        )
      ).sort();
      onChangeExactAlerts(uniqueExacts);
    }
  };

  const handlePresetChange = (uid: string, selected: string) => {
    if (disabled) return;
    if (selected === "custom") {
      setRows((prev) =>
        prev.map((r) =>
          r.kind === "rule" && r.uid === uid
            ? { ...r, isCustom: true, amount: String(r.value) }
            : r
        )
      );
      return;
    }
    if (selected === "exact" && allowExact) {
      const nextRows: EditorRow[] = rows.map((r) =>
        r.uid === uid
          ? {
              kind: "exact",
              uid: r.uid,
              fireAtLocal: defaultExactDateTime || "",
            }
          : r
      );
      emit(nextRows, { emitRules: true, emitExact: Boolean(defaultExactDateTime) });
      return;
    }
    const found = presets.find((p) => p.key === selected);
    if (!found) return;
    const nextRows = rows.map((r) => {
      if (r.kind !== "rule" || r.uid !== uid) return r;
      return {
        ...r,
        unit: found.unit,
        value: found.value,
        atTime: isDayOrWeek(found.unit) ? r.atTime || defaultAtTime : defaultAtTime,
        isCustom: false,
        amount: String(found.value),
      };
    });
    emit(nextRows, { emitRules: true, emitExact: false });
  };

  const handleTimeChange = (uid: string, nextTime: string) => {
    if (disabled) return;
    const clean = nextTime || defaultAtTime;
    const nextRows = rows.map((r) =>
      r.kind === "rule" && r.uid === uid ? { ...r, atTime: clean } : r
    );
    emit(nextRows, { emitRules: true, emitExact: false });
  };

  const handleCustomAmountInput = (uid: string, raw: string) => {
    setRows((prev) =>
      prev.map((r) => (r.kind === "rule" && r.uid === uid ? { ...r, amount: raw } : r))
    );
  };

  const commitCustomRule = (uid: string, overrideUnit?: ReminderRuleUnit) => {
    if (disabled) return;
    const nextRows = rows.map((r) => {
      if (r.kind !== "rule" || r.uid !== uid) return r;
      const unit = overrideUnit ?? r.unit;
      const clamped = clampRuleValue(unit, r.amount);
      return {
        ...r,
        unit,
        value: clamped,
        amount: String(clamped),
        atTime: isDayOrWeek(unit) ? r.atTime || defaultAtTime : defaultAtTime,
      };
    });
    emit(nextRows, { emitRules: true, emitExact: false });
  };

  const handleExactChange = (uid: string, nextVal: string) => {
    setRows((prev) =>
      prev.map((r) => (r.kind === "exact" && r.uid === uid ? { ...r, fireAtLocal: nextVal } : r))
    );
  };

  const commitExactChange = (uid: string, nextVal?: string) => {
    if (disabled || !allowExact) return;
    const nextRows = rows.map((r) =>
      r.kind === "exact" && r.uid === uid
        ? { ...r, fireAtLocal: nextVal !== undefined ? nextVal : r.fireAtLocal }
        : r
    );
    emit(nextRows, { emitRules: false, emitExact: true });
  };

  const handleRemoveRow = (uid: string) => {
    if (disabled) return;
    const target = rows.find((r) => r.uid === uid);
    const nextRows = rows.filter((r) => r.uid !== uid);
    emit(nextRows, {
      emitRules: target?.kind === "rule",
      emitExact: target?.kind === "exact",
    });
  };

  const handleAddRule = () => {
    if (disabled || rows.length >= MAX_TOTAL_ROWS) return;
    const existingKeys = new Set(
      rows
        .filter((r): r is RuleRow => r.kind === "rule")
        .map((r) => `${r.unit}:${r.value}`)
    );
    const preferredOrder = allowSubDay
      ? ["day:1", "hour:2", "minute:30", "minute:15", "day:3", "week:1", "day:0", "minute:0"]
      : ["day:1", "day:3", "week:1", "day:0", "week:2", "day:2", "day:30"];
    const nextKey = preferredOrder.find((k) => !existingKeys.has(k));
    const preset = nextKey ? presets.find((p) => p.key === nextKey) : undefined;
    idCounterRef.current += 1;
    const newRow: RuleRow = preset
      ? {
          kind: "rule",
          uid: `rem-${idCounterRef.current}`,
          unit: preset.unit,
          value: preset.value,
          atTime: defaultAtTime,
          isCustom: false,
          amount: String(preset.value),
        }
      : {
          kind: "rule",
          uid: `rem-${idCounterRef.current}`,
          unit: allowSubDay ? "minute" : "day",
          value: allowSubDay ? 45 : 5,
          atTime: defaultAtTime,
          isCustom: true,
          amount: allowSubDay ? "45" : "5",
        };
    emit([...rows, newRow], { emitRules: true, emitExact: false });
  };

  const handleAddExact = () => {
    if (disabled || !allowExact || rows.length >= MAX_TOTAL_ROWS) return;
    idCounterRef.current += 1;
    const newRow: ExactRow = {
      kind: "exact",
      uid: `rem-exact-${idCounterRef.current}`,
      fireAtLocal: defaultExactDateTime || "",
    };
    const nextRows = [...rows, newRow];
    if (defaultExactDateTime) {
      emit(nextRows, { emitRules: false, emitExact: true });
    } else {
      setRows(nextRows);
    }
  };

  const isStack = layout === "stack";
  const controlClass = compact ? "py-1.5" : "";
  const presetWidth = isStack ? "flex-1 min-w-0" : "w-48 shrink-0";
  const unitWidth = isStack ? "flex-1 min-w-[5.5rem]" : "w-24 shrink-0";
  const timeWidth = compact ? "w-28 shrink-0" : "w-32 shrink-0";

  return (
    <div className="space-y-2.5 text-sm">
      {rows.length === 0 ? (
        <div className="flex flex-wrap items-center gap-3">
          <span className="text-[var(--md-sys-color-on-surface-variant)]">不提醒</span>
          <button
            type="button"
            disabled={disabled}
            onClick={handleAddRule}
            className="inline-flex items-center gap-1 font-medium text-[var(--md-sys-color-primary)] hover:underline disabled:opacity-50"
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            <span>添加提醒</span>
          </button>
          {allowExact && (
            <button
              type="button"
              disabled={disabled}
              onClick={handleAddExact}
              className="inline-flex items-center gap-1 font-medium text-[var(--md-sys-color-on-surface-variant)] hover:text-[var(--md-sys-color-primary)] hover:underline disabled:opacity-50"
            >
              <CalendarClock className="h-3.5 w-3.5" aria-hidden="true" />
              <span>指定时间</span>
            </button>
          )}
        </div>
      ) : (
        <>
          <div className="space-y-2">
            {rows.map((row, idx) => {
              if (row.kind === "exact") {
                return (
                  <div
                    key={row.uid}
                    className={`flex items-center gap-2 ${isStack ? "min-w-0" : "flex-wrap"}`}
                  >
                    <input
                      type="datetime-local"
                      disabled={disabled}
                      value={row.fireAtLocal}
                      aria-label={`指定提醒时间 ${idx + 1}`}
                      onChange={(e) => {
                        const v = e.target.value;
                        handleExactChange(row.uid, v);
                        if (v) commitExactChange(row.uid, v);
                      }}
                      onBlur={() => commitExactChange(row.uid)}
                      className={`lt-input tabular-nums ${
                        isStack ? "flex-1 min-w-0" : "w-56 shrink-0"
                      } ${controlClass}`}
                    />
                    <button
                      type="button"
                      disabled={disabled}
                      aria-label={`删除提醒 ${idx + 1}`}
                      onClick={() => handleRemoveRow(row.uid)}
                      className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-[var(--md-sys-color-surface-container)] hover:text-[var(--md-sys-color-error)] disabled:opacity-40"
                    >
                      <X className="h-3.5 w-3.5" aria-hidden="true" />
                    </button>
                  </div>
                );
              }

              const needsClock = isDayOrWeek(row.unit);
              return (
                <div
                  key={row.uid}
                  className={`flex items-center gap-2 ${isStack ? "min-w-0" : "flex-wrap"}`}
                >
                  {row.isCustom ? (
                    <>
                      <span className="shrink-0 text-[var(--md-sys-color-on-surface-variant)]">
                        提前
                      </span>
                      <input
                        type="number"
                        min={0}
                        max={row.unit === "day" ? 365 : row.unit === "week" ? 52 : 43200}
                        disabled={disabled}
                        value={row.amount}
                        aria-label={`自定义提醒数值 ${idx + 1}`}
                        onChange={(e) => handleCustomAmountInput(row.uid, e.target.value)}
                        onBlur={() => commitCustomRule(row.uid)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") {
                            e.preventDefault();
                            commitCustomRule(row.uid);
                          }
                        }}
                        className={`lt-input w-20 shrink-0 tabular-nums ${controlClass}`}
                      />
                      <MdSelect
                        disabled={disabled}
                        value={row.unit}
                        aria-label={`自定义提醒单位 ${idx + 1}`}
                        onChange={(e) =>
                          commitCustomRule(row.uid, e.target.value as ReminderRuleUnit)
                        }
                        wrapperClassName={unitWidth}
                        className={controlClass}
                      >
                        {allowSubDay && (
                          <>
                            <option value="minute">分钟</option>
                            <option value="hour">小时</option>
                          </>
                        )}
                        <option value="day">天</option>
                        <option value="week">周</option>
                      </MdSelect>
                    </>
                  ) : (
                    <MdSelect
                      disabled={disabled}
                      value={`${row.unit}:${row.value}`}
                      aria-label={`提醒时间 ${idx + 1}`}
                      onChange={(e) => handlePresetChange(row.uid, e.target.value)}
                      wrapperClassName={presetWidth}
                      className={controlClass}
                    >
                      {presets.map((p) => (
                        <option key={p.key} value={p.key}>
                          {p.label}
                        </option>
                      ))}
                      <option value="custom">自定义提前...</option>
                      {allowExact && <option value="exact">指定日期时间...</option>}
                    </MdSelect>
                  )}

                  {needsClock && (
                    <input
                      type="time"
                      aria-label={`提醒钟点 ${idx + 1}`}
                      disabled={disabled}
                      value={row.atTime || defaultAtTime}
                      onChange={(e) => handleTimeChange(row.uid, e.target.value)}
                      className={`lt-input ${timeWidth} tabular-nums ${controlClass}`}
                    />
                  )}

                  <button
                    type="button"
                    disabled={disabled}
                    aria-label={`删除提醒 ${idx + 1}`}
                    onClick={() => handleRemoveRow(row.uid)}
                    className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-[var(--md-sys-color-surface-container)] hover:text-[var(--md-sys-color-error)] disabled:opacity-40"
                  >
                    <X className="h-3.5 w-3.5" aria-hidden="true" />
                  </button>
                </div>
              );
            })}
          </div>

          {rows.length < MAX_TOTAL_ROWS && (
            <div className="flex flex-wrap items-center gap-4 pt-0.5 text-xs">
              <button
                type="button"
                disabled={disabled}
                onClick={handleAddRule}
                className="inline-flex items-center gap-1 font-medium text-[var(--md-sys-color-primary)] hover:underline disabled:opacity-50"
              >
                <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                <span>添加提醒</span>
              </button>
              {allowExact && (
                <button
                  type="button"
                  disabled={disabled}
                  onClick={handleAddExact}
                  className="inline-flex items-center gap-1 font-medium text-[var(--md-sys-color-on-surface-variant)] hover:text-[var(--md-sys-color-primary)] hover:underline disabled:opacity-50"
                >
                  <CalendarClock className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>指定时间</span>
                </button>
              )}
            </div>
          )}
        </>
      )}
    </div>
  );
}
