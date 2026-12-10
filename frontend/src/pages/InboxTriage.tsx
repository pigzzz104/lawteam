import { useEffect, useId, useMemo, useRef, useState, type FormEvent } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  ArrowRight,
  Ban,
  CheckCircle2,
  ChevronDown,
  Download,
  Eye,
  FileText,
  Inbox,
  KeyRound,
  RotateCcw,
  Search,
  Send,
  Settings2,
  Sparkles,
  Upload,
} from "lucide-react";
import { casesApi, inboxApi, rulesApi } from "@/api/client";
import { ModalDialog } from "@/components/ModalDialog";
import { PageHeader } from "@/components/PageHeader";
import { TriageStatusBadge } from "@/components/StatusBadges";
import { InboxAiSuggestionCard } from "@/components/agent";
import {
  ConfirmDialog,
  MdCheckbox,
  MdFileDropzone,
  MdRadioGroup,
  MdSegmentedButton,
  MdSelect,
  MdSwitch,
} from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import {
  CASE_CATEGORY_META,
  CRIME_TYPE_OPTIONS,
  EVENT_TYPE_PRESETS,
  SERVICE_METHOD_OPTIONS,
  STANDARD_CASE_SUBFOLDERS,
  formatShanghaiDateTime,
  getEventTypeLabel,
  toShanghaiDateTimeLocal,
  toShanghaiIsoWithOffset,
  todayShanghaiIso,
} from "@/lib/domain";
import type {
  AutoTriagePolicy,
  CaseCategory,
  CaseVisibility,
  InboxAdoptAiRequest,
  InboxTriageRead,
} from "@/types/api";

const SMS_PRESETS = [
  {
    label: "法院送达（上海一中院 / 尾号8966）",
    sender: "1069012368",
    content:
      "【上海市第一中级人民法院】张晨你好，请查收（2026）沪01民终6604号案件中你的送达文书。点击链接查阅：https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?qdbh=d912b9c5315f4aafa1662b2e5cbf8fe3&sdbh=2bc0bb21b92f46198b836e138ae23c&sdsin=77b305fb135ee6acca10ab3e138ae23c",
  },
  {
    label: "广州越秀法院（上诉缴费单）",
    sender: "1069012368",
    content:
      "【广州市越秀区人民法院】张晨你好，请查收（2025）粤0104民初27096号案件中你的送达文书（上诉缴费单）。点击链接查阅：https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?qdbh=d872f6c92c934cf1b9008b4600ec761f&sdbh=dbbd740def8d4def8820d463989b1c2d&sdsin=3331de5887a4f94040efd365fef43d9f",
  },
  {
    label: "12309 检察院移送审查起诉",
    sender: "12309",
    content:
      "【12309中国检察网】张律师您好，您辩护的(2026)沪0115刑检108号案件已移送本院审查起诉，可联系案管大厅预约阅卷。",
  },
  {
    label: "公安刑事拘留家属通知",
    sender: "110",
    content:
      "【上海市公安局浦东分局】通知：嫌疑人李某涉嫌职务侵占罪已于2026-11-10被刑事拘留，现羁押于浦东新区看守所。",
  },
  {
    label: "电子发票开具提醒",
    sender: "1069800",
    content:
      "【诺诺发票】您已开具电子发票（价税合计5000.00元），备注：(2026)沪01民终6604号律师费，点击下载：https://nnfp.jss.com.cn/invoice/demo.pdf",
  },
];

type InboxViewTab = "needs_action" | "auto_archived" | "manual_confirmed" | "ignored" | "all";

function addMinutesLocal(isoLocal: string, minutes: number): string {
  const isoWithOffset = toShanghaiIsoWithOffset(isoLocal);
  const parsed = new Date(isoWithOffset);
  if (Number.isNaN(parsed.getTime())) return isoLocal;
  const shifted = new Date(parsed.getTime() + minutes * 60_000);
  return toShanghaiDateTimeLocal(shifted.toISOString());
}

function tabForItem(item: InboxTriageRead): InboxViewTab {
  if (item.status === "pending" || item.status === "manual") return "needs_action";
  if (item.status === "confirmed") return item.auto_archived ? "auto_archived" : "manual_confirmed";
  if (item.status === "ignored") return "ignored";
  return "all";
}

export function InboxTriage() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryIdParam = searchParams.get("id");

  const [viewTab, setViewTab] = useState<InboxViewTab>(queryIdParam ? "all" : "needs_action");
  const [searchKw, setSearchKw] = useState("");
  const [selectedId, setSelectedId] = useState<number | null>(
    queryIdParam ? Number(queryIdParam) : null
  );
  const detailPanelRef = useRef<HTMLDivElement>(null);
  const lastSyncedIdRef = useRef<string | null>(null);

  const [feedback, setFeedback] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [adoptBusyAction, setAdoptBusyAction] = useState<string | null>(null);
  const [simError, setSimError] = useState<string | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [batchIgnoreConfirmOpen, setBatchIgnoreConfirmOpen] = useState(false);
  const [policyOpen, setPolicyOpen] = useState(false);

  // Verification retry inputs
  const [retryPhoneLast4, setRetryPhoneLast4] = useState(user?.phone_last4 || "");
  const [retryIdLast4, setRetryIdLast4] = useState(user?.id_card_last4 || "");
  const [retryCode, setRetryCode] = useState("");

  // Confirm form state
  const [caseMode, setCaseMode] = useState<"existing" | "new">("existing");
  const [caseModeTouched, setCaseModeTouched] = useState(false);
  const [targetCaseId, setTargetCaseId] = useState<string>("");
  const [newCaseTitle, setNewCaseTitle] = useState("");
  const [newCaseNumber, setNewCaseNumber] = useState("");
  const [newCaseCategory, setNewCaseCategory] = useState<CaseCategory>("civil");
  const [newClientName, setNewClientName] = useState("");
  const [newOpponentName, setNewOpponentName] = useState("");
  const [newVisibility, setNewVisibility] = useState<CaseVisibility>("team");
  const [newAgency, setNewAgency] = useState("");
  const [newCrimeType, setNewCrimeType] = useState("一般犯罪");
  const [newChargeName, setNewChargeName] = useState("");

  const [advancedOpen, setAdvancedOpen] = useState(false);
  const advancedPanelId = useId();
  const [fileSubfolder, setFileSubfolder] = useState<string>(STANDARD_CASE_SUBFOLDERS[0]);
  const [newStage, setNewStage] = useState("");
  const [eventType, setEventType] = useState("");
  const [eventDate, setEventDate] = useState(todayShanghaiIso());
  const [serviceMethod, setServiceMethod] = useState("electronic");
  const [authorityDays, setAuthorityDays] = useState("");
  const [createHearing, setCreateHearing] = useState(false);
  const [hearingTitle, setHearingTitle] = useState("");
  const [hearingStart, setHearingStart] = useState(`${todayShanghaiIso()}T09:30`);
  const [hearingEnd, setHearingEnd] = useState(`${todayShanghaiIso()}T11:00`);
  const [hearingLoc, setHearingLoc] = useState("");

  // Simulate SMS modal
  const [simOpen, setSimOpen] = useState(false);
  const [simContent, setSimContent] = useState(SMS_PRESETS[0].content);
  const [simSender, setSimSender] = useState(SMS_PRESETS[0].sender);
  const [simPhoneLast4, setSimPhoneLast4] = useState(user?.phone_last4 || "8966");
  const [simAutoFetch, setSimAutoFetch] = useState(true);

  // Manual upload modal
  const [uploadOpen, setUploadOpen] = useState(false);
  const [uploadType, setUploadType] = useState<"judicial_stage_and_doc" | "invoice_archive">(
    "judicial_stage_and_doc"
  );
  const [uploadCaseId, setUploadCaseId] = useState<string>("");
  const [uploadFiles, setUploadFiles] = useState<File[]>([]);
  const [uploadNotes, setUploadNotes] = useState("");
  const [uploadAutoArchive, setUploadAutoArchive] = useState(true);

  const needsActionQuery = useQuery({
    queryKey: ["inbox", "needs-action"],
    queryFn: async () => {
      const [pending, manual] = await Promise.all([
        inboxApi.list({ status: "pending", limit: 500 }),
        inboxApi.list({ status: "manual", limit: 500 }),
      ]);
      const byId = new Map<number, InboxTriageRead>();
      for (const item of [...pending, ...manual]) {
        byId.set(item.id, item);
      }
      return Array.from(byId.values()).sort((a, b) => b.id - a.id);
    },
  });

  const inboxQuery = useQuery({
    queryKey: ["inbox", "items"],
    queryFn: () => inboxApi.list({ limit: 500 }),
  });

  const casesQuery = useQuery({
    queryKey: ["cases", "all-for-inbox"],
    queryFn: () => casesApi.list(),
  });

  const templatesQuery = useQuery({
    queryKey: ["stage-templates"],
    queryFn: rulesApi.stageTemplates,
  });

  const policiesQuery = useQuery({
    queryKey: ["auto-triage-policies"],
    queryFn: rulesApi.autoTriagePolicies,
    enabled: policyOpen,
  });

  useEffect(() => {
    if (!user) return;
    setRetryPhoneLast4((prev) => prev || user.phone_last4 || "");
    setRetryIdLast4((prev) => prev || user.id_card_last4 || "");
  }, [user]);

  const queryIdNum =
    queryIdParam && /^\d+$/.test(queryIdParam.trim()) ? Number(queryIdParam.trim()) : null;
  const listsSettled = !inboxQuery.isLoading && !needsActionQuery.isLoading;
  const hasQueryIdInLists =
    queryIdNum !== null &&
    ((needsActionQuery.data ?? []).some((it) => it.id === queryIdNum) ||
      (inboxQuery.data ?? []).some((it) => it.id === queryIdNum));

  const deepLinkQuery = useQuery({
    queryKey: ["inbox", "item", queryIdNum],
    queryFn: () => inboxApi.get(queryIdNum!),
    enabled: queryIdNum !== null && listsSettled && !hasQueryIdInLists,
    retry: false,
  });

  const needsActionItems = useMemo(() => {
    const byId = new Map<number, InboxTriageRead>();
    for (const item of needsActionQuery.data ?? []) {
      byId.set(item.id, item);
    }
    const extra = deepLinkQuery.data;
    if (extra && (extra.status === "pending" || extra.status === "manual") && !byId.has(extra.id)) {
      byId.set(extra.id, extra);
    }
    return Array.from(byId.values()).sort((a, b) => b.id - a.id);
  }, [needsActionQuery.data, deepLinkQuery.data]);

  const allItems = useMemo(() => {
    const byId = new Map<number, InboxTriageRead>();
    for (const item of inboxQuery.data ?? []) {
      byId.set(item.id, item);
    }
    for (const item of needsActionItems) {
      if (!byId.has(item.id)) {
        byId.set(item.id, item);
      }
    }
    if (deepLinkQuery.data && !byId.has(deepLinkQuery.data.id)) {
      byId.set(deepLinkQuery.data.id, deepLinkQuery.data);
    }
    return Array.from(byId.values()).sort((a, b) => b.id - a.id);
  }, [inboxQuery.data, needsActionItems, deepLinkQuery.data]);

  // Deep-link sync `/inbox?id=123` only once per URL param change (so 30s refetches never snap viewTab back)
  useEffect(() => {
    if (!queryIdParam) {
      lastSyncedIdRef.current = null;
      return;
    }
    if (lastSyncedIdRef.current === queryIdParam) return;
    if (!listsSettled) return;
    const idNum = Number(queryIdParam);
    if (!Number.isFinite(idNum)) return;
    const match = allItems.find((it) => it.id === idNum);
    if (!match && deepLinkQuery.isLoading) return;
    lastSyncedIdRef.current = queryIdParam;
    setSelectedId(idNum);
    if (match) {
      setViewTab(tabForItem(match));
    } else {
      setViewTab("all");
    }
  }, [queryIdParam, listsSettled, allItems, deepLinkQuery.isLoading]);

  const counts = useMemo(() => {
    let autoArchived = 0;
    let manualConfirmed = 0;
    let ignored = 0;
    for (const it of allItems) {
      if (it.status === "confirmed") {
        if (it.auto_archived) autoArchived += 1;
        else manualConfirmed += 1;
      } else if (it.status === "ignored") {
        ignored += 1;
      }
    }
    return {
      needsAction: needsActionItems.length,
      autoArchived,
      manualConfirmed,
      ignored,
      all: allItems.length,
    };
  }, [allItems, needsActionItems.length]);

  const items = useMemo(() => {
    const kw = searchKw.trim().toLowerCase();
    const source = viewTab === "needs_action" ? needsActionItems : allItems;
    return source.filter((it) => {
      if (viewTab === "auto_archived" && !(it.status === "confirmed" && it.auto_archived)) {
        return false;
      }
      if (viewTab === "manual_confirmed" && !(it.status === "confirmed" && !it.auto_archived)) {
        return false;
      }
      if (viewTab === "ignored" && it.status !== "ignored") {
        return false;
      }
      if (!kw) return true;
      const p = it.extracted_payload || {};
      const haystack = [
        String(p.case_number || ""),
        String(p.doc_title_hint || ""),
        String(p.agency || ""),
        it.matched_case_title || "",
        it.matched_case_number || "",
        it.sms_content || "",
        it.sms_sender || "",
        it.triage_reason || "",
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(kw);
    });
  }, [allItems, needsActionItems, viewTab, searchKw]);

  const selectedItem: InboxTriageRead | undefined =
    items.find((i) => i.id === selectedId) ?? items[0];

  const syncPayloadKey = selectedItem
    ? `${selectedItem.id}:${selectedItem.status}:${selectedItem.matched_case_id ?? ""}:${selectedItem.downloaded_files.length}:${String(selectedItem.extracted_payload?.case_number || "")}:${String(selectedItem.extracted_payload?.case_category_guess || "")}:${String(selectedItem.extracted_payload?.doc_title_hint || "")}:${String(selectedItem.extracted_payload?.agency || "")}:${String(selectedItem.extracted_payload?.client_hint || "")}:${String(selectedItem.extracted_payload?.client_name_guess || "")}:${String(selectedItem.extracted_payload?.opponent_name || "")}:${String(selectedItem.extracted_payload?.charge_name || "")}:${String(selectedItem.extracted_payload?.event_type_guess || "")}:${String(selectedItem.extracted_payload?.hearing_time || "")}:${String(selectedItem.extracted_payload?.hearing_location || "")}`
    : "";

  useEffect(() => {
    if (!selectedItem) return;
    const p = selectedItem.extracted_payload || {};
    const parsedClient = (p.client_hint as string) || (p.client_name_guess as string) || "";
    const parsedOpponent = (p.opponent_name as string) || "";
    const parsedCharge = (p.charge_name as string) || "";
    const parsedCause = (p.cause_of_action as string) || "";
    setCaseModeTouched(false);
    if (selectedItem.matched_case_id) {
      setCaseMode("existing");
      setTargetCaseId(String(selectedItem.matched_case_id));
    } else {
      setCaseMode((casesQuery.data?.length ?? 0) > 0 ? "existing" : "new");
      setTargetCaseId("");
    }
    setNewCaseNumber((p.case_number as string) || "");
    setNewCaseTitle(
      (p.case_number as string)
        ? `${p.case_number} 新建协同案件`
        : parsedClient && parsedCharge
          ? `${parsedClient}涉嫌${parsedCharge}`
          : parsedCause || parsedClient || (p.doc_title_hint as string) || "短信导入新案件"
    );
    setNewCaseCategory((p.case_category_guess as CaseCategory) || "civil");
    setNewVisibility("team");
    setNewClientName(parsedClient || "待补充委托人");
    setNewOpponentName(parsedOpponent);
    setNewAgency(
      selectedItem.item_type === "invoice_archive"
        ? ""
        : (p.agency as string) || (p.court_or_agency as string) || ""
    );
    setNewCrimeType((p.crime_type as string) || "一般犯罪");
    setNewChargeName(parsedCharge);
    setFileSubfolder(
      selectedItem.item_type === "invoice_archive" ? "05_财务与发票" : "01_司法与程序文书"
    );
    setNewStage((p.suggested_stage as string) || (p.stage_suggestion as string) || "");
    const evGuess = (p.event_type_guess as string) || "";
    setEventType(evGuess);
    setAdvancedOpen(selectedItem.item_type !== "invoice_archive" && !evGuess);
    setEventDate(
      typeof p.event_date === "string" && /^\d{4}-\d{2}-\d{2}/.test(p.event_date)
        ? p.event_date.slice(0, 10)
        : todayShanghaiIso()
    );
    setServiceMethod("electronic");
    setAuthorityDays(p.authority_specified_days ? String(p.authority_specified_days) : "");
    setRetryCode("");
    setCreateHearing(Boolean(p.hearing_time));
    if (typeof p.hearing_time === "string") {
      const startLocal = toShanghaiDateTimeLocal(p.hearing_time) || `${todayShanghaiIso()}T09:30`;
      setHearingStart(startLocal);
      setHearingEnd(addMinutesLocal(startLocal, 90));
      setHearingTitle(`${(p.case_number as string) || ""} 开庭审理`.trim());
      setHearingLoc((p.hearing_location as string) || "");
    } else {
      setHearingStart(`${todayShanghaiIso()}T09:30`);
      setHearingEnd(`${todayShanghaiIso()}T11:00`);
      setHearingTitle("");
      setHearingLoc("");
    }
  }, [syncPayloadKey]); // eslint-disable-line react-hooks/exhaustive-deps

  // Resolve async casesQuery race so default caseMode updates if user hasn't manually toggled
  useEffect(() => {
    if (!selectedItem || caseModeTouched || selectedItem.matched_case_id) return;
    if (!casesQuery.isSuccess) return;
    setCaseMode((casesQuery.data?.length ?? 0) > 0 ? "existing" : "new");
  }, [casesQuery.isSuccess, casesQuery.data?.length, selectedItem, caseModeTouched]);

  const refreshInbox = () => {
    queryClient.invalidateQueries({ queryKey: ["inbox"] });
    queryClient.invalidateQueries({ queryKey: ["cases"] });
    queryClient.invalidateQueries({ queryKey: ["case-detail"] });
    queryClient.invalidateQueries({ queryKey: ["case-schedules"] });
    queryClient.invalidateQueries({ queryKey: ["case-audit-logs"] });
    queryClient.invalidateQueries({ queryKey: ["calendar"] });
  };

  const retryMut = useMutation({
    mutationFn: () => {
      if (!selectedItem) throw new Error("未选中条目");
      return inboxApi.retryFetch(selectedItem.id, {
        phone_last4: retryPhoneLast4.trim() || null,
        id_card_last4: retryIdLast4.trim() || null,
        extraction_code: retryCode.trim() || null,
        confirm_sign: true,
      });
    },
    onSuccess: (updated) => {
      refreshInbox();
      setErrorMsg(null);
      setFeedback(
        updated.status === "pending"
          ? `取回成功，已获取 ${updated.downloaded_files.length} 份文书`
          : updated.status === "confirmed"
            ? "验证取回后已自动归档"
            : `重试完成：${updated.error_or_manual_reason || updated.triage_reason || "请继续确认"}`
      );
    },
    onError: (err: Error) => {
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  const confirmMut = useMutation({
    mutationFn: () => {
      if (!selectedItem) throw new Error("未选中条目");
      if (createHearing) {
        const startIso = toShanghaiIsoWithOffset(hearingStart);
        const endIso = toShanghaiIsoWithOffset(hearingEnd);
        const startMs = new Date(startIso).getTime();
        const endMs = new Date(endIso).getTime();
        if (Number.isNaN(startMs) || Number.isNaN(endMs) || endMs <= startMs) {
          throw new Error("开庭结束时间必须晚于开始时间");
        }
      }
      return inboxApi.confirm(selectedItem.id, {
        case_id: caseMode === "existing" && targetCaseId ? Number(targetCaseId) : null,
        create_case:
          caseMode === "new"
            ? {
                case_title: newCaseTitle.trim(),
                case_number: newCaseNumber.trim() || null,
                case_category: newCaseCategory,
                visibility: newVisibility,
                client_name: newClientName.trim() || "待补充委托人",
                opponent_name: newOpponentName.trim() || null,
                handling_agency: newAgency.trim() || null,
                ...(newCaseCategory === "criminal"
                  ? {
                      crime_type: newCrimeType,
                      charge_name: newChargeName.trim() || null,
                    }
                  : {}),
              }
            : null,
        event_type: eventType.trim() || null,
        event_date: eventType.trim() ? eventDate : null,
        service_method: serviceMethod,
        authority_specified_days: authorityDays ? Number(authorityDays) : null,
        new_stage: newStage.trim() || null,
        file_subfolder: fileSubfolder,
        create_hearing: createHearing
          ? {
              category: "hearing",
              title: hearingTitle.trim() || "开庭审理",
              start_time: toShanghaiIsoWithOffset(hearingStart),
              end_time: toShanghaiIsoWithOffset(hearingEnd),
              location: hearingLoc.trim() || null,
              risk_level: "high",
            }
          : null,
      });
    },
    onSuccess: (res) => {
      refreshInbox();
      setErrorMsg(null);
      setFeedback(
        `入案确认成功！归档 ${res.archived_documents.length} 份文件，派生 ${res.generated_deadline_count} 条期限`
      );
    },
    onError: (err: Error) => {
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  const adoptAiMut = useMutation({
    mutationFn: ({ triageId, req }: { triageId: number; req: InboxAdoptAiRequest }) =>
      inboxApi.adoptAi(triageId, req),
    onMutate: ({ req }) => {
      const key =
        req.action === "select_candidate_case" && req.case_id
          ? `select_candidate_case:${req.case_id}`
          : req.action === "create_custom_deadline" && req.hint_index !== undefined
            ? `create_custom_deadline:${req.hint_index}`
            : req.action;
      setAdoptBusyAction(key);
    },
    onSuccess: (res, { req }) => {
      setAdoptBusyAction(null);
      if (req.action === "select_candidate_case" && req.case_id) {
        setCaseModeTouched(true);
        setCaseMode("existing");
        setTargetCaseId(String(req.case_id));
      }
      refreshInbox();
      setErrorMsg(null);
      setFeedback(res.message || "已采纳智能补全建议");
    },
    onError: (err: Error) => {
      setAdoptBusyAction(null);
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  const ignoreMut = useMutation({
    mutationFn: (id: number) => inboxApi.ignore(id),
    onSuccess: () => {
      refreshInbox();
      setErrorMsg(null);
      setFeedback("已忽略该条短信记录");
    },
    onError: (err: Error) => {
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  const reopenMut = useMutation({
    mutationFn: (id: number) => inboxApi.reopen(id),
    onSuccess: (reopened) => {
      refreshInbox();
      setErrorMsg(null);
      lastSyncedIdRef.current = String(reopened.id);
      setViewTab("needs_action");
      setSelectedId(reopened.id);
      setSearchParams({ id: String(reopened.id) }, { replace: true });
      setFeedback(`已恢复 #${reopened.id} 到待处理队列`);
    },
    onError: (err: Error) => {
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  const batchIgnoreMut = useMutation({
    mutationFn: (ids: number[]) => inboxApi.batchIgnore(ids),
    onSuccess: (res) => {
      refreshInbox();
      setBatchIgnoreConfirmOpen(false);
      setErrorMsg(null);
      setFeedback(`已批量忽略 ${res.ignored_count} 条待处理记录`);
    },
    onError: (err: Error) => {
      setBatchIgnoreConfirmOpen(false);
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  const simulateMut = useMutation({
    mutationFn: () =>
      inboxApi.simulate({
        content: simContent,
        sender: simSender,
        auto_fetch: simAutoFetch,
        phone_last4: simPhoneLast4.trim() || null,
        confirm_sign: true,
      }),
    onSuccess: (created) => {
      refreshInbox();
      setSimOpen(false);
      setSimError(null);
      lastSyncedIdRef.current = String(created.id);
      setSelectedId(created.id);
      setSearchParams({ id: String(created.id) }, { replace: true });
      setViewTab(tabForItem(created));
      if (created.status === "confirmed" && created.auto_archived) {
        setFeedback(`已自动归档 #${created.id}：${created.triage_reason || "命中规则并自动入案"}`);
      } else if (created.status === "ignored") {
        setFeedback(`非涉案短信 #${created.id} 已自动忽略`);
      } else {
        setFeedback(`已接入并转待处理 #${created.id}：${created.triage_reason || "请确认入案"}`);
      }
    },
    onError: (err: Error) => setSimError(err.message),
  });

  const manualUploadMut = useMutation({
    mutationFn: () =>
      inboxApi.manualUpload({
        files: uploadFiles,
        item_type: uploadType,
        case_id: uploadCaseId ? Number(uploadCaseId) : null,
        notes: uploadNotes.trim() || undefined,
        auto_archive: uploadAutoArchive,
      }),
    onSuccess: (created) => {
      refreshInbox();
      setUploadOpen(false);
      setUploadError(null);
      setUploadFiles([]);
      setUploadCaseId("");
      setUploadNotes("");
      lastSyncedIdRef.current = String(created.id);
      setSelectedId(created.id);
      setSearchParams({ id: String(created.id) }, { replace: true });
      setViewTab(tabForItem(created));
      if (created.status === "confirmed" && created.auto_archived) {
        setFeedback(`上传文件已自动归档 #${created.id}：${created.triage_reason || "已入案"}`);
      } else {
        setFeedback(`已上传并解析文件，请确认入案 #${created.id}`);
      }
    },
    onError: (err: Error) => setUploadError(err.message),
  });

  const updatePolicyMut = useMutation({
    mutationFn: ({ key, mode }: { key: string; mode: "auto_archive" | "require_confirm" }) =>
      rulesApi.updateAutoTriagePolicy(key, mode),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["auto-triage-policies"] });
    },
    onError: (err: Error) => {
      setErrorMsg(err.message);
    },
  });

  const sortedCases = useMemo(() => {
    const list = casesQuery.data ?? [];
    return [...list].sort((a, b) => Number(a.is_archived) - Number(b.is_archived));
  }, [casesQuery.data]);

  // Match stageSuggestions with selected case's category + procedure_subtype
  const existingSelectedCase = useMemo(
    () => sortedCases.find((c) => String(c.id) === targetCaseId),
    [sortedCases, targetCaseId]
  );
  const effectiveCategory: CaseCategory =
    caseMode === "existing" && existingSelectedCase
      ? existingSelectedCase.case_category
      : newCaseCategory;
  const effectiveSubtype =
    caseMode === "existing" && existingSelectedCase ? existingSelectedCase.procedure_subtype : undefined;

  const stageSuggestions = useMemo(() => {
    const catTpl = templatesQuery.data?.categories?.[effectiveCategory];
    if (!catTpl) return [];
    if (effectiveSubtype && catTpl.subtypes?.[effectiveSubtype]) {
      return catTpl.subtypes[effectiveSubtype];
    }
    return catTpl.stages ?? [];
  }, [templatesQuery.data, effectiveCategory, effectiveSubtype]);

  const filteredEventPresets = useMemo(() => {
    const matching = EVENT_TYPE_PRESETS.filter(
      (p) => !p.categories || p.categories.includes(effectiveCategory)
    );
    return matching.length > 0 ? matching : EVENT_TYPE_PRESETS;
  }, [effectiveCategory]);

  const ambiguousCandidateIds = Array.isArray(selectedItem?.extracted_payload?.ambiguous_case_ids)
    ? (selectedItem?.extracted_payload?.ambiguous_case_ids as number[])
    : [];
  const ambiguousCases = sortedCases.filter((c) => ambiguousCandidateIds.includes(c.id));
  const needsActionIds = items
    .filter((it) => it.status === "pending" || it.status === "manual")
    .map((it) => it.id);

  const selectedPayload = selectedItem?.extracted_payload || {};
  const isAutoCreatedCase = Boolean(selectedPayload.auto_created_case);
  const rawRelatedHint = selectedPayload.related_case_hint;
  const relatedCaseHintObj =
    rawRelatedHint &&
    typeof rawRelatedHint === "object" &&
    !Array.isArray(rawRelatedHint) &&
    typeof (rawRelatedHint as { case_id?: unknown }).case_id === "number"
      ? (rawRelatedHint as {
          case_id: number;
          case_title?: string;
          case_number?: string | null;
          procedure_subtype?: string | null;
        })
      : null;
  const relatedCaseHintText =
    typeof rawRelatedHint === "string" && rawRelatedHint.trim() ? rawRelatedHint.trim() : null;

  return (
    <div>
      <PageHeader
        title="收件箱"
        actions={
          <>
            <button
              type="button"
              onClick={() => {
                setSimError(null);
                setSimOpen(true);
              }}
              className="lt-btn-secondary"
            >
              <Sparkles className="h-4 w-4" aria-hidden="true" />
              <span>模拟短信</span>
            </button>
            <button
              type="button"
              onClick={() => setPolicyOpen(true)}
              className="lt-btn-secondary"
            >
              <Settings2 className="h-4 w-4" aria-hidden="true" />
              <span>自动规则</span>
            </button>
            <button
              type="button"
              onClick={() => {
                setUploadError(null);
                setUploadOpen(true);
              }}
              className="lt-btn-primary"
            >
              <Upload className="h-4 w-4" aria-hidden="true" />
              <span>上传文件</span>
            </button>
          </>
        }
      />

      <div className="lt-page-body">

      {/* Status Filter Tabs & Search */}
      <div className="lt-card p-3.5 sm:px-4 flex flex-col sm:flex-row sm:flex-wrap sm:items-center sm:justify-between gap-3">
        <div className="-mx-1 px-1 sm:mx-0 sm:px-0 overflow-x-auto [scrollbar-width:none]">
          <MdSegmentedButton<InboxViewTab>
            mode="tabs"
            value={viewTab}
            onChange={(nextTab) => {
              setViewTab(nextTab);
              if (queryIdParam) {
                lastSyncedIdRef.current = null;
                setSearchParams({}, { replace: true });
              }
            }}
            ariaLabel="收件箱状态筛选"
            className="w-max max-w-none sm:w-auto sm:max-w-full"
            options={[
              { value: "needs_action", label: "待处理", count: counts.needsAction },
              { value: "auto_archived", label: "自动归档", count: counts.autoArchived },
              { value: "manual_confirmed", label: "人工归档", count: counts.manualConfirmed },
              { value: "ignored", label: "已忽略", count: counts.ignored },
              { value: "all", label: "全部", count: counts.all },
            ]}
          />
        </div>

        <div className="flex flex-wrap items-center gap-2 w-full sm:w-auto">
          <div className="relative flex-1 sm:flex-initial">
            <Search
              aria-hidden="true"
              className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--md-sys-color-on-surface-variant)]"
            />
            <input
              type="search"
              value={searchKw}
              onChange={(e) => setSearchKw(e.target.value)}
              placeholder="搜索案号、文书或短信"
              aria-label="搜索收件箱"
              className="lt-input pl-8 py-1.5 w-full sm:w-56"
            />
          </div>

          {viewTab === "needs_action" && needsActionIds.length > 1 && (
            <button
              type="button"
              disabled={batchIgnoreMut.isPending}
              onClick={() => setBatchIgnoreConfirmOpen(true)}
              className="lt-btn-secondary lt-btn-sm"
            >
              <Ban className="h-3.5 w-3.5" aria-hidden="true" />
              <span className="tabular-nums">批量忽略 ({needsActionIds.length})</span>
            </button>
          )}
        </div>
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

      {inboxQuery.isLoading || needsActionQuery.isLoading || deepLinkQuery.isLoading ? (
        <div className="lt-card p-12 text-center text-sm text-[var(--md-sys-color-on-surface-variant)]">
          正在加载收件箱...
        </div>
      ) : (viewTab === "needs_action"
          ? needsActionQuery.isError
          : inboxQuery.isError && needsActionQuery.isError) ? (
        <div role="alert" className="lt-alert-error flex items-center justify-between gap-3">
          <span>收件箱加载失败，请重试。</span>
          <button
            type="button"
            onClick={() => {
              void needsActionQuery.refetch();
              void inboxQuery.refetch();
            }}
            className="lt-btn-secondary lt-btn-sm"
          >
            重新加载
          </button>
        </div>
      ) : items.length === 0 ? (
        <div className="lt-card flex flex-col items-center justify-center gap-3 px-6 py-12 text-center">
          <Inbox className="h-7 w-7 text-[var(--md-sys-color-on-surface-variant)]" aria-hidden="true" />
          <p className="text-sm font-medium text-[var(--md-sys-color-on-surface-variant)]">
            {viewTab === "needs_action" ? "当前没有待处理的短信或文书" : "当前分类下暂无记录"}
          </p>
        </div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
          {/* Left Queue */}
          <div className="lg:col-span-5 space-y-2.5">
            {items.map((item) => {
              const p = item.extracted_payload || {};
              const active = selectedItem?.id === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  aria-current={active ? "true" : undefined}
                  onClick={() => {
                    lastSyncedIdRef.current = String(item.id);
                    setSelectedId(item.id);
                    setSearchParams({ id: String(item.id) }, { replace: true });
                    if (window.innerWidth < 1024) {
                      window.setTimeout(() => {
                        detailPanelRef.current?.scrollIntoView({
                          behavior: "smooth",
                          block: "nearest",
                        });
                      }, 60);
                    }
                  }}
                  className={`w-full text-left rounded-[var(--md-sys-shape-corner-lg)] border p-4 transition-[border-color,background-color,box-shadow] space-y-2 ${
                    active
                      ? "border-[var(--md-sys-color-primary)] bg-primary-container/55 shadow-sm ring-1 ring-primary/25"
                      : "border-border/80 bg-[var(--md-sys-color-surface-container-lowest)] hover:border-outline/50 hover:bg-[var(--md-sys-color-surface-container-low)]"
                  }`}
                >
                  <span className="flex items-center justify-between gap-2">
                    <span className="flex items-center gap-2 flex-wrap">
                      <TriageStatusBadge status={item.status} />
                      {item.auto_archived && (
                        <span className="text-xs font-medium text-[var(--md-sys-color-tertiary)]">
                          自动归档
                        </span>
                      )}
                      {Boolean(p.auto_created_case) && (
                        <span className="text-xs font-medium text-[var(--md-sys-color-primary)]">
                          自动建案
                        </span>
                      )}
                    </span>
                    <span className="text-xs text-[var(--md-sys-color-on-surface-variant)] tabular-nums shrink-0">
                      {formatShanghaiDateTime(item.created_at)}
                    </span>
                  </span>
                  <span className="block text-sm font-semibold text-[var(--md-sys-color-on-surface)] tabular-nums">
                    {(p.case_number as string) ||
                      (p.doc_title_hint as string) ||
                      (p.client_hint && p.charge_name
                        ? `${String(p.client_hint)}涉嫌${String(p.charge_name)}`
                        : "") ||
                      (p.event_type_guess ? getEventTypeLabel(String(p.event_type_guess)) : "") ||
                      (item.item_type === "invoice_archive" ? "电子发票归档" : `待确认事项 #${item.id}`)}
                  </span>
                  <span className="block text-xs text-[var(--md-sys-color-on-surface-variant)] line-clamp-2">
                    {item.sms_content || (p.notes as string) || "手动上传文档"}
                  </span>
                  {item.triage_reason && (
                    <span className="block text-xs text-[var(--md-sys-color-on-warning-container)] line-clamp-1">
                      {item.triage_reason}
                    </span>
                  )}
                  <span className="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-[var(--md-sys-color-on-surface-variant)]">
                    <span>{item.owner_name}</span>
                    {item.matched_case_title && (
                      <>
                        <span aria-hidden="true" className="lt-vsep" />
                        <span className="font-medium text-[var(--md-sys-color-primary)] truncate max-w-[180px]">
                          {item.matched_case_title}
                        </span>
                      </>
                    )}
                    {item.downloaded_files.length > 0 && (
                      <>
                        <span aria-hidden="true" className="lt-vsep" />
                        <span className="tabular-nums">
                          {item.downloaded_files.length} 份附件
                        </span>
                      </>
                    )}
                  </span>
                </button>
              );
            })}
          </div>

          {/* Right Detail & Confirm */}
          {selectedItem && (
            <div ref={detailPanelRef} className="lg:col-span-7 lt-card p-6 space-y-5">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="flex items-start gap-3 min-w-0">
                  <span className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-[var(--md-sys-color-primary-container)] text-[var(--md-sys-color-on-primary-container)] mt-0.5">
                    <Inbox className="h-4 w-4" aria-hidden="true" />
                  </span>
                  <div className="min-w-0">
                    <h2 className="text-base font-semibold text-[var(--md-sys-color-on-surface)] break-words tabular-nums">
                      {(selectedPayload.case_number as string) ||
                        (selectedPayload.doc_title_hint as string) ||
                        (selectedPayload.client_hint && selectedPayload.charge_name
                          ? `${String(selectedPayload.client_hint)}涉嫌${String(selectedPayload.charge_name)}`
                          : "") ||
                        (selectedPayload.event_type_guess
                          ? getEventTypeLabel(String(selectedPayload.event_type_guess))
                          : "") ||
                        (selectedItem.item_type === "invoice_archive" ? "电子发票归档" : "待确认事项")}
                    </h2>
                    <div className="mt-1.5 flex flex-wrap items-center gap-2">
                      <TriageStatusBadge status={selectedItem.status} />
                      {selectedItem.auto_archived && (
                        <span className="text-xs font-medium text-[var(--md-sys-color-tertiary)]">
                          规则自动归档
                        </span>
                      )}
                      {isAutoCreatedCase && (
                        <span className="text-xs font-medium text-[var(--md-sys-color-primary)]">
                          已自动建案
                        </span>
                      )}
                      <span className="inline-flex items-center gap-2 text-xs text-[var(--md-sys-color-on-surface-variant)] tabular-nums">
                        <span>#{selectedItem.id}</span>
                        <span aria-hidden="true" className="lt-vsep" />
                        <span>{selectedItem.sms_sender || "手动上传"}</span>
                      </span>
                    </div>
                  </div>
                </div>
                {selectedItem.status !== "confirmed" && selectedItem.status !== "ignored" && (
                  <button
                    type="button"
                    disabled={ignoreMut.isPending}
                    onClick={() => ignoreMut.mutate(selectedItem.id)}
                    className="lt-btn-secondary lt-btn-sm"
                  >
                    <Ban className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>忽略</span>
                  </button>
                )}
              </div>

              {selectedItem.triage_reason &&
                (selectedItem.status === "pending" || selectedItem.status === "manual") && (
                  <div className="lt-alert-warning text-xs flex items-start gap-2">
                    <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" aria-hidden="true" />
                    <span>{selectedItem.triage_reason}</span>
                  </div>
                )}

              {(relatedCaseHintObj || relatedCaseHintText) && (
                <div className="rounded-[var(--md-sys-shape-corner-md)] border border-primary/25 bg-primary-container/40 px-3.5 py-2.5 text-xs text-[var(--md-sys-color-on-primary-container)] flex flex-wrap items-center justify-between gap-2">
                  {relatedCaseHintObj ? (
                    <>
                      <span>
                        同委托人关联在办案卷：
                        <strong className="font-semibold">
                          {relatedCaseHintObj.case_title || `案件#${relatedCaseHintObj.case_id}`}
                        </strong>
                        {relatedCaseHintObj.procedure_subtype ? `（${relatedCaseHintObj.procedure_subtype}）` : ""}
                        {relatedCaseHintObj.case_number ? ` · ${relatedCaseHintObj.case_number}` : ""}
                      </span>
                      <Link
                        to={`/cases/${relatedCaseHintObj.case_id}`}
                        className="inline-flex items-center gap-1 font-semibold underline underline-offset-2 hover:opacity-80"
                      >
                        <span>查看关联案卷</span>
                        <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
                      </Link>
                    </>
                  ) : (
                    <span>{relatedCaseHintText}</span>
                  )}
                </div>
              )}

              {(() => {
                const liftNotice =
                  selectedPayload.preservation_lift_notice &&
                  typeof selectedPayload.preservation_lift_notice === "object"
                    ? (selectedPayload.preservation_lift_notice as { message?: string })
                    : null;
                if (!liftNotice?.message) return null;
                return (
                  <div className="lt-alert-warning text-xs flex items-start gap-2">
                    <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" aria-hidden="true" />
                    <span>{liftNotice.message}</span>
                  </div>
                );
              })()}

              {selectedItem.sms_content && (
                <div className="border-l-2 border-border pl-3.5 py-0.5">
                  <p className="text-[13px] text-[var(--md-sys-color-on-surface)] whitespace-pre-wrap break-all leading-relaxed">
                    {selectedItem.sms_content}
                  </p>
                </div>
              )}

              {(() => {
                const parsedCaseNo = typeof selectedPayload.case_number === "string" ? selectedPayload.case_number : "";
                const parsedAgency =
                  selectedItem.item_type !== "invoice_archive" && typeof selectedPayload.agency === "string"
                    ? selectedPayload.agency
                    : "";
                const parsedEventLabel =
                  typeof selectedPayload.event_type_guess === "string" && selectedPayload.event_type_guess
                    ? getEventTypeLabel(selectedPayload.event_type_guess)
                    : "";
                const parsedDocTitle = typeof selectedPayload.doc_title_hint === "string" ? selectedPayload.doc_title_hint : "";
                const parsedClient =
                  (typeof selectedPayload.client_hint === "string" && selectedPayload.client_hint) ||
                  (typeof selectedPayload.client_name_guess === "string" && selectedPayload.client_name_guess) ||
                  "";
                const parsedOpponent =
                  typeof selectedPayload.opponent_name === "string" ? selectedPayload.opponent_name : "";
                const parsedCharge = typeof selectedPayload.charge_name === "string" ? selectedPayload.charge_name : "";
                const parsedEventDate = typeof selectedPayload.event_date === "string" ? selectedPayload.event_date : "";
                const parsedHearingTime = typeof selectedPayload.hearing_time === "string" ? selectedPayload.hearing_time : "";
                const parsedHearingLoc = typeof selectedPayload.hearing_location === "string" ? selectedPayload.hearing_location : "";
                const parsedReason = typeof selectedPayload.summons_reason === "string" ? selectedPayload.summons_reason : "";
                const parsedCause = typeof selectedPayload.cause_of_action === "string" ? selectedPayload.cause_of_action : "";
                const parsedJudge = typeof selectedPayload.judge_name === "string" ? selectedPayload.judge_name : "";
                const invMeta =
                  selectedPayload.invoice_meta && typeof selectedPayload.invoice_meta === "object"
                    ? (selectedPayload.invoice_meta as Record<string, unknown>)
                    : null;
                const invAmount = typeof invMeta?.total_amount === "string" ? invMeta.total_amount : "";
                const invItem = typeof invMeta?.item_name === "string" ? invMeta.item_name : "";
                const invBuyer = typeof invMeta?.buyer_name === "string" ? invMeta.buyer_name : "";
                const invNo = typeof invMeta?.invoice_number === "string" ? invMeta.invoice_number : "";
                const invRemark = typeof invMeta?.remark === "string" ? invMeta.remark : "";
                const facts = [
                  parsedCaseNo ? { label: "案号", value: parsedCaseNo } : null,
                  parsedAgency ? { label: "办案机构", value: parsedAgency } : null,
                  parsedDocTitle ? { label: "文书类型", value: parsedDocTitle } : null,
                  parsedEventLabel && parsedEventLabel !== parsedDocTitle ? { label: "程序节点", value: parsedEventLabel } : null,
                  parsedClient ? { label: "委托人", value: parsedClient } : null,
                  parsedOpponent ? { label: "利益相对方", value: parsedOpponent } : null,
                  parsedCharge ? { label: "涉嫌罪名", value: parsedCharge } : null,
                  parsedEventDate && selectedItem.item_type !== "invoice_archive"
                    ? { label: "送达/发生日", value: parsedEventDate }
                    : null,
                  parsedHearingTime ? { label: "应到时间", value: formatShanghaiDateTime(parsedHearingTime) } : null,
                  parsedHearingLoc ? { label: "开庭地点", value: parsedHearingLoc } : null,
                  parsedReason ? { label: "传唤事由", value: parsedReason } : null,
                  parsedCause ? { label: "案由", value: parsedCause } : null,
                  parsedJudge ? { label: "承办法官", value: parsedJudge } : null,
                  invAmount ? { label: "价税合计", value: `¥${invAmount}` } : null,
                  invItem ? { label: "项目名称", value: invItem } : null,
                  invBuyer ? { label: "购买方", value: invBuyer } : null,
                  invNo ? { label: "发票号码", value: invNo } : null,
                  invRemark ? { label: "发票备注", value: invRemark } : null,
                ].filter((x): x is { label: string; value: string } => x !== null);
                if (facts.length === 0) return null;
                return (
                  <dl className="lt-section-divider grid grid-cols-1 sm:grid-cols-2 gap-x-6 gap-y-2.5 text-xs">
                    {facts.map((f) => (
                      <div key={f.label} className="flex items-baseline gap-2 min-w-0">
                        <dt className="shrink-0 text-[var(--md-sys-color-on-surface-variant)]">{f.label}</dt>
                        <dd className="min-w-0 break-words font-medium text-[var(--md-sys-color-on-surface)] tabular-nums">{f.value}</dd>
                      </div>
                    ))}
                  </dl>
                );
              })()}

              {selectedItem.status !== "ignored" && (
                <InboxAiSuggestionCard
                  key={selectedItem.id}
                  enrichment={selectedItem.ai_enrichment}
                  selectedCaseId={targetCaseId}
                  busyAction={adoptBusyAction}
                  disabled={selectedItem.status === "confirmed"}
                  onAdopt={(req) =>
                    adoptAiMut.mutate({ triageId: selectedItem.id, req })
                  }
                />
              )}

              {selectedItem.error_or_manual_reason && (
                <div className="lt-alert-error space-y-3">
                  <div className="flex items-start gap-2 text-xs font-normal">
                    <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" aria-hidden="true" />
                    <div>
                      <p className="font-semibold">需补充核验</p>
                      <p className="mt-0.5">{selectedItem.error_or_manual_reason}</p>
                    </div>
                  </div>
                  {selectedItem.status !== "confirmed" && selectedItem.status !== "ignored" && (
                    <form
                      onSubmit={(e) => {
                        e.preventDefault();
                        retryMut.mutate();
                      }}
                      className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2 pt-1"
                    >
                      <input
                        type="text"
                        aria-label="手机号后4位"
                        maxLength={4}
                        value={retryPhoneLast4}
                        onChange={(e) => setRetryPhoneLast4(e.target.value)}
                        placeholder="手机尾号4位"
                        className="lt-input lt-input-sm"
                      />
                      <input
                        type="text"
                        aria-label="证件后4位"
                        maxLength={4}
                        value={retryIdLast4}
                        onChange={(e) => setRetryIdLast4(e.target.value)}
                        placeholder="证件尾号4位"
                        className="lt-input lt-input-sm"
                      />
                      <input
                        type="text"
                        aria-label="短信提取码"
                        value={retryCode}
                        onChange={(e) => setRetryCode(e.target.value)}
                        placeholder="提取码"
                        className="lt-input lt-input-sm"
                      />
                      <button
                        type="submit"
                        disabled={retryMut.isPending}
                        className="lt-btn-accent lt-btn-sm"
                      >
                        <KeyRound className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>{retryMut.isPending ? "取回中..." : "补充重试"}</span>
                      </button>
                    </form>
                  )}
                </div>
              )}

              {selectedItem.downloaded_files.length > 0 && (
                <div className="lt-section-divider space-y-2.5">
                  <p className="text-xs font-semibold text-[var(--md-sys-color-on-surface)] tabular-nums">
                    {selectedItem.status === "confirmed" ? "已归档文件" : "已暂存文件"}（{selectedItem.downloaded_files.length}）
                  </p>
                  <ul className="lt-list">
                    {selectedItem.downloaded_files.map((fp) => {
                      const fname = fp.split("/").pop() || "document.pdf";
                      return (
                        <li
                          key={fp}
                          className="flex items-center justify-between gap-2 py-2 text-xs text-[var(--md-sys-color-on-surface)]"
                        >
                          <div className="flex items-center gap-2 min-w-0">
                            <FileText className="h-3.5 w-3.5 text-[var(--md-sys-color-primary)] shrink-0" aria-hidden="true" />
                            <span className="truncate font-medium">{fname}</span>
                          </div>
                          <div className="flex items-center gap-1 shrink-0">
                            <button
                              type="button"
                              onClick={() =>
                                void inboxApi
                                  .downloadFile(selectedItem.id, fp, fname, true)
                                  .catch((err: Error) => setErrorMsg(err.message))
                              }
                              className="lt-btn-text lt-btn-sm"
                            >
                              <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                              <span>预览</span>
                            </button>
                            <button
                              type="button"
                              onClick={() =>
                                void inboxApi
                                  .downloadFile(selectedItem.id, fp, fname, false)
                                  .catch((err: Error) => setErrorMsg(err.message))
                              }
                              className="lt-btn-text lt-btn-sm"
                            >
                              <Download className="h-3.5 w-3.5" aria-hidden="true" />
                              <span>下载</span>
                            </button>
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                </div>
              )}

              {selectedItem.status === "confirmed" ? (
                <div className="lt-alert-success p-4 text-xs space-y-2.5">
                  <p className="font-semibold flex items-center gap-1.5">
                    <CheckCircle2 className="h-4 w-4" aria-hidden="true" />
                    <span className="tabular-nums">
                      {selectedItem.auto_archived ? "已自动归档" : "已确认归档"}（
                      {formatShanghaiDateTime(selectedItem.confirmed_at)}）
                    </span>
                  </p>
                  {selectedItem.triage_reason && <p>{selectedItem.triage_reason}</p>}
                  <div className="flex flex-wrap items-center gap-3 pt-1">
                    {selectedItem.matched_case_id && (
                      <Link
                        to={
                          selectedItem.item_type === "invoice_archive"
                            ? `/cases/${selectedItem.matched_case_id}?tab=files`
                            : Boolean(selectedPayload.auto_created_schedule_id) &&
                                selectedPayload.event_type_guess === "hearing_scheduled"
                              ? `/cases/${selectedItem.matched_case_id}?tab=schedules`
                              : `/cases/${selectedItem.matched_case_id}`
                        }
                        className="lt-btn-secondary lt-btn-sm"
                      >
                        <span>查看归档案件</span>
                        <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
                      </Link>
                    )}
                    <button
                      type="button"
                      disabled={reopenMut.isPending}
                      onClick={() => reopenMut.mutate(selectedItem.id)}
                      className="lt-btn-secondary lt-btn-sm"
                    >
                      <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{reopenMut.isPending ? "撤回中..." : "撤回归档"}</span>
                    </button>
                  </div>
                </div>
              ) : selectedItem.status === "ignored" ? (
                <div className="lt-section-divider flex flex-wrap items-center justify-between gap-3 text-xs">
                  <div className="flex items-center gap-2 text-[var(--md-sys-color-on-surface-variant)]">
                    <Ban className="h-4 w-4 shrink-0" aria-hidden="true" />
                    <span>{selectedItem.triage_reason || "该条记录已忽略。"}</span>
                  </div>
                  <button
                    type="button"
                    disabled={reopenMut.isPending}
                    onClick={() => reopenMut.mutate(selectedItem.id)}
                    className="lt-btn-secondary lt-btn-sm"
                  >
                    <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>{reopenMut.isPending ? "恢复中..." : "恢复到待处理"}</span>
                  </button>
                </div>
              ) : (
                <form
                  onSubmit={(e: FormEvent) => {
                    e.preventDefault();
                    confirmMut.mutate();
                  }}
                  className="space-y-4"
                >
                  <div className="lt-section-divider space-y-4">
                    <MdSegmentedButton<"existing" | "new">
                      value={caseMode}
                      onChange={(v) => {
                        setCaseModeTouched(true);
                        setCaseMode(v);
                      }}
                      ariaLabel="案件归属方式"
                      options={[
                        { value: "existing", label: "归入已有案件" },
                        { value: "new", label: "确认时新建案件" },
                      ]}
                    />

                    {caseMode === "existing" ? (
                      <div className="space-y-2.5">
                        {ambiguousCases.length > 0 && (
                          <div className="space-y-1.5">
                            <span className="block text-xs font-semibold text-[var(--md-sys-color-on-warning-container)]">
                              候选案件
                            </span>
                            <div className="flex flex-wrap gap-1.5">
                              {ambiguousCases.map((c) => (
                                <button
                                  key={c.id}
                                  type="button"
                                  onClick={() => setTargetCaseId(String(c.id))}
                                  className={`lt-chip ${targetCaseId === String(c.id) ? "lt-chip-active" : ""}`}
                                >
                                  {c.case_title}
                                  {c.case_number ? ` (${c.case_number})` : ""}
                                  {c.is_archived ? "（已归档）" : ""}
                                </button>
                              ))}
                            </div>
                          </div>
                        )}
                        <div>
                          <label
                            htmlFor="cf-case"
                            className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
                          >
                            目标归档案件 *
                          </label>
                          <MdSelect
                            id="cf-case"
                            required
                            value={targetCaseId}
                            onChange={(e) => setTargetCaseId(e.target.value)}
                          >
                            <option value="">请选择案件...</option>
                            {selectedItem.matched_case_id &&
                              !sortedCases.some((c) => c.id === selectedItem.matched_case_id) && (
                                <option value={selectedItem.matched_case_id}>
                                  {selectedItem.matched_case_title || `案件 #${selectedItem.matched_case_id}`}
                                  {selectedItem.matched_case_number
                                    ? ` (${selectedItem.matched_case_number})`
                                    : ""}
                                </option>
                              )}
                            {sortedCases.map((c) => (
                              <option key={c.id} value={c.id}>
                                {c.case_title}
                                {c.case_number ? ` (${c.case_number})` : ""}
                                {c.is_archived ? "（已归档）" : ""}
                              </option>
                            ))}
                          </MdSelect>
                        </div>
                      </div>
                    ) : (
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                        <div className="sm:col-span-2">
                          <label htmlFor="cf-ntitle" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                            新案件名称 *
                          </label>
                          <input
                            id="cf-ntitle"
                            type="text"
                            required
                            value={newCaseTitle}
                            onChange={(e) => setNewCaseTitle(e.target.value)}
                            className="lt-input"
                          />
                        </div>
                        <div>
                          <label htmlFor="cf-ncat" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                            案种
                          </label>
                          <MdSelect
                            id="cf-ncat"
                            value={newCaseCategory}
                            onChange={(e) => setNewCaseCategory(e.target.value as CaseCategory)}
                          >
                            {(Object.keys(CASE_CATEGORY_META) as CaseCategory[]).map((cat) => (
                              <option key={cat} value={cat}>
                                {CASE_CATEGORY_META[cat].label}
                              </option>
                            ))}
                          </MdSelect>
                        </div>
                        <div>
                          <label htmlFor="cf-nnum" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                            案号
                          </label>
                          <input
                            id="cf-nnum"
                            type="text"
                            value={newCaseNumber}
                            onChange={(e) => setNewCaseNumber(e.target.value)}
                            className="lt-input"
                          />
                        </div>
                        <div>
                          <label htmlFor="cf-nclient" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                            委托人 *
                          </label>
                          <input
                            id="cf-nclient"
                            type="text"
                            required
                            value={newClientName}
                            onChange={(e) => setNewClientName(e.target.value)}
                            className="lt-input"
                          />
                        </div>
                        <div>
                          <label htmlFor="cf-nopponent" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                            利益相对方
                          </label>
                          <input
                            id="cf-nopponent"
                            type="text"
                            value={newOpponentName}
                            onChange={(e) => setNewOpponentName(e.target.value)}
                            className="lt-input"
                          />
                        </div>
                        <div>
                          <label htmlFor="cf-nagency" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                            承办机关
                          </label>
                          <input
                            id="cf-nagency"
                            type="text"
                            value={newAgency}
                            onChange={(e) => setNewAgency(e.target.value)}
                            className="lt-input"
                          />
                        </div>
                        <div>
                          <label htmlFor="cf-nvis" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                            可见性
                          </label>
                          <MdSelect
                            id="cf-nvis"
                            value={newVisibility}
                            onChange={(e) => setNewVisibility(e.target.value as CaseVisibility)}
                          >
                            <option value="team">团队协同</option>
                            <option value="private">个人私密</option>
                          </MdSelect>
                        </div>
                        {newCaseCategory === "criminal" && (
                          <>
                            <div>
                              <label htmlFor="cf-ncrime" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                                案件情形
                              </label>
                              <MdSelect
                                id="cf-ncrime"
                                value={newCrimeType}
                                onChange={(e) => setNewCrimeType(e.target.value)}
                              >
                                {CRIME_TYPE_OPTIONS.map((opt) => (
                                  <option key={opt.value} value={opt.value}>
                                    {opt.label}
                                  </option>
                                ))}
                              </MdSelect>
                            </div>
                            <div>
                              <label htmlFor="cf-ncharge" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                                涉嫌罪名
                              </label>
                              <input
                                id="cf-ncharge"
                                type="text"
                                value={newChargeName}
                                onChange={(e) => setNewChargeName(e.target.value)}
                                className="lt-input"
                              />
                            </div>
                          </>
                        )}
                      </div>
                    )}
                  </div>

                  <div className="lt-section-divider space-y-3">
                    <button
                      type="button"
                      aria-expanded={advancedOpen}
                      aria-controls={advancedPanelId}
                      onClick={() => setAdvancedOpen((prev) => !prev)}
                      className="flex w-full items-center justify-between gap-3 rounded-sm text-left"
                    >
                      <span className="block min-w-0">
                        <span className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                          归档与程序节点
                        </span>
                        <span className="ml-2 text-xs text-[var(--md-sys-color-on-surface-variant)] tabular-nums">
                          {selectedItem.item_type === "invoice_archive"
                            ? [
                                fileSubfolder,
                                Boolean(selectedPayload.invoice_meta)
                                  ? `¥${String(
                                      (selectedPayload.invoice_meta as Record<string, unknown>)
                                        ?.total_amount ?? "待核"
                                    )}`
                                  : "",
                              ]
                                .filter(Boolean)
                                .join(" / ")
                            : [
                                eventType ? `${getEventTypeLabel(eventType)} (${eventDate})` : fileSubfolder,
                                authorityDays ? `${authorityDays} 日` : "",
                                createHearing ? `开庭 ${hearingStart.replace("T", " ")}` : "",
                              ]
                                .filter(Boolean)
                                .join(" / ")}
                        </span>
                      </span>
                      <ChevronDown
                        className={`h-4 w-4 shrink-0 text-[var(--md-sys-color-on-surface-variant)] transition-transform ${
                          advancedOpen ? "rotate-180" : ""
                        }`}
                        aria-hidden="true"
                      />
                    </button>

                    {advancedOpen && (
                      <div id={advancedPanelId} className="space-y-4 pt-1">
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                          <div>
                            <label htmlFor="cf-folder" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                              归档目录
                            </label>
                            <MdSelect
                              id="cf-folder"
                              value={fileSubfolder}
                              onChange={(e) => setFileSubfolder(e.target.value)}
                            >
                              {STANDARD_CASE_SUBFOLDERS.map((sf) => (
                                <option key={sf} value={sf}>
                                  {sf}
                                </option>
                              ))}
                            </MdSelect>
                          </div>
                          <div>
                            <label htmlFor="cf-stage" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                              推进阶段
                            </label>
                            <MdSelect
                              id="cf-stage"
                              value={newStage}
                              onChange={(e) => setNewStage(e.target.value)}
                            >
                              <option value="">自动判断</option>
                              {newStage && !stageSuggestions.includes(newStage) && (
                                <option value={newStage}>{newStage}</option>
                              )}
                              {stageSuggestions.map((sg) => (
                                <option key={sg} value={sg}>
                                  {sg}
                                </option>
                              ))}
                            </MdSelect>
                          </div>
                        </div>

                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                          <div>
                            <label htmlFor="cf-evtype" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                              程序节点
                            </label>
                            <MdSelect
                              id="cf-evtype"
                              value={eventType}
                              onChange={(e) => setEventType(e.target.value)}
                            >
                              <option value="">不触发节点</option>
                              {eventType && !filteredEventPresets.some((p) => p.value === eventType) && (
                                <option value={eventType}>{getEventTypeLabel(eventType)}</option>
                              )}
                              {filteredEventPresets.map((p) => (
                                <option key={p.value} value={p.value}>
                                  {p.label}
                                </option>
                              ))}
                            </MdSelect>
                          </div>
                          <div>
                            <label htmlFor="cf-evdate" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                              送达日期
                            </label>
                            <input
                              id="cf-evdate"
                              type="date"
                              value={eventDate}
                              onChange={(e) => setEventDate(e.target.value)}
                              className="lt-input"
                            />
                          </div>
                          <div>
                            <label htmlFor="cf-evmethod" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                              送达方式
                            </label>
                            <MdSelect
                              id="cf-evmethod"
                              value={serviceMethod}
                              onChange={(e) => setServiceMethod(e.target.value)}
                            >
                              {SERVICE_METHOD_OPTIONS.map((m) => (
                                <option key={m.value} value={m.value}>
                                  {m.label}
                                </option>
                              ))}
                            </MdSelect>
                          </div>
                          {eventType === "evidence_notice_served" && (
                            <div>
                              <label htmlFor="cf-evdays" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                                指定举证天数
                              </label>
                              <input
                                id="cf-evdays"
                                type="number"
                                min={1}
                                value={authorityDays}
                                onChange={(e) => setAuthorityDays(e.target.value)}
                                className="lt-input"
                              />
                            </div>
                          )}
                        </div>

                        <div className="border-t border-border/50 pt-3 space-y-3">
                          <MdCheckbox
                            checked={createHearing}
                            onChange={setCreateHearing}
                            label={<span className="text-[13px] font-medium">写入开庭日程</span>}
                          />
                          {createHearing && (
                            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                              <div>
                                <label htmlFor="cf-htitle" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                                  日程标题
                                </label>
                                <input
                                  id="cf-htitle"
                                  type="text"
                                  value={hearingTitle}
                                  onChange={(e) => setHearingTitle(e.target.value)}
                                  className="lt-input"
                                />
                              </div>
                              <div>
                                <label htmlFor="cf-hloc" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                                  法庭地点
                                </label>
                                <input
                                  id="cf-hloc"
                                  type="text"
                                  value={hearingLoc}
                                  onChange={(e) => setHearingLoc(e.target.value)}
                                  className="lt-input"
                                />
                              </div>
                              <div>
                                <label htmlFor="cf-hstart" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                                  开始时间
                                </label>
                                <input
                                  id="cf-hstart"
                                  type="datetime-local"
                                  value={hearingStart}
                                  onChange={(e) => setHearingStart(e.target.value)}
                                  className="lt-input"
                                />
                              </div>
                              <div>
                                <label htmlFor="cf-hend" className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                                  结束时间
                                </label>
                                <input
                                  id="cf-hend"
                                  type="datetime-local"
                                  value={hearingEnd}
                                  onChange={(e) => setHearingEnd(e.target.value)}
                                  className="lt-input"
                                />
                              </div>
                            </div>
                          )}
                        </div>
                      </div>
                    )}
                  </div>

                  <button
                    type="submit"
                    disabled={confirmMut.isPending}
                    className="lt-btn-primary w-full py-2.5 text-sm"
                  >
                    <CheckCircle2 className="h-4 w-4" aria-hidden="true" />
                    <span>
                      {confirmMut.isPending
                        ? "正在归档..."
                        : selectedItem.item_type === "invoice_archive"
                          ? "确认归档至财务目录"
                          : "确认入案并归档"}
                    </span>
                  </button>
                </form>
              )}
            </div>
          )}
        </div>
      )}

      {/* Auto-Triage Policy Settings Modal */}
      <ModalDialog
        open={policyOpen}
        onClose={() => setPolicyOpen(false)}
        title="自动归档规则"
      >
        <div className="space-y-3">
          {policiesQuery.isLoading ? (
            <p className="py-6 text-center text-xs text-[var(--md-sys-color-on-surface-variant)]">
              正在加载规则开关...
            </p>
          ) : (
            <div className="lt-list">
              {(policiesQuery.data ?? []).map((policy: AutoTriagePolicy) => {
                const isAuto = policy.mode === "auto_archive";
                return (
                  <div key={policy.policy_key} className="py-3 first:pt-0 last:pb-0">
                    <MdSwitch
                      checked={isAuto}
                      disabled={user?.system_role !== "admin" || updatePolicyMut.isPending}
                      onChange={(checked) =>
                        updatePolicyMut.mutate({
                          key: policy.policy_key,
                          mode: checked ? "auto_archive" : "require_confirm",
                        })
                      }
                      label={policy.label}
                      description={policy.description}
                    />
                  </div>
                );
              })}
            </div>
          )}
          {user?.system_role !== "admin" && (
            <p className="text-xs text-[var(--md-sys-color-on-surface-variant)]">仅管理员可修改</p>
          )}
        </div>
      </ModalDialog>

      {/* Batch Ignore Confirm Dialog */}
      <ConfirmDialog
        open={batchIgnoreConfirmOpen}
        onClose={() => setBatchIgnoreConfirmOpen(false)}
        onConfirm={() => batchIgnoreMut.mutate(needsActionIds)}
        loading={batchIgnoreMut.isPending}
        title="批量忽略待处理记录"
        description={`将当前队列中的 ${needsActionIds.length} 条记录标记为已忽略，后续可在「已忽略」中恢复。`}
        confirmLabel="确认忽略"
      />

      {/* Simulate SMS Modal */}
      <ModalDialog open={simOpen} onClose={() => setSimOpen(false)} title="模拟短信接入">
        <form
          onSubmit={(e) => {
            e.preventDefault();
            simulateMut.mutate();
          }}
          className="space-y-4"
        >
          {simError && (
            <div role="alert" className="lt-alert-error">
              {simError}
            </div>
          )}

          <div className="space-y-2">
            <span className="block text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
              短信样本
            </span>
            <div className="flex flex-wrap gap-1.5">
              {SMS_PRESETS.map((p) => (
                <button
                  key={p.label}
                  type="button"
                  onClick={() => {
                    setSimContent(p.content);
                    setSimSender(p.sender);
                  }}
                  className="lt-chip py-1 px-2.5"
                >
                  {p.label}
                </button>
              ))}
            </div>
          </div>

          <div>
            <label htmlFor="sim-sender" className="block text-xs font-semibold mb-1">
              发件号码
            </label>
            <input
              id="sim-sender"
              type="text"
              value={simSender}
              onChange={(e) => setSimSender(e.target.value)}
              className="lt-input"
            />
          </div>

          <div>
            <label htmlFor="sim-content" className="block text-xs font-semibold mb-1">
              短信正文 *
            </label>
            <textarea
              id="sim-content"
              rows={4}
              required
              value={simContent}
              onChange={(e) => setSimContent(e.target.value)}
              className="lt-input"
            />
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 items-center">
            <div>
              <label htmlFor="sim-phone4" className="block text-xs font-semibold mb-1">
                手机号后 4 位
              </label>
              <input
                id="sim-phone4"
                type="text"
                maxLength={4}
                value={simPhoneLast4}
                onChange={(e) => setSimPhoneLast4(e.target.value.replace(/\D/g, ""))}
                className="lt-input"
              />
            </div>
            <div className="sm:pt-5">
              <MdCheckbox
                checked={simAutoFetch}
                onChange={setSimAutoFetch}
                label="自动尝试取回送达文书"
              />
            </div>
          </div>

          <div className="flex justify-end gap-2 pt-2">
            <button type="button" onClick={() => setSimOpen(false)} className="lt-btn-text">
              取消
            </button>
            <button type="submit" disabled={simulateMut.isPending} className="lt-btn-primary">
              <Send className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{simulateMut.isPending ? "处理中..." : "模拟接收"}</span>
            </button>
          </div>
        </form>
      </ModalDialog>

      {/* Manual PDF / Invoice Upload Modal */}
      <ModalDialog
        open={uploadOpen}
        onClose={() => setUploadOpen(false)}
        title="上传文书或发票"
      >
        <form
          onSubmit={(e) => {
            e.preventDefault();
            manualUploadMut.mutate();
          }}
          className="space-y-4"
        >
          {uploadError && (
            <div role="alert" className="lt-alert-error">
              {uploadError}
            </div>
          )}

          <MdRadioGroup<"judicial_stage_and_doc" | "invoice_archive">
            value={uploadType}
            onChange={setUploadType}
            columns={2}
            ariaLabel="上传文件类型"
            options={[
              { value: "judicial_stage_and_doc", label: "司法送达文书", badge: "PDF/Word" },
              { value: "invoice_archive", label: "电子发票", badge: "PDF/OFD/XML" },
            ]}
          />

          <div>
            <label htmlFor="m-up-case" className="block text-xs font-semibold mb-1">
              关联案件
            </label>
            <MdSelect
              id="m-up-case"
              value={uploadCaseId}
              onChange={(e) => setUploadCaseId(e.target.value)}
            >
              <option value="">自动识别</option>
              {sortedCases.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.case_title}
                  {c.case_number ? ` (${c.case_number})` : ""}
                  {c.is_archived ? "（已归档）" : ""}
                </option>
              ))}
            </MdSelect>
          </div>

          <MdFileDropzone
            files={uploadFiles}
            onFilesChange={setUploadFiles}
            multiple
            accept=".pdf,.ofd,.xml,.doc,.docx,.jpg,.jpeg,.png"
            label="选择或拖拽文件"
            hint="PDF / OFD / XML / Word / 图片"
          />

          <div>
            <label htmlFor="m-up-notes" className="block text-xs font-semibold mb-1">
              备注
            </label>
            <input
              id="m-up-notes"
              type="text"
              value={uploadNotes}
              onChange={(e) => setUploadNotes(e.target.value)}
              className="lt-input"
            />
          </div>

          <MdCheckbox
            checked={uploadAutoArchive}
            onChange={setUploadAutoArchive}
            label="命中规则时自动归档"
          />

          <div className="flex justify-end gap-2 pt-2">
            <button type="button" onClick={() => setUploadOpen(false)} className="lt-btn-text">
              取消
            </button>
            <button
              type="submit"
              disabled={manualUploadMut.isPending || uploadFiles.length === 0}
              className="lt-btn-primary"
            >
              <Upload className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{manualUploadMut.isPending ? "解析中..." : "上传并解析"}</span>
            </button>
          </div>
        </form>
      </ModalDialog>
      </div>
    </div>
  );
}
