import { useEffect, useState } from "react";
import { api, errorMessage, list, number, object, text, useResource } from "./api";
import { Badge, ErrorNotice, Panel, RefreshIcon } from "./components";
import { useLang, useT } from "./i18n";
import { notify } from "./toast";
import s from "./ui.module.scss";

type VersionFields = Record<string, string>;
export type ClientVersionRow = {
  id: string;
  local: VersionFields;
  defaults: VersionFields;
  remote: VersionFields | null;
  updateAvailable: boolean;
  different: boolean;
  status: string;
};
export type ClientVersionsState = {
  repository: string;
  source: string;
  branch: string;
  checkedAt: number | null;
  error: string | null;
  localError: string | null;
  updateAvailable: boolean;
  clients: ClientVersionRow[];
};

export const CLIENT_VERSIONS_UPDATE_EVENT = "codebuddy2api:client-versions-update";

export function notifyClientVersionsUpdate(updateAvailable: boolean) {
  window.dispatchEvent(
    new CustomEvent(CLIENT_VERSIONS_UPDATE_EVENT, { detail: updateAvailable === true }),
  );
}

const CLIENT_LABELS: Record<string, string> = {
  "cn-cli": "clientVersions.client.cn-cli",
  "intl-cli": "clientVersions.client.intl-cli",
  "cn-work": "clientVersions.client.cn-work",
  "intl-work": "clientVersions.client.intl-work",
};

function optional(value: unknown): string | null {
  return typeof value === "string" && value ? value : null;
}
function safeUrl(value: unknown): string | null {
  return typeof value === "string" && value.startsWith("https://") ? value : null;
}
function versionMap(value: unknown, context: string): VersionFields {
  const source = object(value, context);
  const result: VersionFields = {};
  for (const [key, item] of Object.entries(source)) {
    if (typeof item !== "string" || !item) throw new Error(`${context}格式不符合接口契约`);
    result[key] = item;
  }
  return result;
}

export function normalizeClientVersions(value: unknown): ClientVersionsState {
  const d = object(value, "客户端版本状态");
  const clients = list(d.clients, "客户端版本列表").map((item) => {
    const id = typeof item.id === "string" && item.id ? item.id : null;
    if (!id) throw new Error("客户端版本列表缺少客户端 ID");
    return {
      id,
      local: versionMap(item.local ?? {}, `${id} 当前版本`),
      defaults: versionMap(item.defaults ?? {}, `${id} 默认版本`),
      remote: item.remote == null ? null : versionMap(item.remote, `${id} 远端版本`),
      updateAvailable: item.update_available === true,
      different: item.different === true,
      status: text(item.status),
    };
  });
  return {
    repository: safeUrl(d.repository) ?? "",
    source: safeUrl(d.source) ?? "",
    branch: optional(d.branch) ?? "",
    checkedAt: number(d.checked_at),
    error: optional(d.error),
    localError: optional(d.local_error),
    updateAvailable: d.update_available === true,
    clients,
  };
}

type Translate = (key: string, vars?: Record<string, string | number>) => string;

function clientName(t: Translate, id: string): string {
  const key = CLIENT_LABELS[id];
  return key ? t(key) : id;
}

function formatVersions(id: string, fields: VersionFields): string {
  if (id.endsWith("-cli")) return `CLI ${fields.cli_version ?? "—"}`;
  return `WorkBuddy ${fields.client_version ?? "—"} · CLI ${fields.cli_version ?? "—"}`;
}

const VERSION_RE = /^[0-9]+(?:\.[0-9]+)+$/;

function versionFieldsFor(id: string): string[] {
  return id.endsWith("-cli") ? ["cli_version"] : ["client_version", "cli_version"];
}

function fieldLabelKey(field: string): string {
  return field === "client_version" ? "clientVersions.field.client" : "clientVersions.field.cli";
}

function formatDate(value: number | null, lang: string): string {
  if (value === null) return "";
  const parsed = new Date(value * 1000);
  return Number.isNaN(parsed.valueOf())
    ? ""
    : parsed.toLocaleString(lang === "en" ? "en-US" : "zh-CN");
}

function rowBadge(
  t: Translate,
  row: ClientVersionRow,
): { tone: "good" | "neutral" | "warn"; label: string } {
  if (row.remote === null || row.status === "unchecked")
    return { tone: "neutral", label: t("clientVersions.badge.unchecked") };
  if (row.updateAvailable) return { tone: "good", label: t("clientVersions.badge.update") };
  if (row.different) return { tone: "warn", label: t("clientVersions.badge.different") };
  return { tone: "neutral", label: t("clientVersions.badge.current") };
}

function notifyCheck(result: ClientVersionsState, t: Translate) {
  if (result.error) {
    notify({
      key: "client-version-check",
      tone: "bad",
      title: t("clientVersions.checkFailed"),
      body: <span>{result.error}</span>,
    });
    return;
  }
  const updated = result.clients
    .filter((row) => row.updateAvailable)
    .map((row) => clientName(t, row.id));
  if (updated.length) {
    notify({
      key: "client-version-check",
      tone: "good",
      title: t("clientVersions.updatesFound"),
      body: (
        <span>
          {t("clientVersions.updatesFoundBody", {
            clients: updated.join(t("clientVersions.separator")),
          })}
        </span>
      ),
    });
    return;
  }
  const different = result.clients
    .filter((row) => row.different)
    .map((row) => clientName(t, row.id));
  if (different.length) {
    notify({
      key: "client-version-check",
      tone: "warn",
      title: t("clientVersions.differencesFound"),
      body: (
        <span>
          {t("clientVersions.differencesFoundBody", {
            clients: different.join(t("clientVersions.separator")),
          })}
        </span>
      ),
    });
    return;
  }
  notify({
    key: "client-version-check",
    tone: "good",
    title: t("clientVersions.upToDate"),
    body: <span>{t("clientVersions.upToDateBody")}</span>,
  });
}

export function ClientVersionsPanel() {
  const lang = useLang();
  const t = useT();
  const resource = useResource("/client-versions", normalizeClientVersions);
  const [checking, setChecking] = useState(false);
  const [syncing, setSyncing] = useState<string | null>(null);
  const [saving, setSaving] = useState<string | null>(null);
  const [drafts, setDrafts] = useState<Record<string, VersionFields>>({});
  const [actionError, setActionError] = useState<string | null>(null);
  const d = resource.data;
  const available = d?.updateAvailable;
  const busy = checking || syncing !== null || saving !== null;

  useEffect(() => {
    if (available !== undefined) notifyClientVersionsUpdate(available);
  }, [available]);

  const clearRowDraft = (id: string) => {
    setDrafts((old) => {
      if (!(id in old)) return old;
      const next = { ...old };
      delete next[id];
      return next;
    });
  };

  const check = () => {
    if (busy) return;
    setChecking(true);
    setActionError(null);
    void api
      .post<unknown>("/client-versions/check")
      .then((response) => {
        const result = normalizeClientVersions(response.data);
        notifyClientVersionsUpdate(result.updateAvailable);
        notifyCheck(result, t);
        resource.setData(result);
      })
      .catch((err: unknown) => {
        const message = errorMessage(err);
        setActionError(message);
        notify({
          key: "client-version-check",
          tone: "bad",
          title: t("clientVersions.checkFailed"),
          body: <span>{message}</span>,
        });
      })
      .finally(() => setChecking(false));
  };

  const syncClient = (row: ClientVersionRow) => {
    if (busy) return;
    const label = clientName(t, row.id);
    setSyncing(row.id);
    setActionError(null);
    void api
      .post<unknown>("/client-versions/sync", { client: row.id })
      .then((response) => {
        const result = normalizeClientVersions(response.data);
        notifyClientVersionsUpdate(result.updateAvailable);
        const updated = result.clients.find((item) => item.id === row.id) ?? row;
        notify({
          key: "client-version-sync",
          tone: "good",
          title: t("clientVersions.synced", { client: label }),
          body: (
            <span>
              {t("clientVersions.syncedBody", { versions: formatVersions(row.id, updated.local) })}
            </span>
          ),
        });
        clearRowDraft(row.id);
        resource.setData(result);
      })
      .catch((err: unknown) => {
        const message = errorMessage(err);
        setActionError(message);
        notify({
          key: "client-version-sync",
          tone: "bad",
          title: t("clientVersions.syncFailed"),
          body: <span>{message}</span>,
        });
      })
      .finally(() => setSyncing(null));
  };

  const updateDraft = (row: ClientVersionRow, field: string, value: string) => {
    setDrafts((old) => {
      const current = old[row.id] ?? {};
      return { ...old, [row.id]: { ...current, [field]: value } };
    });
  };

  const saveClient = (row: ClientVersionRow) => {
    if (busy) return;
    const label = clientName(t, row.id);
    const values: VersionFields = {};
    for (const field of versionFieldsFor(row.id)) {
      const value = drafts[row.id]?.[field] ?? row.local[field] ?? "";
      if (value.length > 64 || !VERSION_RE.test(value)) {
        const message = t("clientVersions.invalidVersion");
        setActionError(message);
        notify({
          key: "client-version-save",
          tone: "bad",
          title: t("clientVersions.saveFailed"),
          body: <span>{message}</span>,
        });
        return;
      }
      values[field] = value;
    }
    setSaving(row.id);
    setActionError(null);
    void api
      .post<unknown>("/client-versions/update", { client: row.id, values })
      .then((response) => {
        const result = normalizeClientVersions(response.data);
        notifyClientVersionsUpdate(result.updateAvailable);
        const updated = result.clients.find((item) => item.id === row.id) ?? row;
        notify({
          key: "client-version-save",
          tone: "good",
          title: t("clientVersions.saved", { client: label }),
          body: (
            <span>
              {t("clientVersions.savedBody", { versions: formatVersions(row.id, updated.local) })}
            </span>
          ),
        });
        clearRowDraft(row.id);
        resource.setData(result);
      })
      .catch((err: unknown) => {
        const message = errorMessage(err);
        setActionError(message);
        notify({
          key: "client-version-save",
          tone: "bad",
          title: t("clientVersions.saveFailed"),
          body: <span>{message}</span>,
        });
      })
      .finally(() => setSaving(null));
  };

  return (
    <Panel
      title={t("clientVersions.title")}
      hint={
        d?.checkedAt
          ? `${t("updates.checkedAt")} ${formatDate(d.checkedAt, lang)}`
          : t("clientVersions.autoCheck")
      }
      action={
        <button
          type="button"
          className={s.pill}
          aria-label={checking ? t("clientVersions.checking") : t("clientVersions.check")}
          disabled={busy}
          onClick={check}
        >
          <RefreshIcon spinning={checking} />
          <span className={s.pillLabel}>
            {checking ? t("clientVersions.checking") : t("clientVersions.check")}
          </span>
        </button>
      }
    >
      <div className={s.panelBody}>
        <p className={s.storageLead}>{t("clientVersions.desc")}</p>
        {d?.source && (
          <small className={s.storageSubtle}>
            <a href={d.source} target="_blank" rel="noreferrer">
              {d.source}
            </a>
          </small>
        )}
        <ErrorNotice
          message={resource.error}
          retry={() => {
            resource.reload();
          }}
        />
        <ErrorNotice message={actionError} />
        <ErrorNotice message={d?.localError ?? null} />
        <ErrorNotice message={d?.error ?? null} />
        {!d && resource.loading && <p className={s.storageLead}>{t("common.loading")}</p>}
        {d && (
          <div className={s.tableWrap}>
            <table>
              <thead>
                <tr>
                  <th>{t("clientVersions.col.client")}</th>
                  <th>{t("clientVersions.col.local")}</th>
                  <th>{t("clientVersions.col.remote")}</th>
                  <th>{t("clientVersions.col.status")}</th>
                  <th>{t("clientVersions.col.action")}</th>
                </tr>
              </thead>
              <tbody>
                {d.clients.map((row) => {
                  const label = clientName(t, row.id);
                  const badge = rowBadge(t, row);
                  const syncingRow = syncing === row.id;
                  const savingRow = saving === row.id;
                  return (
                    <tr key={row.id} data-client={row.id}>
                      <td>{label}</td>
                      <td>
                        <div className={s.versionFields}>
                          {versionFieldsFor(row.id).map((field) => {
                            const fieldLabel = t(fieldLabelKey(field));
                            return (
                              <label className={s.versionField} key={field}>
                                <span>{fieldLabel}</span>
                                <input
                                  type="text"
                                  aria-label={t("clientVersions.fieldAria", {
                                    client: label,
                                    field: fieldLabel,
                                  })}
                                  value={drafts[row.id]?.[field] ?? row.local[field] ?? ""}
                                  disabled={busy}
                                  onChange={(event) => updateDraft(row, field, event.target.value)}
                                />
                              </label>
                            );
                          })}
                        </div>
                      </td>
                      <td>{row.remote ? formatVersions(row.id, row.remote) : "—"}</td>
                      <td>
                        <Badge tone={badge.tone}>{badge.label}</Badge>
                      </td>
                      <td>
                        <div className={s.rowActions}>
                          <button
                            type="button"
                            aria-label={t("clientVersions.saveClient", { client: label })}
                            disabled={busy}
                            onClick={() => saveClient(row)}
                          >
                            {savingRow ? t("clientVersions.saving") : t("clientVersions.save")}
                          </button>
                          <button
                            type="button"
                            aria-label={t("clientVersions.syncClient", { client: label })}
                            disabled={busy}
                            onClick={() => syncClient(row)}
                          >
                            {syncingRow ? t("clientVersions.syncing") : t("clientVersions.sync")}
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </Panel>
  );
}
