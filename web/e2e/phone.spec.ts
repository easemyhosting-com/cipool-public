// One phone-width smoke per screen: it renders its heading and the page never scrolls sideways at 390 px.
import { expect, noHorizontalScroll, test } from "./fixtures";

const SCREENS = [
  ["/", "Overview"],
  ["/queue/", "Queue"],
  ["/workers/", "Workers"],
  ["/repositories/", "Repositories"],
  ["/accounts/", "Accounts"],
  ["/activity/", "Activity"],
  ["/recommendations/", "Recommendations"],
  ["/get-started/", "Set up your CI pool"],
  ["/integrations/", "Integrations"],
  ["/settings/", "Settings"],
] as const;

test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });

for (const [path, title] of SCREENS) {
  test(`${path} fits a 390 px screen`, async ({ page }) => {
    await page.goto(path);
    await expect(page.getByRole("heading", { level: 1, name: title })).toBeVisible();
    // Wait for the controller data, then open every folded section so its content counts too.
    await expect(page.getByText(/^Loading/)).toHaveCount(0);
    await page.locator("main details").evaluateAll((all) => all.forEach((d) => d.setAttribute("open", "")));
    await noHorizontalScroll(page);
  });
}

test("keyboard users can skip navigation and open worker registration", async ({ page }) => {
  await page.goto("/workers/");
  await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: "Skip to main content" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("main")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("button", { name: "Refresh inventory" })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("button", { name: "Add worker" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("form", { name: "Add a worker" })).toBeVisible();
});

test("the open worker registration fits at 320 px", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 800 });
  await page.goto("/workers/");
  await page.getByRole("button", { name: "Add worker" }).click();
  const form = page.getByRole("form", { name: "Add a worker" });
  await expect(form.getByLabel("SSH address")).toBeVisible();
  await expect(form.getByLabel("Login")).toBeVisible();
  await noHorizontalScroll(page);
  expect(await form.evaluate((element) => element.scrollWidth)).toBeLessThanOrEqual(320);
});

test("Overview follows system appearance and keeps its measures in view", async ({ page }) => {
  test.skip(process.env.CIPOOL_E2E_SCENARIO === "empty", "Usage gauges require account data.");
  await page.emulateMedia({ colorScheme: "dark", reducedMotion: "reduce" });
  await page.goto("/");
  await expect(page.getByRole("region", { name: "Hosted minutes" })).toBeVisible();
  await expect(page.getByText(/CIPool starts no runners/)).toBeVisible();
  await expect(page.locator("html")).toHaveCSS("background-color", "rgb(14, 22, 33)");
  await expect(page.locator("body")).toHaveCSS("font-family", /Bricolage Grotesque Variable/);
  for (const width of [320, 760, 1280]) {
    await page.setViewportSize({ width, height: 900 });
    await page.reload();
    await expect(page.getByRole("region", { name: "Hosted minutes" })).toBeVisible();
    await test.step(`fits ${width} px`, () => noHorizontalScroll(page));
  }
  await page.emulateMedia({ colorScheme: "light" });
  await expect(page.locator("html")).toHaveCSS("background-color", "rgb(241, 244, 248)");
});

test("each Overview layout is chosen in Settings, kept after a reload and fits every width", async ({ page }) => {
  for (const [name, own] of [["Briefing", "Who is working?"], ["Slot board", "Slots"]] as const) {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/");
    await page.getByRole("link", { name: "Change the layout" }).click();
    await expect(page).toHaveURL(/\/settings\/#layout$/);
    await page.getByRole("radio", { name }).check();
    await page.goto("/");
    await page.reload();
    await expect(page.getByRole("heading", { level: 2, name: own, exact: true })).toBeVisible();
    await expect(page.getByRole("heading", { level: 2, name: /^What must I do\?/ })).toBeVisible();
    for (const width of [320, 390, 760, 1024, 1280]) {
      await page.setViewportSize({ width, height: 900 });
      await test.step(`${name} fits ${width} px`, () => noHorizontalScroll(page));
    }
  }
});

test("the Slot board puts the queue beside the slots from laptop width", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 900 });
  await page.goto("/");
  const queue = await page.getByRole("region", { name: "Next in queue" }).boundingBox();
  const slots = await page.getByRole("region", { name: "Slots" }).boundingBox();
  expect(slots!.y).toBe(queue!.y);
  expect(slots!.x).toBeGreaterThan(queue!.x + queue!.width);
});

test("both Overview layouts wrap long names at 320 px", async ({ page }) => {
  test.skip(process.env.CIPOOL_E2E_SCENARIO === "empty", "Long names require workers.");
  const long = "averylongnamewithoutanyplacetobreak".repeat(3); // no hyphens: a browser breaks lines there
  let answers = true;
  await page.route("**/api/v1/state", async (route) => {
    if (!answers) return route.abort();
    const response = await route.fetch();
    const body = await response.json();
    // Its own workers, whatever earlier tests changed: one is missing, so the title names it.
    body.live = true;
    body.machines.forEach((m: object, i: number) => Object.assign(m, {
      enabled: 1, online: i ? 1 : 0, class: "always_on", in_inventory: true, tagged: true, slots: 2, backoff_until: 0,
      stuck_runners: [], probe_checked_at: body.now, capacity_checked_at: body.now,
    }));
    for (const m of body.machines) m.name = `${m.name}-${long}`;
    for (const j of body.queue) Object.assign(j, { job_name: long, repo: `${j.repo}-${long}` });
    for (const o of body.owners) o.login = `${o.login}-${long}`;
    await route.fulfill({ response, json: body });
  });
  await page.setViewportSize({ width: 320, height: 800 });
  for (const [layout, own] of [["board", "Slots"], ["briefing", "Who is working?"]] as const) {
    await page.goto("/");
    await page.evaluate((value) => localStorage.setItem("cipool.overview", value), layout);
    await page.reload();
    await expect(page.getByRole("heading", { level: 2, name: own, exact: true })).toBeVisible();
    await page.locator("main details").evaluateAll((all) => all.forEach((d) => d.setAttribute("open", "")));
    await test.step(layout, () => noHorizontalScroll(page));
    answers = false; // the title moves into the paragraph below it
    await expect(page.getByText(/^When last read: CIPool is working without .*averylongname/)).toBeVisible();
    await test.step(`${layout}, controller not answering`, () => noHorizontalScroll(page));
    answers = true;
  }
  await page.unrouteAll({ behavior: "ignoreErrors" });
});
