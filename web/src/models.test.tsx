import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import { api, type ModelRule } from "./api";
import { ModelEditor, Models, validateRule } from "./pages/Models";
import { choose } from "./test-utils";

const rule: ModelRule = {
  id: "source",
  public_id: "public",
  upstream_id: "source",
  enabled: true,
  keep_original: false,
  region: "",
  profile: "",
  credential_ids: [],
};
const credentials = [{ id: "one", name: "one.info", profile: "intl-work", enabled: true }];
afterEach(() => vi.restoreAllMocks());
function editor(model = rule, creating = false) {
  const saved = vi.fn(),
    close = vi.fn();
  const view = render(
    <ModelEditor
      model={model}
      models={[rule]}
      credentials={credentials}
      revision={4}
      creating={creating}
      onSaved={saved}
      onClose={close}
    />,
  );
  return { ...view, saved, close };
}
describe("independent model routes", () => {
  it("creates a model with separate public and upstream IDs", async () => {
    const post = vi.spyOn(api, "post").mockResolvedValue({ data: { revision: 5 } });
    const { saved, close } = editor({ ...rule, id: "", public_id: "", upstream_id: "" }, true);
    fireEvent.change(screen.getByLabelText("对外 ID"), { target: { value: "my-client-model" } });
    fireEvent.change(screen.getByLabelText("上游 ID"), { target: { value: "provider-model" } });
    fireEvent.click(screen.getByRole("radio", { name: /指定区域/ }));
    choose(screen.getByLabelText("区域"), "intl");
    fireEvent.click(screen.getByRole("button", { name: "创建模型" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        "/models",
        expect.objectContaining({
          revision: 4,
          public_id: "my-client-model",
          upstream_id: "provider-model",
          region: "intl",
          credential_ids: [],
        }),
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      ),
    );
    expect(saved).toHaveBeenCalledOnce();
    expect(close).toHaveBeenCalledOnce();
  });
  it("clears opposite constraints and does not silently save an empty account scope", async () => {
    const put = vi.spyOn(api, "put").mockResolvedValue({ data: { revision: 5 } });
    editor({ ...rule, credential_ids: ["one"] });
    fireEvent.click(screen.getByRole("radio", { name: /指定区域/ }));
    expect(screen.queryByRole("checkbox", { name: /one.info/ })).toBeNull();
    choose(screen.getByLabelText("区域"), "intl");
    choose(screen.getByLabelText("产品"), "intl-work");
    fireEvent.click(screen.getByRole("radio", { name: /指定账号/ }));
    expect(screen.queryByLabelText("区域")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "保存规则" }));
    expect(await screen.findByText("请选择至少一个账号")).toBeTruthy();
    expect(put).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("checkbox", { name: /one.info/ }));
    fireEvent.click(screen.getByRole("button", { name: "保存规则" }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(
        "/models/source",
        expect.objectContaining({
          region: null,
          profile: null,
          credential_ids: ["one"],
        }),
        expect.anything(),
      ),
    );
  });
  it("retains legacy combined scopes until an explicit mode is selected", async () => {
    const put = vi.spyOn(api, "put").mockResolvedValue({ data: { revision: 5 } });
    editor({ ...rule, region: "intl", profile: "intl-work", credential_ids: ["one"] });
    expect(screen.getByText(/当前仍按原交集执行/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "保存规则" }));
    expect(put).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("radio", { name: /指定账号/ }));
    fireEvent.click(screen.getByRole("button", { name: "保存规则" }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(
        "/models/source",
        expect.objectContaining({
          region: null,
          profile: null,
          credential_ids: ["one"],
        }),
        expect.anything(),
      ),
    );
  });
  it("aborts an unmounted preview and prevents edits or dismissal while submitting", async () => {
    let resolve!: (value: { data: unknown }) => void;
    const post = vi.spyOn(api, "post").mockReturnValue(
      new Promise((done) => {
        resolve = done;
      }),
    );
    const { unmount, close, saved } = editor();
    fireEvent.click(screen.getByRole("button", { name: "预览候选路由" }));
    expect(screen.getByRole("button", { name: "关闭抽屉" })).toHaveProperty("disabled", true);
    expect(screen.getByLabelText("上游 ID").closest("fieldset")).toHaveProperty("disabled", true);
    fireEvent(screen.getByRole("dialog"), new Event("cancel", { cancelable: true }));
    expect(close).not.toHaveBeenCalled();
    const signal = post.mock.calls[0][2]!.signal as AbortSignal;
    unmount();
    expect(signal.aborted).toBe(true);
    await act(async () => resolve({ data: { candidates: [], excluded: [] } }));
    expect(saved).not.toHaveBeenCalled();
  });
  it("does not accept a save without a new server revision", async () => {
    vi.spyOn(api, "put").mockResolvedValue({ data: { ok: false } });
    const { close, saved } = editor();
    fireEvent.click(screen.getByRole("button", { name: "保存规则" }));
    expect(await screen.findByText(/后端未确认模型保存/)).toBeTruthy();
    expect(saved).not.toHaveBeenCalled();
    expect(close).not.toHaveBeenCalled();
  });
  it("validates both identifiers and mutual exclusion", () => {
    expect(validateRule({ ...rule, upstream_id: "" }, [])).not.toBeNull();
    expect(validateRule({ ...rule, public_id: "bad id" }, [])).not.toBeNull();
    expect(validateRule({ ...rule, region: "cn", credential_ids: ["one"] }, [])).not.toBeNull();
    expect(
      validateRule({ ...rule, profile: "cn-cli", credential_ids: ["one"] }, []),
    ).not.toBeNull();
  });
});

describe("catalog multi-select batch toggle", () => {
  const catalogModels = (): ModelRule[] => [
    { ...rule, id: "alpha", public_id: "alpha", upstream_id: "alpha", enabled: true },
    { ...rule, id: "beta", public_id: "beta", upstream_id: "beta", enabled: false },
    { ...rule, id: "gamma", public_id: "gamma", upstream_id: "gamma", enabled: true },
  ];
  function mockCatalog(initial = catalogModels()) {
    let current = initial;
    let revision = 1;
    const get = vi.spyOn(api, "get").mockImplementation(
      async (path: string) =>
        ({
          data:
            path === "/models"
              ? { revision, models: current }
              : path === "/models/scan"
                ? {
                    status: "idle",
                    total: 0,
                    completed: 0,
                    success: 0,
                    failed: 0,
                    differences: 0,
                    started_at: null,
                    finished_at: null,
                    profiles: {},
                  }
                : { credentials: [] },
        }) as never,
    );
    const post = vi.spyOn(api, "post").mockImplementation(async (path, body) => {
      const payload = body as { revision: number; ids: string[]; enabled: boolean };
      if (path !== "/models/bulk-enabled" || payload.revision !== revision)
        throw { isAxiosError: true, response: { status: 409, data: {} } };
      revision += 1;
      current = current.map((m) =>
        payload.ids.includes(m.id) ? { ...m, enabled: payload.enabled } : m,
      );
      return {
        data: { ok: true, revision, count: payload.ids.length, enabled: payload.enabled },
      } as never;
    });
    return {
      get,
      post,
      bumpRevision: () => {
        revision += 1;
      },
    };
  }

  it("enters multi-select, batch-closes then batch-opens, and exits without touching models", async () => {
    const { post } = mockCatalog();
    render(<Models />);
    await screen.findByText("alpha", { selector: "strong" });

    const modeSwitch = screen.getByRole("switch", { name: "多选" });
    expect(modeSwitch).toHaveProperty("checked", false);
    expect(screen.queryByRole("button", { name: "批量打开" })).toBeNull();
    expect(screen.queryByRole("checkbox", { name: "选择模型 alpha" })).toBeNull();

    fireEvent.click(modeSwitch);
    const enableBtn = screen.getByRole("button", { name: "批量打开" }) as HTMLButtonElement;
    const disableBtn = screen.getByRole("button", { name: "批量关闭" }) as HTMLButtonElement;
    expect(enableBtn.disabled).toBe(true);
    expect(disableBtn.disabled).toBe(true);

    fireEvent.click(screen.getByRole("checkbox", { name: "选择模型 alpha" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "选择模型 beta" }));
    expect(screen.getByText("已选 2 个")).toBeTruthy();
    expect((screen.getByRole("checkbox", { name: "全选" }) as HTMLInputElement).indeterminate).toBe(
      true,
    );

    fireEvent.click(disableBtn);
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/models/bulk-enabled", {
        revision: 1,
        ids: ["alpha", "beta"],
        enabled: false,
      }),
    );
    await waitFor(() => expect(screen.getAllByText("已停用")).toHaveLength(2));
    await waitFor(() =>
      expect((screen.getByRole("button", { name: "批量打开" }) as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    fireEvent.click(screen.getByRole("button", { name: "批量打开" }));
    await waitFor(() =>
      expect(post).toHaveBeenLastCalledWith("/models/bulk-enabled", {
        revision: 2,
        ids: ["alpha", "beta"],
        enabled: true,
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "清空" }));
    expect(screen.getByText("已选 0 个")).toBeTruthy();

    fireEvent.click(screen.getByRole("checkbox", { name: "选择模型 alpha" }));
    expect(screen.getByText("已选 1 个")).toBeTruthy();
    fireEvent.click(screen.getByRole("switch", { name: "多选" }));
    expect(screen.queryByRole("button", { name: "批量打开" })).toBeNull();
    expect(screen.queryByRole("checkbox", { name: "选择模型 alpha" })).toBeNull();
    expect(post).toHaveBeenCalledTimes(2);

    fireEvent.click(screen.getByRole("switch", { name: "多选" }));
    expect(screen.getByText("已选 0 个")).toBeTruthy();
    expect(
      (screen.getByRole("checkbox", { name: "选择模型 alpha" }) as HTMLInputElement).checked,
    ).toBe(false);
    expect(post).toHaveBeenCalledTimes(2);
  });

  it("scopes select-all to filtered rows and keeps selections across filters", async () => {
    const { post } = mockCatalog();
    render(<Models />);
    await screen.findByText("alpha", { selector: "strong" });
    fireEvent.click(screen.getByRole("switch", { name: "多选" }));

    const search = screen.getByRole("textbox", { name: "搜索模型" });
    fireEvent.change(search, { target: { value: "alpha" } });
    expect(screen.queryByText("beta", { selector: "strong" })).toBeNull();

    const selectAll = screen.getByRole("checkbox", { name: "全选" });
    fireEvent.click(selectAll);
    expect(screen.getByText("已选 1 个")).toBeTruthy();

    fireEvent.change(search, { target: { value: "" } });
    expect(
      (screen.getByRole("checkbox", { name: "选择模型 alpha" }) as HTMLInputElement).checked,
    ).toBe(true);
    expect(
      (screen.getByRole("checkbox", { name: "选择模型 beta" }) as HTMLInputElement).checked,
    ).toBe(false);
    expect(selectAll).toHaveProperty("indeterminate", true);

    fireEvent.click(selectAll);
    expect(screen.getByText("已选 3 个")).toBeTruthy();

    fireEvent.change(search, { target: { value: "beta" } });
    fireEvent.click(screen.getByRole("checkbox", { name: "全选" }));
    expect(screen.getByText("已选 2 个")).toBeTruthy();
    expect(
      (screen.getByRole("checkbox", { name: "选择模型 beta" }) as HTMLInputElement).checked,
    ).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "批量打开" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/models/bulk-enabled", {
        revision: 1,
        ids: ["alpha", "gamma"],
        enabled: true,
      }),
    );
  });

  it("surfaces batch conflicts and keeps the selection", async () => {
    const { post } = mockCatalog();
    post.mockRejectedValueOnce({ isAxiosError: true, response: { status: 409, data: {} } });
    render(<Models />);
    await screen.findByText("alpha", { selector: "strong" });
    fireEvent.click(screen.getByRole("switch", { name: "多选" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "选择模型 alpha" }));
    fireEvent.click(screen.getByRole("button", { name: "批量关闭" }));

    expect((await screen.findByRole("alert")).textContent).toContain("保存冲突");
    expect(screen.getByText("已选 1 个")).toBeTruthy();
    expect((screen.getByRole("button", { name: "批量关闭" }) as HTMLButtonElement).disabled).toBe(
      false,
    );
  });

  it("reloads the revision after a conflict so the next attempt succeeds without manual reload", async () => {
    const { get, post, bumpRevision } = mockCatalog();
    render(<Models />);
    await screen.findByText("alpha", { selector: "strong" });
    fireEvent.click(screen.getByRole("switch", { name: "多选" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "选择模型 alpha" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "选择模型 beta" }));
    expect(screen.getByText("已选 2 个")).toBeTruthy();

    const modelsGetsBefore = get.mock.calls.filter((c) => c[0] === "/models").length;
    bumpRevision();
    fireEvent.click(screen.getByRole("button", { name: "批量关闭" }));
    expect((await screen.findByRole("alert")).textContent).toContain("保存冲突");
    expect(screen.getByText("已选 2 个")).toBeTruthy();

    await waitFor(() => {
      const modelsGetsNow = get.mock.calls.filter((c) => c[0] === "/models").length;
      expect(modelsGetsNow).toBeGreaterThan(modelsGetsBefore);
      expect((screen.getByRole("button", { name: "批量关闭" }) as HTMLButtonElement).disabled).toBe(
        false,
      );
    });

    fireEvent.click(screen.getByRole("button", { name: "批量关闭" }));
    await waitFor(() =>
      expect(post).toHaveBeenLastCalledWith("/models/bulk-enabled", {
        revision: 2,
        ids: ["alpha", "beta"],
        enabled: false,
      }),
    );
    expect(await screen.findByText("已批量关闭 2 个模型")).toBeTruthy();
  });
});
