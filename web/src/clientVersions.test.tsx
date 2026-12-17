// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import { AppRoutes } from "./App";
import { LanguageProvider, chooseLanguage } from "./i18n";
import { api, useSession } from "./api";
import { ClientVersionsPanel } from "./ClientVersions";
import { ToastRegion, clearToasts } from "./toast";

afterEach(() => {
  vi.restoreAllMocks();
  clearToasts();
  useSession.setState({ status: "checking", csrf: null });
});

const defaults = {
  "cn-cli": { cli_version: "2.191.1" },
  "intl-cli": { cli_version: "2.191.1" },
  "cn-work": { client_version: "5.13.1", cli_version: "2.185.0" },
  "intl-work": { client_version: "5.12.5", cli_version: "2.181.0" },
};

type VersionRow = {
  id: string;
  local: Record<string, string>;
  defaults: Record<string, string>;
  remote: Record<string, string> | null;
  update_available: boolean;
  different: boolean;
  status: string;
};
type ClientVersionsPayload = {
  repository: string;
  source: string;
  branch: string;
  checked_at: number | null;
  error: string | null;
  local_error: string | null;
  update_available: boolean;
  clients: VersionRow[];
};

function clientVersionsPayload(
  overrides: Partial<ClientVersionsPayload> = {},
): ClientVersionsPayload {
  return {
    repository: "https://github.com/maiphucgiang/codebuddy2api",
    source:
      "https://raw.githubusercontent.com/maiphucgiang/codebuddy2api/main/client_versions.json",
    branch: "main",
    checked_at: 1792497600,
    error: null,
    local_error: null,
    update_available: true,
    clients: [
      {
        id: "cn-cli",
        local: { cli_version: "2.191.1" },
        defaults: defaults["cn-cli"],
        remote: { cli_version: "2.192.0" },
        update_available: true,
        different: true,
        status: "update",
      },
      {
        id: "intl-cli",
        local: { cli_version: "2.191.1" },
        defaults: defaults["intl-cli"],
        remote: { cli_version: "2.191.1" },
        update_available: false,
        different: false,
        status: "current",
      },
      {
        id: "cn-work",
        local: { client_version: "5.13.1", cli_version: "2.185.0" },
        defaults: defaults["cn-work"],
        remote: { client_version: "5.12.5", cli_version: "2.181.0" },
        update_available: false,
        different: true,
        status: "different",
      },
      {
        id: "intl-work",
        local: { client_version: "5.12.5", cli_version: "2.181.0" },
        defaults: defaults["intl-work"],
        remote: null,
        update_available: false,
        different: false,
        status: "unchecked",
      },
    ],
    ...overrides,
  };
}

function mountPanel() {
  return render(
    <>
      <ClientVersionsPanel />
      <ToastRegion />
    </>,
  );
}

function rowFor(label: string) {
  const row = screen.getByText(label).closest("tr");
  if (!row) throw new Error(`missing row for ${label}`);
  return row;
}

describe("client versions panel", () => {
  it("renders each client with local, remote and status separately", async () => {
    vi.spyOn(api, "get").mockResolvedValue({ data: clientVersionsPayload() });
    mountPanel();
    await screen.findByText("国内 CodeBuddy CLI");
    const cnCli = within(rowFor("国内 CodeBuddy CLI"));
    expect(cnCli.getByText("CLI 2.191.1")).toBeTruthy();
    expect(cnCli.getByText("CLI 2.192.0")).toBeTruthy();
    expect(cnCli.getByText("有更新")).toBeTruthy();
    expect(cnCli.getByRole("button", { name: "同步 国内 CodeBuddy CLI" })).toBeTruthy();
    const intlCli = within(rowFor("国际 CodeBuddy CLI"));
    expect(intlCli.getByText("已是最新")).toBeTruthy();
    const cnWork = within(rowFor("国内 WorkBuddy"));
    expect(cnWork.getByText("WorkBuddy 5.13.1 · CLI 2.185.0")).toBeTruthy();
    expect(cnWork.getByText("WorkBuddy 5.12.5 · CLI 2.181.0")).toBeTruthy();
    expect(cnWork.getByText("有差异")).toBeTruthy();
    const intlWork = within(rowFor("国际 WorkBuddy"));
    expect(intlWork.getByText("未检查")).toBeTruthy();
    expect(intlWork.getByText("—")).toBeTruthy();
    expect(screen.getByRole("link", { name: /client_versions\.json/ }).getAttribute("href")).toBe(
      "https://raw.githubusercontent.com/maiphucgiang/codebuddy2api/main/client_versions.json",
    );
  });

  it("formats the checked time in the current interface language", async () => {
    vi.spyOn(api, "get").mockResolvedValue({ data: clientVersionsPayload() });
    render(
      <LanguageProvider>
        <ClientVersionsPanel />
      </LanguageProvider>,
    );
    try {
      act(() => chooseLanguage("zh"));
      const instant = new Date(1792497600 * 1000);
      expect(await screen.findByText(`上次检查 ${instant.toLocaleString("zh-CN")}`)).toBeTruthy();
      act(() => chooseLanguage("en"));
      expect(
        await screen.findByText(`Last checked ${instant.toLocaleString("en-US")}`),
      ).toBeTruthy();
    } finally {
      act(() => chooseLanguage("zh"));
      try {
        localStorage.removeItem("codebuddy2api.lang");
      } catch {
        /* Storage is unavailable in this environment. */
      }
    }
  });

  it("shows server errors through ErrorNotice", async () => {
    vi.spyOn(api, "get").mockResolvedValue({
      data: clientVersionsPayload({
        update_available: false,
        error: "无法连接 GitHub，请检查网络或代理设置（HTTPS_PROXY）",
      }),
    });
    mountPanel();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("无法连接 GitHub");
  });

  it("checks on demand and reports found updates, differences, up-to-date and failure as toasts", async () => {
    let view = clientVersionsPayload();
    const get = vi.spyOn(api, "get").mockImplementation(async () => ({ data: view }));
    const post = vi.spyOn(api, "post").mockResolvedValue({ data: view });
    mountPanel();
    const button = await screen.findByRole("button", { name: "检查客户端版本" });
    const initialGets = get.mock.calls.length;
    fireEvent.click(button);
    await waitFor(() => expect(post).toHaveBeenCalledWith("/client-versions/check"));
    expect(await screen.findByText("发现客户端版本更新")).toBeTruthy();
    expect(screen.getByText("可更新的客户端：国内 CodeBuddy CLI")).toBeTruthy();
    await waitFor(() => expect(button).toHaveProperty("disabled", false));

    view = clientVersionsPayload({
      update_available: false,
      clients: clientVersionsPayload().clients.map((row) => ({
        ...row,
        update_available: false,
        different: row.id === "cn-work",
        status: row.id === "cn-work" ? "different" : "current",
        remote: row.remote ?? row.local,
      })),
    });
    post.mockResolvedValueOnce({ data: view });
    fireEvent.click(button);
    expect(await screen.findByText("客户端版本与远端不同")).toBeTruthy();
    await waitFor(() => expect(button).toHaveProperty("disabled", false));

    view = clientVersionsPayload({
      update_available: false,
      clients: clientVersionsPayload().clients.map((row) => ({
        ...row,
        update_available: false,
        different: false,
        status: "current",
        remote: row.local,
      })),
    });
    post.mockResolvedValueOnce({ data: view });
    fireEvent.click(button);
    expect(await screen.findByText("客户端版本已是最新")).toBeTruthy();
    await waitFor(() => expect(button).toHaveProperty("disabled", false));

    post.mockResolvedValueOnce({
      data: clientVersionsPayload({
        error: "无法连接 GitHub，请检查网络或代理设置（HTTPS_PROXY）",
      }),
    });
    fireEvent.click(button);
    expect(await screen.findByText("检查客户端版本失败")).toBeTruthy();
    expect(screen.getAllByText(/无法连接 GitHub，请检查网络或代理设置/).length).toBeGreaterThan(0);

    post.mockRejectedValueOnce(new Error("网络中断"));
    await waitFor(() => expect(button).toHaveProperty("disabled", false));
    fireEvent.click(button);
    expect((await screen.findAllByText("网络中断")).length).toBeGreaterThan(0);
    expect(get).toHaveBeenCalledTimes(initialGets);
  });

  it("syncs each client independently with its own payload and only updates that row", async () => {
    let view = clientVersionsPayload();
    const get = vi.spyOn(api, "get").mockImplementation(async () => ({ data: view }));
    const post = vi.spyOn(api, "post").mockImplementation(async (path, body) => {
      expect(path).toBe("/client-versions/sync");
      const client = (body as { client: string }).client;
      view = {
        ...view,
        clients: view.clients.map((row) =>
          row.id === client && row.remote
            ? {
                ...row,
                local: row.remote,
                update_available: false,
                different: false,
                status: "current",
              }
            : row,
        ),
      };
      return { data: view };
    });
    mountPanel();
    await screen.findByText("国内 CodeBuddy CLI");
    const initialGets = get.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "同步 国内 CodeBuddy CLI" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/client-versions/sync", { client: "cn-cli" }),
    );
    expect(await screen.findByText("已同步 国内 CodeBuddy CLI")).toBeTruthy();
    expect(screen.getByText("当前版本：CLI 2.192.0")).toBeTruthy();
    await waitFor(() =>
      expect(within(rowFor("国内 CodeBuddy CLI")).getByText("已是最新")).toBeTruthy(),
    );
    expect(within(rowFor("国内 WorkBuddy")).getByText("有差异")).toBeTruthy();
    expect(
      within(rowFor("国内 WorkBuddy")).getByText("WorkBuddy 5.13.1 · CLI 2.185.0"),
    ).toBeTruthy();
    expect(post).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "同步 国内 WorkBuddy" })).toHaveProperty(
        "disabled",
        false,
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "同步 国内 WorkBuddy" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/client-versions/sync", { client: "cn-work" }),
    );
    expect(await screen.findByText("已同步 国内 WorkBuddy")).toBeTruthy();
    expect(screen.getByText("当前版本：WorkBuddy 5.12.5 · CLI 2.181.0")).toBeTruthy();
    expect(within(rowFor("国内 WorkBuddy")).getByText("已是最新")).toBeTruthy();
    expect(within(rowFor("国内 CodeBuddy CLI")).getAllByText("CLI 2.192.0").length).toBeGreaterThan(
      0,
    );
    expect(post).toHaveBeenCalledTimes(2);
    expect(get).toHaveBeenCalledTimes(initialGets);
  });

  it("shows busy state and reports sync failures without changing the row", async () => {
    vi.spyOn(api, "get").mockResolvedValue({ data: clientVersionsPayload() });
    let resolveRequest: (value: { data: unknown }) => void = () => undefined;
    const post = vi.spyOn(api, "post").mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveRequest = resolve;
        }),
    );
    mountPanel();
    const syncButton = await screen.findByRole("button", { name: "同步 国内 CodeBuddy CLI" });
    fireEvent.click(syncButton);
    await waitFor(() => expect(syncButton).toHaveProperty("disabled", true));
    expect(syncButton.textContent).toContain("同步中…");
    expect(screen.getByRole("button", { name: "同步 国内 WorkBuddy" })).toHaveProperty(
      "disabled",
      true,
    );
    resolveRequest({ data: clientVersionsPayload() });
    await waitFor(() => expect(syncButton).toHaveProperty("disabled", false));

    post.mockRejectedValueOnce(new Error("本地配置写入失败"));
    fireEvent.click(syncButton);
    expect(await screen.findByText("同步客户端版本失败")).toBeTruthy();
    const alerts = screen.getAllByRole("alert");
    expect(alerts.some((node) => node.textContent?.includes("本地配置写入失败"))).toBe(true);
    expect(within(rowFor("国内 CodeBuddy CLI")).getByText("CLI 2.191.1")).toBeTruthy();
  });
});

function noClientUpdates() {
  return clientVersionsPayload({
    update_available: false,
    clients: clientVersionsPayload().clients.map((row) => {
      const local = { ...row.local };
      return {
        ...row,
        local,
        remote: { ...local },
        update_available: false,
        different: false,
        status: "current",
      };
    }),
  });
}

describe("client versions navigation badge", () => {
  it("flags Updates when a client version update is available without a release update", async () => {
    useSession.setState({ status: "authenticated", csrf: "synthetic" });
    vi.spyOn(api, "get").mockImplementation(async (path) => ({
      data:
        path === "/update"
          ? {
              current: "1.5.0",
              repository: "https://github.com/maiphucgiang/codebuddy2api",
              deployment: "archive",
              self_update: { available: true, reason: null },
              checked_at: 1792497600,
              error: null,
              latest: "1.5.0",
              update_available: false,
              releases: [],
              job: { status: "idle" },
            }
          : path === "/client-versions"
            ? clientVersionsPayload()
            : { degraded: false, archives: [], backups: [] },
    }));
    render(
      <MemoryRouter initialEntries={["/dashboard/storage"]}>
        <AppRoutes />
      </MemoryRouter>,
    );
    expect(await screen.findByRole("link", { name: "版本更新 · 有可用更新" })).toBeTruthy();
  });

  it("updates and clears the sidebar reminder after check and sync results change", async () => {
    useSession.setState({ status: "authenticated", csrf: "synthetic" });
    let view = noClientUpdates();
    const get = vi.spyOn(api, "get").mockImplementation(async (path) => ({
      data:
        path === "/update"
          ? {
              current: "1.5.0",
              repository: "https://github.com/maiphucgiang/codebuddy2api",
              deployment: "archive",
              self_update: { available: true, reason: null },
              checked_at: 1792497600,
              error: null,
              latest: "1.5.0",
              update_available: false,
              releases: [],
              job: { status: "idle" },
            }
          : path === "/client-versions"
            ? view
            : { degraded: false, archives: [], backups: [] },
    }));
    const post = vi.spyOn(api, "post").mockImplementation(async (path) => {
      if (path === "/client-versions/check") {
        view = clientVersionsPayload();
        return { data: view };
      }
      if (path === "/client-versions/sync") {
        view = noClientUpdates();
        return { data: view };
      }
      throw new Error(`unexpected POST ${path}`);
    });
    render(
      <MemoryRouter initialEntries={["/dashboard/updates"]}>
        <AppRoutes />
      </MemoryRouter>,
    );
    expect(await screen.findByRole("link", { name: "版本更新" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "版本更新 · 有可用更新" })).toBeNull();
    const checkButton = await screen.findByRole("button", { name: "检查客户端版本" });
    const initialGets = get.mock.calls.length;
    fireEvent.click(checkButton);
    await waitFor(() =>
      expect(screen.getByRole("link", { name: "版本更新 · 有可用更新" })).toBeTruthy(),
    );
    expect(post).toHaveBeenCalledWith("/client-versions/check");
    const syncButton = await screen.findByRole("button", { name: "同步 国内 CodeBuddy CLI" });
    await waitFor(() => expect(syncButton).toHaveProperty("disabled", false));
    fireEvent.click(syncButton);
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/client-versions/sync", { client: "cn-cli" }),
    );
    await waitFor(() => expect(screen.getByRole("link", { name: "版本更新" })).toBeTruthy());
    expect(screen.queryByRole("link", { name: "版本更新 · 有可用更新" })).toBeNull();
    expect(get).toHaveBeenCalledTimes(initialGets);
  });
});
