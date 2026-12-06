import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type DragEvent,
  type KeyboardEvent,
} from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  BrainCircuit,
  Briefcase,
  Check,
  Cpu,
  Edit3,
  FileText,
  Loader2,
  MessageSquare,
  MessageSquarePlus,
  PanelLeftClose,
  PanelLeftOpen,
  Paperclip,
  SendHorizontal,
  Sparkles,
  Square,
  Trash2,
  X,
} from "lucide-react";
import { agentApi, casesApi } from "@/api/client";
import {
  MarkdownContent,
  ProposalCard,
  ThinkingCollapsible,
  ToolCallStrip,
  type ToolCallDisplayItem,
} from "@/components/agent";
import { ConfirmDialog, MdFilePickerButton, MdSelect } from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import type {
  AgentAttachmentRead,
  AgentMessageRead,
  AgentProposalRead,
  AgentSessionMessagesResponse,
  AgentSessionRead,
  ThinkingLevel,
  ThinkingLevelOption,
} from "@/types/api";

const STORAGE_MODEL_KEY = "lawteam_agent_model_id";
const STORAGE_THINKING_KEY = "lawteam_agent_thinking_level";
const STORAGE_HISTORY_COLLAPSED_KEY = "lawteam_assistant_history_collapsed";

const VALID_THINKING_LEVELS = new Set<ThinkingLevel>([
  "auto",
  "off",
  "minimal",
  "low",
  "medium",
  "high",
  "max",
]);

function normalizeThinkingLevel(raw?: string | null): ThinkingLevel {
  if (!raw) return "auto";
  const lower = raw.trim().toLowerCase();
  if (lower === "fast") return "low";
  if (lower === "balanced") return "medium";
  if (lower === "deep") return "high";
  if (VALID_THINKING_LEVELS.has(lower as ThinkingLevel)) {
    return lower as ThinkingLevel;
  }
  return "auto";
}

function formatThinkingOptionLabel(opt: ThinkingLevelOption): string {
  if (opt.value === "auto") return "自动思考";
  if (opt.value === "off") return "关闭思考";
  return `思考 ${opt.label}`;
}

const STARTER_PROMPTS = [
  "查看本周临近截止的期限",
  "列出待处理的收件箱条目",
  "检索我的在办案件列表",
  "查看近期开庭与重点日程",
];

interface StreamingDraft {
  reasoning: string;
  content: string;
  tools: ToolCallDisplayItem[];
  proposals: AgentProposalRead[];
  isThinking: boolean;
}

interface OptimisticUserTurn {
  message: AgentMessageRead;
  baseCount: number;
}

function formatShortTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const min = String(d.getMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${min}`;
}

export function AssistantPage() {
  const { user } = useAuth();
  const queryClient = useQueryClient();

  const [activeSessionId, setActiveSessionId] = useState<number | null>(null);
  const [mobileHistoryOpen, setMobileHistoryOpen] = useState(false);
  const [historyCollapsed, setHistoryCollapsed] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem(STORAGE_HISTORY_COLLAPSED_KEY) === "1";
    } catch {
      return false;
    }
  });

  useEffect(() => {
    try {
      window.localStorage.setItem(
        STORAGE_HISTORY_COLLAPSED_KEY,
        historyCollapsed ? "1" : "0"
      );
    } catch {
      // ignore storage failure
    }
  }, [historyCollapsed]);

  const [selectedModelId, setSelectedModelId] = useState<string>(() => {
    try {
      return window.localStorage.getItem(STORAGE_MODEL_KEY) || "";
    } catch {
      return "";
    }
  });
  const [thinkingLevel, setThinkingLevel] = useState<ThinkingLevel>(() => {
    try {
      return normalizeThinkingLevel(window.localStorage.getItem(STORAGE_THINKING_KEY));
    } catch {
      return "auto";
    }
  });
  const [boundCaseId, setBoundCaseId] = useState<number | null>(null);

  const [inputText, setInputText] = useState("");
  const [pendingAttachments, setPendingAttachments] = useState<AgentAttachmentRead[]>([]);
  const [uploadingFiles, setUploadingFiles] = useState(false);
  const [draggingFiles, setDraggingFiles] = useState(false);

  const [optimisticUserTurn, setOptimisticUserTurn] = useState<OptimisticUserTurn | null>(null);
  const [streaming, setStreaming] = useState<StreamingDraft | null>(null);
  const [streamError, setStreamError] = useState<string | null>(null);
  const [proposalBusyId, setProposalBusyId] = useState<number | null>(null);

  // Rename / Delete session UI state
  const [renamingId, setRenamingId] = useState<number | null>(null);
  const [renameText, setRenameText] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<AgentSessionRead | null>(null);

  const abortRef = useRef<AbortController | null>(null);
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const statusQuery = useQuery({
    queryKey: ["agent", "status"],
    queryFn: agentApi.status,
    staleTime: 30_000,
  });

  const sessionsQuery = useQuery({
    queryKey: ["agent", "sessions"],
    queryFn: agentApi.listSessions,
    enabled: Boolean(statusQuery.data?.assistant_enabled),
  });

  const casesQuery = useQuery({
    queryKey: ["cases", "active-for-agent"],
    queryFn: () => casesApi.list({ is_archived: false }),
    enabled: Boolean(statusQuery.data?.assistant_enabled),
    staleTime: 60_000,
  });

  const messagesQuery = useQuery({
    queryKey: ["agent", "messages", activeSessionId],
    queryFn: () => agentApi.getSessionMessages(activeSessionId!),
    enabled: Boolean(activeSessionId && statusQuery.data?.assistant_enabled && !streaming),
    refetchOnWindowFocus: false,
  });

  const availableModels = useMemo(
    () => statusQuery.data?.models ?? [],
    [statusQuery.data?.models]
  );

  // Ensure a valid default model is selected when status loads
  useEffect(() => {
    if (availableModels.length === 0) return;
    if (selectedModelId && availableModels.some((m) => m.id === selectedModelId)) {
      return;
    }
    const fallback =
      statusQuery.data?.default_model_id &&
      availableModels.some((m) => m.id === statusQuery.data?.default_model_id)
        ? statusQuery.data.default_model_id
        : availableModels[0].id;
    setSelectedModelId(fallback);
  }, [availableModels, selectedModelId, statusQuery.data?.default_model_id]);

  // Persist user preferences locally
  useEffect(() => {
    try {
      if (selectedModelId) window.localStorage.setItem(STORAGE_MODEL_KEY, selectedModelId);
    } catch {
      // ignore
    }
  }, [selectedModelId]);

  useEffect(() => {
    try {
      window.localStorage.setItem(STORAGE_THINKING_KEY, thinkingLevel);
    } catch {
      // ignore
    }
  }, [thinkingLevel]);

  // Auto-select first session on initial load if none selected
  useEffect(() => {
    if (activeSessionId !== null) return;
    const list = sessionsQuery.data ?? [];
    if (list.length > 0) {
      setActiveSessionId(list[0].id);
    }
  }, [activeSessionId, sessionsQuery.data]);

  // Sync session settings when switching sessions
  useEffect(() => {
    const sess = messagesQuery.data?.session;
    if (!sess) return;
    setBoundCaseId(sess.bound_case_id ?? null);
    if (sess.selected_model_id && availableModels.some((m) => m.id === sess.selected_model_id)) {
      setSelectedModelId(sess.selected_model_id);
    }
    if (sess.thinking_level) {
      setThinkingLevel(normalizeThinkingLevel(sess.thinking_level));
    }
  }, [messagesQuery.data?.session, availableModels]);

  // Auto-scroll to bottom on new messages/stream chunks
  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messagesQuery.data?.messages.length, streaming?.content, streaming?.reasoning, streaming?.tools.length, streaming?.proposals.length]);

  const currentModel = useMemo(
    () => availableModels.find((m) => m.id === selectedModelId) ?? null,
    [availableModels, selectedModelId]
  );

  const modelThinkingLevels = useMemo<ThinkingLevelOption[]>(
    () => currentModel?.thinking_levels ?? [],
    [currentModel]
  );

  const effectiveThinkingLevel = useMemo<ThinkingLevel>(() => {
    if (modelThinkingLevels.length === 0) return "auto";
    if (modelThinkingLevels.some((opt) => opt.value === thinkingLevel)) {
      return thinkingLevel;
    }
    if (modelThinkingLevels.some((opt) => opt.value === "auto")) {
      return "auto";
    }
    return modelThinkingLevels[0].value;
  }, [modelThinkingLevels, thinkingLevel]);

  // Coerce stored thinkingLevel when switching to a model with a different supported set
  useEffect(() => {
    if (modelThinkingLevels.length === 0) return;
    if (thinkingLevel !== effectiveThinkingLevel) {
      setThinkingLevel(effectiveThinkingLevel);
    }
  }, [modelThinkingLevels.length, thinkingLevel, effectiveThinkingLevel]);

  const createSessionMut = useMutation({
    mutationFn: (opts?: { bound_case_id?: number | null }) =>
      agentApi.createSession({
        title: "新对话",
        bound_case_id: opts?.bound_case_id ?? boundCaseId,
        selected_model_id: selectedModelId || null,
        thinking_level: thinkingLevel,
      }),
    onSuccess: (created) => {
      queryClient.invalidateQueries({ queryKey: ["agent", "sessions"] });
      setActiveSessionId(created.id);
      setPendingAttachments([]);
      setStreamError(null);
      setMobileHistoryOpen(false);
    },
  });

  const renameSessionMut = useMutation({
    mutationFn: ({ id, title }: { id: number; title: string }) =>
      agentApi.updateSession(id, { title }),
    onSuccess: () => {
      setRenamingId(null);
      queryClient.invalidateQueries({ queryKey: ["agent", "sessions"] });
      if (activeSessionId) {
        queryClient.invalidateQueries({ queryKey: ["agent", "messages", activeSessionId] });
      }
    },
  });

  const deleteSessionMut = useMutation({
    mutationFn: (id: number) => agentApi.deleteSession(id),
    onMutate: async (deletedId) => {
      await queryClient.cancelQueries({ queryKey: ["agent", "messages", deletedId] });
    },
    onSuccess: (_, deletedId) => {
      setDeleteTarget(null);
      const remaining = (
        queryClient.getQueryData<AgentSessionRead[]>(["agent", "sessions"]) ??
        sessionsQuery.data ??
        []
      ).filter((s) => s.id !== deletedId);
      queryClient.setQueryData<AgentSessionRead[]>(["agent", "sessions"], remaining);
      queryClient.removeQueries({ queryKey: ["agent", "messages", deletedId] });
      if (activeSessionId === deletedId) {
        setActiveSessionId(remaining[0]?.id ?? null);
        setPendingAttachments([]);
        setStreamError(null);
      }
      queryClient.invalidateQueries({ queryKey: ["agent", "sessions"] });
    },
  });

  const updateBoundCase = async (nextCaseId: number | null) => {
    setBoundCaseId(nextCaseId);
    if (activeSessionId) {
      try {
        await agentApi.updateSession(activeSessionId, { bound_case_id: nextCaseId });
        queryClient.invalidateQueries({ queryKey: ["agent", "sessions"] });
      } catch {
        // non-blocking
      }
    }
  };

  const ensureSession = useCallback(async (): Promise<number> => {
    if (activeSessionId) return activeSessionId;
    const created = await agentApi.createSession({
      title: "新对话",
      bound_case_id: boundCaseId,
      selected_model_id: selectedModelId || null,
      thinking_level: thinkingLevel,
    });
    queryClient.invalidateQueries({ queryKey: ["agent", "sessions"] });
    setActiveSessionId(created.id);
    return created.id;
  }, [activeSessionId, boundCaseId, selectedModelId, thinkingLevel, queryClient]);

  const handleUploadFiles = async (files: File[]) => {
    if (files.length === 0) return;
    setUploadingFiles(true);
    setStreamError(null);
    try {
      const sid = await ensureSession();
      const uploaded: AgentAttachmentRead[] = [];
      for (const file of files) {
        const rec = await agentApi.uploadAttachment(sid, file);
        uploaded.push(rec);
      }
      setPendingAttachments((prev) => [...prev, ...uploaded]);
    } catch (err) {
      setStreamError(err instanceof Error ? err.message : "附件上传失败");
    } finally {
      setUploadingFiles(false);
    }
  };

  const handleSend = async (overrideText?: string) => {
    const content = (overrideText ?? inputText).trim();
    if ((!content && pendingAttachments.length === 0) || streaming) return;
    if (availableModels.length === 0) {
      setStreamError("尚未配置可用模型，请联系管理员在团队配置中添加模型服务商");
      return;
    }

    setStreamError(null);
    const attachmentSnapshot = [...pendingAttachments];
    if (!overrideText) setInputText("");
    setPendingAttachments([]);

    let sid: number;
    try {
      sid = await ensureSession();
    } catch (err) {
      setStreamError(err instanceof Error ? err.message : "创建会话失败");
      return;
    }

    const isExistingActiveSession = activeSessionId === sid;
    const cachedMsgs = isExistingActiveSession
      ? (queryClient.getQueryData<AgentSessionMessagesResponse>(["agent", "messages", sid])
          ?.messages ?? [])
      : [];
    const baseCount = cachedMsgs.filter(
      (m) => m.role === "user" || m.role === "assistant"
    ).length;

    const tempUserMsg: AgentMessageRead = {
      id: -Date.now(),
      session_id: sid,
      role: "user",
      content: content || "请帮我阅读上传的附件内容",
      attachments: attachmentSnapshot.map((a) => ({
        attachment_id: a.attachment_id,
        file_name: a.file_name,
        size_bytes: a.size_bytes,
      })),
      created_at: new Date().toISOString(),
    };
    setOptimisticUserTurn({ message: tempUserMsg, baseCount });
    setStreaming({
      reasoning: "",
      content: "",
      tools: [],
      proposals: [],
      isThinking: false,
    });
    void queryClient.cancelQueries({ queryKey: ["agent", "messages", sid] });

    const controller = new AbortController();
    abortRef.current = controller;

    try {
      await agentApi.streamMessage(
        sid,
        {
          content: tempUserMsg.content,
          model_id: selectedModelId || null,
          thinking_level:
            modelThinkingLevels.length > 0 ? effectiveThinkingLevel : "auto",
          attachment_ids: attachmentSnapshot.map((a) => a.attachment_id),
          bound_case_id: boundCaseId,
        },
        (ev) => {
          setStreaming((prev) => {
            const cur = prev ?? {
              reasoning: "",
              content: "",
              tools: [],
              proposals: [],
              isThinking: false,
            };
            if (ev.type === "reasoning_delta") {
              const needsGap =
                !cur.isThinking &&
                cur.reasoning.trim().length > 0 &&
                !cur.reasoning.endsWith("\n");
              return {
                ...cur,
                reasoning: cur.reasoning + (needsGap ? "\n\n" : "") + ev.delta,
                isThinking: true,
              };
            }
            if (ev.type === "text_delta") {
              return {
                ...cur,
                content: cur.content + ev.delta,
                isThinking: false,
              };
            }
            if (ev.type === "tool_start") {
              const id = ev.call_id || `${ev.tool_name || "tool"}-${cur.tools.length}`;
              const exists = cur.tools.some((t) => t.id === id);
              const preToolText = cur.content.trim();
              const mergedReasoning = preToolText
                ? cur.reasoning.trim()
                  ? `${cur.reasoning.trim()}\n\n${preToolText}`
                  : preToolText
                : cur.reasoning;
              return {
                ...cur,
                reasoning: mergedReasoning,
                content: preToolText ? "" : cur.content,
                isThinking: false,
                tools: exists
                  ? cur.tools
                  : [
                      ...cur.tools,
                      {
                        id,
                        toolName: ev.tool_name,
                        label: ev.label,
                        status: "running",
                      },
                    ],
              };
            }
            if (ev.type === "tool_done") {
              const id = ev.call_id;
              let updated = false;
              const nextTools = cur.tools.map((t) => {
                if ((id && t.id === id) || (!id && t.status === "running" && t.label === ev.label)) {
                  updated = true;
                  return {
                    ...t,
                    label: ev.label ?? t.label,
                    summary: ev.summary ?? t.summary,
                    status: (ev.ok === false ? "error" : "done") as "done" | "error",
                  };
                }
                return t;
              });
              if (!updated) {
                nextTools.push({
                  id: id || `tool-${cur.tools.length}`,
                  toolName: ev.tool_name,
                  label: ev.label,
                  summary: ev.summary,
                  status: ev.ok === false ? "error" : "done",
                });
              }
              return { ...cur, tools: nextTools };
            }
            if (ev.type === "proposal") {
              const exists = cur.proposals.some((p) => p.id === ev.proposal.id);
              return {
                ...cur,
                proposals: exists
                  ? cur.proposals.map((p) => (p.id === ev.proposal.id ? ev.proposal : p))
                  : [...cur.proposals, ev.proposal],
              };
            }
            if (ev.type === "error") {
              setStreamError(ev.message);
              return { ...cur, isThinking: false };
            }
            if (ev.type === "done") {
              return {
                ...cur,
                isThinking: false,
              };
            }
            return cur;
          });
        },
        controller.signal
      );
    } catch (err) {
      if ((err as Error)?.name !== "AbortError") {
        setStreamError(err instanceof Error ? err.message : "发送消息失败，请重试");
      }
    } finally {
      abortRef.current = null;
      try {
        await queryClient.fetchQuery({
          queryKey: ["agent", "messages", sid],
          queryFn: () => agentApi.getSessionMessages(sid),
        });
      } catch {
        // fallback: invalidate below if fetch fails
      }
      setStreaming(null);
      setOptimisticUserTurn(null);
      void queryClient.invalidateQueries({ queryKey: ["agent", "sessions"] });
    }
  };

  const handleStopStream = () => {
    abortRef.current?.abort();
  };

  const handleProposalAction = async (proposalId: number, action: "confirm" | "cancel") => {
    setProposalBusyId(proposalId);
    setStreamError(null);
    try {
      if (action === "confirm") {
        await agentApi.confirmProposal(proposalId);
        queryClient.invalidateQueries({ queryKey: ["cases"] });
        queryClient.invalidateQueries({ queryKey: ["calendar"] });
        queryClient.invalidateQueries({ queryKey: ["inbox"] });
      } else {
        await agentApi.cancelProposal(proposalId);
      }
      if (activeSessionId) {
        await queryClient.invalidateQueries({
          queryKey: ["agent", "messages", activeSessionId],
        });
      }
    } catch (err) {
      setStreamError(err instanceof Error ? err.message : "操作确认单失败");
    } finally {
      setProposalBusyId(null);
    }
  };

  const handleTextareaKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void handleSend();
    }
  };

  const handleDropFiles = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setDraggingFiles(false);
    const files = Array.from(e.dataTransfer.files);
    if (files.length > 0) {
      void handleUploadFiles(files);
    }
  };

  const visibleMessages = useMemo(() => {
    const raw = (messagesQuery.data?.messages ?? []).filter(
      (m) => m.role === "user" || m.role === "assistant"
    );
    if (optimisticUserTurn && optimisticUserTurn.message.session_id === activeSessionId) {
      const targetContent = optimisticUserTurn.message.content.trim();
      const addedSinceSend = raw.slice(optimisticUserTurn.baseCount);
      const alreadyPersisted =
        addedSinceSend.some(
          (m) => m.role === "user" && m.content.trim() === targetContent
        ) ||
        (raw.length > 0 &&
          raw[raw.length - 1].role === "user" &&
          raw[raw.length - 1].content.trim() === targetContent);
      if (!alreadyPersisted) {
        return [...raw, optimisticUserTurn.message];
      }
    }
    return raw;
  }, [messagesQuery.data?.messages, optimisticUserTurn, activeSessionId]);

  const allProposals = useMemo(() => {
    const persisted = messagesQuery.data?.proposals ?? [];
    if (!streaming || streaming.proposals.length === 0) return persisted;
    const map = new Map<number, AgentProposalRead>();
    for (const p of persisted) map.set(p.id, p);
    for (const p of streaming.proposals) map.set(p.id, p);
    return Array.from(map.values()).sort((a, b) => a.id - b.id);
  }, [messagesQuery.data?.proposals, streaming]);

  type DisplayTurnItem =
    | { kind: "user"; key: string; message: AgentMessageRead }
    | {
        kind: "assistant_turn";
        key: string;
        reasoningText: string;
        toolItems: ToolCallDisplayItem[];
        content: string;
        proposals: AgentProposalRead[];
      };

  const { displayItems, trailingProposals } = useMemo<{
    displayItems: DisplayTurnItem[];
    trailingProposals: AgentProposalRead[];
  }>(() => {
    // 1. Group consecutive assistant messages into a single turn bubble
    const rawTurns: Array<
      | { kind: "user"; message: AgentMessageRead }
      | { kind: "assistant_group"; messages: AgentMessageRead[] }
    > = [];

    for (const msg of visibleMessages) {
      if (msg.role === "user") {
        rawTurns.push({ kind: "user", message: msg });
      } else {
        const prev = rawTurns[rawTurns.length - 1];
        if (prev && prev.kind === "assistant_group") {
          prev.messages.push(msg);
        } else {
          rawTurns.push({ kind: "assistant_group", messages: [msg] });
        }
      }
    }

    // 2. Partition persisted proposals chronologically to their owning assistant turn
    const streamingProposalIds = new Set(
      (streaming?.proposals ?? []).map((p) => p.id)
    );
    const remainingProposals = allProposals.filter(
      (p) => !streamingProposalIds.has(p.id)
    );
    const assignedProposalIds = new Set<number>();

    const items: DisplayTurnItem[] = rawTurns.map((turn, turnIdx) => {
      if (turn.kind === "user") {
        return {
          kind: "user",
          key: `user-${turn.message.id}`,
          message: turn.message,
        };
      }

      const group = turn.messages;
      const lastMsg = group[group.length - 1];
      const finalContentTrimmed = lastMsg.content.trim();
      let content = finalContentTrimmed;
      let fallbackSourceIdx = -1;

      if (!content) {
        for (let i = group.length - 1; i >= 0; i -= 1) {
          const candidate = group[i].content.trim();
          if (candidate) {
            content = candidate;
            fallbackSourceIdx = i;
            break;
          }
        }
      }

      const reasoningParts: string[] = [];
      const toolItems: ToolCallDisplayItem[] = [];

      group.forEach((m, idx) => {
        const r = m.reasoning_text?.trim();
        if (r) reasoningParts.push(r);

        for (const [stepIdx, step] of (m.tool_steps ?? []).entries()) {
          toolItems.push({
            id: step.call_id || `${m.id}-step-${stepIdx}`,
            label: step.label,
            summary: step.summary,
            status: step.ok ? "done" : "error",
          });
        }

        // Fold intermediate pre-tool transition sentences into the single collapsible section
        const isLast = idx === group.length - 1;
        const isFallbackBody = idx === fallbackSourceIdx;
        const midText = m.content.trim();
        if (
          !isLast &&
          !isFallbackBody &&
          midText &&
          ((m.tool_steps?.length ?? 0) > 0 || Boolean(finalContentTrimmed))
        ) {
          reasoningParts.push(midText);
        }
      });

      // Match proposals created before the next user message
      let nextUserTime = Number.POSITIVE_INFINITY;
      for (let j = turnIdx + 1; j < rawTurns.length; j += 1) {
        const nextTurn = rawTurns[j];
        if (nextTurn.kind === "user") {
          const ts = Date.parse(nextTurn.message.created_at);
          if (!Number.isNaN(ts)) nextUserTime = ts;
          break;
        }
      }

      const turnProposals: AgentProposalRead[] = [];
      for (const p of remainingProposals) {
        if (assignedProposalIds.has(p.id)) continue;
        const pTime = Date.parse(p.created_at);
        if (Number.isNaN(pTime) || pTime <= nextUserTime) {
          turnProposals.push(p);
          assignedProposalIds.add(p.id);
        }
      }

      return {
        kind: "assistant_turn",
        key: `assistant-${group[0].id}-${lastMsg.id}`,
        reasoningText: reasoningParts.join("\n\n"),
        toolItems,
        content,
        proposals: turnProposals,
      };
    });

    const leftover = remainingProposals.filter((p) => !assignedProposalIds.has(p.id));
    return {
      displayItems: items,
      trailingProposals: streaming
        ? [...leftover, ...(streaming.proposals ?? [])]
        : leftover,
    };
  }, [visibleMessages, allProposals, streaming]);

  const sessions = sessionsQuery.data ?? [];
  const activeSession = useMemo(
    () => sessions.find((s) => s.id === activeSessionId) ?? messagesQuery.data?.session ?? null,
    [sessions, activeSessionId, messagesQuery.data?.session]
  );

  if (statusQuery.isLoading) {
    return (
      <div className="flex h-full min-h-0 flex-1 items-center justify-center bg-[var(--md-sys-color-surface)] text-sm text-[var(--md-sys-color-on-surface-variant)]">
        正在加载工作台...
      </div>
    );
  }

  if (statusQuery.data && !statusQuery.data.assistant_enabled) {
    return (
      <div className="flex h-full min-h-0 flex-1 items-center justify-center bg-[var(--md-sys-color-surface)] p-6">
        <div className="lt-card max-w-md w-full p-6 text-center space-y-4">
          <span className="mx-auto inline-flex h-12 w-12 items-center justify-center rounded-2xl bg-[var(--md-sys-color-primary-container)] text-[var(--md-sys-color-on-primary-container)]">
            <Sparkles className="h-6 w-6" aria-hidden="true" />
          </span>
          <div className="space-y-1">
            <h2 className="text-base font-semibold text-[var(--md-sys-color-on-surface)]">
              AI 助手暂未开启
            </h2>
            <p className="text-sm text-[var(--md-sys-color-on-surface-variant)]">
              {user?.system_role === "admin"
                ? "请前往个人设置 → AI 模型配置模型服务商并打开「AI 助手」开关。"
                : "请联系律所管理员在后台开启 AI 助手功能。"}
            </p>
          </div>
          {user?.system_role === "admin" && (
            <Link to="/settings?tab=ai" className="lt-btn-primary inline-flex">
              前往配置
            </Link>
          )}
        </div>
      </div>
    );
  }

  const renderSessionSidebar = (isMobileDrawer: boolean) => (
    <div className="flex h-full w-[236px] flex-col bg-[var(--md-sys-color-surface-container-low)]">
      {/* Compact seamless top bar inside history rail */}
      <div className="flex h-14 lg:h-16 shrink-0 items-center justify-between gap-2 px-3">
        <button
          type="button"
          disabled={createSessionMut.isPending}
          onClick={() => createSessionMut.mutate({})}
          className="inline-flex h-8 items-center gap-1.5 rounded-full bg-[var(--md-sys-color-primary-container)] px-3 text-xs font-semibold text-[var(--md-sys-color-on-primary-container)] transition-colors hover:bg-[#cdddf8] disabled:cursor-not-allowed disabled:opacity-55"
        >
          <MessageSquarePlus className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span>新对话</span>
        </button>

        <button
          type="button"
          aria-label="收起历史对话"
          title="收起历史对话"
          onClick={() => {
            if (isMobileDrawer) setMobileHistoryOpen(false);
            else setHistoryCollapsed(true);
          }}
          className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-black/[0.05] hover:text-[var(--md-sys-color-on-surface)]"
        >
          <PanelLeftClose className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>

      {/* Session items */}
      <div className="flex-1 min-h-0 overflow-y-auto px-2 pb-3 pt-0.5 space-y-0.5">
        {sessions.length === 0 ? (
          <div className="flex h-full flex-col items-center justify-center gap-2 pb-12 text-[var(--md-sys-color-on-surface-variant)]">
            <MessageSquare className="h-5 w-5 opacity-35" aria-hidden="true" />
            <span className="text-xs opacity-65">暂无历史对话</span>
          </div>
        ) : (
          sessions.map((sess) => {
            const active = sess.id === activeSessionId;
            const isRenaming = renamingId === sess.id;

            return (
              <div
                key={sess.id}
                className={`group flex items-center gap-1.5 rounded-xl px-2.5 py-2 transition-colors ${
                  active
                    ? "bg-[var(--md-sys-color-secondary-container)] text-[var(--md-sys-color-on-secondary-container)]"
                    : "text-[var(--md-sys-color-on-surface)] hover:bg-black/[0.04]"
                }`}
              >
                {isRenaming ? (
                  <form
                    className="flex min-w-0 flex-1 items-center gap-1"
                    onSubmit={(e) => {
                      e.preventDefault();
                      const trimmed = renameText.trim();
                      if (trimmed) {
                        renameSessionMut.mutate({ id: sess.id, title: trimmed });
                      } else {
                        setRenamingId(null);
                      }
                    }}
                  >
                    <input
                      type="text"
                      autoFocus
                      aria-label="会话标题"
                      value={renameText}
                      onChange={(e) => setRenameText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Escape") setRenamingId(null);
                      }}
                      className="lt-input min-w-0 flex-1 py-1 px-2 text-xs"
                    />
                    <button
                      type="submit"
                      aria-label="保存标题"
                      className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full hover:bg-black/10"
                    >
                      <Check className="h-3.5 w-3.5" aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      aria-label="取消重命名"
                      onClick={() => setRenamingId(null)}
                      className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full hover:bg-black/10"
                    >
                      <X className="h-3.5 w-3.5" aria-hidden="true" />
                    </button>
                  </form>
                ) : (
                  <>
                    <button
                      type="button"
                      onClick={() => {
                        setActiveSessionId(sess.id);
                        setStreamError(null);
                        setPendingAttachments([]);
                        setMobileHistoryOpen(false);
                      }}
                      className="min-w-0 flex-1 text-left"
                    >
                      <p className={`truncate text-[13px] ${active ? "font-semibold" : "font-medium"}`}>
                        {sess.title}
                      </p>
                      <p className="mt-0.5 text-[11px] opacity-60 tabular-nums">
                        {formatShortTime(sess.updated_at)}
                      </p>
                    </button>

                    <div className="flex shrink-0 items-center gap-0.5 opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
                      <button
                        type="button"
                        aria-label="重命名对话"
                        title="重命名"
                        onClick={() => {
                          setRenamingId(sess.id);
                          setRenameText(sess.title);
                        }}
                        className="inline-flex h-6 w-6 items-center justify-center rounded-full hover:bg-black/10"
                      >
                        <Edit3 className="h-3 w-3" aria-hidden="true" />
                      </button>
                      <button
                        type="button"
                        aria-label="删除对话"
                        title="删除"
                        onClick={() => setDeleteTarget(sess)}
                        className="inline-flex h-6 w-6 items-center justify-center rounded-full hover:bg-black/10 hover:text-[var(--md-sys-color-error)]"
                      >
                        <Trash2 className="h-3 w-3" aria-hidden="true" />
                      </button>
                    </div>
                  </>
                )}
              </div>
            );
          })
        )}
      </div>
    </div>
  );

  const hasConversation = visibleMessages.length > 0 || Boolean(streaming);
  const showHeaderTitle = Boolean(
    activeSession && (hasConversation || (activeSession.title && activeSession.title !== "新对话"))
  );

  return (
    <div className="flex h-full min-h-0 flex-col bg-[var(--md-sys-color-surface)]">
      <div className="relative flex min-h-0 flex-1 flex-row overflow-hidden bg-[var(--md-sys-color-surface)]">
      {/* Desktop collapsible history sidebar */}
      <aside
        aria-label="历史对话列表"
        aria-hidden={historyCollapsed}
        className={`hidden lg:flex shrink-0 flex-col overflow-hidden bg-[var(--md-sys-color-surface-container-low)] transition-[width,opacity] duration-200 ease-out ${
          historyCollapsed
            ? "w-0 opacity-0 pointer-events-none"
            : "w-[236px] border-r border-black/[0.06] opacity-100"
        }`}
      >
        {renderSessionSidebar(false)}
      </aside>

      {/* Mobile slide-over history drawer */}
      {mobileHistoryOpen && (
        <div className="absolute inset-0 z-30 flex lg:hidden">
          <div className="h-full border-r border-border/45 shadow-xl">
            {renderSessionSidebar(true)}
          </div>
          <button
            type="button"
            aria-label="关闭历史对话栏"
            onClick={() => setMobileHistoryOpen(false)}
            className="flex-1 bg-black/25 backdrop-blur-[1px]"
          />
        </div>
      )}

      {/* Unified seamless main chat canvas */}
      <div className="flex min-w-0 min-h-0 flex-1 flex-col bg-[var(--md-sys-color-surface)]">
        {/* Seamless floating inline top controls (zero border / zero split gray bar) */}
        <div className="flex h-14 lg:h-16 shrink-0 items-center justify-between gap-3 px-4 sm:px-6">
          <div className="flex min-w-0 items-center gap-1.5">
            {/* Mobile history drawer toggle */}
            <button
              type="button"
              aria-label="展开历史对话"
              title="历史对话"
              onClick={() => setMobileHistoryOpen(true)}
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-black/[0.05] hover:text-[var(--md-sys-color-on-surface)] lg:hidden"
            >
              <PanelLeftOpen className="h-4 w-4" aria-hidden="true" />
            </button>

            {/* Desktop expand + quick new chat when history sidebar is collapsed */}
            {historyCollapsed && (
              <div className="hidden lg:flex items-center gap-1">
                <button
                  type="button"
                  aria-label="展开历史对话"
                  title="展开历史对话"
                  onClick={() => setHistoryCollapsed(false)}
                  className="inline-flex h-8 w-8 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-black/[0.05] hover:text-[var(--md-sys-color-on-surface)]"
                >
                  <PanelLeftOpen className="h-4 w-4" aria-hidden="true" />
                </button>
                <button
                  type="button"
                  disabled={createSessionMut.isPending}
                  aria-label="新建对话"
                  title="新建对话"
                  onClick={() => createSessionMut.mutate({})}
                  className="inline-flex h-8 items-center gap-1.5 rounded-full px-2.5 text-xs font-medium text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-black/[0.05] hover:text-[var(--md-sys-color-on-surface)] disabled:opacity-55"
                >
                  <MessageSquarePlus className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>新对话</span>
                </button>
              </div>
            )}

            {/* Mobile quick new chat */}
            <button
              type="button"
              disabled={createSessionMut.isPending}
              aria-label="新建对话"
              title="新建对话"
              onClick={() => createSessionMut.mutate({})}
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-black/[0.05] hover:text-[var(--md-sys-color-on-surface)] lg:hidden"
            >
              <MessageSquarePlus className="h-4 w-4" aria-hidden="true" />
            </button>

            {showHeaderTitle && (
              <h1 className="ml-1 truncate text-[13.5px] font-medium text-[var(--md-sys-color-on-surface-variant)]">
                {activeSession!.title}
              </h1>
            )}
          </div>
        </div>

        {/* Messages viewport or centered empty state */}
        {!hasConversation ? (
          <div className="flex flex-1 min-h-0 flex-col items-center justify-center overflow-y-auto px-4 pb-6 sm:px-6">
            <div className="mx-auto flex w-full max-w-2xl flex-col items-center text-center space-y-5">
              <span className="inline-flex h-12 w-12 items-center justify-center rounded-2xl bg-[var(--md-sys-color-primary-container)] text-[var(--md-sys-color-on-primary-container)] shadow-sm">
                <Sparkles className="h-6 w-6" aria-hidden="true" />
              </span>
              <h2 className="text-xl font-semibold tracking-tight text-[var(--md-sys-color-on-surface)]">
                今天需要协助处理什么案件事务？
              </h2>
              <div className="flex flex-wrap justify-center gap-2 max-w-xl">
                {STARTER_PROMPTS.map((prompt) => (
                  <button
                    key={prompt}
                    type="button"
                    onClick={() => void handleSend(prompt)}
                    className="lt-chip cursor-pointer px-3.5 py-1.5 text-xs shadow-[0_1px_2px_rgb(15_23_42/0.03)]"
                  >
                    {prompt}
                  </button>
                ))}
              </div>
              {streamError && (
                <div role="alert" className="lt-alert-error flex w-full max-w-lg items-center justify-between gap-2 text-left">
                  <span>{streamError}</span>
                  <button
                    type="button"
                    aria-label="关闭错误提示"
                    onClick={() => setStreamError(null)}
                    className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full hover:bg-black/10"
                  >
                    <X className="h-3.5 w-3.5" aria-hidden="true" />
                  </button>
                </div>
              )}
            </div>
          </div>
        ) : (
          <div className="flex-1 min-h-0 overflow-y-auto px-4 pt-1 pb-6 sm:px-6">
            <div className="mx-auto max-w-3xl space-y-4">
              {displayItems.map((item) => {
                if (item.kind === "user") {
                  const msg = item.message;
                  return (
                    <div key={item.key} className="flex justify-end">
                      <div className="max-w-[82%] rounded-[20px] bg-[var(--md-sys-color-primary-container)] px-4 py-3 text-sm text-[var(--md-sys-color-on-primary-container)] space-y-2">
                        {msg.attachments && msg.attachments.length > 0 && (
                          <div className="flex flex-wrap gap-1.5">
                            {msg.attachments.map((att, idx) => {
                              const attId =
                                typeof att.attachment_id === "string"
                                  ? att.attachment_id
                                  : `${msg.id}-att-${idx}`;
                              const fileName =
                                typeof att.file_name === "string"
                                  ? att.file_name
                                  : "附件";
                              return (
                                <span
                                  key={attId}
                                  className="inline-flex items-center gap-1 rounded-full bg-white/75 px-2.5 py-0.5 text-xs font-medium text-[var(--md-sys-color-on-surface)]"
                                >
                                  <FileText className="h-3 w-3 shrink-0" aria-hidden="true" />
                                  <span className="max-w-[180px] truncate">{fileName}</span>
                                </span>
                              );
                            })}
                          </div>
                        )}
                        <p className="whitespace-pre-wrap break-words leading-relaxed">
                          {msg.content}
                        </p>
                      </div>
                    </div>
                  );
                }

                return (
                  <div key={item.key} className="w-full space-y-2.5">
                    <div className="w-full rounded-[20px] border border-border/60 bg-[var(--md-sys-color-surface-container-lowest)] px-4 py-3.5 shadow-[0_1px_3px_rgb(15_23_42/0.03)]">
                      {item.reasoningText && (
                        <ThinkingCollapsible text={item.reasoningText} />
                      )}
                      {item.toolItems.length > 0 && (
                        <ToolCallStrip items={item.toolItems} />
                      )}
                      {item.content && <MarkdownContent content={item.content} />}
                    </div>

                    {item.proposals.map((proposal) => (
                      <ProposalCard
                        key={proposal.id}
                        proposal={proposal}
                        busy={proposalBusyId === proposal.id}
                        onConfirm={(id) => void handleProposalAction(id, "confirm")}
                        onCancel={(id) => void handleProposalAction(id, "cancel")}
                      />
                    ))}
                  </div>
                );
              })}

              {/* Active streaming reply (same w-full width as ProposalCard & composer) */}
              {streaming && (
                <div className="w-full space-y-2.5">
                  <div className="w-full rounded-[20px] border border-border/60 bg-[var(--md-sys-color-surface-container-lowest)] px-4 py-3.5 shadow-[0_1px_3px_rgb(15_23_42/0.03)]">
                    {(streaming.reasoning || streaming.isThinking) && (
                      <ThinkingCollapsible
                        text={streaming.reasoning}
                        isStreaming={streaming.isThinking}
                      />
                    )}
                    {streaming.tools.length > 0 && (
                      <ToolCallStrip items={streaming.tools} />
                    )}
                    {streaming.content ? (
                      <MarkdownContent content={streaming.content} />
                    ) : (
                      !streaming.isThinking &&
                      streaming.tools.length === 0 && (
                        <div className="flex items-center gap-2 text-xs text-[var(--md-sys-color-on-surface-variant)]">
                          <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                          <span>正在回复…</span>
                        </div>
                      )
                    )}
                  </div>
                </div>
              )}

              {/* Trailing / live streaming confirmation proposals */}
              {trailingProposals.length > 0 && (
                <div className="w-full space-y-2.5">
                  {trailingProposals.map((proposal) => (
                    <ProposalCard
                      key={proposal.id}
                      proposal={proposal}
                      busy={proposalBusyId === proposal.id}
                      onConfirm={(id) => void handleProposalAction(id, "confirm")}
                      onCancel={(id) => void handleProposalAction(id, "cancel")}
                    />
                  ))}
                </div>
              )}

              {streamError && (
                <div role="alert" className="lt-alert-error flex items-center justify-between gap-2">
                  <span>{streamError}</span>
                  <button
                    type="button"
                    aria-label="关闭错误提示"
                    onClick={() => setStreamError(null)}
                    className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full hover:bg-black/10"
                  >
                    <X className="h-3.5 w-3.5" aria-hidden="true" />
                  </button>
                </div>
              )}

              <div ref={messagesEndRef} />
            </div>
          </div>
        )}

        {/* Seamless floating composer (transparent outer wrapper — zero white edges) */}
        <div className="shrink-0 px-4 pb-5 pt-2 sm:px-6">
          <div
            onDragOver={(e) => {
              e.preventDefault();
              setDraggingFiles(true);
            }}
            onDragLeave={() => setDraggingFiles(false)}
            onDrop={handleDropFiles}
            className={`mx-auto max-w-3xl rounded-[24px] border transition-[border-color,box-shadow,background-color] ${
              draggingFiles
                ? "border-[var(--md-sys-color-primary)] bg-primary-container/25 shadow-md"
                : "border-border/80 bg-[var(--md-sys-color-surface-container-lowest)] shadow-[0_2px_14px_rgb(15_23_42/0.055),0_1px_3px_rgb(15_23_42/0.03)] focus-within:border-primary/45 focus-within:shadow-[0_4px_20px_rgb(24_61_122/0.09)]"
            }`}
          >
            {/* Pending attachments strip */}
            {(pendingAttachments.length > 0 || uploadingFiles) && (
              <div className="flex flex-wrap items-center gap-1.5 px-4 pt-3">
                {pendingAttachments.map((att) => (
                  <span
                    key={att.attachment_id}
                    className="inline-flex items-center gap-1.5 rounded-full border border-[var(--md-sys-color-outline-variant)] bg-[var(--md-sys-color-surface-container-low)] px-2.5 py-1 text-xs text-[var(--md-sys-color-on-surface)]"
                  >
                    <FileText className="h-3.5 w-3.5 shrink-0 text-[var(--md-sys-color-primary)]" />
                    <span className="max-w-[180px] truncate font-medium">{att.file_name}</span>
                    <span className="text-[11px] text-[var(--md-sys-color-on-surface-variant)]">
                      {(att.size_bytes / 1024).toFixed(0)}KB
                    </span>
                    <button
                      type="button"
                      aria-label={`移除附件 ${att.file_name}`}
                      onClick={() =>
                        setPendingAttachments((prev) =>
                          prev.filter((a) => a.attachment_id !== att.attachment_id)
                        )
                      }
                      className="inline-flex h-4 w-4 items-center justify-center rounded-full hover:bg-black/10"
                    >
                      <X className="h-3 w-3" aria-hidden="true" />
                    </button>
                  </span>
                ))}
                {uploadingFiles && (
                  <span className="inline-flex items-center gap-1 text-xs text-[var(--md-sys-color-on-surface-variant)]">
                    <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                    <span>正在解析附件…</span>
                  </span>
                )}
              </div>
            )}

            {/* Input area */}
            <div className="px-4 pt-3.5 pb-1.5">
              <textarea
                ref={textareaRef}
                rows={2}
                value={inputText}
                onChange={(e) => setInputText(e.target.value)}
                onKeyDown={handleTextareaKeyDown}
                placeholder="输入指令或问题，Enter 发送，Shift+Enter 换行，可拖入 PDF / 图片"
                aria-label="输入对话内容"
                className="w-full resize-none bg-transparent text-sm text-[var(--md-sys-color-on-surface)] placeholder:text-muted-foreground/75 focus:outline-none"
              />
            </div>

            {/* Bottom pill controls & send button */}
            <div className="flex flex-wrap items-center justify-between gap-2 px-3 pb-2.5 pt-1">
              <div className="flex flex-wrap items-center gap-1.5">
                {/* Model pill */}
                <div className="relative inline-flex items-center">
                  <Cpu
                    className="pointer-events-none absolute left-2.5 h-3.5 w-3.5 text-[var(--md-sys-color-primary)] z-10"
                    aria-hidden="true"
                  />
                  <MdSelect
                    aria-label="选择模型"
                    value={selectedModelId}
                    disabled={availableModels.length === 0 || Boolean(streaming)}
                    onChange={(e) => setSelectedModelId(e.target.value)}
                    className="!min-h-8 !rounded-full !border-border/70 !bg-[var(--md-sys-color-surface-container-low)] hover:!bg-[var(--md-sys-color-surface-container)] !py-1 !pl-7 !pr-7 !text-xs !w-auto max-w-[180px]"
                  >
                    {availableModels.length === 0 ? (
                      <option value="">未配置模型</option>
                    ) : (
                      availableModels.map((m) => (
                        <option key={m.id} value={m.id}>
                          {m.label}
                        </option>
                      ))
                    )}
                  </MdSelect>
                </div>

                {/* Dynamic thinking level control based on current model capabilities */}
                {modelThinkingLevels.length === 1 && (
                  <span className="inline-flex min-h-8 items-center gap-1.5 rounded-full border border-border/70 bg-[var(--md-sys-color-surface-container-low)] px-3 py-1 text-xs font-medium text-[var(--md-sys-color-on-surface-variant)]">
                    <BrainCircuit
                      className="h-3.5 w-3.5 shrink-0 text-[var(--md-sys-color-primary)]"
                      aria-hidden="true"
                    />
                    <span>深度思考</span>
                  </span>
                )}
                {modelThinkingLevels.length >= 2 && (
                  <div className="relative inline-flex items-center">
                    <BrainCircuit
                      className="pointer-events-none absolute left-2.5 h-3.5 w-3.5 text-[var(--md-sys-color-primary)] z-10"
                      aria-hidden="true"
                    />
                    <MdSelect
                      aria-label="思考档位"
                      value={effectiveThinkingLevel}
                      disabled={Boolean(streaming)}
                      onChange={(e) => setThinkingLevel(e.target.value as ThinkingLevel)}
                      className="!min-h-8 !rounded-full !border-primary/30 !bg-[var(--md-sys-color-surface-container-low)] hover:!bg-[var(--md-sys-color-surface-container)] !text-[var(--md-sys-color-primary)] !font-medium !py-1 !pl-7 !pr-7 !text-xs !w-auto"
                    >
                      {modelThinkingLevels.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {formatThinkingOptionLabel(opt)}
                        </option>
                      ))}
                    </MdSelect>
                  </div>
                )}

                {/* Attachment upload button (wrapped in components/ui) */}
                <MdFilePickerButton
                  accept=".pdf,image/png,image/jpeg,image/webp"
                  disabled={uploadingFiles || Boolean(streaming)}
                  onSelect={(files) => void handleUploadFiles(files)}
                  ariaLabel="上传 PDF 或图片附件"
                  title="上传 PDF 或图片附件"
                  className="lt-chip !border-border/70 !bg-[var(--md-sys-color-surface-container-low)] hover:!bg-[var(--md-sys-color-surface-container)] cursor-pointer disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <Paperclip className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  <span>附件</span>
                </MdFilePickerButton>

                {/* Optional bound case pill */}
                <div className="relative inline-flex items-center">
                  <Briefcase
                    className="pointer-events-none absolute left-2.5 h-3.5 w-3.5 text-[var(--md-sys-color-on-surface-variant)] z-10"
                    aria-hidden="true"
                  />
                  <MdSelect
                    aria-label="关联案件"
                    value={boundCaseId ? String(boundCaseId) : ""}
                    disabled={Boolean(streaming)}
                    onChange={(e) =>
                      void updateBoundCase(e.target.value ? Number(e.target.value) : null)
                    }
                    className="!min-h-8 !rounded-full !border-border/70 !bg-[var(--md-sys-color-surface-container-low)] hover:!bg-[var(--md-sys-color-surface-container)] !py-1 !pl-7 !pr-7 !text-xs !w-auto max-w-[190px]"
                  >
                    <option value="">不关联案件</option>
                    {(casesQuery.data ?? []).map((c) => (
                      <option key={c.id} value={String(c.id)}>
                        {c.case_title}
                      </option>
                    ))}
                  </MdSelect>
                </div>
              </div>

              {/* Send / Stop button */}
              <div>
                {streaming ? (
                  <button
                    type="button"
                    onClick={handleStopStream}
                    className="lt-btn-secondary min-h-8 px-3.5 py-1 text-xs"
                  >
                    <Square className="h-3 w-3 fill-current" aria-hidden="true" />
                    <span>停止</span>
                  </button>
                ) : (
                  <button
                    type="button"
                    disabled={
                      (!inputText.trim() && pendingAttachments.length === 0) ||
                      uploadingFiles ||
                      availableModels.length === 0
                    }
                    onClick={() => void handleSend()}
                    className="lt-btn-primary min-h-8 px-4 py-1 text-xs"
                  >
                    <SendHorizontal className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>发送</span>
                  </button>
                )}
              </div>
            </div>
          </div>
        </div>
      </div>

      </div>

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onClose={() => setDeleteTarget(null)}
        onConfirm={() => {
          if (deleteTarget) deleteSessionMut.mutate(deleteTarget.id);
        }}
        title="删除对话"
        description={`确认删除「${deleteTarget?.title ?? "该对话"}」及其全部消息记录吗？此操作无法撤销。`}
        confirmLabel="确认删除"
        tone="danger"
        loading={deleteSessionMut.isPending}
      />
    </div>
  );
}
