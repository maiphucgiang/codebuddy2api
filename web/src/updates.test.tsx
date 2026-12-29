// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import axios from "axios";
import { AppRoutes } from "./App";
import { api, useSession } from "./api";
import { Markdown } from "./markdown";
import { Storage } from "./pages/Storage";
import { Updates } from "./pages/Updates";
import { ToastRegion } from "./toast";

afterEach(() => {
  vi.restoreAllMocks();
  useSession.setState({ status: "checking", csrf: null });
});

const releases = [
  {
    tag: "v1.5.0",
    version: "1.5.0",
    name: "v1.5.0",
    notes:
      "## Highlights\n\n- One-click **updates** with `backups`\n- See [PR](https://github.com/x/y/pull/1)",
    published_at: "2026-10-20T00:00:00Z",
    url: "https://github.com/maiphucgiang/codebuddy2api/releases/tag/v1.5.0",
    installable: true,
  },
  {
    tag: "v1.4.0",
    version: "1.4.0",
    name: "v1.4.0",
    notes: "Older notes",
    published_at: "2026-10-19T00:00:00Z",
    url: "https://github.com/maiphucgiang/codebuddy2api/releases/tag/v1.4.0",
    installable: true,
  },
];
function payload(overrides: Record<string, unknown> = {}) {
  return {
    current: "1.4.0",
    repository: "https://github.com/maiphucgiang/codebuddy2api",
    deployment: "archive",
    self_update: { available: true, reason: null },
    checked_at: 1792497600,
    error: null,
    latest: "1.5.0",
    update_available: true,
    releases,
    job: { status: "idle" },
    ...overrides,
  };
}
function mockGet(releaseData: unknown) {
  return vi.spyOn(api, "get").mockImplementation(async () => ({ data: releaseData }));
}
function mount(path = "/dashboard/updates") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/dashboard/updates" element={<Updates />} />
        <Route path="/dashboard/updates/:tag" element={<Updates />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("release notes markdown", () => {
  it("renders headings, lists, code and https links without interpreting HTML", () => {
    const { container } = render(
      <Markdown
        source={
          "## Title\n- item with `code` and **bold**\n  continued\n\n<img src=x onerror=alert(1)> [bad](javascript:alert(1)) https://example.com/a"
        }
      />,
    );
    expect(container.querySelector("h3")?.textContent).toBe("Title");
    expect(container.querySelector("li")?.textContent).toBe("item with code and bold continued");
    expect(container.querySelector("code")?.textContent).toBe("code");
    expect(container.querySelector("img")).toBeNull();
    const links = Array.from(container.querySelectorAll("a"));
    expect(links.map((link) => link.getAttribute("href"))).toEqual(["https://example.com/a"]);
    expect(links[0]!.getAttribute("rel")).toBe("noreferrer");
    expect(container.textContent).toContain("<img src=x onerror=alert(1)>");
  });
});

describe("updates page", () => {
  it("shows the repository, latest notes and switches releases by route", async () => {
    mockGet(payload());
    mount();
    expect(await screen.findByText("Highlights")).toBeTruthy();
    expect(screen.getByRole("link", { name: "GitHub 仓库" }).getAttribute("href")).toBe(
      "https://github.com/maiphucgiang/codebuddy2api",
    );
    expect(screen.getByText("updates")).toBeTruthy();
    expect(screen.getByRole("link", { name: "在 GitHub 查看" }).getAttribute("href")).toBe(
      releases[0]!.url,
    );
    fireEvent.click(screen.getByRole("link", { name: /v1\.4\.0/ }));
    expect(await screen.findByText("Older notes")).toBeTruthy();
    expect(screen.getAllByText("当前").length).toBeGreaterThan(0);
  });

  it("does not fetch or render the client versions panel", async () => {
    const get = mockGet(payload());
    mount();
    expect(await screen.findByText("Highlights")).toBeTruthy();
    expect(get.mock.calls.every(([path]) => path === "/update")).toBe(true);
    expect(screen.queryByRole("heading", { name: "客户端版本" })).toBeNull();
    expect(screen.queryByRole("button", { name: "检查客户端版本" })).toBeNull();
  });

  it("answers every update check with a toast, also when nothing changed or it failed", async () => {
    mockGet(payload({ latest: "1.4.0", update_available: false, releases: releases.slice(1) }));
    const post = vi.spyOn(api, "post").mockResolvedValue({
      data: payload({ latest: "1.4.0", update_available: false, releases: releases.slice(1) }),
    });
    render(
      <>
        <MemoryRouter initialEntries={["/dashboard/updates"]}>
          <Routes>
            <Route path="/dashboard/updates" element={<Updates />} />
          </Routes>
        </MemoryRouter>
        <ToastRegion />
      </>,
    );
    const button = await screen.findByRole("button", { name: "检查更新" });
    fireEvent.click(button);
    const body = await screen.findByText("当前 v1.4.0 就是最新的稳定版本，无需更新。");
    expect(body.previousElementSibling?.textContent).toBe("已是最新版本");

    post.mockResolvedValueOnce({ data: payload() });
    // The toast lands before the request settles; the button re-enables right after.
    await waitFor(() => expect(button).toHaveProperty("disabled", false));
    fireEvent.click(button);
    expect(await screen.findByText("发现新版本 v1.5.0")).toBeTruthy();

    post.mockResolvedValueOnce({
      data: payload({ error: "无法连接 GitHub，请检查网络或代理设置（HTTPS_PROXY）" }),
    });
    await waitFor(() => expect(button).toHaveProperty("disabled", false));
    fireEvent.click(button);
    expect(await screen.findByText("检查更新失败")).toBeTruthy();
    expect(screen.getAllByText(/无法连接 GitHub/).length).toBeGreaterThan(0);

    post.mockRejectedValueOnce(new Error("网络中断"));
    await waitFor(() => expect(button).toHaveProperty("disabled", false));
    fireEvent.click(button);
    expect(await screen.findByText("网络中断")).toBeTruthy();
  });

  it("warns when the running code may not be the release its version names", async () => {
    let releaseView: unknown = payload({
      deployment: "git",
      build: { commit: "05a7d74dbf6c", tag_commit: "aca8db58d53a", dirty: true, exact: false },
    });
    vi.spyOn(api, "get").mockImplementation(async () => ({ data: releaseView }));
    const { unmount } = mount();
    const warning = await screen.findByText(
      /当前提交 05a7d74dbf6c 不是 v1\.4\.0 标签的提交 aca8db58d53a，且有未提交的修改/,
    );
    expect(warning.closest("[role=status]")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /更新到 v1\.5\.0/ }));
    expect(screen.getAllByText(/运行的代码可能不是 v1\.4\.0/)).toHaveLength(2);
    unmount();

    releaseView = payload({
      deployment: "docker",
      build: { channel: "edge", commit: "0123456789ab" },
    });
    const edge = mount();
    expect(await screen.findByText(/当前是 edge 镜像（main 分支提交 0123456789ab）/)).toBeTruthy();
    edge.unmount();

    for (const build of [
      { commit: "aca8db58d53a", tag_commit: "aca8db58d53a", dirty: false, exact: true },
      { channel: "stable", commit: "aca8db58d53a" },
    ]) {
      releaseView = payload({ deployment: "git", build });
      const clean = mount();
      expect(await screen.findByText("Highlights")).toBeTruthy();
      expect(screen.queryByText(/可能不是|edge 镜像/)).toBeNull();
      clean.unmount();
    }
  });

  it("confirms before installing and polls the running job", async () => {
    let releaseView: unknown = payload();
    vi.spyOn(api, "get").mockImplementation(async () => ({ data: releaseView }));
    const post = vi.spyOn(api, "post").mockResolvedValue({ data: {} });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: /更新到 v1\.5\.0/ }));
    expect(screen.getByText(/按原启动参数重启/)).toBeTruthy();
    releaseView = payload({
      job: { status: "running", step: "backup", target: "1.5.0", message: null, backup: null },
    });
    fireEvent.click(screen.getByRole("button", { name: "确认" }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/update/install", { tag: "v1.5.0" }));
    expect(await screen.findByRole("status")).toBeTruthy();
    expect(screen.getByText("正在备份配置…")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /更新到 v1\.5\.0/ })).toBeNull();
  });

  it("animates the download with received bytes and percent", async () => {
    mockGet(
      payload({
        job: {
          status: "running",
          step: "download",
          target: "1.5.0",
          received: 524288,
          total: 1048576,
        },
      }),
    );
    mount();
    expect(await screen.findByText("已下载 0.5 / 1.0 MB")).toBeTruthy();
    expect(screen.getByText("正在下载发布包…")).toBeTruthy();
    expect(screen.getByText("35%")).toBeTruthy();
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("35");
  });

  it("tells the user the page is about to reload once the new version answers", async () => {
    let releaseView: unknown = payload({
      job: { status: "restarting", step: "restart", target: "1.5.0", backup: "update-x.tar.gz" },
    });
    vi.spyOn(api, "get").mockImplementation(async () => ({ data: releaseView }));
    mount();
    expect(await screen.findByText("已替换为 v1.5.0，正在按原启动参数重启…")).toBeTruthy();
    releaseView = payload({ current: "1.5.0" });
    expect(
      await screen.findByText("已更新到 v1.5.0，即将刷新页面…", undefined, { timeout: 4000 }),
    ).toBeTruthy();
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("100");
  });

  it("keeps polling through restart connection failures and recovers without manual reload", async () => {
    let phase: "idle" | "running" | "down" | "up" = "idle";
    let failedPolls = 0;
    vi.spyOn(api, "post").mockImplementation(async () => {
      phase = "running";
      return { data: {} };
    });
    const getSpy = vi.spyOn(api, "get").mockImplementation(async () => {
      if (phase === "down") {
        failedPolls += 1;
        throw new axios.AxiosError("Network Error", "ERR_NETWORK");
      }
      if (phase === "running") {
        return {
          data: payload({
            job: {
              status: "running",
              step: "replace",
              target: "1.5.0",
              message: null,
              backup: null,
              received: null,
              total: null,
            },
          }),
        };
      }
      if (phase === "idle") return { data: payload() };
      return {
        data: payload({
          current: "1.5.0",
          latest: "1.5.0",
          update_available: false,
          job: { status: "idle" },
        }),
      };
    });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: /更新到 v1\.5\.0/ }));
    fireEvent.click(await screen.findByRole("button", { name: "确认" }));
    expect(await screen.findByText("正在替换程序文件…", undefined, { timeout: 5000 })).toBeTruthy();

    phase = "down";
    // Survive at least three consecutive failed polls; previously polling died on the first one.
    await waitFor(() => expect(failedPolls).toBeGreaterThanOrEqual(3), { timeout: 5000 });
    expect(screen.getByText("连接暂时中断，正在自动重连并确认更新进度…")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();

    phase = "up";
    expect(
      await screen.findByText("已更新到 v1.5.0，即将刷新页面…", undefined, { timeout: 5000 }),
    ).toBeTruthy();
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("100");
    expect(screen.queryByText("连接暂时中断，正在自动重连并确认更新进度…")).toBeNull();
    expect(getSpy.mock.calls.length).toBeGreaterThan(0);
  });

  it("stops polling once a settled failure job is reported", async () => {
    let phase: "idle" | "running" | "failed" = "idle";
    vi.spyOn(api, "post").mockImplementation(async () => {
      phase = "running";
      return { data: {} };
    });
    const getSpy = vi.spyOn(api, "get").mockImplementation(async () => {
      const job =
        phase === "idle"
          ? { status: "idle" }
          : phase === "running"
            ? { status: "running", step: "verify", target: "1.5.0" }
            : { status: "failed", message: "checksum mismatch", target: "1.5.0" };
      return { data: payload({ job }) };
    });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: /更新到 v1\.5\.0/ }));
    fireEvent.click(await screen.findByRole("button", { name: "确认" }));
    expect(await screen.findByText("正在校验 SHA-256…", undefined, { timeout: 5000 })).toBeTruthy();

    phase = "failed";
    expect(
      await screen.findByText(/更新未完成：checksum mismatch/, undefined, { timeout: 5000 }),
    ).toBeTruthy();
    expect(screen.queryByRole("progressbar")).toBeNull();
    const callsAtFailure = getSpy.mock.calls.length;
    await new Promise((r) => setTimeout(r, 1800));
    expect(getSpy.mock.calls.length).toBe(callsAtFailure);
  });

  it("lets slow polls slower than the poll interval finish without aborting them", async () => {
    let phase: "idle" | "running" | "up" = "idle";
    let slowCompleted = 0;
    let abortedCount = 0;
    vi.spyOn(api, "post").mockImplementation(async () => {
      phase = "running";
      return { data: {} };
    });
    let inFlight = 0;
    let maxInFlight = 0;
    vi.spyOn(api, "get").mockImplementation(
      (_url, config) =>
        new Promise((resolve, reject) => {
          const signal = config?.signal as AbortSignal | undefined;
          let finished = false;
          const finish = () => {
            if (!finished) {
              finished = true;
              inFlight -= 1;
            }
          };
          inFlight += 1;
          maxInFlight = Math.max(maxInFlight, inFlight);
          const delay = phase === "running" ? 1200 : 0;
          const timer = setTimeout(() => {
            finish();
            if (signal?.aborted) {
              abortedCount += 1;
              reject(new Error("aborted"));
              return;
            }
            if (phase === "running") {
              slowCompleted += 1;
              resolve({
                data: payload({
                  job: { status: "running", step: "replace", target: "1.5.0" },
                }),
              });
              return;
            }
            resolve({
              data: payload({
                current: phase === "up" ? "1.5.0" : "1.4.0",
                latest: "1.5.0",
                update_available: phase !== "up",
                job: { status: "idle" },
              }),
            });
          }, delay);
          signal?.addEventListener("abort", () => {
            clearTimeout(timer);
            finish();
          });
        }),
    );
    mount();
    fireEvent.click(await screen.findByRole("button", { name: /更新到 v1\.5\.0/ }));
    fireEvent.click(await screen.findByRole("button", { name: "确认" }));

    // At least two 1.2s responses must finish serially (never overlapping) even though JOB_POLL is 800ms.
    await waitFor(() => expect(slowCompleted).toBeGreaterThanOrEqual(2), { timeout: 6000 });
    expect(abortedCount).toBe(0);
    expect(maxInFlight).toBe(1);

    phase = "up";
    expect(
      await screen.findByText("已更新到 v1.5.0，即将刷新页面…", undefined, { timeout: 5000 }),
    ).toBeTruthy();
  }, 12000);

  it("shows non-transient HTTP poll errors with a retry instead of treating them as restart drops", async () => {
    let phase: "idle" | "running" | "http404" = "idle";
    let pollsAfter404 = 0;
    vi.spyOn(api, "post").mockImplementation(async () => {
      phase = "running";
      return { data: {} };
    });
    vi.spyOn(api, "get").mockImplementation(async () => {
      if (phase === "http404") {
        pollsAfter404 += 1;
        throw {
          isAxiosError: true,
          response: { status: 404, data: { detail: "update endpoint not found" } },
        };
      }
      return {
        data: payload({
          job:
            phase === "running"
              ? { status: "running", step: "replace", target: "1.5.0" }
              : { status: "idle" },
        }),
      };
    });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: /更新到 v1\.5\.0/ }));
    fireEvent.click(await screen.findByRole("button", { name: "确认" }));
    expect(await screen.findByText("正在替换程序文件…", undefined, { timeout: 5000 })).toBeTruthy();

    phase = "http404";
    expect(
      await screen.findByText("update endpoint not found", undefined, { timeout: 5000 }),
    ).toBeTruthy();
    expect(screen.queryByText("连接暂时中断，正在自动重连并确认更新进度…")).toBeNull();
    expect(screen.getByRole("button", { name: "重试" })).toBeTruthy();

    const countAtPause = pollsAfter404;
    await new Promise((r) => setTimeout(r, 1800));
    expect(pollsAfter404).toBe(countAtPause);
  });

  it("retries the initial page load automatically when opened during a gateway restart", async () => {
    let phase: "down" | "up" = "down";
    vi.spyOn(api, "get").mockImplementation(async () => {
      if (phase === "down") {
        throw new axios.AxiosError("connect ECONNREFUSED", "ECONNREFUSED");
      }
      return { data: payload() };
    });
    mount();
    // Initial load fails while gateway is restarting and shows the network error banner.
    expect(await screen.findByText(/无法连接管理 API/, undefined, { timeout: 5000 })).toBeTruthy();

    // Gateway comes back before the 2s retry; page recovers without clicking retry or reloading.
    phase = "up";
    expect(
      await screen.findByRole("button", { name: /更新到 v1\.5\.0/ }, { timeout: 8000 }),
    ).toBeTruthy();
  }, 10000);

  it("treats HTTP 408 as a transient polling drop and keeps retrying", async () => {
    let phase: "idle" | "running" | "408" = "idle";
    let count408 = 0;
    vi.spyOn(api, "post").mockImplementation(async () => {
      phase = "running";
      return { data: {} };
    });
    vi.spyOn(api, "get").mockImplementation(async () => {
      if (phase === "408") {
        count408 += 1;
        throw {
          isAxiosError: true,
          response: { status: 408, data: { detail: "request timeout" } },
        };
      }
      return {
        data: payload({
          job:
            phase === "running"
              ? { status: "running", step: "replace", target: "1.5.0" }
              : { status: "idle" },
        }),
      };
    });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: /更新到 v1\.5\.0/ }));
    fireEvent.click(await screen.findByRole("button", { name: "确认" }));
    expect(await screen.findByText("正在替换程序文件…", undefined, { timeout: 5000 })).toBeTruthy();

    phase = "408";
    await waitFor(() => expect(count408).toBeGreaterThanOrEqual(2), { timeout: 5000 });
    expect(screen.getByText("连接暂时中断，正在自动重连并确认更新进度…")).toBeTruthy();
    expect(screen.queryByText("request timeout")).toBeNull();
  });
  it("reloads when opening mid-update with a failed first poll and a settled restart", async () => {
    let phase: "initial" | "down" | "up" = "initial";
    vi.spyOn(api, "get").mockImplementation(async () => {
      if (phase === "down") {
        throw new axios.AxiosError("connect ECONNREFUSED", "ECONNREFUSED");
      }
      if (phase === "up") {
        return {
          data: payload({
            current: "1.5.0",
            latest: "1.5.0",
            update_available: false,
            job: { status: "idle" },
          }),
        };
      }
      phase = "down";
      return {
        data: payload({
          job: { status: "restarting", step: "restart", target: "1.5.0" },
        }),
      };
    });
    mount();
    expect(
      await screen.findByText("已替换为 v1.5.0，正在按原启动参数重启…", undefined, {
        timeout: 5000,
      }),
    ).toBeTruthy();

    expect(await screen.findByText("连接暂时中断，正在自动重连并确认更新进度…")).toBeTruthy();
    phase = "up";
    expect(
      await screen.findByText("已更新到 v1.5.0，即将刷新页面…", undefined, { timeout: 5000 }),
    ).toBeTruthy();
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("100");
  });

  it("rolls back to an older release with a git-specific note", async () => {
    mockGet(payload({ current: "1.5.0", deployment: "git", update_available: false }));
    mount("/dashboard/updates/v1.4.0");
    fireEvent.click(await screen.findByRole("button", { name: "回滚到 v1.4.0" }));
    expect(screen.getByText(/无法读取当前数据库时会自动中止/)).toBeTruthy();
    expect(screen.getByText(/未跟踪与已忽略的文件保留/)).toBeTruthy();
  });

  it("falls back to deployment guidance when self-update is unavailable", async () => {
    mockGet(
      payload({
        deployment: "docker",
        self_update: { available: false, reason: "程序目录不可写，无法自动更新" },
      }),
    );
    mount("/dashboard/updates/v1.4.0");
    expect(await screen.findByText(/程序目录不可写/)).toBeTruthy();
    expect(screen.getByText(/docker compose pull/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /更新到|回滚到/ })).toBeNull();
    expect(screen.getByText("Older notes")).toBeTruthy();
  });

  it("tests every source or one in the drawer and switches the download source", async () => {
    mockGet(payload({ mirrors: ["https://ghfast.top/", "https://gh-proxy.com/"], mirror: "" }));
    const all = [
      { mirror: "https://ghfast.top/", ok: true, latency_ms: 120, speed: 1536 },
      { mirror: "", ok: true, latency_ms: 900, speed: 80 },
      { mirror: "https://gh-proxy.com/", ok: false, error: "返回的不是发布包" },
    ];
    // Answers every source even for a single test, like a server from before single tests.
    const post = vi
      .spyOn(api, "post")
      .mockImplementation(async (path) =>
        path === "/update/mirrors/test" ? { data: { results: all } } : { data: {} },
      );
    mount();
    fireEvent.click(await screen.findByRole("button", { name: /^下载源/ }));
    const rows = within(await screen.findByRole("list", { name: "下载源列表" })).getAllByRole(
      "listitem",
    );
    expect(rows).toHaveLength(4);
    expect(within(rows[1]!).getByText("未测速")).toBeTruthy();
    expect(within(rows[3]!).getByRole("button", { name: "测速 自定义下载源" })).toHaveProperty(
      "disabled",
      true,
    );
    fireEvent.click(within(rows[2]!).getByRole("button", { name: "测速 gh-proxy.com" }));
    expect(await within(rows[2]!).findByText("返回的不是发布包")).toBeTruthy();
    expect(post).toHaveBeenCalledWith(
      "/update/mirrors/test",
      { mirror: "https://gh-proxy.com/" },
      { timeout: 60000 },
    );
    expect(within(rows[1]!).getByText("未测速")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "全部测速" }));
    expect(await within(rows[1]!).findByText("120 ms · 1.5 MB/s")).toBeTruthy();
    expect(within(rows[1]!).getByText("最快")).toBeTruthy();
    expect(within(rows[0]!).getAllByText("使用中")).toHaveLength(2);
    expect(within(rows[2]!).getByText("返回的不是发布包")).toBeTruthy();
    expect(within(rows[2]!).getByRole("button", { name: "使用 gh-proxy.com" })).toHaveProperty(
      "disabled",
      true,
    );
    fireEvent.click(within(rows[1]!).getByRole("button", { name: "使用 ghfast.top" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/update/mirror", { mirror: "https://ghfast.top/" }),
    );
  });

  it("fills, uses and remembers the custom download source", async () => {
    mockGet(
      payload({
        mirrors: ["https://ghfast.top/"],
        mirror: "",
        mirror_custom: "https://saved.example/",
      }),
    );
    const post = vi.spyOn(api, "post").mockResolvedValue({ data: {} });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: /^下载源/ }));
    const slot = await screen.findByRole("textbox", { name: "自定义下载源" });
    expect(slot).toHaveProperty("value", "https://saved.example/");
    fireEvent.change(slot, { target: { value: "https://my.example" } });
    fireEvent.click(screen.getByRole("button", { name: "使用 自定义下载源" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/update/mirror", {
        mirror: "https://my.example",
        custom: "https://my.example",
      }),
    );
  });

  it("shows the failure reason from the job", async () => {
    mockGet(
      payload({
        job: {
          status: "failed",
          step: "verify",
          target: "1.5.0",
          message: "发布包校验失败，已放弃更新",
        },
      }),
    );
    mount();
    expect(await screen.findByText("更新未完成：发布包校验失败，已放弃更新")).toBeTruthy();
  });
});

describe("update badge", () => {
  it("flags the navigation entry when a newer release exists", async () => {
    useSession.setState({ status: "authenticated", csrf: "synthetic" });
    vi.spyOn(api, "get").mockImplementation(async (path) => ({
      data:
        path === "/update"
          ? payload()
          : path === "/client-versions"
            ? { update_available: false }
            : { degraded: false, archives: [], backups: [] },
    }));
    render(
      <MemoryRouter initialEntries={["/dashboard/storage"]}>
        <AppRoutes />
      </MemoryRouter>,
    );
    expect(await screen.findByRole("link", { name: "版本更新 · 有可用更新" })).toBeTruthy();
    expect(screen.getByRole("link", { name: "系统设置" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "系统设置 · 有可用更新" })).toBeNull();
  });
});

describe("update backups on the storage page", () => {
  it("lists backups with a download link and deletes after confirmation", async () => {
    const name = "update-1.4.0-to-1.5.0-20261020-120000.tar.gz";
    vi.spyOn(api, "get").mockResolvedValue({
      data: {
        degraded: false,
        archives: [],
        backups: [{ name, from: "1.4.0", to: "1.5.0", created_at: 1792497600, size: 2048 }],
      },
    });
    const remove = vi.spyOn(api, "delete").mockResolvedValue({ data: { deleted: name } });
    render(<Storage />);
    const item = (await screen.findByTitle(name)).closest("li")!;
    expect(within(item).getByText(/v1\.4\.0 → v1\.5\.0/)).toBeTruthy();
    expect(within(item).getByRole("link", { name: "下载" }).getAttribute("href")).toBe(
      `/admin/storage/backups/${name}`,
    );
    fireEvent.click(within(item).getByRole("button", { name: "删除" }));
    expect(remove).not.toHaveBeenCalled();
    fireEvent.click(within(item).getByRole("button", { name: "确认删除" }));
    await waitFor(() => expect(remove).toHaveBeenCalledWith(`/storage/backups/${name}`));
  });
});
