import { useEffect, useRef, useState } from "react";
import { Plus, X } from "lucide-react";
import { MdSelect } from "./MdSelect";

type DayUnit = "day" | "week";
type MinuteUnit = "minute" | "hour" | "day" | "week";

interface ReminderRow {
  uid: string;
  value: number;
  isCustom: boolean;
  amount: string;
  unit: DayUnit | MinuteUnit;
}

const DAY_PRESETS: Array<{ value: number; label: string }> = [
  { value: 0, label: "到期当天" },
  { value: 1, label: "提前 1 天" },
  { value: 2, label: "提前 2 天" },
  { value: 3, label: "提前 3 天" },
  { value: 7, label: "提前 1 周" },
  { value: 14, label: "提前 2 周" },
  { value: 30, label: "提前 30 天" },
];

const MINUTE_PRESETS: Array<{ value: number; label: string }> = [
  { value: 0, label: "活动开始时" },
  { value: 5, label: "提前 5 分钟" },
  { value: 15, label: "提前 15 分钟" },
  { value: 30, label: "提前 30 分钟" },
  { value: 60, label: "提前 1 小时" },
  { value: 120, label: "提前 2 小时" },
  { value: 1440, label: "提前 1 天" },
  { value: 2880, label: "提前 2 天" },
  { value: 10080, label: "提前 1 周" },
];

const MAX_ROWS = 8;

function decomposeDayValue(days: number): { amount: string; unit: DayUnit } {
  if (days > 0 && days % 7 === 0) {
    return { amount: String(days / 7), unit: "week" };
  }
  return { amount: String(Math.max(0, days)), unit: "day" };
}

function decomposeMinuteValue(minutes: number): { amount: string; unit: MinuteUnit } {
  if (minutes > 0 && minutes % 10080 === 0) {
    return { amount: String(minutes / 10080), unit: "week" };
  }
  if (minutes > 0 && minutes % 1440 === 0) {
    return { amount: String(minutes / 1440), unit: "day" };
  }
  if (minutes > 0 && minutes % 60 === 0) {
    return { amount: String(minutes / 60), unit: "hour" };
  }
  return { amount: String(Math.max(0, minutes)), unit: "minute" };
}

function composeValue(
  mode: "days" | "minutes",
  rawAmount: string,
  unit: DayUnit | MinuteUnit
): number {
  const n = Number.parseInt(rawAmount.trim(), 10);
  const safe = Number.isNaN(n) || n < 0 ? 0 : n;
  if (mode === "days") {
    const days = unit === "week" ? safe * 7 : safe;
    return Math.min(365, Math.max(0, days));
  }
  const factor =
    unit === "week" ? 10080 : unit === "day" ? 1440 : unit === "hour" ? 60 : 1;
  return Math.min(43200, Math.max(0, safe * factor));
}

function normalizeValues(vals: number[]): number[] {
  return Array.from(new Set(vals)).sort((a, b) => b - a);
}

function valuesEqual(a: number[], b: number[]): boolean {
  const na = normalizeValues(a);
  const nb = normalizeValues(b);
  return na.length === nb.length && na.every((v, i) => v === nb[i]);
}

interface ReminderOffsetsEditorProps {
  mode: "days" | "minutes";
  value: number[];
  onChange: (next: number[]) => void;
  notifyTime?: string;
  onNotifyTimeChange?: (nextTime: string) => void;
  disabled?: boolean;
  compact?: boolean;
  layout?: "inline" | "grid" | "stack";
}

export function ReminderOffsetsEditor({
  mode,
  value,
  onChange,
  notifyTime,
  onNotifyTimeChange,
  disabled = false,
  compact = false,
  layout = "inline",
}: ReminderOffsetsEditorProps) {
  const presets = mode === "days" ? DAY_PRESETS : MINUTE_PRESETS;
  const presetValues = new Set(presets.map((p) => p.value));
  const idCounterRef = useRef(0);

  const buildRowsFromValues = (vals: number[]): ReminderRow[] =>
    normalizeValues(vals).map((v) => {
      idCounterRef.current += 1;
      const isPreset = presetValues.has(v);
      const decomp = mode === "days" ? decomposeDayValue(v) : decomposeMinuteValue(v);
      return {
        uid: `rem-${idCounterRef.current}`,
        value: v,
        isCustom: !isPreset,
        amount: decomp.amount,
        unit: decomp.unit,
      };
    });

  const [rows, setRows] = useState<ReminderRow[]>(() => buildRowsFromValues(value));

  useEffect(() => {
    setRows((prev) => {
      const prevVals = prev.map((r) => r.value);
      if (valuesEqual(prevVals, value)) return prev;
      return buildRowsFromValues(value);
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value, mode]);

  const emitRows = (nextRows: ReminderRow[]) => {
    setRows(nextRows);
    onChange(normalizeValues(nextRows.map((r) => r.value)));
  };

  const handlePresetChange = (uid: string, selected: string) => {
    if (disabled) return;
    if (selected === "custom") {
      setRows((prev) =>
        prev.map((r) => {
          if (r.uid !== uid) return r;
          const decomp =
            mode === "days" ? decomposeDayValue(r.value) : decomposeMinuteValue(r.value);
          return { ...r, isCustom: true, amount: decomp.amount, unit: decomp.unit };
        })
      );
      return;
    }
    const nextVal = Number.parseInt(selected, 10);
    if (Number.isNaN(nextVal)) return;
    const nextRows = rows.map((r) => {
      if (r.uid !== uid) return r;
      const decomp =
        mode === "days" ? decomposeDayValue(nextVal) : decomposeMinuteValue(nextVal);
      return {
        ...r,
        value: nextVal,
        isCustom: false,
        amount: decomp.amount,
        unit: decomp.unit,
      };
    });
    emitRows(nextRows);
  };

  const handleCustomAmountChange = (uid: string, rawAmount: string) => {
    setRows((prev) =>
      prev.map((r) => (r.uid === uid ? { ...r, amount: rawAmount } : r))
    );
  };

  const commitCustomRow = (uid: string, overrideUnit?: DayUnit | MinuteUnit) => {
    if (disabled) return;
    const nextRows = rows.map((r) => {
      if (r.uid !== uid) return r;
      const unit = overrideUnit ?? r.unit;
      const computed = composeValue(mode, r.amount, unit);
      const safeAmount =
        mode === "days"
          ? String(unit === "week" ? Math.round(computed / 7) : computed)
          : String(
              unit === "week"
                ? Math.round(computed / 10080)
                : unit === "day"
                  ? Math.round(computed / 1440)
                  : unit === "hour"
                    ? Math.round(computed / 60)
                    : computed
            );
      return { ...r, unit, amount: safeAmount, value: computed };
    });
    emitRows(nextRows);
  };

  const handleRemoveRow = (uid: string) => {
    if (disabled) return;
    emitRows(rows.filter((r) => r.uid !== uid));
  };

  const handleAddRow = () => {
    if (disabled || rows.length >= MAX_ROWS) return;
    const existing = new Set(rows.map((r) => r.value));
    const preferredOrder =
      mode === "days" ? [1, 3, 7, 0, 14, 2, 30] : [15, 30, 60, 1440, 120, 5, 0, 2880, 10080];
    const nextPreset = preferredOrder.find((v) => !existing.has(v));
    idCounterRef.current += 1;
    if (nextPreset !== undefined) {
      const decomp =
        mode === "days" ? decomposeDayValue(nextPreset) : decomposeMinuteValue(nextPreset);
      emitRows([
        ...rows,
        {
          uid: `rem-${idCounterRef.current}`,
          value: nextPreset,
          isCustom: false,
          amount: decomp.amount,
          unit: decomp.unit,
        },
      ]);
    } else {
      const fallback = mode === "days" ? 5 : 45;
      const decomp =
        mode === "days" ? decomposeDayValue(fallback) : decomposeMinuteValue(fallback);
      emitRows([
        ...rows,
        {
          uid: `rem-${idCounterRef.current}`,
          value: fallback,
          isCustom: true,
          amount: decomp.amount,
          unit: decomp.unit,
        },
      ]);
    }
  };

  const showEditableTime = mode === "days" && Boolean(onNotifyTimeChange);
  const fillRow = layout === "grid" || layout === "stack";
  const textClass = "text-sm";
  const controlClass = compact ? "py-1.5" : "";
  const presetWidth = fillRow ? "flex-1 min-w-0" : "w-48 shrink-0";
  const numWidth = fillRow ? "w-20 shrink-0" : "w-20";
  const unitWidth = fillRow ? "flex-1 min-w-0" : "w-24 shrink-0";
  const timeWidth = "w-32 shrink-0";
  const listClass =
    layout === "grid" ? "grid grid-cols-1 sm:grid-cols-2 gap-3" : "space-y-2";

  return (
    <div className="space-y-2.5">
      {rows.length === 0 ? (
        <div className={`flex flex-wrap items-center gap-3 ${textClass}`}>
          {showEditableTime && (
            <input
              id="settings-deadline-time"
              type="time"
              aria-label="每日提醒时间"
              disabled={disabled}
              value={notifyTime || "09:00"}
              onChange={(e) => onNotifyTimeChange?.(e.target.value || "09:00")}
              className={`lt-input ${timeWidth} tabular-nums ${controlClass}`}
            />
          )}
          <span className="text-[var(--md-sys-color-on-surface-variant)]">不提醒</span>
          <button
            type="button"
            disabled={disabled}
            onClick={handleAddRow}
            className="inline-flex items-center gap-1 font-medium text-[var(--md-sys-color-primary)] hover:underline disabled:opacity-50"
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            <span>添加提醒</span>
          </button>
        </div>
      ) : (
        <>
          <div className={listClass}>
            {rows.map((row, idx) => (
              <div
                key={row.uid}
                className={`flex items-center gap-2 ${fillRow ? "min-w-0" : "flex-wrap"} ${textClass}`}
              >
                {row.isCustom ? (
                  <>
                    <span className="shrink-0 text-[var(--md-sys-color-on-surface-variant)]">
                      提前
                    </span>
                    <input
                      type="number"
                      min={0}
                      max={mode === "days" ? 365 : 43200}
                      disabled={disabled}
                      value={row.amount}
                      aria-label={`自定义提醒数值 ${idx + 1}`}
                      onChange={(e) => handleCustomAmountChange(row.uid, e.target.value)}
                      onBlur={() => commitCustomRow(row.uid)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") {
                          e.preventDefault();
                          commitCustomRow(row.uid);
                        }
                      }}
                      className={`lt-input ${numWidth} tabular-nums ${controlClass}`}
                    />
                    <MdSelect
                      disabled={disabled}
                      value={row.unit}
                      aria-label={`自定义提醒单位 ${idx + 1}`}
                      onChange={(e) =>
                        commitCustomRow(row.uid, e.target.value as DayUnit | MinuteUnit)
                      }
                      wrapperClassName={unitWidth}
                      className={controlClass}
                    >
                      {mode === "days" ? (
                        <>
                          <option value="day">天</option>
                          <option value="week">周</option>
                        </>
                      ) : (
                        <>
                          <option value="minute">分钟</option>
                          <option value="hour">小时</option>
                          <option value="day">天</option>
                          <option value="week">周</option>
                        </>
                      )}
                    </MdSelect>
                  </>
                ) : (
                  <MdSelect
                    disabled={disabled}
                    value={String(row.value)}
                    aria-label={`提醒时间 ${idx + 1}`}
                    onChange={(e) => handlePresetChange(row.uid, e.target.value)}
                    wrapperClassName={presetWidth}
                    className={controlClass}
                  >
                    {presets.map((p) => (
                      <option key={p.value} value={String(p.value)}>
                        {p.label}
                      </option>
                    ))}
                    <option value="custom">自定义...</option>
                  </MdSelect>
                )}

                {showEditableTime && (
                  <input
                    id={idx === 0 ? "settings-deadline-time" : undefined}
                    type="time"
                    aria-label={`每日提醒时间 ${idx + 1}`}
                    disabled={disabled}
                    value={notifyTime || "09:00"}
                    onChange={(e) => onNotifyTimeChange?.(e.target.value || "09:00")}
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
            ))}
          </div>

          {rows.length < MAX_ROWS && (
            <button
              type="button"
              disabled={disabled}
              onClick={handleAddRow}
              className="inline-flex items-center gap-1 pt-0.5 text-xs font-medium text-[var(--md-sys-color-primary)] hover:underline disabled:opacity-50"
            >
              <Plus className="h-3.5 w-3.5" aria-hidden="true" />
              <span>添加提醒</span>
            </button>
          )}
        </>
      )}
    </div>
  );
}
