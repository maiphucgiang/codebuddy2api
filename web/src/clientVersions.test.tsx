// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import { AppRoutes } from "./App";
import { LanguageProvider, chooseLanguage } from "./i18n";
import { api, useSession } from "./api";
import { CLIENT_VERSIONS_UPDATE_EVENT, ClientVersionsPanel } from "./ClientVersions";
import { Settings } from "./pages/Settings";
import { ToastRegion, clearToasts } from "./toast";

afterEach(() => {
  vi.restoreAllMocks();
  clearToasts();
  useSession.setState({ status: "checking", csrf: null });
  window.history.replaceState({}, "", "/");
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

const settingsPayload = { revision: 1, items: [], audit: {}, session: {} };

function releasePayload(overrides: Record<string, unknown> = {}) {
  return {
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
  it("renders editable local inputs, remote versions and status separately", async () => {
    vi.spyOn(api, "get").mockResolvedValue({ data: clientVersionsPayload() });
    mountPanel();
    await screen.findByText("国内 CodeBuddy CLI");
    const cnCli = within(rowFor("国内 CodeBuddy CLI"));
    expect(cnCli.getByLabelText("国内 CodeBuddy CLI：CLI 版本")).toHaveProperty("value", "2.191.1");
    expect(cnCli.getByText("CLI 2.192.0")).toBeTruthy();
    expect(cnCli.getByText("有更新")).toBeTruthy();
    expect(cnCli.getByRole("button", { name: "保存 国内 CodeBuddy CLI" })).toBeTruthy();
    expect(cnCli.getByRole("button", { name: "同步 国内 CodeBuddy CLI" })).toBeTruthy();
    const intlCli = within(rowFor("国际 CodeBuddy CLI"));
    expect(intlCli.getByLabelText("国际 CodeBuddy CLI：CLI 版本")).toHaveProperty(
      "value",
      "2.191.1",
    );
    expect(intlCli.getByText("已是最新")).toBeTruthy();
    const cnWork = within(rowFor("国内 WorkBuddy"));
    expect(cnWork.getByLabelText("国内 WorkBuddy：WorkBuddy 版本")).toHaveProperty(
      "value",
      "5.13.1",
    );
    expect(cnWork.getByLabelText("国内 WorkBuddy：CLI 版本")).toHaveProperty("value", "2.185.0");
    expect(cnWork.getByText("WorkBuddy 5.12.5 · CLI 2.181.0")).toBeTruthy();
    expect(cnWork.getByText("有差异")).toBeTruthy();
    const intlWork = within(rowFor("国际 WorkBuddy"));
    expect(intlWork.getByLabelText("国际 WorkBuddy：WorkBuddy 版本")).toHaveProperty(
      "value",
      "5.12.5",
    );
    expect(intlWork.getByLabelText("国际 WorkBuddy：CLI 版本")).toHaveProperty("value", "2.181.0");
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
      expect(
        within(rowFor("国内 CodeBuddy CLI")).getByLabelText("国内 CodeBuddy CLI：CLI 版本"),
      ).toHaveProperty("value", "2.192.0"),
    );
    await waitFor(() =>
      expect(within(rowFor("国内 CodeBuddy CLI")).getByText("已是最新")).toBeTruthy(),
    );
    expect(within(rowFor("国内 WorkBuddy")).getByText("有差异")).toBeTruthy();
    expect(
      within(rowFor("国内 WorkBuddy")).getByLabelText("国内 WorkBuddy：WorkBuddy 版本"),
    ).toHaveProperty("value", "5.13.1");
    expect(
      within(rowFor("国内 WorkBuddy")).getByLabelText("国内 WorkBuddy：CLI 版本"),
    ).toHaveProperty("value", "2.185.0");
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
    await waitFor(() =>
      expect(
        within(rowFor("国内 WorkBuddy")).getByLabelText("国内 WorkBuddy：WorkBuddy 版本"),
      ).toHaveProperty("value", "5.12.5"),
    );
    expect(
      within(rowFor("国内 WorkBuddy")).getByLabelText("国内 WorkBuddy：CLI 版本"),
    ).toHaveProperty("value", "2.181.0");
    expect(within(rowFor("国内 WorkBuddy")).getByText("已是最新")).toBeTruthy();
    expect(
      within(rowFor("国内 CodeBuddy CLI")).getByLabelText("国内 CodeBuddy CLI：CLI 版本"),
    ).toHaveProperty("value", "2.192.0");
    expect(post).toHaveBeenCalledTimes(2);
    expect(get).toHaveBeenCalledTimes(initialGets);
  });

  it("saves one profile manually, resets its inputs and notifies the sidebar event", async () => {
    let view = clientVersionsPayload();
    const get = vi.spyOn(api, "get").mockImplementation(async () => ({ data: view }));
    const post = vi.spyOn(api, "post").mockImplementation(async (path, body) => {
      expect(path).toBe("/client-versions/update");
      expect(body).toEqual({
        client: "cn-work",
        values: { client_version: "5.14.0", cli_version: "2.186.0" },
      });
      view = {
        ...view,
        clients: view.clients.map((row) =>
          row.id === "cn-work"
            ? {
                ...row,
                local: { client_version: "5.14.0", cli_version: "2.186.0" },
                update_available: false,
                different: true,
                status: "different",
              }
            : row,
        ),
      };
      return { data: view };
    });
    const events: boolean[] = [];
    const listener = (event: Event) => events.push((event as CustomEvent<boolean>).detail === true);
    window.addEventListener(CLIENT_VERSIONS_UPDATE_EVENT, listener);
    try {
      mountPanel();
      await screen.findByText("国内 WorkBuddy");
      const workVersion = screen.getByLabelText("国内 WorkBuddy：WorkBuddy 版本");
      const workCli = screen.getByLabelText("国内 WorkBuddy：CLI 版本");
      fireEvent.change(workVersion, { target: { value: "5.14.0" } });
      fireEvent.change(workCli, { target: { value: "2.186.0" } });
      const beforeSave = events.length;
      fireEvent.click(screen.getByRole("button", { name: "保存 国内 WorkBuddy" }));
      await waitFor(() =>
        expect(post).toHaveBeenCalledWith("/client-versions/update", {
          client: "cn-work",
          values: { client_version: "5.14.0", cli_version: "2.186.0" },
        }),
      );
      expect(await screen.findByText("已保存 国内 WorkBuddy")).toBeTruthy();
      expect(screen.getByText("当前版本：WorkBuddy 5.14.0 · CLI 2.186.0")).toBeTruthy();
      await waitFor(() => expect(workVersion).toHaveProperty("value", "5.14.0"));
      expect(workCli).toHaveProperty("value", "2.186.0");
      expect(within(rowFor("国内 WorkBuddy")).getByText("有差异")).toBeTruthy();
      expect(screen.getByLabelText("国内 CodeBuddy CLI：CLI 版本")).toHaveProperty(
        "value",
        "2.191.1",
      );
      await waitFor(() => expect(events.length).toBeGreaterThan(beforeSave));
      expect(events.at(-1)).toBe(true);
      expect(get).toHaveBeenCalledTimes(1);
    } finally {
      window.removeEventListener(CLIENT_VERSIONS_UPDATE_EVENT, listener);
    }
  });

  it("validates manual versions locally before calling the API", async () => {
    vi.spyOn(api, "get").mockResolvedValue({ data: clientVersionsPayload() });
    const post = vi.spyOn(api, "post");
    mountPanel();
    const input = await screen.findByLabelText("国内 CodeBuddy CLI：CLI 版本");
    for (const value of ["", "2.193.0-beta", "v2.193.0"]) {
      fireEvent.change(input, { target: { value } });
      fireEvent.click(screen.getByRole("button", { name: "保存 国内 CodeBuddy CLI" }));
      expect(
        (await screen.findAllByText("版本号格式无效，请使用数字和点分隔，例如 2.191.1")).length,
      ).toBeGreaterThan(0);
      expect(input).toHaveProperty("value", value);
    }
    const workCli = screen.getByLabelText("国内 WorkBuddy：CLI 版本");
    fireEvent.change(workCli, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "保存 国内 WorkBuddy" }));
    expect(post).not.toHaveBeenCalled();
  });

  it("shows saving state, disables controls and surfaces save failures", async () => {
    vi.spyOn(api, "get").mockResolvedValue({ data: clientVersionsPayload() });
    let rejectRequest: (reason?: unknown) => void = () => undefined;
    const post = vi.spyOn(api, "post").mockImplementation(
      () =>
        new Promise((_, reject) => {
          rejectRequest = reject;
        }),
    );
    mountPanel();
    const input = await screen.findByLabelText("国内 CodeBuddy CLI：CLI 版本");
    fireEvent.change(input, { target: { value: "2.193.0" } });
    const saveButton = screen.getByRole("button", { name: "保存 国内 CodeBuddy CLI" });
    fireEvent.click(saveButton);
    await waitFor(() => expect(saveButton).toHaveProperty("disabled", true));
    expect(saveButton.textContent).toContain("保存中…");
    expect(post).toHaveBeenCalledWith("/client-versions/update", {
      client: "cn-cli",
      values: { cli_version: "2.193.0" },
    });
    expect(screen.getByRole("button", { name: "同步 国内 CodeBuddy CLI" })).toHaveProperty(
      "disabled",
      true,
    );
    expect(screen.getByRole("button", { name: "检查客户端版本" })).toHaveProperty("disabled", true);
    expect(screen.getByLabelText("国内 WorkBuddy：WorkBuddy 版本")).toHaveProperty(
      "disabled",
      true,
    );
    rejectRequest(new Error("本地配置写入失败"));
    expect(await screen.findByText("保存客户端版本失败")).toBeTruthy();
    const alerts = screen.getAllByRole("alert");
    expect(alerts.some((node) => node.textContent?.includes("本地配置写入失败"))).toBe(true);
    await waitFor(() => expect(saveButton).toHaveProperty("disabled", false));
    expect(saveButton.textContent).toContain("保存");
    expect(input).toHaveProperty("value", "2.193.0");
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
    expect(screen.getByLabelText("国内 CodeBuddy CLI：CLI 版本")).toHaveProperty("disabled", true);
    resolveRequest({ data: clientVersionsPayload() });
    await waitFor(() => expect(syncButton).toHaveProperty("disabled", false));

    post.mockRejectedValueOnce(new Error("本地配置写入失败"));
    fireEvent.click(syncButton);
    expect(await screen.findByText("同步客户端版本失败")).toBeTruthy();
    const alerts = screen.getAllByRole("alert");
    expect(alerts.some((node) => node.textContent?.includes("本地配置写入失败"))).toBe(true);
    expect(
      within(rowFor("国内 CodeBuddy CLI")).getByLabelText("国内 CodeBuddy CLI：CLI 版本"),
    ).toHaveProperty("value", "2.191.1");
  });

  it("preserves unsaved drafts in other rows across check, save and sync", async () => {
    let view = clientVersionsPayload();
    const get = vi.spyOn(api, "get").mockImplementation(async () => ({ data: view }));
    const post = vi.spyOn(api, "post").mockImplementation(async (path, body) => {
      if (path === "/client-versions/check") return { data: view };
      const client = (body as { client?: string }).client;
      if (path === "/client-versions/update") {
        const values = (body as { values: Record<string, string> }).values;
        view = {
          ...view,
          clients: view.clients.map((row) =>
            row.id === client
              ? {
                  ...row,
                  local: values,
                  update_available: false,
                  different: true,
                  status: "different",
                }
              : row,
          ),
        };
        return { data: view };
      }
      if (path === "/client-versions/sync") {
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
      }
      throw new Error(`unexpected POST ${path}`);
    });
    mountPanel();
    await screen.findByText("国内 WorkBuddy");
    const workVersion = screen.getByLabelText("国内 WorkBuddy：WorkBuddy 版本");
    const cliVersion = screen.getByLabelText("国内 CodeBuddy CLI：CLI 版本");
    fireEvent.change(workVersion, { target: { value: "5.14.0" } });
    fireEvent.change(cliVersion, { target: { value: "2.193.0" } });

    const checkButton = screen.getByRole("button", { name: "检查客户端版本" });
    fireEvent.click(checkButton);
    await waitFor(() => expect(post).toHaveBeenCalledWith("/client-versions/check"));
    await waitFor(() => expect(checkButton).toHaveProperty("disabled", false));
    expect(workVersion).toHaveProperty("value", "5.14.0");
    expect(cliVersion).toHaveProperty("value", "2.193.0");

    fireEvent.click(screen.getByRole("button", { name: "保存 国内 WorkBuddy" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/client-versions/update", {
        client: "cn-work",
        values: { client_version: "5.14.0", cli_version: "2.185.0" },
      }),
    );
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "保存 国内 WorkBuddy" })).toHaveProperty(
        "disabled",
        false,
      ),
    );
    expect(workVersion).toHaveProperty("value", "5.14.0");
    expect(cliVersion).toHaveProperty("value", "2.193.0");

    fireEvent.change(workVersion, { target: { value: "5.15.0" } });
    fireEvent.click(screen.getByRole("button", { name: "同步 国内 CodeBuddy CLI" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/client-versions/sync", { client: "cn-cli" }),
    );
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "同步 国内 CodeBuddy CLI" })).toHaveProperty(
        "disabled",
        false,
      ),
    );
    expect(workVersion).toHaveProperty("value", "5.15.0");
    expect(cliVersion).toHaveProperty("value", "2.192.0");
    expect(get).toHaveBeenCalledTimes(1);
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

describe("client versions settings tab and navigation badge", () => {
  it("opens the client versions tab from the tab bar and from ?tab=client-versions", async () => {
    const get = vi.spyOn(api, "get").mockImplementation(async (path) => {
      if (path === "/settings") return { data: settingsPayload };
      if (path === "/client-versions") return { data: clientVersionsPayload() };
      throw new Error(`Unexpected GET ${path}`);
    });
    window.history.replaceState({}, "", "/dashboard/settings");
    const first = render(
      <MemoryRouter initialEntries={["/dashboard/settings"]}>
        <Settings />
      </MemoryRouter>,
    );
    expect(await screen.findByRole("tab", { name: "客户端版本" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "检查客户端版本" })).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: "客户端版本" }));
    expect(window.location.search).toBe("?tab=client-versions");
    expect(await screen.findByRole("heading", { name: "客户端版本" })).toBeTruthy();
    expect(await screen.findByRole("button", { name: "检查客户端版本" })).toBeTruthy();
    first.unmount();

    window.history.replaceState({}, "", "/dashboard/settings?tab=client-versions");
    render(
      <MemoryRouter initialEntries={["/dashboard/settings?tab=client-versions"]}>
        <Settings />
      </MemoryRouter>,
    );
    expect(await screen.findByRole("button", { name: "检查客户端版本" })).toBeTruthy();
    expect(screen.getByRole("tab", { name: "客户端版本" }).getAttribute("aria-selected")).toBe(
      "true",
    );
    expect(get).toHaveBeenCalledWith("/client-versions", expect.anything());
  });

  it("flags Settings when a client version update is available without a release update", async () => {
    useSession.setState({ status: "authenticated", csrf: "synthetic" });
    vi.spyOn(api, "get").mockImplementation(async (path) => ({
      data:
        path === "/update"
          ? releasePayload()
          : path === "/client-versions"
            ? clientVersionsPayload()
            : { degraded: false, archives: [], backups: [] },
    }));
    render(
      <MemoryRouter initialEntries={["/dashboard/storage"]}>
        <AppRoutes />
      </MemoryRouter>,
    );
    expect(await screen.findByRole("link", { name: "系统设置 · 有可用更新" })).toBeTruthy();
    expect(screen.getByRole("link", { name: "版本更新" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "版本更新 · 有可用更新" })).toBeNull();
  });

  it("updates and clears the Settings reminder after check and sync results change", async () => {
    useSession.setState({ status: "authenticated", csrf: "synthetic" });
    let view = noClientUpdates();
    const get = vi.spyOn(api, "get").mockImplementation(async (path) => ({
      data:
        path === "/update"
          ? releasePayload()
          : path === "/client-versions"
            ? view
            : path === "/settings"
              ? settingsPayload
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
    window.history.replaceState({}, "", "/dashboard/settings?tab=client-versions");
    render(
      <MemoryRouter initialEntries={["/dashboard/settings?tab=client-versions"]}>
        <AppRoutes />
      </MemoryRouter>,
    );
    expect(await screen.findByRole("link", { name: "版本更新" })).toBeTruthy();
    expect(await screen.findByRole("link", { name: "系统设置" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "系统设置 · 有可用更新" })).toBeNull();
    const checkButton = await screen.findByRole("button", { name: "检查客户端版本" });
    const initialGets = get.mock.calls.length;
    fireEvent.click(checkButton);
    await waitFor(() =>
      expect(screen.getByRole("link", { name: "系统设置 · 有可用更新" })).toBeTruthy(),
    );
    expect(screen.getByRole("link", { name: "版本更新" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "版本更新 · 有可用更新" })).toBeNull();
    expect(post).toHaveBeenCalledWith("/client-versions/check");
    const syncButton = await screen.findByRole("button", { name: "同步 国内 CodeBuddy CLI" });
    await waitFor(() => expect(syncButton).toHaveProperty("disabled", false));
    fireEvent.click(syncButton);
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/client-versions/sync", { client: "cn-cli" }),
    );
    await waitFor(() => expect(screen.getByRole("link", { name: "系统设置" })).toBeTruthy());
    expect(screen.queryByRole("link", { name: "系统设置 · 有可用更新" })).toBeNull();
    expect(get).toHaveBeenCalledTimes(initialGets);
  });
});
