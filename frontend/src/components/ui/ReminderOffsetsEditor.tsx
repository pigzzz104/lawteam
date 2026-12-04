import { useState } from "react";
import { Check, Plus } from "lucide-react";
import { MdSelect } from "./MdSelect";
import { formatDeadlineOffsetLabel, formatScheduleOffsetLabel } from "@/lib/domain";

const DAY_PRESETS = [14, 7, 3, 1, 0];
const MINUTE_PRESETS = [4320, 1440, 120, 30, 15, 0];

interface ReminderOffsetsEditorProps {
  mode: "days" | "minutes";
  value: number[];
  onChange: (next: number[]) => void;
  notifyTime?: string;
  disabled?: boolean;
  compact?: boolean;
}

export function ReminderOffsetsEditor({
  mode,
  value,
  onChange,
  notifyTime,
  disabled = false,
  compact = false,
}: ReminderOffsetsEditorProps) {
  const [customAmount, setCustomAmount] = useState("");
  const [dayUnit, setDayUnit] = useState<"day" | "week">("day");
  const [minuteUnit, setMinuteUnit] = useState<"minute" | "hour" | "day">("minute");
  const [localError, setLocalError] = useState<string | null>(null);

  const presets = mode === "days" ? DAY_PRESETS : MINUTE_PRESETS;
  const allOptions = Array.from(new Set([...presets, ...value])).sort((a, b) => b - a);

  const toggleOffset = (offset: number) => {
    if (disabled) return;
    const selected = value.includes(offset);
    const next = selected
      ? value.filter((x) => x !== offset)
      : Array.from(new Set([...value, offset])).sort((a, b) => b - a);
    onChange(next);
  };

  const handleAddCustom = () => {
    if (disabled) return;
    const raw = customAmount.trim();
    if (!raw) {
      setLocalError("请输入提醒数值");
      return;
    }
    const parsed = Number.parseInt(raw, 10);
    if (Number.isNaN(parsed) || parsed < 0) {
      setLocalError("请输入不小于 0 的整数");
      return;
    }

    if (mode === "days") {
      const days = dayUnit === "week" ? parsed * 7 : parsed;
      if (days > 365) {
        setLocalError("提前天数不能超过 365 天");
        return;
      }
      setLocalError(null);
      if (!value.includes(days)) {
        onChange(Array.from(new Set([...value, days])).sort((a, b) => b - a));
      }
      setCustomAmount("");
      return;
    }

    const minutes =
      minuteUnit === "day"
        ? parsed * 1440
        : minuteUnit === "hour"
          ? parsed * 60
          : parsed;
    if (minutes > 43200) {
      setLocalError("日程提前提醒最长支持 30 天");
      return;
    }
    setLocalError(null);
    if (!value.includes(minutes)) {
      onChange(Array.from(new Set([...value, minutes])).sort((a, b) => b - a));
    }
    setCustomAmount("");
  };

  const chipPadding = compact ? "py-1 text-xs" : "";

  return (
    <div className={compact ? "space-y-2" : "space-y-3"}>
      <div className="flex flex-wrap gap-1.5">
        {allOptions.map((offset) => {
          const selected = value.includes(offset);
          const label =
            mode === "days"
              ? formatDeadlineOffsetLabel(offset, notifyTime)
              : formatScheduleOffsetLabel(offset);
          return (
            <button
              key={offset}
              type="button"
              disabled={disabled}
              aria-pressed={selected}
              onClick={() => toggleOffset(offset)}
              className={`lt-chip ${chipPadding} ${selected ? "lt-chip-active" : ""}`}
            >
              {selected && <Check className="h-3 w-3 shrink-0" aria-hidden="true" />}
              <span>{label}</span>
            </button>
          );
        })}
      </div>

      <div className="flex flex-wrap items-center gap-1.5">
        <input
          type="number"
          min={0}
          max={mode === "days" ? 365 : 43200}
          disabled={disabled}
          value={customAmount}
          onChange={(e) => {
            setCustomAmount(e.target.value);
            if (localError) setLocalError(null);
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              handleAddCustom();
            }
          }}
          placeholder={mode === "days" ? "自定义天数" : "自定义提前量"}
          aria-label={mode === "days" ? "自定义提前天数" : "自定义日程提前量"}
          className={`lt-input ${compact ? "w-28 py-1.5 text-xs" : "w-32"}`}
        />

        {mode === "days" ? (
          <div className={compact ? "w-20" : "w-24"}>
            <MdSelect
              disabled={disabled}
              value={dayUnit}
              onChange={(e) => setDayUnit(e.target.value as "day" | "week")}
              aria-label="提前时间单位"
              className={compact ? "py-1.5 text-xs" : ""}
            >
              <option value="day">天</option>
              <option value="week">周</option>
            </MdSelect>
          </div>
        ) : (
          <div className="w-24">
            <MdSelect
              disabled={disabled}
              value={minuteUnit}
              onChange={(e) => setMinuteUnit(e.target.value as "minute" | "hour" | "day")}
              aria-label="日程提前单位"
              className={compact ? "py-1.5 text-xs" : ""}
            >
              <option value="minute">分钟</option>
              <option value="hour">小时</option>
              <option value="day">天</option>
            </MdSelect>
          </div>
        )}

        <button
          type="button"
          disabled={disabled}
          onClick={handleAddCustom}
          className={`lt-btn-secondary ${compact ? "min-h-8 px-2.5 py-1 text-xs" : ""}`}
        >
          <Plus className="h-3.5 w-3.5" aria-hidden="true" />
          <span>添加</span>
        </button>
      </div>

      {localError && (
        <p role="alert" className="text-xs text-[var(--md-sys-color-error)]">
          {localError}
        </p>
      )}
    </div>
  );
}
