// Connecting a computer without SSH, end to end: the real page and controller code, with a simulated worker that joins
// and types the code (test-only routes in tests/preview_dashboard.py).
import { expect, noHorizontalScroll, row, test, unfold } from "./fixtures";

// The controller outlives a failed test, and a leftover worker would fail the retry and the next test.
test.afterEach(async ({ request }) => {
  for (const [path, data] of [["outbound/revoke", {}], ["machine", { enabled: false }], ["remove-machine", {}]] as const) {
    await request.post(`/api/v1/${path}`, { headers: { "X-CiPool": "1" }, data: { name: "lent-mac", ...data } }); // refused when it is gone
  }
});

for (const [size, viewport] of Object.entries({ desktop: { width: 1440, height: 900 }, phone: { width: 375, height: 812 } })) {
  test(`connect, enable, limit, revoke and remove a computer (${size})`, async ({ page, request }) => {
    await page.setViewportSize(viewport);
    await page.goto("/workers/");
    await page.getByRole("button", { name: "Add worker" }).click();
    await page.getByRole("button", { name: "Connect a computer without SSH" }).click();
    await page.getByLabel("Worker name").fill("lent-mac");
    await page.getByRole("checkbox", { name: "alice/api" }).check();
    await noHorizontalScroll(page);
    await page.screenshot({ path: test.info().outputPath("invite.png") });
    await page.getByRole("button", { name: "Create link" }).click();
    const shown = page.getByRole("textbox", { name: "Connection link" });
    await expect(shown).toHaveValue(/^https:\/\/cipool\.example\.com\/worker\/connect#1\./);

    const joined = await (await request.post("/__fixture__/outbound/join", { data: { link: await shown.inputValue() } })).json();
    await page.goto(`/workers/?connect=${joined.request}`);
    const waiting = page.getByRole("listitem").filter({ hasText: joined.words });
    await expect(waiting).toBeFocused();
    await expect(waiting).toContainText("alice/api");
    await noHorizontalScroll(page);
    await page.screenshot({ path: test.info().outputPath("request.png") });
    await waiting.getByRole("button", { name: "Approve" }).focus();
    await page.keyboard.press("Enter");

    const code = page.getByText(/^[2-9B-Z]{4}-[2-9B-Z]{4}$/);
    await expect(code).toBeFocused();
    await noHorizontalScroll(page);
    await page.screenshot({ path: test.info().outputPath("code.png") });
    const typed = await request.post("/__fixture__/outbound/code", { data: { code: await code.textContent() } });
    expect(await typed.json()).toEqual({ connected: true });
    await page.getByRole("button", { name: "Dismiss" }).click();
    await expect(page.getByText("Computers waiting to connect")).toHaveCount(0);

    await page.reload();
    const worker = row(page, "lent-mac");
    await expect(worker).toContainText("Connected, 8 h left");
    await worker.getByRole("button", { name: /Enable worker/ }).click();
    await expect(worker.getByRole("button", { name: /Drain/ })).toBeVisible();
    await unfold(worker, "Worker settings");
    await worker.getByLabel(/Only run/).fill("alice/web");
    await worker.getByRole("button", { name: "Save settings" }).click();
    await expect(worker).toContainText("Only alice/web");
    await noHorizontalScroll(page);
    await worker.screenshot({ path: test.info().outputPath("worker.png") });

    await worker.getByRole("button", { name: "Revoke connection to lent-mac" }).click();
    await worker.getByRole("group", { name: "Confirm revoking lent-mac" }).getByRole("button", { name: "Revoke connection" }).click();
    await expect(worker.getByRole("button", { name: "Revoke connection to lent-mac" })).toHaveCount(0);
    await worker.getByRole("button", { name: "Remove lent-mac" }).click();
    await worker.getByRole("group", { name: "Confirm removing lent-mac" }).getByRole("button", { name: /Remove/ }).click();
    await expect(worker).toHaveCount(0);
  });
}
