import { useState } from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vite-plus/test";
import { Credentials } from "./pages/Credentials";
import { api, credentialResponse, useResource, type Credential } from "./api";
import { TravelSummary } from "./Travel";

function openRowMenu(credentialName: string) {
  const row = screen
    .getAllByText(credentialName)
    .map((el) => el.closest<HTMLElement>("tr, article"))
    .find((tr) => tr && within(tr).queryByRole("button", { name: /^更多/ }));
  if (!row) throw new Error(`row for ${credentialName} not found`);
  fireEvent.click(within(row).getByRole("button", { name: /^更多/ }));
}

vi.mock("./api", async (original) => ({
  ...(await original<typeof import("./api")>()),
  useResource: vi.fn(),
}));
beforeEach(() => vi.restoreAllMocks());
function fixture() {
  const rows: Credential[] = [
    {
      id: "cn",
      name: "cn.info",
      profile: "cn-cli",
      enabled: true,
      health: "ready",
      auto_checkin: true,
      auto_travel: true,
      travel_supported: true,
      checkin: { state: "success", date: "2026-09-15", message: "签到成功" },
      travel: { state: "traveling", message: "Buddy 旅行中" },
    },
    {
      id: "intl",
      name: "intl.info",
      profile: "intl-work",
      enabled: true,
      health: "ready",
      catalog_ready: true,
      sync_pending: true,
      sync_error: "credits: billing unavailable",
      auto_checkin: false,
      auto_travel: false,
      travel_supported: false,
      daily_chat_supported: true,
      auto_daily_chat: false,
      checkin: { state: "inactive", date: "2026-09-15", message: "签到活动未开放或已结束" },
      travel: { state: "unknown", message: "尚未查询" },
      daily_chat: { state: "idle", day: "2026-10-03", message: "尚未执行" },
    },
  ];
  const reload = vi.fn();
  vi.mocked(useResource).mockReturnValue({
    data: rows,
    reload,
    setData: vi.fn(),
    loading: false,
    refreshing: false,
    error: null,
  });
  return { rows, reload };
}

it("excludes one account from routing without disabling the account or check-in", async () => {
  const { rows } = fixture();
  rows[0].routing_enabled = true;
  const reload = vi.fn();
  vi.mocked(useResource<Credential[]>).mockImplementation(function useTestResource() {
    const [data, setData] = useState(rows);
    return { data, setData, reload, loading: false, refreshing: false, error: null };
  });
  const patch = vi.spyOn(api, "patch").mockResolvedValue({
    data: { id: "cn", routing_enabled: false, revision: 1 },
  });
  render(<Credentials />);
  fireEvent.click(screen.getByRole("button", { name: "任务配置 cn.info" }));
  const routing = screen.getByRole("switch", { name: "参与模型调度 cn.info" });
  await act(async () => fireEvent.click(routing));
  expect(patch).toHaveBeenCalledWith("/credentials/cn", { routing_enabled: false });
  expect(rows[0].routing_enabled).toBe(true);
  expect(reload).toHaveBeenCalled();
  expect(screen.getByRole("switch", { name: "参与模型调度 cn.info" })).toHaveProperty(
    "checked",
    false,
  );
  expect(screen.getByRole("switch", { name: "自动签到 cn.info" })).toHaveProperty("checked", true);
  expect(rows[0].enabled).toBe(true);
  expect(screen.getAllByText("不参与调度").length).toBeGreaterThan(0);
});

it("renders server preferences, allows international checkin opt-in, but never offers domestic travel there", async () => {
  const { rows, reload } = fixture();
  const patch = vi.spyOn(api, "patch").mockImplementation(async (url, body) => {
    const target = rows.find((r) => url === `/credentials/${r.id}`)!;
    Object.assign(target, body);
    return { data: { ...target, revision: 1 } };
  });
  const post = vi.spyOn(api, "post");
  render(<Credentials />);
  fireEvent.click(screen.getByRole("button", { name: "任务配置 cn.info" }));
  expect(screen.getByText("目录已就绪")).toBeTruthy();
  expect(screen.getByText("同步异常")).toBeTruthy();
  expect(screen.getByRole("switch", { name: "自动签到 cn.info" })).toHaveProperty("checked", true);
  expect(screen.getByRole("switch", { name: "自动旅行 cn.info" })).toHaveProperty("checked", true);
  // The daily turn is international-only, so the domestic switch is shown but unusable.
  expect(screen.getByRole("switch", { name: "自动活跃打卡 cn.info" })).toHaveProperty(
    "disabled",
    true,
  );
  fireEvent.click(screen.getByRole("button", { name: "任务配置 intl.info" }));
  expect(screen.getByRole("switch", { name: "自动签到 intl.info" })).toHaveProperty(
    "checked",
    false,
  );
  expect(screen.getByRole("switch", { name: "自动旅行 intl.info" })).toHaveProperty(
    "disabled",
    true,
  );
  expect(screen.queryByRole("button", { name: "旅行领派 intl.info" })).toBeNull();
  expect(screen.getByRole("switch", { name: "自动活跃打卡 intl.info" })).toHaveProperty(
    "checked",
    false,
  );
  expect(screen.getByText("今日打卡：尚未执行")).toBeTruthy();
  await act(async () =>
    fireEvent.click(screen.getByRole("switch", { name: "自动签到 intl.info" })),
  );
  expect(patch).toHaveBeenCalledWith("/credentials/intl", { auto_checkin: true });
  expect(screen.getByRole("switch", { name: "自动签到 intl.info" })).toHaveProperty(
    "checked",
    true,
  );
  expect(screen.getByText(/保存不会立即执行/)).toBeTruthy();
  expect(reload).toHaveBeenCalled();
  post.mockClear();
  // Opting into the daily turn only persists; the sweep decides when the turn runs.
  await act(async () =>
    fireEvent.click(screen.getByRole("switch", { name: "自动活跃打卡 intl.info" })),
  );
  expect(patch).toHaveBeenLastCalledWith("/credentials/intl", { auto_daily_chat: true });
  expect(post).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "任务配置 cn.info" }));
  await act(async () => fireEvent.click(screen.getByRole("switch", { name: "自动旅行 cn.info" })));
  expect(patch).toHaveBeenLastCalledWith("/credentials/cn", { auto_travel: false });
  expect(screen.getByRole("switch", { name: "自动签到 cn.info" })).toHaveProperty("checked", true);
  expect(post).not.toHaveBeenCalled();
});

it("explains an enterprise account's travel exemption instead of blaming the region", async () => {
  const { rows } = fixture();
  // The growth center is personal-only, so the enterprise card must state the real reason.
  rows.push({
    id: "ent",
    name: "ent.info",
    profile: "cn-cli",
    enabled: true,
    health: "ready",
    enterprise: true,
    enterpriseName: "示例企业",
    auto_checkin: true,
    auto_travel: false,
    travel_supported: false,
    travel: { state: "unavailable", message: "企业账号不参与成长中心，无法旅行" },
  });
  render(<Credentials />);
  fireEvent.click(screen.getByRole("button", { name: "任务配置 ent.info" }));
  expect(screen.getByRole("switch", { name: "自动旅行 ent.info" })).toHaveProperty(
    "disabled",
    true,
  );
  expect(screen.getByText("企业账号不参与成长中心，无法旅行")).toBeTruthy();
  // The manual travel actions are hidden, so no request can be sent for this account.
  expect(screen.queryByRole("button", { name: "旅行领派 ent.info" })).toBeNull();
  expect(screen.queryByRole("button", { name: "旅行状态 ent.info" })).toBeNull();
});

it("does not pretend a failed or malformed save succeeded", async () => {
  fixture();
  const patch = vi.spyOn(api, "patch").mockResolvedValue({ data: { id: "intl", revision: 1 } });
  render(<Credentials />);
  fireEvent.click(screen.getByRole("button", { name: "任务配置 intl.info" }));
  await act(async () =>
    fireEvent.click(screen.getByRole("switch", { name: "自动签到 intl.info" })),
  );
  expect(screen.getByText(/设置保存结果未确认/)).toBeTruthy();
  expect(screen.getByRole("switch", { name: "自动签到 intl.info" })).toHaveProperty(
    "checked",
    false,
  );
  patch.mockRejectedValueOnce(new Error("network unavailable"));
  fireEvent.click(screen.getByRole("button", { name: "任务配置 cn.info" }));
  await act(async () => fireEvent.click(screen.getByRole("switch", { name: "自动旅行 cn.info" })));
  expect(screen.getByRole("switch", { name: "自动旅行 cn.info" })).toHaveProperty("checked", true);
});

it("keeps manual checkin and travel separate from the automation preference writes", async () => {
  fixture();
  const post = vi.spyOn(api, "post").mockResolvedValue({
    data: {
      results: [
        {
          id: "cn",
          name: "cn.info",
          ok: false,
          claimed: true,
          message: "领取已确认，后续状态查询失败，未派出",
        },
      ],
    },
  });
  render(<Credentials />);
  for (const [label, path] of [
    ["旅行状态 cn.info", "/credentials/cn/travel-status"],
    ["旅行领派 cn.info", "/credentials/cn/travel"],
    ["签到 intl.info", "/credentials/intl/checkin"],
  ]) {
    openRowMenu(label.split(" ").pop()!);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: label })));
    expect(post).toHaveBeenLastCalledWith(
      path,
      undefined,
      expect.objectContaining({ timeout: 300000 }),
    );
  }
  expect(screen.getByText("部分完成")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "任务配置 intl.info" }));
  expect(screen.getByText(/签到活动未开放或已结束/)).toBeTruthy();
});

it("shows partial completion when checkin is unavailable but departure succeeded", async () => {
  fixture();
  vi.spyOn(api, "post").mockResolvedValue({
    data: {
      results: [
        {
          id: "cn",
          name: "cn.info",
          ok: false,
          skipped: true,
          checkin_ok: false,
          travel: { departed: true },
          message: "活动未开放；Buddy 已派出",
        },
      ],
    },
  });
  render(<Credentials />);
  openRowMenu("cn.info");
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "签到 cn.info" })));
  expect(screen.getByText("部分完成")).toBeTruthy();
});

it("disables switches when an older backend omits them and rejects malformed types", () => {
  vi.mocked(useResource).mockReturnValue({
    data: [{ id: "old", name: "old.info", enabled: true }],
    reload: vi.fn(),
    setData: vi.fn(),
    loading: false,
    refreshing: false,
    error: null,
  });
  render(<Credentials />);
  fireEvent.click(screen.getByRole("button", { name: "任务配置 old.info" }));
  expect(screen.getByRole("switch", { name: "自动签到 old.info" })).toHaveProperty(
    "disabled",
    true,
  );
  expect(() => credentialResponse({ credentials: [{ id: "bad", auto_checkin: "false" }] })).toThrow(
    "自动任务状态必须为布尔值",
  );
});

it("shows server-provided travel locations and snapshot durations without triggering requests", () => {
  const { rows } = fixture();
  Object.assign(rows[0].travel as Record<string, unknown>, {
    location_name: "海边书店",
    remaining_seconds: 3661,
    phase: "after_depart",
    stale: false,
  });
  const post = vi.spyOn(api, "post");
  render(<Credentials />);
  expect(screen.getByText("旅行地点：海边书店")).toBeTruthy();
  expect(screen.getByText("查询时剩余：1 小时 2 分钟")).toBeTruthy();
  expect(screen.getByText("派遣后核验")).toBeTruthy();
  expect(post).not.toHaveBeenCalled();
});

it("shows durable travel write holds and storage failures without making requests", () => {
  const post = vi.spyOn(api, "post");
  render(
    <TravelSummary
      trip={{
        departure_pending: true,
        claim_pending: true,
        phase: "after_depart",
        error_kind: "storage",
      }}
    />,
  );
  expect(screen.getByText("派遣记录待核验，不重复派出")).toBeTruthy();
  expect(screen.getByText("奖励领取待核验，不重复领取")).toBeTruthy();
  expect(screen.getByText("状态记录不可用")).toBeTruthy();
  expect(post).not.toHaveBeenCalled();
});

it("keeps confirmed departure visible when its status read fails", async () => {
  fixture();
  vi.spyOn(api, "post").mockResolvedValue({
    data: {
      results: [
        {
          id: "cn",
          name: "cn.info",
          action: "travel",
          ok: false,
          departed: true,
          stale: true,
          state: "unknown",
          phase: "after_depart",
          error_kind: "http",
          http_status: 503,
          code: 123,
          remaining_seconds: 300,
          message: "派遣已确认，后续状态查询失败；勿重复派出",
        },
      ],
    },
  });
  render(<Credentials />);
  openRowMenu("cn.info");
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "旅行领派 cn.info" })));
  expect(screen.getByText("部分完成")).toBeTruthy();
  expect(screen.getByText("派遣后核验")).toBeTruthy();
  expect(screen.getByText("上游 HTTP 错误")).toBeTruthy();
  expect(screen.getByText(/HTTP 503/)).toBeTruthy();
  expect(screen.getByText(/业务码 123/)).toBeTruthy();
  expect(screen.queryByText(/查询时剩余/)).toBeNull();
});

it("shows nested travel diagnostics independently from checkin", async () => {
  fixture();
  vi.spyOn(api, "post").mockResolvedValue({
    data: {
      results: [
        {
          id: "cn",
          name: "cn.info",
          action: "checkin",
          ok: false,
          checkin_ok: true,
          message: "签到成功；地点配置查询失败，未派出",
          travel: { phase: "config", http_status: 404, error_kind: "http", code: 12 },
        },
      ],
    },
  });
  render(<Credentials />);
  openRowMenu("cn.info");
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "签到 cn.info" })));
  expect(screen.getByText("部分完成")).toBeTruthy();
  expect(screen.getByText("地点配置")).toBeTruthy();
  expect(screen.getByText(/HTTP 404/)).toBeTruthy();
});

it("does not invent a duration or a claimed credit amount", () => {
  const { rerender } = render(<TravelSummary trip={{ state: "traveling", claimed: true }} />);
  expect(screen.getByText("领取已确认，积分数额未返回")).toBeTruthy();
  expect(screen.queryByText(/查询时剩余/)).toBeNull();
  for (const remaining of [null, true, "300", -1, NaN, Infinity]) {
    rerender(<TravelSummary trip={{ state: "traveling", remaining_seconds: remaining }} />);
    expect(screen.queryByText(/查询时剩余/)).toBeNull();
  }
  rerender(<TravelSummary trip={{ state: "traveling", remaining_seconds: 300, stale: true }} />);
  expect(screen.queryByText(/查询时剩余/)).toBeNull();
  rerender(<TravelSummary trip={{ state: "arrived", remaining_seconds: 300 }} />);
  expect(screen.queryByText(/查询时剩余/)).toBeNull();
  rerender(<TravelSummary trip={{ claimed: true, claimed_credit: 0 }} />);
  expect(screen.queryByText(/积分数额未返回/)).toBeNull();
  rerender(<TravelSummary trip={{ state: "traveling", remaining_seconds: 0 }} />);
  expect(screen.getByText(/预计已到达，请查询核验/)).toBeTruthy();
});

it("reports a batch run as a toast that lists only the unfinished accounts", async () => {
  fixture();
  const post = vi.spyOn(api, "post").mockResolvedValue({
    data: {
      results: [
        { id: "cn", name: "cn.info", ok: true, message: "余额、目录和用量已同步" },
        { id: "intl", name: "intl.info", ok: false, message: "操作失败（RuntimeError）" },
      ],
    },
  });
  render(<Credentials />);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "同步全部余额" })));
  expect(post).toHaveBeenLastCalledWith("/sync", undefined, expect.anything());
  expect(screen.getByText("已完成 1 · 未完成 1")).toBeTruthy();
  expect(screen.getByText("操作失败（RuntimeError）")).toBeTruthy();
  expect(screen.queryByText("余额、目录和用量已同步")).toBeNull();
  // Refreshing the list clears the report along with the stale rows.
  fireEvent.click(screen.getByRole("button", { name: "刷新列表" }));
  expect(screen.queryByText("已完成 1 · 未完成 1")).toBeNull();
});
