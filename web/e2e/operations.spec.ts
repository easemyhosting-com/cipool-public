// Operations journeys (P5–P10) against the simulated dry-run preview controller. Each test puts back what it changes.
import { DRY_RUN, expect, reported, row, test, unfold } from "./fixtures";

test.describe("Workers (P3, P5)", () => {
  test("drains and resumes a worker", async ({ page }) => {
    await page.goto("/workers/");
    const node = row(page, "build-node");
    await node.getByRole("button", { name: "Drain" }).click();
    await reported(page, `Draining build-node: new runner launches paused. Running jobs finish. ${DRY_RUN}`);
    await expect(node.getByText("Paused", { exact: true })).toBeVisible();
    await node.getByRole("button", { name: "Resume" }).click();
    await reported(page, "build-node resumed.");
    await expect(node.getByRole("button", { name: "Drain" })).toBeVisible();
  });

  test("sets a worker's own memory reserve and explains when it has no room", async ({ page }) => {
    await page.goto("/workers/");
    const node = row(page, "build-node");
    const reserve = async (value: string) => {
      await unfold(node, "Worker settings");
      await node.getByLabel(/^Keep memory free/).fill(value);
      await node.getByRole("button", { name: "Save settings" }).click();
    };
    await reserve("90%");
    await expect(node.getByText(/Not enough room for a runner: .* memory free after a .* reserve/)).toBeVisible();
    await reserve("");
    await expect(node.getByText(/Not enough room for a runner/)).toBeHidden();
  });

  test("checks a connection and changes a worker's slots", async ({ page }) => {
    await page.goto("/workers/");
    const node = row(page, "build-node");
    await node.getByRole("button", { name: "Check connection to build-node" }).click();
    await reported(page, "build-node: Docker works on the controller host.");
    await expect(node.getByText("Passed. Docker works on the controller host.")).toBeVisible();

    for (const slots of ["3", "2"]) {
      await unfold(node, "Worker settings");
      await node.getByLabel("Total slots").fill(slots);
      await node.getByRole("button", { name: "Save settings" }).click();
      await reported(page, "Saved settings for build-node.");
      await page.reload(); // read the stored value back; also avoids typing into a form that is about to remount
      await expect(node.getByText(`/ ${slots} slots`)).toBeVisible();
    }
  });

  test("opens a worker connection check from the Overview alert", async ({ page }) => {
    await page.goto("/");
    await page.getByRole("link", { name: "Open worker connection check" }).click();
    await expect(page).toHaveURL(/\/workers\/#worker-builder$/);
    const check = page.getByRole("button", { name: "Check connection to builder" });
    const result = page.waitForResponse((r) => r.url().endsWith("/api/v1/check-machine") && r.request().method() === "POST");
    await check.click();
    const response = await result;
    expect(response.request().postDataJSON()).toEqual({ name: "builder" });
    expect(response.status()).toBe(200);
    expect((await response.json()).connection.status).toBe("ready");
  });

  test("refreshes the inventory", async ({ page }) => {
    await page.goto("/workers/");
    await page.getByRole("button", { name: "Refresh inventory" }).click();
    await reported(page, "Inventory refresh started. New peers appear shortly.");
  });

  test("registers an SSH worker, checks it and enables it", async ({ page }) => {
    await page.goto("/workers/");
    await page.getByRole("button", { name: "Add worker" }).click();
    const form = page.getByRole("form", { name: "Add a worker" });
    await form.getByLabel("SSH address").fill("e2e-box.example.test");
    await form.getByLabel("Login").fill("cipool");
    await form.getByRole("button", { name: "Register and check" }).click();
    await expect(form.getByLabel("passed")).toHaveCount(3);
    await form.getByRole("button", { name: "Enable worker" }).click();
    // Enabling closes the form and lists the worker, enabled with the chosen slots.
    await expect(form).toHaveCount(0);
    const box = row(page, "e2e-box");
    await expect(box).toContainText("Docker over SSH · registered");
    await expect(box.getByRole("button", { name: "Drain" })).toBeVisible();
  });

  test("shows each worker's backend and a Kubernetes namespace", async ({ page }) => {
    await page.goto("/workers/");
    await expect(row(page, "ci-host")).toContainText("Docker on this host");
    await expect(row(page, "builder")).toContainText("Docker over SSH · registered");
    const cluster = row(page, "cluster");
    await expect(cluster).toContainText("Kubernetes · namespace ci-runners");
    await expect(cluster).toContainText("Not measured · the cluster schedules pods");
  });
});

test.describe("Queue (P6)", () => {
  test("prioritizes a job and undoes it", async ({ page }) => {
    await page.goto("/queue/");
    const waiting = page.getByRole("region", { name: "Waiting for the pool" });
    const prioritize = waiting.getByRole("button", { name: /^Prioritize .* \(job \d+\)$/ }).first();
    const label = (await prioritize.getAttribute("aria-label"))!;
    const job = label.replace(/^Prioritize /, "");
    await prioritize.click();
    await reported(page, `Prioritized runner provisioning for up to one hour. ${DRY_RUN}`);
    await waiting.getByRole("button", { name: `Undo priority for ${job}` }).click();
    await reported(page, "Priority restored.");
    await expect(waiting.getByRole("button", { name: label })).toBeVisible();
  });

  test("prioritizes a PR so its jobs inherit it, then requires a worker for a repository", async ({ page }) => {
    await page.goto("/queue/");
    const waiting = page.getByRole("table", { name: "Jobs waiting for the pool" });
    const pr = waiting.getByRole("row").filter({ has: page.getByRole("button", { name: /^PR #/ }) }).first();
    const label = (await pr.getByRole("button", { name: /^Prioritize / }).getAttribute("aria-label"))!;
    await pr.getByRole("button", { name: label }).click();
    await reported(page, `goes first until you undo it. ${DRY_RUN}`);
    await expect(waiting.getByText("Via PR").first()).toBeVisible();
    await pr.getByRole("button", { name: label.replace("Prioritize", "Undo priority for") }).click();
    await reported(page, "Priority restored.");
    await expect(waiting.getByText("Via PR")).toHaveCount(0);

    await waiting.getByRole("button", { name: "Worker for alice/web: Any worker" }).click();
    const picker = waiting.getByRole("group", { name: "Worker for alice/web" });
    await picker.getByRole("button", { name: "Only", exact: true }).click();
    await picker.getByRole("button", { name: /^build-node/ }).click();
    await reported(page, "alice/web waits for build-node.");
    await expect(waiting.getByRole("button", { name: /^Worker for alice\/web .*\(job \d+\): Only build-node$/ }).first()).toBeVisible();
    await page.getByText("Saved choices (1)").click();
    await page.getByRole("button", { name: "Undo saved worker build-node for alice/web" }).click();
    await reported(page, "alice/web no longer has its own worker choice.");
    await expect(page.getByText(/^Saved choices/)).toHaveCount(0);
  });

  test("collapses groups and compares run times", async ({ page }) => {
    await page.goto("/queue/");
    const waiting = page.getByRole("table", { name: "Jobs waiting for the pool" });
    await expect(waiting.getByText(/Pool \d\.\d× (slower|faster)/).first()).toBeVisible();
    await page.getByRole("button", { name: "Collapse all" }).click();
    await expect(waiting.getByRole("button", { name: /\(job \d+\)$/ })).toHaveCount(0);
    await page.getByRole("button", { name: "Expand all" }).click();
    await expect(waiting.getByRole("button", { name: /\(job \d+\)$/ }).first()).toBeVisible();
  });
});

test.describe("Repositories (P7)", () => {
  test("disables and enables a repository and edits its caps", async ({ page }) => {
    await page.goto("/repositories/");
    const repo = row(page, "alice/web", 3);
    await repo.getByRole("button", { name: "Disable alice/web" }).click();
    await reported(page, "alice/web disabled.");
    await repo.getByRole("button", { name: "Enable alice/web" }).click();
    await reported(page, "alice/web enabled.");

    for (const [priority, cap] of [["7", "3"], ["5", "0"]] as const) {
      await unfold(repo, "Edit priority and caps");
      await repo.getByLabel("Priority").fill(priority);
      await repo.getByLabel("Max slots").fill(cap);
      await repo.getByRole("button", { name: "Save priority and caps" }).click();
      await reported(page, "Saved priority and caps for alice/web.");
      await page.reload();
      await expect(repo.getByRole("definition").nth(1)).toHaveText(priority);
    }
    await expect(repo).toContainText("No cap");
  });
});

test.describe("Accounts (P8)", () => {
  test("edits an account's reserve and puts it back", async ({ page }) => {
    await page.goto("/accounts/");
    const alice = page.getByRole("region", { name: "alice" });
    for (const reserve of ["250", "0"]) {
      const fields = alice.getByText("Edit allowance, reserve and hysteresis", { exact: true });
      if (!(await alice.getByLabel("Reserve (min)").isVisible())) await fields.press("Enter");
      await alice.getByLabel("Reserve (min)").fill(reserve);
      await alice.getByRole("button", { name: "Save limits" }).press("Enter");
      await reported(page, "Saved allowance, reserve and hysteresis for alice.");
      await page.reload();
      await unfold(alice, "Edit allowance, reserve and hysteresis");
      await expect(alice.getByLabel("Reserve (min)")).toHaveValue(reserve);
    }
  });
});

test.describe("Activity (P9)", () => {
  test("previews the router and shows timings", async ({ page }) => {
    await page.goto("/activity/");
    await page.getByRole("button", { name: "Preview routing" }).click();
    await expect(page.getByRole("list", { name: "Latest preview" }).getByRole("listitem").first()).toBeVisible();
    await expect(page.getByRole("heading", { name: "Timings" })).toBeVisible();
    await expect(page.getByRole("region", { name: "Finished jobs" })).toContainText("alice/api");
  });

  test("resolves an open alert", async ({ page }) => {
    await page.goto("/activity/");
    const alerts = page.getByRole("region", { name: "Open alerts" });
    await alerts.getByRole("button", { name: "Resolve alert: Worker backing off (builder)" }).click();
    await reported(page, /Alert resolved: Worker backing off/);
    await expect(alerts.getByRole("button", { name: /Resolve alert/ })).toHaveCount(0);
    await expect(page.getByText(/Resolved alerts \(1\)/)).toBeVisible();
  });
});

test.describe("Settings (P10)", () => {
  test("shows dry run and does not offer Go live while the runner config blocks it", async ({ page, request }) => {
    await page.goto("/settings/");
    const mode = page.getByRole("region", { name: "Controller mode" });
    await expect(mode).toContainText("Dry run");
    await expect(mode).toContainText("Live mode is blocked: Configure a verified runner image to go live.");
    await expect(page.getByRole("button", { name: /Go live/ })).toHaveCount(0);

    // The controller enforces the same guard: a direct request with a valid header is refused, and nothing changes.
    const refused = await request.post("/api/v1/mode", { headers: { "X-CiPool": "1" }, data: { live: true } });
    expect(refused.status()).toBe(409);
    expect((await refused.json()).readiness.checks).toEqual(expect.arrayContaining([
      expect.objectContaining({ check: "scope", status: "fail" }),
    ]));
    const state = await (await request.get("/api/v1/state")).json();
    expect(state.live).toBe(false);
  });

  test("asks for confirmation before going live, and Cancel sends nothing", async ({ page, request, guard }) => {
    // Without a blocker the screen offers Go live. Only this browser's copy of the state drops the blocker; the
    // controller still has it, so even a mistaken confirm would be refused (previous test).
    await page.route("**/api/v1/state", async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...(await response.json()), live_blocker: "", live_confirmation: "GO LIVE example/app build-node" } });
    });
    await page.goto("/settings/");
    const goLive = page.getByRole("button", { name: "Go live…" });
    await goLive.press("Enter");
    const confirm = page.getByRole("group", { name: "Confirm live mode" });
    await expect(confirm).toContainText("Go live only with the owner's approval");
    await expect(confirm.getByRole("button", { name: "Yes, go live" })).toBeDisabled();
    await expect(confirm.getByRole("button", { name: "Cancel" })).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(confirm).toHaveCount(0);
    await expect(goLive).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(confirm.getByRole("button", { name: "Cancel" })).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(goLive).toBeFocused();
    expect(guard.filter((r) => r.url().endsWith("/api/v1/mode"))).toHaveLength(0);
    expect((await (await request.get("/api/v1/state")).json()).live).toBe(false);
  });
});
