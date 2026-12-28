import { expect, test } from "@playwright/test";

for (const width of [1440, 375]) {
  test(`model catalog multi-select batch enable and disable at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 1050 });
    const errors: string[] = [];
    page.on("pageerror", (error) => errors.push(error.message));
    let revision = 1;
    let models = [
      { id: "alpha", public_id: "alpha", upstream_id: "alpha", enabled: true },
      { id: "beta", public_id: "beta", upstream_id: "beta", enabled: false },
      { id: "gamma", public_id: "gamma", upstream_id: "gamma", enabled: true },
    ].map((m) => ({ ...m, keep_original: false, region: null, profile: null, credential_ids: [] }));
    const bodies: Record<string, unknown>[] = [];

    await page.route("**/admin/**", async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (path === "/admin/session")
        return route.fulfill({ json: { authenticated: true, csrf_token: "synthetic-csrf" } });
      if (path === "/admin/credentials") return route.fulfill({ json: { credentials: [] } });
      if (path === "/admin/models/bulk-enabled" && request.method() === "POST") {
        const body = request.postDataJSON() as {
          revision: number;
          ids: string[];
          enabled: boolean;
        };
        bodies.push(body);
        if (body.revision !== revision)
          return route.fulfill({ status: 409, json: { error: { message: "配置已更新" } } });
        revision += 1;
        models = models.map((m) => (body.ids.includes(m.id) ? { ...m, enabled: body.enabled } : m));
        return route.fulfill({
          json: { revision, ok: true, count: body.ids.length, enabled: body.enabled },
        });
      }
      if (path === "/admin/models") return route.fulfill({ json: { revision, models } });
      if (path === "/admin/models/scan")
        return route.fulfill({
          json: {
            status: "idle",
            total: 0,
            completed: 0,
            success: 0,
            failed: 0,
            differences: 0,
            started_at: null,
            finished_at: null,
            profiles: {},
          },
        });
      return route.fulfill({ json: {} });
    });

    await page.goto("/dashboard/models");
    await expect(page.locator("strong", { hasText: /^alpha$/ })).toBeVisible();
    const modeSwitch = page.getByRole("switch", { name: "多选", exact: true });
    await expect(modeSwitch).not.toBeChecked();
    await expect(page.getByRole("button", { name: "批量打开" })).toHaveCount(0);
    await expect(page.getByRole("checkbox", { name: "选择模型 alpha" })).toHaveCount(0);

    await modeSwitch.click();
    await expect(page.getByText("已选 0 个")).toBeVisible();
    await expect(page.getByRole("button", { name: "批量关闭" })).toBeDisabled();

    const search = page.getByRole("textbox", { name: "搜索模型" });
    await search.fill("alpha");
    await expect(page.getByText("beta", { exact: true })).toHaveCount(0);
    await page.getByRole("checkbox", { name: "全选" }).click();
    await expect(page.getByText("已选 1 个")).toBeVisible();
    await search.fill("");
    await expect(page.getByRole("checkbox", { name: "选择模型 alpha" })).toBeChecked();
    await expect(page.getByRole("checkbox", { name: "选择模型 beta" })).not.toBeChecked();
    await page.getByRole("checkbox", { name: "选择模型 beta" }).click();
    await expect(page.getByText("已选 2 个")).toBeVisible();

    await page.getByRole("button", { name: "批量关闭" }).click();
    await expect(page.getByText("已停用")).toHaveCount(2);
    expect(bodies[0]).toEqual({ revision: 1, ids: ["alpha", "beta"], enabled: false });

    await page.getByRole("button", { name: "批量打开" }).click();
    await expect(page.getByText("已停用")).toHaveCount(0);
    expect(bodies[1]).toEqual({ revision: 2, ids: ["alpha", "beta"], enabled: true });

    await page.getByRole("button", { name: "清空" }).click();
    await expect(page.getByText("已选 0 个")).toBeVisible();
    await page.getByRole("checkbox", { name: "选择模型 alpha" }).click();
    await expect(page.getByText("已选 1 个")).toBeVisible();
    await modeSwitch.click();
    await expect(page.getByRole("button", { name: "批量打开" })).toHaveCount(0);
    await modeSwitch.click();
    await expect(page.getByText("已选 0 个")).toBeVisible();
    await expect(page.getByRole("checkbox", { name: "选择模型 alpha" })).not.toBeChecked();
    expect(bodies).toHaveLength(2);
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1),
    ).toBe(true);
    await modeSwitch.click();
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1),
    ).toBe(true);
    expect(errors).toEqual([]);
  });
}
