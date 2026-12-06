import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  ApiError,
  authApi,
  getStoredToken,
  registerUnauthorizedHandler,
  setStoredToken,
} from "@/api/client";
import type { UserSelfRead } from "@/types/api";

interface AuthContextValue {
  user: UserSelfRead | null;
  token: string | null;
  loading: boolean;
  sessionError: string | null;
  login: (username: string, password: string) => Promise<void>;
  logout: () => void;
  refreshUser: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [token, setToken] = useState<string | null>(() => getStoredToken());
  const [user, setUser] = useState<UserSelfRead | null>(null);
  const [loading, setLoading] = useState<boolean>(() => Boolean(getStoredToken()));
  const [sessionError, setSessionError] = useState<string | null>(null);
  const initAttemptedTokenRef = useRef<string | null>(null);

  const logout = useCallback(() => {
    setStoredToken(null);
    setToken(null);
    setUser(null);
    setSessionError(null);
    setLoading(false);
    initAttemptedTokenRef.current = null;
    queryClient.clear();
  }, [queryClient]);

  useEffect(() => {
    registerUnauthorizedHandler(logout);
  }, [logout]);

  const refreshUser = useCallback(async () => {
    const activeToken = getStoredToken();
    if (!activeToken) {
      setUser(null);
      setSessionError(null);
      setLoading(false);
      return;
    }
    setSessionError(null);
    try {
      const me = await authApi.me();
      setUser(me);
      setSessionError(null);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        logout();
        return;
      }
      const message =
        err instanceof ApiError
          ? err.detail || "服务暂时不可用，请稍后重试"
          : "网络连接异常，暂时无法同步账号信息，请稍后重试";
      setSessionError(message);
    } finally {
      setLoading(false);
    }
  }, [logout]);

  useEffect(() => {
    if (!token) {
      initAttemptedTokenRef.current = null;
      setLoading(false);
      return;
    }
    if (!user && initAttemptedTokenRef.current !== token) {
      initAttemptedTokenRef.current = token;
      setLoading(true);
      void refreshUser();
    }
  }, [token, user, refreshUser]);

  const login = useCallback(
    async (username: string, password: string) => {
      queryClient.clear();
      const res = await authApi.login(username, password);
      setStoredToken(res.access_token);
      initAttemptedTokenRef.current = res.access_token;
      setToken(res.access_token);
      setUser(res.user);
      setSessionError(null);
      setLoading(false);
    },
    [queryClient]
  );

  const showBootstrapRetry = Boolean(token && !user && !loading && sessionError);

  return (
    <AuthContext.Provider value={{ user, token, loading, sessionError, login, logout, refreshUser }}>
      {showBootstrapRetry ? (
        <div className="min-h-dvh flex items-center justify-center bg-[var(--md-sys-color-surface)] px-4">
          <div className="lt-card w-full max-w-md p-6 space-y-4 text-center">
            <h1 className="text-lg font-semibold text-[var(--md-sys-color-on-surface)]">
              暂时无法连接律所工作台
            </h1>
            <p className="text-sm text-[var(--md-sys-color-on-surface-variant)]">
              {sessionError}（您的登录状态已保留，服务恢复后可继续使用）
            </p>
            <div className="flex items-center justify-center gap-3 pt-1">
              <button
                type="button"
                onClick={() => {
                  setLoading(true);
                  void refreshUser();
                }}
                className="lt-btn-primary"
              >
                重新连接
              </button>
              <button type="button" onClick={logout} className="lt-btn-secondary">
                返回登录
              </button>
            </div>
          </div>
        </div>
      ) : (
        children
      )}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside AuthProvider");
  return ctx;
}
