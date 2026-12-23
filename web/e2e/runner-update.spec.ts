// New runner settings waiting while live. The preview controller only runs dry, so the state is edited on its way in.
import { expect, noHorizontalScroll, test } from "./fixtures";

const IMAGE = "ghcr.io/example/cipool-runner@sha256:";

for (const [size, viewport] of Object.entries({ desktop: { width: 1440, height: 900 }, phone: { width: 375, height: 812 } })) {
  test(`shows waiting runner settings without leaving live mode (${size})`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await page.route("**/api/v1/state", async (route) => {
      const response = await route.fetch();
      const body = await response.json();
      Object.assign(body, { live: true, live_blocker: null, runner_update: {
        changes: [{ key: "image", current: IMAGE + "0".repeat(64), new: IMAGE + "1".repeat(64) }], confirmation: "USE RUNNER abc123def456" } });
      await route.fulfill({ response, json: body });
    });
    await page.goto("/settings/");
    const form = page.getByRole("form", { name: "New runner settings" });
    await expect(form.getByRole("button", { name: "Approve" })).toBeDisabled();
    await form.getByRole("textbox").fill("USE RUNNER abc123def456");
    await expect(form.getByRole("button", { name: "Approve" })).toBeEnabled();
    await noHorizontalScroll(page);
    await form.scrollIntoViewIfNeeded();
    await page.screenshot({ path: test.info().outputPath("update.png") });
  });
}
