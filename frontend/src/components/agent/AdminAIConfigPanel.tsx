import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  CheckCircle2,
  Eye,
  EyeOff,
  Loader2,
  PlugZap,
  Plus,
  RefreshCw,
  Save,
  Sparkles,
  Trash2,
  XCircle,
} from "lucide-react";
import { agentApi } from "@/api/client";
import { ConfirmDialog, MdSelect, MdSwitch } from "@/components/ui";
import type {
  AgentModelConfig,
  AgentProtocol,
  AgentProviderConfigWrite,
  AgentTestProviderResponse,
} from "@/types/api";

interface EditableProvider {
  id: string;
  label: string;
  protocol: AgentProtocol;
  base_url: string;
  api_key: string;
  has_api_key: boolean;
  api_key_masked?: string | null;
  models: AgentModelConfig[];
}

const PROTOCOL_OPTIONS: Array<{
  value: AgentProtocol;
  label: string;
  defaultUrl: string;
}> = [
  {
    value: "openai_responses",
    label: "OpenAI Responses",
    defaultUrl: "https://api.openai.com/v1",
  },
  {
    value: "openai_compatible",
    label: "OpenAI 兼容（DeepSeek / Qwen 等）",
    defaultUrl: "https://api.deepseek.com/v1",
  },
  {
    value: "anthropic",
    label: "Anthropic (Claude)",
    defaultUrl: "https://api.anthropic.com",
  },
  {
    value: "gemini",
    label: "Google Gemini",
    defaultUrl: "https://generativelanguage.googleapis.com",
  },
];

const DEFAULT_URLS = new Set(PROTOCOL_OPTIONS.map((p) => p.defaultUrl));

function newProviderId(): string {
  return `provider-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
}

export function AdminAIConfigPanel() {
  const queryClient = useQueryClient();

  const [assistantEnabled, setAssistantEnabled] = useState(false);
  const [proactiveEnabled, setProactiveEnabled] = useState(false);
  const [defaultModelId, setDefaultModelId] = useState<string>("");
  const [providers, setProviders] = useState<EditableProvider[]>([]);
  const [initialized, setInitialized] = useState(false);

  const [revealedKeys, setRevealedKeys] = useState<Record<string, boolean>>({});
  const [fetchedModelsByProvider, setFetchedModelsByProvider] = useState<
    Record<string, AgentModelConfig[]>
  >({});
  const [fetchingProviderId, setFetchingProviderId] = useState<string | null>(null);
  const [testingProviderId, setTestingProviderId] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<
    Record<string, { ok: boolean; message: string; latencyMs?: number }>
  >({});
  const [deleteTargetId, setDeleteTargetId] = useState<string | null>(null);

  const [feedback, setFeedback] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const configQuery = useQuery({
    queryKey: ["agent", "admin-config"],
    queryFn: agentApi.getAdminConfig,
  });

  useEffect(() => {
    if (!configQuery.data || initialized) return;
    const cfg = configQuery.data;
    setAssistantEnabled(cfg.assistant_enabled);
    setProactiveEnabled(cfg.proactive_enabled);
    setDefaultModelId(cfg.default_model_id ?? "");
    setProviders(
      (cfg.providers ?? []).map((p) => ({
        id: p.id,
        label: p.label,
        protocol: p.protocol,
        base_url: p.base_url,
        api_key: "",
        has_api_key: p.has_api_key,
        api_key_masked: p.api_key_masked,
        models: (p.models ?? []).map((m) => ({
          id: m.id,
          label: m.label,
          supports_thinking: Boolean(m.supports_thinking),
          supports_vision: Boolean(m.supports_vision),
        })),
      }))
    );
    setInitialized(true);
  }, [configQuery.data, initialized]);

  const allModelOptions = useMemo(() => {
    const out: Array<{ id: string; label: string; providerLabel: string }> = [];
    for (const p of providers) {
      for (const m of p.models) {
        const trimmedId = m.id.trim();
        if (!trimmedId) continue;
        out.push({
          id: trimmedId,
          label: m.label.trim() || trimmedId,
          providerLabel: p.label.trim() || "未命名服务商",
        });
      }
    }
    return out;
  }, [providers]);

  const saveMut = useMutation({
    mutationFn: async () => {
      const cleanedProviders: AgentProviderConfigWrite[] = providers.map((p) => ({
        id: p.id,
        label: p.label.trim() || "默认服务商",
        protocol: p.protocol,
        base_url: p.base_url.trim(),
        ...(p.api_key.trim() ? { api_key: p.api_key.trim() } : {}),
        models: p.models
          .filter((m) => m.id.trim().length > 0)
          .map((m) => ({
            id: m.id.trim(),
            label: m.label.trim() || m.id.trim(),
            supports_thinking: m.supports_thinking,
            supports_vision: m.supports_vision,
          })),
      }));

      const validModelIds = new Set(
        cleanedProviders.flatMap((p) => p.models.map((m) => m.id))
      );
      const resolvedDefault =
        defaultModelId && validModelIds.has(defaultModelId)
          ? defaultModelId
          : cleanedProviders[0]?.models[0]?.id ?? null;

      return agentApi.updateAdminConfig({
        assistant_enabled: assistantEnabled,
        proactive_enabled: proactiveEnabled,
        default_model_id: resolvedDefault,
        providers: cleanedProviders,
      });
    },
    onSuccess: (saved) => {
      setAssistantEnabled(saved.assistant_enabled);
      setProactiveEnabled(saved.proactive_enabled);
      setDefaultModelId(saved.default_model_id ?? "");
      setProviders(
        (saved.providers ?? []).map((p) => ({
          id: p.id,
          label: p.label,
          protocol: p.protocol,
          base_url: p.base_url,
          api_key: "",
          has_api_key: p.has_api_key,
          api_key_masked: p.api_key_masked,
          models: p.models ?? [],
        }))
      );
      setErrorMsg(null);
      setFeedback("AI 助手配置已保存");
      queryClient.invalidateQueries({ queryKey: ["agent", "status"] });
      queryClient.invalidateQueries({ queryKey: ["agent", "admin-config"] });
    },
    onError: (err: Error) => {
      setFeedback(null);
      setErrorMsg(err.message || "保存 AI 配置失败");
    },
  });

  const addProvider = () => {
    const id = newProviderId();
    setProviders((prev) => [
      ...prev,
      {
        id,
        label: prev.length === 0 ? "主力模型服务" : `模型服务 ${prev.length + 1}`,
        protocol: "openai_compatible",
        base_url: "https://api.deepseek.com/v1",
        api_key: "",
        has_api_key: false,
        models: [],
      },
    ]);
  };

  const updateProvider = (
    providerId: string,
    updater: (p: EditableProvider) => EditableProvider
  ) => {
    setProviders((prev) =>
      prev.map((p) => (p.id === providerId ? updater(p) : p))
    );
  };

  const handleProtocolChange = (providerId: string, protocol: AgentProtocol) => {
    const meta = PROTOCOL_OPTIONS.find((o) => o.value === protocol);
    updateProvider(providerId, (p) => {
      const shouldReplaceUrl = !p.base_url.trim() || DEFAULT_URLS.has(p.base_url.trim());
      return {
        ...p,
        protocol,
        base_url: shouldReplaceUrl && meta ? meta.defaultUrl : p.base_url,
      };
    });
  };

  const addModelRow = (providerId: string) => {
    updateProvider(providerId, (p) => ({
      ...p,
      models: [
        ...p.models,
        { id: "", label: "", supports_thinking: false, supports_vision: false },
      ],
    }));
  };

  const updateModelRow = (
    providerId: string,
    index: number,
    patch: Partial<AgentModelConfig>
  ) => {
    updateProvider(providerId, (p) => ({
      ...p,
      models: p.models.map((m, i) => (i === index ? { ...m, ...patch } : m)),
    }));
  };

  const removeModelRow = (providerId: string, index: number) => {
    updateProvider(providerId, (p) => ({
      ...p,
      models: p.models.filter((_, i) => i !== index),
    }));
  };

  const addFetchedModel = (providerId: string, model: AgentModelConfig) => {
    updateProvider(providerId, (p) => {
      if (p.models.some((m) => m.id === model.id)) return p;
      return { ...p, models: [...p.models, model] };
    });
  };

  const handleFetchModels = async (provider: EditableProvider) => {
    setFetchingProviderId(provider.id);
    setErrorMsg(null);
    try {
      const res = await agentApi.fetchModels({
        provider_id: provider.has_api_key ? provider.id : null,
        protocol: provider.protocol,
        base_url: provider.base_url.trim(),
        api_key: provider.api_key.trim() || null,
      });
      setFetchedModelsByProvider((prev) => ({
        ...prev,
        [provider.id]: res.models ?? [],
      }));
      if ((res.models ?? []).length === 0) {
        setFeedback("未从该接口拉取到可用模型，请手动添加模型名称");
      }
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "拉取模型列表失败");
    } finally {
      setFetchingProviderId(null);
    }
  };

  const handleTestProvider = async (provider: EditableProvider) => {
    const firstModel = provider.models.find((m) => m.id.trim());
    if (!firstModel) {
      setTestResults((prev) => ({
        ...prev,
        [provider.id]: { ok: false, message: "请先添加至少一个模型再测试连接" },
      }));
      return;
    }
    setTestingProviderId(provider.id);
    setTestResults((prev) => {
      const next = { ...prev };
      delete next[provider.id];
      return next;
    });
    try {
      const res: AgentTestProviderResponse = await agentApi.testProvider({
        provider_id: provider.has_api_key ? provider.id : null,
        protocol: provider.protocol,
        base_url: provider.base_url.trim(),
        api_key: provider.api_key.trim() || null,
        model_id: firstModel.id.trim(),
        supports_thinking: firstModel.supports_thinking,
      });
      const summary = res.ok
        ? res.tool_calling_ok
          ? "连接正常 · 支持工具调用"
          : "连接正常 · 基础对话可用"
        : res.error || "连接测试未通过";
      setTestResults((prev) => ({
        ...prev,
        [provider.id]: { ok: res.ok, message: summary, latencyMs: res.latency_ms },
      }));
    } catch (err) {
      setTestResults((prev) => ({
        ...prev,
        [provider.id]: {
          ok: false,
          message: err instanceof Error ? err.message : "连接测试失败",
        },
      }));
    } finally {
      setTestingProviderId(null);
    }
  };

  const deleteTarget = providers.find((p) => p.id === deleteTargetId) ?? null;

  return (
    <section aria-label="AI 助手配置" className="lt-card p-5 space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <span className="inline-flex h-9 w-9 items-center justify-center rounded-full bg-[var(--md-sys-color-primary-container)] text-[var(--md-sys-color-on-primary-container)]">
            <Sparkles className="h-4 w-4" aria-hidden="true" />
          </span>
          <h2 className="text-base font-semibold text-[var(--md-sys-color-on-surface)]">
            AI 助手与模型配置
          </h2>
        </div>

        <button
          type="button"
          disabled={saveMut.isPending || configQuery.isLoading}
          onClick={() => saveMut.mutate()}
          className="lt-btn-primary"
        >
          {saveMut.isPending ? (
            <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
          ) : (
            <Save className="h-4 w-4" aria-hidden="true" />
          )}
          <span>{saveMut.isPending ? "保存中..." : "保存 AI 配置"}</span>
        </button>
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

      {configQuery.isLoading ? (
        <p className="py-8 text-center text-sm text-[var(--md-sys-color-on-surface-variant)]">
          正在加载 AI 配置...
        </p>
      ) : configQuery.isError ? (
        <div role="alert" className="lt-alert-error">
          AI 配置加载失败，请刷新重试。
        </div>
      ) : (
        <>
          {/* Master toggles */}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div className="lt-surface-tonal p-4">
              <MdSwitch
                checked={assistantEnabled}
                onChange={setAssistantEnabled}
                label="AI 助手"
                description="开启后，成员可在侧边栏进入独立对话工作台"
              />
            </div>
            <div className="lt-surface-tonal p-4">
              <MdSwitch
                checked={proactiveEnabled}
                onChange={setProactiveEnabled}
                label="收件箱智能补全"
                description="收件箱解析存在缺漏时辅助提取字段与推荐案件"
              />
            </div>
          </div>

          {/* Default model */}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 items-end">
            <div>
              <label
                htmlFor="ai-default-model"
                className="mb-1 block text-xs font-semibold text-[var(--md-sys-color-on-surface)]"
              >
                默认模型
              </label>
              <MdSelect
                id="ai-default-model"
                value={defaultModelId}
                onChange={(e) => setDefaultModelId(e.target.value)}
                disabled={allModelOptions.length === 0}
              >
                {allModelOptions.length === 0 ? (
                  <option value="">请先在下方添加可用模型</option>
                ) : (
                  <>
                    <option value="">自动选用首个可用模型</option>
                    {allModelOptions.map((opt) => (
                      <option key={opt.id} value={opt.id}>
                        {opt.label}（{opt.providerLabel}）
                      </option>
                    ))}
                  </>
                )}
              </MdSelect>
            </div>
            <div className="flex sm:justify-end">
              <button
                type="button"
                onClick={addProvider}
                className="lt-btn-accent"
              >
                <Plus className="h-4 w-4" aria-hidden="true" />
                <span>添加模型服务商</span>
              </button>
            </div>
          </div>

          {/* Providers list */}
          {providers.length === 0 ? (
            <div className="lt-surface-tonal flex flex-col items-center justify-center gap-3 px-4 py-8 text-center">
              <p className="text-sm text-[var(--md-sys-color-on-surface-variant)]">
                尚未配置模型服务商，添加后即可选用模型并测试连接。
              </p>
              <button type="button" onClick={addProvider} className="lt-btn-secondary">
                <Plus className="h-4 w-4" aria-hidden="true" />
                <span>添加首个服务商</span>
              </button>
            </div>
          ) : (
            <div className="space-y-4">
              {providers.map((provider, providerIdx) => {
                const fetched = fetchedModelsByProvider[provider.id];
                const testRes = testResults[provider.id];
                const keyVisible = Boolean(revealedKeys[provider.id]);

                return (
                  <div
                    key={provider.id}
                    className="rounded-[var(--md-sys-shape-corner-md)] border border-[var(--md-sys-color-outline-variant)] bg-[var(--md-sys-color-surface-container-low)] p-4 space-y-4"
                  >
                    {/* Provider header */}
                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-12 items-end">
                      <div className="sm:col-span-4">
                        <label
                          htmlFor={`ai-provider-label-${providerIdx}`}
                          className="mb-1 block text-xs font-semibold"
                        >
                          服务商名称
                        </label>
                        <input
                          id={`ai-provider-label-${providerIdx}`}
                          type="text"
                          value={provider.label}
                          onChange={(e) =>
                            updateProvider(provider.id, (p) => ({
                              ...p,
                              label: e.target.value,
                            }))
                          }
                          placeholder="如：主力聚合接口 / 官方 Claude"
                          className="lt-input"
                        />
                      </div>

                      <div className="sm:col-span-5">
                        <label
                          htmlFor={`ai-provider-proto-${providerIdx}`}
                          className="mb-1 block text-xs font-semibold"
                        >
                          接口协议
                        </label>
                        <MdSelect
                          id={`ai-provider-proto-${providerIdx}`}
                          value={provider.protocol}
                          onChange={(e) =>
                            handleProtocolChange(
                              provider.id,
                              e.target.value as AgentProtocol
                            )
                          }
                        >
                          {PROTOCOL_OPTIONS.map((opt) => (
                            <option key={opt.value} value={opt.value}>
                              {opt.label}
                            </option>
                          ))}
                        </MdSelect>
                      </div>

                      <div className="sm:col-span-3 flex justify-end">
                        <button
                          type="button"
                          onClick={() => setDeleteTargetId(provider.id)}
                          className="lt-btn-text min-h-9 px-3 text-xs text-[var(--md-sys-color-error)]"
                        >
                          <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                          <span>移除服务商</span>
                        </button>
                      </div>
                    </div>

                    {/* URL + API Key */}
                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                      <div>
                        <label
                          htmlFor={`ai-provider-url-${providerIdx}`}
                          className="mb-1 block text-xs font-semibold"
                        >
                          接口地址
                        </label>
                        <input
                          id={`ai-provider-url-${providerIdx}`}
                          type="url"
                          value={provider.base_url}
                          onChange={(e) =>
                            updateProvider(provider.id, (p) => ({
                              ...p,
                              base_url: e.target.value,
                            }))
                          }
                          placeholder="https://api.example.com/v1"
                          className="lt-input"
                        />
                      </div>

                      <div>
                        <div className="mb-1 flex items-center justify-between gap-2">
                          <label
                            htmlFor={`ai-provider-key-${providerIdx}`}
                            className="block text-xs font-semibold"
                          >
                            API Key
                          </label>
                          {provider.has_api_key && !provider.api_key && (
                            <span className="rounded-full bg-[var(--md-sys-color-tertiary-container)] px-2 py-0.5 text-[11px] font-medium text-[var(--md-sys-color-on-tertiary-container)]">
                              {provider.api_key_masked
                                ? `已加密保存（${provider.api_key_masked}）`
                                : "已加密保存"}
                            </span>
                          )}
                        </div>
                        <div className="relative">
                          <input
                            id={`ai-provider-key-${providerIdx}`}
                            type={keyVisible ? "text" : "password"}
                            autoComplete="new-password"
                            value={provider.api_key}
                            onChange={(e) =>
                              updateProvider(provider.id, (p) => ({
                                ...p,
                                api_key: e.target.value,
                              }))
                            }
                            placeholder={
                              provider.has_api_key
                                ? "留空保持原密钥不变"
                                : "输入服务商 API Key"
                            }
                            className="lt-input pr-10"
                          />
                          <button
                            type="button"
                            aria-label={keyVisible ? "隐藏密钥" : "显示密钥"}
                            onClick={() =>
                              setRevealedKeys((prev) => ({
                                ...prev,
                                [provider.id]: !prev[provider.id],
                              }))
                            }
                            className="absolute right-2 top-1/2 -translate-y-1/2 inline-flex h-7 w-7 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] hover:bg-[var(--md-sys-color-surface-container)]"
                          >
                            {keyVisible ? (
                              <EyeOff className="h-3.5 w-3.5" aria-hidden="true" />
                            ) : (
                              <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                            )}
                          </button>
                        </div>
                      </div>
                    </div>

                    {/* Provider toolbar */}
                    <div className="flex flex-wrap items-center gap-2">
                      <button
                        type="button"
                        disabled={fetchingProviderId === provider.id}
                        onClick={() => void handleFetchModels(provider)}
                        className="lt-btn-secondary min-h-8 px-3 text-xs"
                      >
                        {fetchingProviderId === provider.id ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                        ) : (
                          <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                        )}
                        <span>拉取模型列表</span>
                      </button>

                      <button
                        type="button"
                        disabled={testingProviderId === provider.id}
                        onClick={() => void handleTestProvider(provider)}
                        className="lt-btn-secondary min-h-8 px-3 text-xs"
                      >
                        {testingProviderId === provider.id ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                        ) : (
                          <PlugZap className="h-3.5 w-3.5" aria-hidden="true" />
                        )}
                        <span>测试连接</span>
                      </button>

                      {testRes && (
                        <span
                          className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-medium ${
                            testRes.ok
                              ? "bg-[var(--md-sys-color-tertiary-container)] text-[var(--md-sys-color-on-tertiary-container)]"
                              : "bg-[var(--md-sys-color-error-container)] text-[var(--md-sys-color-on-error-container)]"
                          }`}
                        >
                          {testRes.ok ? (
                            <CheckCircle2 className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                          ) : (
                            <XCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                          )}
                          <span>
                            {testRes.message}
                            {typeof testRes.latencyMs === "number"
                              ? ` (${testRes.latencyMs}ms)`
                              : ""}
                          </span>
                        </span>
                      )}
                    </div>

                    {/* Fetched candidate models */}
                    {fetched && fetched.length > 0 && (
                      <div className="rounded-[var(--md-sys-shape-corner-sm)] border border-[var(--md-sys-color-outline-variant)] bg-[var(--md-sys-color-surface-container-lowest)] p-3 space-y-2">
                        <div className="flex items-center justify-between gap-2 text-xs">
                          <span className="font-semibold text-[var(--md-sys-color-on-surface)]">
                            发现 {fetched.length} 个模型，点击加入可用清单
                          </span>
                          <button
                            type="button"
                            onClick={() =>
                              setFetchedModelsByProvider((prev) => {
                                const next = { ...prev };
                                delete next[provider.id];
                                return next;
                              })
                            }
                            className="lt-btn-text min-h-7 px-2 text-xs"
                          >
                            收起
                          </button>
                        </div>
                        <div className="flex flex-wrap gap-1.5 max-h-36 overflow-y-auto">
                          {fetched.map((m) => {
                            const exists = provider.models.some((cur) => cur.id === m.id);
                            return (
                              <button
                                key={m.id}
                                type="button"
                                disabled={exists}
                                onClick={() => addFetchedModel(provider.id, m)}
                                className={`lt-chip ${
                                  exists ? "opacity-50 cursor-default" : "cursor-pointer"
                                }`}
                              >
                                <Plus className="h-3 w-3" aria-hidden="true" />
                                <span>{m.label || m.id}</span>
                              </button>
                            );
                          })}
                        </div>
                      </div>
                    )}

                    {/* Configured models */}
                    <div className="space-y-2 pt-2 border-t border-border/60">
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-xs font-semibold text-[var(--md-sys-color-on-surface)]">
                          可用模型（{provider.models.length}）
                        </span>
                        <button
                          type="button"
                          onClick={() => addModelRow(provider.id)}
                          className="lt-btn-text min-h-8 px-2.5 text-xs text-[var(--md-sys-color-primary)]"
                        >
                          <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                          <span>手动添加模型</span>
                        </button>
                      </div>

                      {provider.models.length === 0 ? (
                        <p className="text-xs text-[var(--md-sys-color-on-surface-variant)]">
                          暂无模型，可点击「拉取模型列表」或「手动添加模型」。
                        </p>
                      ) : (
                        <div className="space-y-2">
                          {provider.models.map((model, mIdx) => (
                            <div
                              key={`${provider.id}-model-${mIdx}`}
                              className="grid grid-cols-1 gap-2 rounded-[var(--md-sys-shape-corner-sm)] border border-[var(--md-sys-color-outline-variant)] bg-[var(--md-sys-color-surface-container-lowest)] p-2.5 sm:grid-cols-12 items-center"
                            >
                              <div className="sm:col-span-4">
                                <input
                                  type="text"
                                  aria-label="模型名称"
                                  value={model.id}
                                  onChange={(e) =>
                                    updateModelRow(provider.id, mIdx, {
                                      id: e.target.value,
                                      label:
                                        !model.label || model.label === model.id
                                          ? e.target.value
                                          : model.label,
                                    })
                                  }
                                  placeholder="模型标识，如 claude-sonnet-4"
                                  className="lt-input py-1.5 text-xs"
                                />
                              </div>
                              <div className="sm:col-span-3">
                                <input
                                  type="text"
                                  aria-label="显示名称"
                                  value={model.label}
                                  onChange={(e) =>
                                    updateModelRow(provider.id, mIdx, {
                                      label: e.target.value,
                                    })
                                  }
                                  placeholder="显示名称"
                                  className="lt-input py-1.5 text-xs"
                                />
                              </div>
                              <div className="sm:col-span-2 flex items-center gap-2">
                                <MdSwitch
                                  checked={model.supports_thinking}
                                  onChange={(checked) =>
                                    updateModelRow(provider.id, mIdx, {
                                      supports_thinking: checked,
                                    })
                                  }
                                  ariaLabel="支持思考"
                                />
                                <span className="text-xs text-[var(--md-sys-color-on-surface-variant)]">
                                  思考
                                </span>
                              </div>
                              <div className="sm:col-span-2 flex items-center gap-2">
                                <MdSwitch
                                  checked={model.supports_vision}
                                  onChange={(checked) =>
                                    updateModelRow(provider.id, mIdx, {
                                      supports_vision: checked,
                                    })
                                  }
                                  ariaLabel="支持识图"
                                />
                                <span className="text-xs text-[var(--md-sys-color-on-surface-variant)]">
                                  识图
                                </span>
                              </div>
                              <div className="sm:col-span-1 flex justify-end">
                                <button
                                  type="button"
                                  aria-label="删除模型"
                                  onClick={() => removeModelRow(provider.id, mIdx)}
                                  className="inline-flex h-8 w-8 items-center justify-center rounded-full text-[var(--md-sys-color-on-surface-variant)] hover:bg-[var(--md-sys-color-surface-container)] hover:text-[var(--md-sys-color-error)]"
                                >
                                  <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                                </button>
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </>
      )}

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onClose={() => setDeleteTargetId(null)}
        onConfirm={() => {
          if (deleteTargetId) {
            setProviders((prev) => prev.filter((p) => p.id !== deleteTargetId));
          }
          setDeleteTargetId(null);
        }}
        title="移除模型服务商"
        description={`确认移除服务商「${deleteTarget?.label || "未命名服务商"}」及其下全部模型吗？需点击「保存 AI 配置」后生效。`}
        confirmLabel="确认移除"
        tone="danger"
      />
    </section>
  );
}
