import { useMemo, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Archive,
  Briefcase,
  Check,
  CheckSquare,
  ChevronDown,
  Clock,
  FolderOpen,
  Lock,
  Plus,
  Search,
  Trash2,
  Users,
} from "lucide-react";
import { casesApi, rulesApi, usersApi } from "@/api/client";
import { ModalDialog } from "@/components/ModalDialog";
import { PageHeader } from "@/components/PageHeader";
import { CustodyBadge } from "@/components/StatusBadges";
import {
  ConfirmDialog,
  MdCheckbox,
  MdRadioGroup,
  MdSelect,
} from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import {
  CASE_CATEGORY_META,
  CASE_MEMBER_ROLE_LABELS,
  CRIME_TYPE_OPTIONS,
  CUSTODY_STATUS_OPTIONS,
  LABOR_CASE_SIDE_OPTIONS,
} from "@/lib/domain";
import type { CaseCategory, CaseListItem, CaseMemberRole, CaseVisibility } from "@/types/api";

export function CaseList() {
  const { user } = useAuth();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const [categoryFilter, setCategoryFilter] = useState<CaseCategory | "">("");
  const [searchText, setSearchText] = useState("");
  const [showArchived, setShowArchived] = useState(false);
  const [staleOnly, setStaleOnly] = useState(false);

  const [selectionMode, setSelectionMode] = useState(false);
  const [selectedIds, setSelectedIds] = useState<number[]>([]);
  const [deleteTarget, setDeleteTarget] = useState<CaseListItem | null>(null);
  const [batchDeleteConfirmOpen, setBatchDeleteConfirmOpen] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const [createOpen, setCreateOpen] = useState(false);
  const [caseTitle, setCaseTitle] = useState("");
  const [caseNumber, setCaseNumber] = useState("");
  const [caseCategory, setCaseCategory] = useState<CaseCategory>("civil");
  const [subtype, setSubtype] = useState("");
  const [stage, setStage] = useState("");
  const [visibility, setVisibility] = useState<CaseVisibility>("team");
  const [clientName, setClientName] = useState("");
  const [clientIdLast4, setClientIdLast4] = useState("");
  const [opponentName, setOpponentName] = useState("");
  const [handlingAgency, setHandlingAgency] = useState("");
  const [isForeignRelated, setIsForeignRelated] = useState(false);
  const [custodyStatus, setCustodyStatus] = useState("");
  const [custodyPlace, setCustodyPlace] = useState("");
  const [crimeType, setCrimeType] = useState("一般犯罪");
  const [chargeName, setChargeName] = useState("");
  const [caseSide, setCaseSide] = useState("");
  const [selectedMembers, setSelectedMembers] = useState<
    Array<{ user_id: number; role_in_case: CaseMemberRole }>
  >([]);

  const casesQuery = useQuery({
    queryKey: ["cases", categoryFilter, showArchived, searchText],
    queryFn: () =>
      casesApi.list({
        case_category: categoryFilter || undefined,
        is_archived: showArchived ? undefined : false,
        search: searchText.trim() || undefined,
      }),
  });

  const templatesQuery = useQuery({
    queryKey: ["stage-templates"],
    queryFn: rulesApi.stageTemplates,
  });

  const usersQuery = useQuery({
    queryKey: ["users", "all"],
    queryFn: usersApi.list,
  });

  const categoryTpl = templatesQuery.data?.categories[caseCategory];
  const subtypeOptions = categoryTpl?.subtypes ? Object.keys(categoryTpl.subtypes) : [];
  const resolvedSubtype = subtype || categoryTpl?.default_subtype || "";
  const stageOptions =
    (resolvedSubtype && categoryTpl?.subtypes?.[resolvedSubtype]) ||
    categoryTpl?.stages ||
    [];

  const openCreateModal = () => {
    setCaseTitle("");
    setCaseNumber("");
    setCaseCategory("civil");
    setSubtype("");
    setStage("");
    setVisibility("team");
    setClientName("");
    setClientIdLast4("");
    setOpponentName("");
    setHandlingAgency("");
    setIsForeignRelated(false);
    setCustodyStatus("");
    setCustodyPlace("");
    setCrimeType("一般犯罪");
    setChargeName("");
    setCaseSide("");
    setSelectedMembers([]);
    setCreateOpen(true);
  };

  const createCaseMut = useMutation({
    mutationFn: () =>
      casesApi.create({
        case_title: caseTitle.trim(),
        case_number: caseNumber.trim() || null,
        case_category: caseCategory,
        procedure_subtype: resolvedSubtype || null,
        current_stage: stage || stageOptions[0] || null,
        visibility,
        client_name: clientName.trim(),
        client_id_last4: clientIdLast4.trim() || null,
        opponent_name: opponentName.trim() || null,
        handling_agency: handlingAgency.trim() || null,
        is_foreign_related: isForeignRelated,
        case_side: caseCategory === "labor_arbitration" ? caseSide.trim() || null : null,
        custody_status: caseCategory === "criminal" ? custodyStatus.trim() || null : null,
        custody_place: caseCategory === "criminal" ? custodyPlace.trim() || null : null,
        crime_type: caseCategory === "criminal" ? crimeType || "一般犯罪" : null,
        charge_name: caseCategory === "criminal" ? chargeName.trim() || null : null,
        members: visibility === "private" ? [] : selectedMembers,
      }),
    onSuccess: (created) => {
      queryClient.invalidateQueries({ queryKey: ["cases"] });
      setCreateOpen(false);
      navigate(`/cases/${created.case.id}`);
    },
  });

  const filteredCases = useMemo(() => {
    const rows = casesQuery.data ?? [];
    if (!staleOnly) return rows;
    return rows.filter((r) => r.stale_warning);
  }, [casesQuery.data, staleOnly]);

  const manageableCases = useMemo(
    () => filteredCases.filter((c) => c.can_manage),
    [filteredCases]
  );

  const manageableIdSet = useMemo(
    () => new Set(manageableCases.map((c) => c.id)),
    [manageableCases]
  );

  const activeSelectedIds = useMemo(
    () => selectedIds.filter((id) => manageableIdSet.has(id)),
    [selectedIds, manageableIdSet]
  );

  const allManageableSelected =
    manageableCases.length > 0 && activeSelectedIds.length === manageableCases.length;

  const toggleSelectId = (caseId: number) => {
    setSelectedIds((prev) =>
      prev.includes(caseId) ? prev.filter((id) => id !== caseId) : [...prev, caseId]
    );
  };

  const toggleSelectAll = (checked: boolean) => {
    setSelectedIds(checked ? manageableCases.map((c) => c.id) : []);
  };

  const invalidateAfterDelete = () => {
    queryClient.invalidateQueries({ queryKey: ["cases"] });
    queryClient.invalidateQueries({ queryKey: ["calendar"] });
    queryClient.invalidateQueries({ queryKey: ["inbox"] });
    queryClient.invalidateQueries({ queryKey: ["reminder-deliveries"] });
  };

  const deleteCaseMut = useMutation({
    mutationFn: (caseId: number) => casesApi.remove(caseId),
    onSuccess: (_res, deletedId) => {
      const title = deleteTarget?.case_title;
      setDeleteTarget(null);
      setSelectedIds((prev) => prev.filter((id) => id !== deletedId));
      setActionError(null);
      setFeedback(title ? `已删除案件「${title}」` : "案件已删除");
      invalidateAfterDelete();
    },
    onError: (err: Error) => {
      setDeleteTarget(null);
      setFeedback(null);
      setActionError(err.message);
    },
  });

  const batchDeleteMut = useMutation({
    mutationFn: (caseIds: number[]) => casesApi.batchDelete(caseIds),
    onSuccess: (res) => {
      setBatchDeleteConfirmOpen(false);
      setSelectionMode(false);
      setSelectedIds([]);
      setActionError(null);
      setFeedback(`已删除 ${res.deleted_count} 个案件`);
      invalidateAfterDelete();
    },
    onError: (err: Error) => {
      setBatchDeleteConfirmOpen(false);
      setFeedback(null);
      setActionError(err.message);
    },
  });

  const toggleMember = (userId: number, role: CaseMemberRole) => {
    setSelectedMembers((prev) => {
      const exists = prev.find((m) => m.user_id === userId);
      if (exists && exists.role_in_case === role) {
        return prev.filter((m) => m.user_id !== userId);
      }
      if (exists) {
        return prev.map((m) => (m.user_id === userId ? { ...m, role_in_case: role } : m));
      }
      return [...prev, { user_id: userId, role_in_case: role }];
    });
  };

  return (
    <div>
      <PageHeader
        title="案件管理"
        actions={
          selectionMode ? (
            <>
              <MdCheckbox
                checked={allManageableSelected}
                disabled={manageableCases.length === 0}
                onChange={toggleSelectAll}
                label={
                  <span className="text-[13px] font-medium tabular-nums">
                    全选 ({manageableCases.length})
                  </span>
                }
              />
              <button
                type="button"
                disabled={activeSelectedIds.length === 0 || batchDeleteMut.isPending}
                onClick={() => setBatchDeleteConfirmOpen(true)}
                className="lt-btn-danger"
              >
                <Trash2 className="h-4 w-4" aria-hidden="true" />
                <span className="tabular-nums">
                  删除所选{activeSelectedIds.length > 0 ? ` (${activeSelectedIds.length})` : ""}
                </span>
              </button>
              <button
                type="button"
                onClick={() => {
                  setSelectionMode(false);
                  setSelectedIds([]);
                }}
                className="lt-btn-secondary"
              >
                取消
              </button>
            </>
          ) : (
            <>
              {manageableCases.length > 0 && (
                <button
                  type="button"
                  onClick={() => {
                    setFeedback(null);
                    setActionError(null);
                    setSelectionMode(true);
                    setSelectedIds([]);
                  }}
                  className="lt-btn-secondary"
                >
                  <CheckSquare className="h-4 w-4" aria-hidden="true" />
                  <span>批量选择</span>
                </button>
              )}
              <button type="button" onClick={openCreateModal} className="lt-btn-primary">
                <Plus className="h-4 w-4" aria-hidden="true" />
                <span>新建案件</span>
              </button>
            </>
          )
        }
      />

      <div className="lt-page-body">
      {feedback && (
        <div role="status" className="lt-alert-success">
          {feedback}
        </div>
      )}
      {actionError && (
        <div role="alert" className="lt-alert-error">
          {actionError}
        </div>
      )}

      <search aria-label="案件搜索与筛选" className="lt-card p-4 space-y-3">
        <div className="flex flex-col sm:flex-row sm:items-center gap-3">
          <div className="relative w-full sm:flex-1">
            <Search
              className="h-4 w-4 text-[var(--md-sys-color-on-surface-variant)] absolute left-3.5 top-1/2 -translate-y-1/2"
              aria-hidden="true"
            />
            <input
              type="search"
              aria-label="搜索案件名称、案号、委托人或利益相对方"
              value={searchText}
              onChange={(e) => setSearchText(e.target.value)}
              placeholder="搜索案名、案号或当事人"
              className="lt-input pl-10"
            />
          </div>

          <div className="flex flex-wrap items-center gap-4 shrink-0">
            <MdCheckbox
              checked={staleOnly}
              onChange={setStaleOnly}
              label={<span className="text-[13px] font-medium">仅看停滞预警</span>}
            />
            <MdCheckbox
              checked={showArchived}
              onChange={setShowArchived}
              label={<span className="text-[13px] font-medium">含已归档</span>}
            />
          </div>
        </div>

        <div className="lt-scroll-strip">
          <button
            type="button"
            aria-pressed={categoryFilter === ""}
            onClick={() => setCategoryFilter("")}
            className={`lt-chip tabular-nums ${categoryFilter === "" ? "lt-chip-active" : ""}`}
          >
            全部{categoryFilter === "" && casesQuery.data ? ` (${casesQuery.data.length})` : ""}
          </button>
          {(Object.keys(CASE_CATEGORY_META) as CaseCategory[]).map((cat) => (
            <button
              key={cat}
              type="button"
              aria-pressed={categoryFilter === cat}
              title={CASE_CATEGORY_META[cat].label}
              onClick={() => setCategoryFilter(cat)}
              className={`lt-chip tabular-nums ${categoryFilter === cat ? "lt-chip-active" : ""}`}
            >
              {CASE_CATEGORY_META[cat].shortLabel}
              {categoryFilter === cat && casesQuery.data ? ` (${casesQuery.data.length})` : ""}
            </button>
          ))}
        </div>
      </search>

      {casesQuery.isLoading ? (
        <div className="lt-card p-12 text-center text-sm text-[var(--md-sys-color-on-surface-variant)]">
          正在加载案件列表...
        </div>
      ) : casesQuery.isError ? (
        <div role="alert" className="lt-alert-error flex items-center justify-between gap-3">
          <span>案件列表加载失败，请重试。</span>
          <button
            type="button"
            onClick={() => casesQuery.refetch()}
            className="lt-btn-secondary lt-btn-sm"
          >
            重新加载
          </button>
        </div>
      ) : filteredCases.length === 0 ? (
        <div className="lt-card flex flex-col items-center justify-center gap-3 px-6 py-12 text-center">
          <Briefcase
            className="h-7 w-7 text-[var(--md-sys-color-on-surface-variant)]"
            aria-hidden="true"
          />
          <p className="text-sm font-medium text-[var(--md-sys-color-on-surface-variant)]">
            暂无符合条件的案件
          </p>
          <button type="button" onClick={openCreateModal} className="lt-btn-secondary">
            <Plus className="h-4 w-4" aria-hidden="true" />
            <span>新建案件</span>
          </button>
        </div>
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4">
          {filteredCases.map((c) => {
            const isSelected = activeSelectedIds.includes(c.id);

            return (
              <article
                key={c.id}
                className={
                  selectionMode
                    ? `group relative lt-card flex flex-col justify-between p-5 transition-[border-color,box-shadow,opacity] ${
                        !c.can_manage
                          ? "opacity-55 cursor-not-allowed"
                          : isSelected
                            ? "cursor-pointer border-[var(--md-sys-color-primary)] shadow-[0_0_0_1px_var(--md-sys-color-primary)]"
                            : "cursor-pointer hover:border-[var(--md-sys-color-primary)]"
                      }`
                    : "group relative lt-card flex flex-col justify-between p-5 hover:border-[var(--md-sys-color-primary)] hover:shadow-md transition-[border-color,box-shadow]"
                }
              >
                <div className="space-y-3">
                  <div className="flex items-start justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--md-sys-color-on-surface-variant)]">
                      {selectionMode && c.can_manage && (
                        <button
                          type="button"
                          role="checkbox"
                          aria-checked={isSelected}
                          aria-label={`选择案件「${c.case_title}」`}
                          onClick={() => toggleSelectId(c.id)}
                          className="inline-flex min-h-7 min-w-7 items-center justify-center -ml-1.5 -my-1.5 mr-0.5 after:absolute after:inset-0 focus-visible:outline-none focus-visible:after:rounded-[var(--md-sys-shape-corner-lg)] focus-visible:after:ring-2 focus-visible:after:ring-[var(--md-sys-color-primary)] focus-visible:after:ring-offset-2"
                        >
                          <span
                            aria-hidden="true"
                            className={`flex h-[18px] w-[18px] items-center justify-center rounded-xs border-2 transition-colors ${
                              isSelected
                                ? "border-[var(--md-sys-color-primary)] bg-[var(--md-sys-color-primary)] text-[var(--md-sys-color-on-primary)]"
                                : "border-[var(--md-sys-color-outline)] bg-[var(--md-sys-color-surface-container-lowest)] text-transparent"
                            }`}
                          >
                            {isSelected && <Check className="h-3.5 w-3.5 stroke-[2.6]" />}
                          </span>
                        </button>
                      )}
                      <span className="font-semibold text-[var(--md-sys-color-primary)]">
                        {CASE_CATEGORY_META[c.case_category].label}
                      </span>
                      <span aria-hidden="true" className="lt-vsep" />
                      <span>{c.procedure_subtype}</span>
                      {c.visibility === "private" && (
                        <span className="inline-flex items-center gap-1 rounded-full bg-[var(--md-sys-color-surface-container)] px-2 py-0.5 text-xs text-[var(--md-sys-color-on-surface-variant)]">
                          <Lock className="h-3 w-3" aria-hidden="true" />
                          私密
                        </span>
                      )}
                      {c.is_archived && (
                        <span className="inline-flex items-center gap-1 rounded-full bg-[var(--md-sys-color-surface-container-high)] px-2 py-0.5 text-xs text-[var(--md-sys-color-on-surface-variant)]">
                          <Archive className="h-3 w-3" aria-hidden="true" />
                          已归档
                        </span>
                      )}
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      {c.stale_warning && (
                        <span className="inline-flex items-center gap-1 rounded-full border border-[var(--md-sys-color-warning-outline)] bg-[var(--md-sys-color-warning-container)] px-2.5 py-0.5 text-xs font-semibold text-[var(--md-sys-color-on-warning-container)] shrink-0 tabular-nums">
                          <AlertTriangle className="h-3 w-3" aria-hidden="true" />
                          停滞 {c.stage_days_elapsed} 天
                        </span>
                      )}
                      {!selectionMode && c.can_manage && (
                        <button
                          type="button"
                          aria-label={`删除案件「${c.case_title}」`}
                          title="删除案件"
                          onClick={() => setDeleteTarget(c)}
                          className="relative z-10 lt-icon-btn lt-icon-btn-danger opacity-70 sm:opacity-55 group-hover:opacity-100 focus-visible:opacity-100 transition-[opacity,background-color,color]"
                        >
                          <Trash2 className="h-4 w-4" aria-hidden="true" />
                        </button>
                      )}
                    </div>
                  </div>

                  <div>
                    <h2 className="text-base font-semibold text-[var(--md-sys-color-on-surface)] group-hover:text-[var(--md-sys-color-primary)] line-clamp-2">
                      {selectionMode ? (
                        c.case_title
                      ) : (
                        <Link
                          to={`/cases/${c.id}`}
                          className="after:absolute after:inset-0 focus-visible:outline-none focus-visible:after:rounded-[var(--md-sys-shape-corner-lg)] focus-visible:after:ring-2 focus-visible:after:ring-[var(--md-sys-color-primary)] focus-visible:after:ring-offset-2"
                        >
                          {c.case_title}
                        </Link>
                      )}
                    </h2>
                    <p className="mt-0.5 text-xs text-[var(--md-sys-color-on-surface-variant)] tabular-nums">
                      {c.case_number || "未填写案号"}
                    </p>
                  </div>

                  <div className="space-y-1 text-sm text-[var(--md-sys-color-on-surface-variant)]">
                    <p>
                      <span className="font-medium text-[var(--md-sys-color-on-surface)]">{c.client_name}</span>
                      {c.opponent_name ? (
                        <span> vs {c.opponent_name}</span>
                      ) : null}
                    </p>
                    {(c.handling_agency || c.judge_or_officer_name) && (
                      <div className="flex flex-wrap items-center gap-2 truncate text-xs">
                        {c.handling_agency && <span className="truncate">{c.handling_agency}</span>}
                        {c.handling_agency && c.judge_or_officer_name && (
                          <span aria-hidden="true" className="lt-vsep" />
                        )}
                        {c.judge_or_officer_name && (
                          <span className="truncate">{c.judge_or_officer_name}</span>
                        )}
                      </div>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--md-sys-color-on-surface-variant)]">
                    <span className="inline-flex items-center gap-1.5 font-medium text-[var(--md-sys-color-on-surface)] tabular-nums">
                      <Clock className="h-3.5 w-3.5 text-[var(--md-sys-color-primary)]" aria-hidden="true" />
                      <span>{c.current_stage}</span>
                      <span aria-hidden="true" className="lt-vsep" />
                      <span className="font-normal text-[var(--md-sys-color-on-surface-variant)]">
                        {c.stage_days_elapsed} 天
                      </span>
                    </span>
                    <CustodyBadge status={c.custody_status} place={c.custody_place} />
                  </div>
                </div>

                <div className="mt-4 border-t border-border/60 pt-3 flex items-center justify-between gap-2 text-xs">
                  <div className="flex items-center gap-1.5 min-w-0 text-[var(--md-sys-color-on-surface-variant)]">
                    <Users className="h-3.5 w-3.5 shrink-0 text-[var(--md-sys-color-on-surface-variant)]" aria-hidden="true" />
                    <span className="truncate">
                      {c.members.map((m) => m.full_name).join("、") || "仅本人"}
                    </span>
                  </div>
                  <div className="flex items-center gap-2 shrink-0 tabular-nums">
                    {c.open_deadlines_count > 0 ? (
                      <span className="inline-flex items-center gap-1.5 rounded-full bg-[var(--md-sys-color-error-container)] px-2.5 py-0.5 font-semibold text-[var(--md-sys-color-on-error-container)]">
                        <span>{c.open_deadlines_count} 项未办结</span>
                        {c.next_deadline_date ? (
                          <span className="font-normal opacity-80">{c.next_deadline_date}</span>
                        ) : null}
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1 text-[var(--md-sys-color-on-surface-variant)]">
                        <FolderOpen className="h-3.5 w-3.5" aria-hidden="true" />
                        无未办结期限
                      </span>
                    )}
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      )}

      <ModalDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        title="新建案件"
        maxWidthClass="max-w-3xl"
      >
        <form
          onSubmit={(e: FormEvent) => {
            e.preventDefault();
            createCaseMut.mutate();
          }}
          className="space-y-4"
        >
          {createCaseMut.error && (
            <div role="alert" className="lt-alert-error">
              {(createCaseMut.error as Error).message}
            </div>
          )}

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div className="sm:col-span-2">
              <label htmlFor="nc-title" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                案件名称 *
              </label>
              <input
                id="nc-title"
                type="text"
                required
                autoFocus
                value={caseTitle}
                onChange={(e) => setCaseTitle(e.target.value)}
                className="lt-input"
              />
            </div>

            <div>
              <label htmlFor="nc-category" className="block text-xs font-semibold mb-1">
                案种 *
              </label>
              <MdSelect
                id="nc-category"
                value={caseCategory}
                onChange={(e) => {
                  setCaseCategory(e.target.value as CaseCategory);
                  setSubtype("");
                  setStage("");
                }}
              >
                {(Object.keys(CASE_CATEGORY_META) as CaseCategory[]).map((cat) => (
                  <option key={cat} value={cat}>
                    {CASE_CATEGORY_META[cat].label}
                  </option>
                ))}
              </MdSelect>
            </div>

            <div>
              <label htmlFor="nc-number" className="block text-xs font-semibold mb-1">
                案号
              </label>
              <input
                id="nc-number"
                type="text"
                value={caseNumber}
                onChange={(e) => setCaseNumber(e.target.value)}
                className="lt-input"
              />
            </div>

            <div>
              <label htmlFor="nc-subtype" className="block text-xs font-semibold mb-1">
                程序子类型
              </label>
              {subtypeOptions.length > 0 ? (
                <MdSelect
                  id="nc-subtype"
                  value={resolvedSubtype}
                  onChange={(e) => {
                    setSubtype(e.target.value);
                    setStage("");
                  }}
                >
                  {subtypeOptions.map((st) => (
                    <option key={st} value={st}>
                      {st}
                    </option>
                  ))}
                </MdSelect>
              ) : (
                <input
                  id="nc-subtype"
                  type="text"
                  value={resolvedSubtype}
                  onChange={(e) => setSubtype(e.target.value)}
                  className="lt-input"
                />
              )}
            </div>

            <div>
              <label htmlFor="nc-stage" className="block text-xs font-semibold mb-1">
                当前阶段
              </label>
              {stageOptions.length > 0 ? (
                <MdSelect
                  id="nc-stage"
                  value={stage || stageOptions[0] || ""}
                  onChange={(e) => setStage(e.target.value)}
                >
                  {stageOptions.map((sg) => (
                    <option key={sg} value={sg}>
                      {sg}
                    </option>
                  ))}
                </MdSelect>
              ) : (
                <input
                  id="nc-stage"
                  type="text"
                  value={stage}
                  onChange={(e) => setStage(e.target.value)}
                  className="lt-input"
                />
              )}
            </div>

            <div>
              <label htmlFor="nc-client" className="block text-xs font-semibold mb-1">
                委托人 *
              </label>
              <input
                id="nc-client"
                type="text"
                required
                value={clientName}
                onChange={(e) => setClientName(e.target.value)}
                className="lt-input"
              />
            </div>

            <div>
              <label htmlFor="nc-agency" className="block text-xs font-semibold mb-1">
                承办机关
              </label>
              <input
                id="nc-agency"
                type="text"
                value={handlingAgency}
                onChange={(e) => setHandlingAgency(e.target.value)}
                className="lt-input"
              />
            </div>
          </div>

          <div className="space-y-2">
            <span className="block text-xs font-semibold">可见性</span>
            <MdRadioGroup<CaseVisibility>
              value={visibility}
              onChange={(nextVis) => {
                setVisibility(nextVis);
                if (nextVis === "private") {
                  setSelectedMembers([]);
                }
              }}
              columns={2}
              variant="list"
              ariaLabel="案件可见性"
              options={[
                { value: "team", label: "团队协同", description: "办案组与管理员可见" },
                { value: "private", label: "个人私密", description: "仅本人可见（管理员不可见）" },
              ]}
            />
          </div>

          {caseCategory === "labor_arbitration" && (
            <div className="lt-section-divider">
              <label
                htmlFor="nc-case-side"
                className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
              >
                代理立场
              </label>
              <MdSelect
                id="nc-case-side"
                value={caseSide}
                onChange={(e) => setCaseSide(e.target.value)}
              >
                {LABOR_CASE_SIDE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </MdSelect>
            </div>
          )}

          {caseCategory === "criminal" && (
            <div className="lt-section-divider grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label htmlFor="nc-crime-type" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                  案件情形
                </label>
                <MdSelect
                  id="nc-crime-type"
                  value={crimeType}
                  onChange={(e) => setCrimeType(e.target.value)}
                >
                  {CRIME_TYPE_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </MdSelect>
              </div>
              <div>
                <label htmlFor="nc-charge" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                  涉嫌罪名
                </label>
                <input
                  id="nc-charge"
                  type="text"
                  value={chargeName}
                  onChange={(e) => setChargeName(e.target.value)}
                  className="lt-input"
                />
              </div>
              <div>
                <label htmlFor="nc-custody" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                  羁押状态
                </label>
                <MdSelect
                  id="nc-custody"
                  value={custodyStatus}
                  onChange={(e) => setCustodyStatus(e.target.value)}
                >
                  {CUSTODY_STATUS_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </MdSelect>
              </div>
              <div>
                <label htmlFor="nc-place" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                  羁押看守所
                </label>
                <input
                  id="nc-place"
                  type="text"
                  value={custodyPlace}
                  onChange={(e) => setCustodyPlace(e.target.value)}
                  className="lt-input"
                />
              </div>
            </div>
          )}

          <details className="lt-disclosure" key={createOpen ? "more-open" : "more-closed"}>
            <summary>
              <span>更多信息与成员分配</span>
              <ChevronDown className="h-4 w-4 shrink-0 lt-disclosure-chevron" aria-hidden="true" />
            </summary>

            <div className="lt-disclosure-body space-y-3">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label htmlFor="nc-opponent" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                    利益相对方
                  </label>
                  <input
                    id="nc-opponent"
                    type="text"
                    value={opponentName}
                    onChange={(e) => setOpponentName(e.target.value)}
                    className="lt-input"
                  />
                </div>
                <div>
                  <label htmlFor="nc-client-id" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                    当事人证件后 4 位
                  </label>
                  <input
                    id="nc-client-id"
                    type="text"
                    maxLength={4}
                    value={clientIdLast4}
                    onChange={(e) => setClientIdLast4(e.target.value)}
                    className="lt-input"
                  />
                </div>
              </div>

              <MdCheckbox
                checked={isForeignRelated}
                onChange={setIsForeignRelated}
                label="涉外案件（境内无住所）"
              />

              {visibility === "team" &&
                (usersQuery.data ?? []).filter((u) => u.is_active).length > 0 && (
                  <div className="space-y-1 pt-1">
                    <p className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">办案成员</p>
                    <div className="lt-list">
                      {(usersQuery.data ?? [])
                        .filter((u) => u.is_active)
                        .map((u) => {
                          const chosen = selectedMembers.find((m) => m.user_id === u.id);
                          const isSelf = u.id === user?.id;
                          return (
                            <div
                              key={u.id}
                              className="flex flex-wrap items-center justify-between gap-2 py-2.5 text-xs"
                            >
                              <span className="font-medium text-[var(--md-sys-color-on-surface)]">
                                {u.full_name}
                                {isSelf && (
                                  <span className="ml-1.5 text-[var(--md-sys-color-on-surface-variant)]">
                                    本人
                                  </span>
                                )}
                              </span>
                              <div className="flex items-center gap-1.5">
                                {(["lead", "co"] as CaseMemberRole[]).map((r) => {
                                  const active = chosen?.role_in_case === r;
                                  return (
                                    <button
                                      key={r}
                                      type="button"
                                      aria-pressed={active}
                                      aria-label={`${u.full_name}：${CASE_MEMBER_ROLE_LABELS[r]}`}
                                      onClick={() => toggleMember(u.id, r)}
                                      className={`lt-chip ${active ? "lt-chip-active" : ""}`}
                                    >
                                      {CASE_MEMBER_ROLE_LABELS[r]}
                                    </button>
                                  );
                                })}
                              </div>
                            </div>
                          );
                        })}
                    </div>
                  </div>
                )}
            </div>
          </details>

          <div className="sticky -bottom-5 -mx-6 mt-4 flex justify-end gap-2 border-t border-border/70 bg-[var(--md-sys-color-surface-container-lowest)] px-6 py-3.5">
            <button
              type="button"
              onClick={() => setCreateOpen(false)}
              className="lt-btn-text"
            >
              取消
            </button>
            <button type="submit" disabled={createCaseMut.isPending} className="lt-btn-primary">
              {createCaseMut.isPending ? "创建中..." : "创建案件"}
            </button>
          </div>
        </form>
      </ModalDialog>

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onClose={() => setDeleteTarget(null)}
        onConfirm={() => {
          if (deleteTarget) deleteCaseMut.mutate(deleteTarget.id);
        }}
        loading={deleteCaseMut.isPending}
        title="删除案件"
        description={`确定永久删除案件「${deleteTarget?.case_title ?? ""}」吗？该案件关联的法定期限、日程安排及归档文书将一并清除，不可撤销。`}
        confirmLabel="确认删除"
        tone="danger"
      />

      <ConfirmDialog
        open={batchDeleteConfirmOpen}
        onClose={() => setBatchDeleteConfirmOpen(false)}
        onConfirm={() => {
          if (activeSelectedIds.length > 0) {
            batchDeleteMut.mutate(activeSelectedIds);
          }
        }}
        loading={batchDeleteMut.isPending}
        title="批量删除案件"
        description={`确定永久删除选中的 ${activeSelectedIds.length} 个案件吗？各案件关联的法定期限、日程安排及归档文书将一并清除，不可撤销。`}
        confirmLabel={`确认删除 (${activeSelectedIds.length})`}
        tone="danger"
      />
      </div>
    </div>
  );
}
