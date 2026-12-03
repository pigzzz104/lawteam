import { useEffect, useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, ChevronDown, Eye, EyeOff, Scale } from "lucide-react";
import { ApiError, authApi } from "@/api/client";
import { useAuth } from "@/context/AuthContext";

const DEMO_ACCOUNTS = [
  { username: "partner_admin", label: "张合伙人（管理员）" },
  { username: "lead_lawyer", label: "李主办律师（执业律师）" },
  { username: "legal_assistant", label: "王法务助理（律师助理）" },
] as const;

export function LoginPage() {
  const { login } = useAuth();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  useEffect(() => {
    document.title = "登录 · LawTeam-OS";
  }, []);

  const healthQuery = useQuery({
    queryKey: ["health"],
    queryFn: authApi.health,
    retry: false,
  });

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setErrorMsg(null);
    setSubmitting(true);
    try {
      await login(username.trim(), password);
    } catch (err) {
      if (err instanceof ApiError) {
        setErrorMsg(err.detail);
      } else {
        setErrorMsg("无法连接后端服务，请稍后重试");
      }
    } finally {
      setSubmitting(false);
    }
  };

  const quickLogin = async (demoUsername: string) => {
    setUsername(demoUsername);
    setPassword("LawTeam@2026");
    setErrorMsg(null);
    setSubmitting(true);
    try {
      await login(demoUsername, "LawTeam@2026");
    } catch (err) {
      setErrorMsg(err instanceof ApiError ? err.detail : "登录失败");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <main className="min-h-dvh bg-[var(--md-sys-color-surface)] text-[var(--md-sys-color-on-surface)] flex items-center justify-center p-4 sm:p-8">
      <div className="lt-card w-full max-w-[400px] p-7 sm:p-8 space-y-6">
        <div className="flex items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-[var(--md-sys-color-primary)] text-[var(--md-sys-color-on-primary)] shadow-sm">
              <Scale className="h-5 w-5" aria-hidden="true" />
            </div>
            <h1 className="text-xl font-semibold tracking-tight text-[var(--md-sys-color-on-surface)]">
              LawTeam-OS
            </h1>
          </div>
          {healthQuery.isError && (
            <span className="inline-flex items-center gap-1 rounded-full bg-[var(--md-sys-color-error-container)] px-2.5 py-1 text-xs font-semibold text-[var(--md-sys-color-on-error-container)]">
              <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />
              <span>服务离线</span>
            </span>
          )}
        </div>

        <form onSubmit={handleSubmit} className="space-y-4">
          <div className="space-y-1.5">
            <label
              htmlFor="login-username"
              className="block text-xs font-semibold text-[var(--md-sys-color-on-surface-variant)]"
            >
              用户名 <span aria-hidden="true" className="text-[var(--md-sys-color-error)]">*</span>
            </label>
            <input
              id="login-username"
              name="username"
              type="text"
              autoComplete="username"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              required
              value={username}
              onChange={(e) => {
                setUsername(e.target.value);
                if (errorMsg) setErrorMsg(null);
              }}
              className="lt-input py-2.5 text-base sm:text-sm"
            />
          </div>

          <div className="space-y-1.5">
            <label
              htmlFor="login-password"
              className="block text-xs font-semibold text-[var(--md-sys-color-on-surface-variant)]"
            >
              密码 <span aria-hidden="true" className="text-[var(--md-sys-color-error)]">*</span>
            </label>
            <div className="relative">
              <input
                id="login-password"
                name="password"
                type={showPassword ? "text" : "password"}
                autoComplete="current-password"
                required
                value={password}
                onChange={(e) => {
                  setPassword(e.target.value);
                  if (errorMsg) setErrorMsg(null);
                }}
                className="lt-input py-2.5 pr-11 text-base sm:text-sm"
              />
              <button
                type="button"
                onClick={() => setShowPassword((prev) => !prev)}
                aria-pressed={showPassword}
                aria-label={showPassword ? "隐藏密码" : "显示密码"}
                className="absolute right-2 top-1/2 -translate-y-1/2 rounded-full p-1.5 text-[var(--md-sys-color-on-surface-variant)] hover:bg-[var(--md-sys-color-surface-container)] hover:text-[var(--md-sys-color-on-surface)]"
              >
                {showPassword ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </button>
            </div>
          </div>

          {errorMsg && (
            <div role="alert" className="lt-alert-error">
              {errorMsg}
            </div>
          )}

          <button
            type="submit"
            disabled={submitting}
            className="lt-btn-primary w-full py-2.5 text-sm"
          >
            {submitting ? "正在验证..." : "登录"}
          </button>
        </form>

        {healthQuery.data?.env === "development" && (
          <details className="group border-t border-border/75 pt-4">
            <summary className="flex cursor-pointer list-none items-center justify-between text-xs font-medium text-[var(--md-sys-color-on-surface-variant)] hover:text-[var(--md-sys-color-on-surface)]">
              <span>快速体验账号</span>
              <ChevronDown className="h-4 w-4 transition-transform group-open:rotate-180" />
            </summary>
            <div className="mt-3 grid grid-cols-1 gap-2">
              {DEMO_ACCOUNTS.map((acc) => (
                <button
                  key={acc.username}
                  type="button"
                  disabled={submitting}
                  onClick={() => quickLogin(acc.username)}
                  className="flex items-center justify-between rounded-xl border border-[var(--md-sys-color-outline-variant)] bg-[var(--md-sys-color-surface-container-low)] px-3.5 py-2.5 text-left text-xs transition-colors hover:border-[var(--md-sys-color-primary)] hover:bg-[var(--md-sys-color-primary-container)]"
                >
                  <span className="font-semibold text-[var(--md-sys-color-on-surface)]">{acc.label}</span>
                  <span className="text-[var(--md-sys-color-on-surface-variant)]">{acc.username}</span>
                </button>
              ))}
            </div>
          </details>
        )}
      </div>
    </main>
  );
}
