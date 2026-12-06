import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { BellRing, Edit3, Plus, ShieldCheck, Users } from "lucide-react";
import { remindersApi, usersApi } from "@/api/client";
import { ModalDialog } from "@/components/ModalDialog";
import { PageHeader } from "@/components/PageHeader";
import { MdColorSwatches, MdHelpPopover, MdSelect, MdSwitch } from "@/components/ui";
import { useAuth } from "@/context/AuthContext";
import {
  NOTIFY_CHANNEL_META,
  SYSTEM_ROLE_LABELS,
  getTonalColorTokens,
  normalizeBrandHex,
} from "@/lib/domain";
import type { CourtAutoFetchMode, NotifyChannel, SystemRole, UserSummary } from "@/types/api";

const COURT_FETCH_MODE_LABELS: Record<CourtAutoFetchMode, string> = {
  confirm_before_sign: "签收前人工确认",
  auto_non_judgment: "仅程序性文书自动签收",
  auto_all: "全部自动取回",
};

export function TeamAdmin() {
  const { user, refreshUser } = useAuth();
  const queryClient = useQueryClient();

  const [modalOpen, setModalOpen] = useState(false);
  const [editingUser, setEditingUser] = useState<UserSummary | null>(null);
  const [username, setUsername] = useState("");
  const [fullName, setFullName] = useState("");
  const [password, setPassword] = useState("");
  const resolveChannel = (raw?: string | null): NotifyChannel =>
    raw && raw in NOTIFY_CHANNEL_META ? (raw as NotifyChannel) : "wecom";

  const emptyChannelTargets = (): Record<NotifyChannel, string> => ({
    wecom: "",
    wxpusher: "",
    pushplus: "",
    webhook: "",
  });

  const extractChannelTargets = (u: UserSummary): Record<NotifyChannel, string> => {
    const ch = resolveChannel(u.notify_channel);
    const map = u.notify_targets ?? {};
    return {
      wecom: map.wecom ?? u.wecom_userid ?? "",
      wxpusher: map.wxpusher ?? (ch === "wxpusher" ? (u.notify_target ?? "") : ""),
      pushplus: map.pushplus ?? (ch === "pushplus" ? (u.notify_target ?? "") : ""),
      webhook: map.webhook ?? (ch === "webhook" ? (u.notify_target ?? "") : ""),
    };
  };

  const [systemRole, setSystemRole] = useState<SystemRole>("lawyer");
  const [notifyChannel, setNotifyChannel] = useState<NotifyChannel>("wecom");
  const [notifyTargets, setNotifyTargets] = useState<Record<NotifyChannel, string>>(
    emptyChannelTargets
  );
  const [phoneOs, setPhoneOs] = useState("ios");
  const [phoneLast4, setPhoneLast4] = useState("");
  const [idCardLast4, setIdCardLast4] = useState("");
  const [courtFetchMode, setCourtFetchMode] = useState<CourtAutoFetchMode>("confirm_before_sign");
  const [calendarColor, setCalendarColor] = useState(() => normalizeBrandHex());
  const [isActive, setIsActive] = useState(true);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [modalError, setModalError] = useState<string | null>(null);

  const usersQuery = useQuery({
    queryKey: ["users", "all"],
    queryFn: usersApi.list,
  });

  const openCreate = () => {
    setEditingUser(null);
    setUsername("");
    setFullName("");
    setPassword("");
    setSystemRole("lawyer");
    setNotifyChannel("wecom");
    setNotifyTargets(emptyChannelTargets());
    setPhoneOs("ios");
    setPhoneLast4("");
    setIdCardLast4("");
    setCourtFetchMode("confirm_before_sign");
    setCalendarColor(normalizeBrandHex());
    setIsActive(true);
    setModalError(null);
    setModalOpen(true);
  };

  const openEdit = (u: UserSummary) => {
    setEditingUser(u);
    setUsername(u.username);
    setFullName(u.full_name);
    setPassword("");
    setSystemRole(u.system_role);
    setNotifyChannel(resolveChannel(u.notify_channel));
    setNotifyTargets(extractChannelTargets(u));
    setPhoneOs(u.phone_os || "ios");
    setPhoneLast4(u.phone_last4 || "");
    setIdCardLast4(u.id_card_last4 || "");
    setCourtFetchMode(u.court_auto_fetch_mode || "confirm_before_sign");
    setCalendarColor(normalizeBrandHex(u.calendar_color));
    setIsActive(u.is_active);
    setModalError(null);
    setModalOpen(true);
  };

  const saveMut = useMutation({
    mutationFn: async () => {
      const cleanedTargets: Partial<Record<NotifyChannel, string | null>> = {
        wecom: notifyTargets.wecom.trim() || null,
        wxpusher: notifyTargets.wxpusher.trim() || null,
        pushplus: notifyTargets.pushplus.trim() || null,
        webhook: notifyTargets.webhook.trim() || null,
      };
      if (editingUser) {
        return usersApi.update(editingUser.id, {
          full_name: fullName.trim(),
          system_role: systemRole,
          notify_channel: notifyChannel,
          notify_targets: cleanedTargets,
          notify_target:
            notifyChannel === "wecom" ? null : (cleanedTargets[notifyChannel] ?? null),
          wecom_userid: cleanedTargets.wecom ?? null,
          phone_os: phoneOs,
          phone_last4: phoneLast4.trim() || null,
          id_card_last4: idCardLast4.trim() || null,
          court_auto_fetch_mode: courtFetchMode,
          calendar_color: calendarColor,
          is_active: isActive,
          ...(password.trim() ? { new_password: password.trim() } : {}),
        });
      }
      return usersApi.create({
        username: username.trim(),
        full_name: fullName.trim(),
        password: password.trim(),
        system_role: systemRole,
        notify_channel: notifyChannel,
        notify_targets: cleanedTargets,
        notify_target:
          notifyChannel === "wecom" ? null : (cleanedTargets[notifyChannel] ?? null),
        wecom_userid: cleanedTargets.wecom ?? null,
        phone_os: phoneOs,
        phone_last4: phoneLast4.trim() || null,
        id_card_last4: idCardLast4.trim() || null,
        court_auto_fetch_mode: courtFetchMode,
        calendar_color: calendarColor,
      });
    },
    onSuccess: async (saved) => {
      queryClient.invalidateQueries({ queryKey: ["users"] });
      queryClient.invalidateQueries({ queryKey: ["calendar"] });
      queryClient.invalidateQueries({ queryKey: ["cases"] });
      if (user && saved.id === user.id) {
        await refreshUser();
      }
      setModalOpen(false);
      setModalError(null);
      setErrorMsg(null);
      setFeedback(editingUser ? "成员信息已更新" : "已新增团队成员");
    },
    onError: (err: Error) => setModalError(err.message),
  });

  const runSweepMut = useMutation({
    mutationFn: () => remindersApi.runOnce(),
    onSuccess: (res) => {
      queryClient.invalidateQueries({ queryKey: ["reminder-deliveries"] });
      setErrorMsg(null);
      setFeedback(
        `团队扫描完成：投递 ${res.sent_count} 条，已办结跳过 ${res.skipped_completed_count} 条，已发送跳过 ${res.already_processed_count} 条，失败 ${res.failed_count} 条`
      );
    },
    onError: (err: Error) => {
      setFeedback(null);
      setErrorMsg(err.message);
    },
  });

  if (user?.system_role !== "admin") {
    return (
      <div>
        <PageHeader title="团队成员" />
        <div className="lt-page-body">
          <div role="alert" className="lt-alert-error">
            仅管理员可以访问团队成员管理。
          </div>
        </div>
      </div>
    );
  }

  return (
    <div>
      <PageHeader
        title="团队成员"
        actions={
          <>
            <button
              type="button"
              disabled={runSweepMut.isPending}
              onClick={() => runSweepMut.mutate()}
              className="lt-btn-secondary"
            >
              <BellRing className="h-4 w-4" aria-hidden="true" />
              <span>{runSweepMut.isPending ? "扫描中..." : "立即扫描提醒"}</span>
            </button>
            <button type="button" onClick={openCreate} className="lt-btn-primary">
              <Plus className="h-4 w-4" aria-hidden="true" />
              <span>新增成员</span>
            </button>
          </>
        }
      />

      <div className="lt-page-body">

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

      <section aria-label="团队成员列表" className="lt-card p-5 sm:p-6 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <span className="inline-flex h-9 w-9 items-center justify-center rounded-full bg-[var(--md-sys-color-primary-container)] text-[var(--md-sys-color-on-primary-container)]">
              <Users className="h-4 w-4" aria-hidden="true" />
            </span>
            <h2 className="text-base font-semibold text-[var(--md-sys-color-on-surface)]">
              成员列表
              {usersQuery.data && (
                <span className="ml-1.5 text-xs font-medium text-[var(--md-sys-color-on-surface-variant)] tabular-nums">
                  {usersQuery.data.length}
                </span>
              )}
            </h2>
          </div>
        </div>

        {usersQuery.isLoading ? (
          <p className="py-10 text-center text-sm text-[var(--md-sys-color-on-surface-variant)]">
            正在加载成员列表...
          </p>
        ) : usersQuery.isError ? (
          <div role="alert" className="lt-alert-error">
            成员列表加载失败，请刷新重试。
          </div>
        ) : (usersQuery.data?.length ?? 0) === 0 ? (
          <p className="py-10 text-center text-sm text-[var(--md-sys-color-on-surface-variant)]">
            暂无团队成员记录
          </p>
        ) : (
          <div
            tabIndex={0}
            role="region"
            aria-label="团队成员表"
            className="table-wrapper rounded-[var(--md-sys-shape-corner-md)] border border-border/60"
          >
            <table className="text-left text-sm">
              <caption className="sr-only">团队成员表</caption>
              <thead className="bg-[var(--md-sys-color-surface-container-low)] text-xs text-[var(--md-sys-color-on-surface-variant)]">
                <tr>
                  <th scope="col" className="border-b border-border/60 px-4 py-3 font-semibold">
                    成员
                  </th>
                  <th scope="col" className="border-b border-border/60 px-4 py-3 font-semibold whitespace-nowrap">
                    系统角色
                  </th>
                  <th scope="col" className="border-b border-border/60 px-4 py-3 font-semibold">
                    提醒通道与目标
                  </th>
                  <th scope="col" className="border-b border-border/60 px-4 py-3 font-semibold">
                    签收策略与尾号
                  </th>
                  <th scope="col" className="border-b border-border/60 px-4 py-3 font-semibold whitespace-nowrap">
                    状态
                  </th>
                  <th scope="col" className="border-b border-border/60 px-4 py-3 font-semibold text-right whitespace-nowrap">
                    操作
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/50">
                {usersQuery.data!.map((u) => {
                  const avatarTone = getTonalColorTokens(u.calendar_color);
                  const notifyTargetText =
                    u.notify_targets?.[u.notify_channel] ||
                    (u.notify_channel === "wecom" ? u.wecom_userid : u.notify_target) ||
                    "";
                  return (
                  <tr
                    key={u.id}
                    className="hover:bg-surface-low/50"
                  >
                    <td className="px-4 py-3">
                      <div className="flex items-center gap-2.5">
                        <span
                          aria-hidden="true"
                          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full border text-xs font-semibold"
                          style={{
                            backgroundColor: avatarTone.softBg,
                            borderColor: avatarTone.border,
                            color: avatarTone.ink,
                          }}
                        >
                          {u.full_name.slice(0, 1)}
                        </span>
                        <div>
                          <p className="font-semibold text-[var(--md-sys-color-on-surface)]">
                            {u.full_name}
                          </p>
                          <p className="text-xs text-[var(--md-sys-color-on-surface-variant)]">
                            {u.username}
                          </p>
                        </div>
                      </div>
                    </td>
                    <td className="px-4 py-3 whitespace-nowrap text-xs text-[var(--md-sys-color-on-surface-variant)]">
                      <span className="inline-flex items-center gap-1.5 font-medium">
                        {u.system_role === "admin" ? (
                          <ShieldCheck
                            className="h-3.5 w-3.5 text-[var(--md-sys-color-primary)]"
                            aria-hidden="true"
                          />
                        ) : (
                          <Users
                            className="h-3.5 w-3.5 text-[var(--md-sys-color-on-surface-variant)]"
                            aria-hidden="true"
                          />
                        )}
                        <span>{SYSTEM_ROLE_LABELS[u.system_role]}</span>
                      </span>
                    </td>
                    <td className="px-4 py-3">
                      <p className="font-medium">
                        {NOTIFY_CHANNEL_META[u.notify_channel]?.shortLabel ?? u.notify_channel}
                      </p>
                      <p
                        title={notifyTargetText || undefined}
                        className="max-w-[240px] truncate text-xs text-[var(--md-sys-color-on-surface-variant)]"
                      >
                        {notifyTargetText || "—"}
                      </p>
                    </td>
                    <td className="px-4 py-3 text-xs text-[var(--md-sys-color-on-surface-variant)]">
                      <div>
                        {u.court_auto_fetch_mode
                          ? COURT_FETCH_MODE_LABELS[u.court_auto_fetch_mode]
                          : "—"}
                      </div>
                      <div className="mt-0.5 flex items-center gap-2 tabular-nums">
                        {u.phone_last4 || u.id_card_last4 ? (
                          <>
                            {u.phone_last4 && <span>手机 *{u.phone_last4}</span>}
                            {u.phone_last4 && u.id_card_last4 && (
                              <span aria-hidden="true" className="lt-vsep" />
                            )}
                            {u.id_card_last4 && <span>证 *{u.id_card_last4}</span>}
                          </>
                        ) : (
                          "—"
                        )}
                      </div>
                    </td>
                    <td className="px-4 py-3 whitespace-nowrap">
                      <span
                        className={`text-xs font-semibold ${
                          u.is_active
                            ? "text-[var(--md-sys-color-tertiary)]"
                            : "text-[var(--md-sys-color-on-surface-variant)]"
                        }`}
                      >
                        {u.is_active ? "正常" : "已停用"}
                      </span>
                    </td>
                    <td className="px-4 py-3 text-right whitespace-nowrap">
                      <button
                        type="button"
                        onClick={() => openEdit(u)}
                        className="lt-btn-text min-h-8 px-2.5 text-xs text-[var(--md-sys-color-primary)]"
                      >
                        <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>编辑</span>
                      </button>
                    </td>
                  </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <ModalDialog
        open={modalOpen}
        onClose={() => setModalOpen(false)}
        title={editingUser ? `编辑成员：${editingUser.full_name}` : "新增团队成员"}
      >
        <form
          onSubmit={(e: FormEvent) => {
            e.preventDefault();
            saveMut.mutate();
          }}
          className="space-y-3.5"
        >
          {modalError && (
            <div role="alert" className="lt-alert-error">
              {modalError}
            </div>
          )}

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label htmlFor="tm-user" className="block text-xs font-semibold mb-1">
                登录用户名 <span aria-hidden="true" className="text-[var(--md-sys-color-error)]">*</span>
              </label>
              <input
                id="tm-user"
                type="text"
                autoComplete="off"
                required
                disabled={Boolean(editingUser)}
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                className="lt-input disabled:bg-[var(--md-sys-color-surface-container)]"
              />
            </div>
            <div>
              <label htmlFor="tm-name" className="block text-xs font-semibold mb-1">
                姓名 <span aria-hidden="true" className="text-[var(--md-sys-color-error)]">*</span>
              </label>
              <input
                id="tm-name"
                type="text"
                required
                value={fullName}
                onChange={(e) => setFullName(e.target.value)}
                className="lt-input"
              />
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label htmlFor="tm-role" className="block text-xs font-semibold mb-1">
                系统角色 <span aria-hidden="true" className="text-[var(--md-sys-color-error)]">*</span>
              </label>
              <MdSelect
                id="tm-role"
                disabled={Boolean(editingUser && user && editingUser.id === user.id)}
                value={systemRole}
                onChange={(e) => setSystemRole(e.target.value as SystemRole)}
              >
                <option value="admin">管理员</option>
                <option value="lawyer">执业律师</option>
                <option value="assistant">律师助理</option>
              </MdSelect>
            </div>
            <div>
              <label htmlFor="tm-pwd" className="block text-xs font-semibold mb-1">
                {editingUser ? (
                  "重置密码"
                ) : (
                  <>
                    初始密码 <span aria-hidden="true" className="text-[var(--md-sys-color-error)]">*</span>
                  </>
                )}
              </label>
              <input
                id="tm-pwd"
                type="password"
                autoComplete="new-password"
                required={!editingUser}
                placeholder={editingUser ? "留空不修改" : undefined}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                className="lt-input"
              />
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <div className="mb-1 flex min-h-5 items-center gap-1">
                <label htmlFor="tm-ch" className="block text-xs font-semibold">
                  默认提醒通道
                </label>
                {NOTIFY_CHANNEL_META[notifyChannel]?.notes && (
                  <MdHelpPopover
                    triggerLabel={`${NOTIFY_CHANNEL_META[notifyChannel].shortLabel} 注意事项`}
                    title={NOTIFY_CHANNEL_META[notifyChannel].notes.title}
                    items={NOTIFY_CHANNEL_META[notifyChannel].notes.items}
                    qrCode={NOTIFY_CHANNEL_META[notifyChannel].notes.qrCode}
                  />
                )}
              </div>
              <MdSelect
                id="tm-ch"
                value={notifyChannel}
                onChange={(e) => setNotifyChannel(e.target.value as NotifyChannel)}
              >
                {(Object.keys(NOTIFY_CHANNEL_META) as NotifyChannel[]).map((ch) => (
                  <option key={ch} value={ch}>
                    {NOTIFY_CHANNEL_META[ch].label}
                  </option>
                ))}
              </MdSelect>
            </div>
            <div>
              <div className="mb-1 flex min-h-5 items-center">
                <label htmlFor="tm-target" className="block text-xs font-semibold">
                  {NOTIFY_CHANNEL_META[notifyChannel]?.targetLabel ?? "接收账号/密钥"}
                </label>
              </div>
              <input
                id="tm-target"
                type="text"
                placeholder={NOTIFY_CHANNEL_META[notifyChannel]?.targetPlaceholder}
                value={notifyTargets[notifyChannel]}
                onChange={(e) => {
                  const nextVal = e.target.value;
                  setNotifyTargets((prev) => ({ ...prev, [notifyChannel]: nextVal }));
                }}
                className="lt-input"
              />
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div>
              <label htmlFor="tm-phone4" className="block text-xs font-semibold mb-1">
                手机号后 4 位
              </label>
              <input
                id="tm-phone4"
                type="text"
                inputMode="numeric"
                maxLength={4}
                value={phoneLast4}
                onChange={(e) => setPhoneLast4(e.target.value.replace(/\D/g, ""))}
                className="lt-input tabular-nums"
              />
            </div>
            <div>
              <label htmlFor="tm-id4" className="block text-xs font-semibold mb-1">
                身份证后 4 位
              </label>
              <input
                id="tm-id4"
                type="text"
                maxLength={4}
                value={idCardLast4}
                onChange={(e) => setIdCardLast4(e.target.value.trim().toUpperCase())}
                className="lt-input tabular-nums"
              />
            </div>
            <div>
              <label htmlFor="tm-os" className="block text-xs font-semibold mb-1">
                常用设备
              </label>
              <MdSelect id="tm-os" value={phoneOs} onChange={(e) => setPhoneOs(e.target.value)}>
                <option value="ios">iPhone / iOS</option>
                <option value="android">Android</option>
              </MdSelect>
            </div>
          </div>

          <div>
            <label htmlFor="tm-fetch-mode" className="block text-xs font-semibold mb-1">
              文书签收策略
            </label>
            <MdSelect
              id="tm-fetch-mode"
              value={courtFetchMode}
              onChange={(e) => setCourtFetchMode(e.target.value as CourtAutoFetchMode)}
            >
              {(Object.keys(COURT_FETCH_MODE_LABELS) as CourtAutoFetchMode[]).map((mode) => (
                <option key={mode} value={mode}>
                  {COURT_FETCH_MODE_LABELS[mode]}
                </option>
              ))}
            </MdSelect>
          </div>

          <div>
            <span className="mb-2 block text-xs font-semibold">日历标识色</span>
            <MdColorSwatches value={calendarColor} onChange={setCalendarColor} />
          </div>

          {editingUser && (
            <div className="pt-2 border-t border-border/55">
              <MdSwitch
                checked={isActive}
                disabled={Boolean(user && editingUser.id === user.id)}
                onChange={setIsActive}
                label="启用账号"
                description={
                  user && editingUser.id === user.id
                    ? "当前登录账号不可自停用"
                    : undefined
                }
              />
            </div>
          )}

          <div className="flex justify-end gap-2 pt-3 border-t border-border/50">
            <button type="button" onClick={() => setModalOpen(false)} className="lt-btn-text">
              取消
            </button>
            <button type="submit" disabled={saveMut.isPending} className="lt-btn-primary">
              {saveMut.isPending ? "保存中..." : "保存成员"}
            </button>
          </div>
        </form>
      </ModalDialog>
      </div>
    </div>
  );
}
