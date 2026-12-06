import { AlertTriangle, CheckCircle2, Clock } from "lucide-react";
import {
  CASE_CATEGORY_META,
  RISK_LEVEL_META,
  TRIAGE_STATUS_META,
} from "@/lib/domain";
import type { CaseCategory, RiskLevel, TriageStatus } from "@/types/api";

export function CategoryBadge({ category }: { category: CaseCategory }) {
  const meta = CASE_CATEGORY_META[category];
  return <span className={`lt-badge ${meta.badgeClass}`}>{meta.label}</span>;
}

export function RiskBadge({ risk }: { risk: RiskLevel }) {
  const meta = RISK_LEVEL_META[risk];
  return <span className={`lt-badge ${meta.badgeClass}`}>{meta.label}</span>;
}

export function TriageStatusBadge({ status }: { status: TriageStatus }) {
  const meta = TRIAGE_STATUS_META[status] ?? {
    label: status,
    badgeClass: "bg-surface-container text-muted-foreground border-border",
  };
  return (
    <span className={`lt-badge ${meta.badgeClass}`}>
      {status === "confirmed" && <CheckCircle2 className="h-3 w-3" aria-hidden="true" />}
      {status === "pending" && <Clock className="h-3 w-3" aria-hidden="true" />}
      {status === "manual" && (
        <AlertTriangle className="h-3 w-3" aria-hidden="true" />
      )}
      {meta.label}
    </span>
  );
}

export function CustodyBadge({
  status,
  place,
}: {
  status: string | null | undefined;
  place?: string | null;
}) {
  if (!status) return null;
  const inCustody = status.includes("在押") || status.includes("刑拘") || status.includes("逮捕");
  return (
    <span
      className={`lt-badge ${
        inCustody
          ? "border-error/30 bg-[var(--md-sys-color-error-container)] text-[var(--md-sys-color-on-error-container)]"
          : "border-tertiary/30 bg-[var(--md-sys-color-tertiary-container)] text-[var(--md-sys-color-on-tertiary-container)]"
      }`}
    >
      <span>{status}</span>
      {place ? (
        <>
          <span aria-hidden="true" className="opacity-35">/</span>
          <span className="opacity-85">{place}</span>
        </>
      ) : null}
    </span>
  );
}
