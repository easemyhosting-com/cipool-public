// Setup journeys (P1, P2, P4) and the read-only screens, against the simulated dry-run preview controller.
import { expect, test } from "./fixtures";

test("P1: Get started shows progress, the six steps and the dry-run acceptance checks", async ({ page }) => {
  await page.route("**/api/v1/onboarding", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    for (const step of body.steps) {
      if (step.id === "connect_github") step.state = "done";
      else if (step.id === "authorize_billing") step.state = "active";
      else if (step.id === "go_live") step.state = "locked";
      else step.state = "todo";
    }
    await route.fulfill({ response, json: body });
  });
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
  const progress = page.getByRole("navigation", { name: "Setup" }).getByRole("link", { name: /Get started/ });
  await expect(progress).toHaveText(/Get started\s*\d\/6/);
  await progress.click();
  await expect(page).toHaveURL(/\/get-started\/$/);
  await expect(page.getByRole("heading", { level: 1, name: "Set up your CI pool" })).toBeVisible();
  const billingStep = page.getByRole("listitem").filter({ hasText: "Allow reading usage" });
  await expect(billingStep).toContainText("The GitHub App is installed");
  await expect(billingStep).toContainText("View billing permission");
  await expect(billingStep).toContainText("Plan: read");
  await expect(billingStep.getByRole("link", { name: "Open GitHub App and billing setup" })).toHaveAttribute("href", "/integrations/");
  for (const step of ["Connect GitHub", "Choose repositories", "Add a worker", "Go live"])
    await expect(page.getByRole("main").getByText(step, { exact: false }).first()).toBeVisible();
  const acceptance = page.getByRole("complementary", { name: "Dry-run acceptance" });
  await expect(acceptance.getByLabel("check by hand").first()).toBeVisible();
  await expect(page.getByRole("complementary").first()).toBeVisible();
  await expect(page.getByRole("status").filter({ hasText: "Dry run" }).first()).toBeVisible();
});

test("P2: GitHub App status distinguishes controller setup, owner and installation link", async ({ page }) => {
  await page.route("**/api/v1/integrations", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    const app = body.integrations.find((item: { id: string }) => item.id === "github_app");
    app.status = "configured";
    app.summary = "1 account with App access · 3 private repos";
    body.github.configured = true;
    body.github.slug = "cipool-demo";
    body.github.app_owner = "example-org";
    body.github.app_owner_type = "organization";
    body.github.install_url = "https://github.com/apps/cipool-demo/installations/new";
    body.github.accounts[0].app_access = true;
    await route.fulfill({ response, json: body });
  });
  await page.goto("/integrations/");

  const appCard = page.getByRole("button").filter({ hasText: "GitHub App" }).first();
  await expect(appCard).toContainText("Configured");
  const panel = page.getByRole("complementary", { name: "GitHub App details" });
  await expect(panel).toContainText("Owned by organization @example-org");
  await expect(panel).toContainText("The controller has verified App access for 1 of 3 known accounts.");
  await expect(panel.getByRole("link", { name: "Install this App on GitHub" })).toHaveAttribute(
    "href", "https://github.com/apps/cipool-demo/installations/new",
  );
  await expect(panel.getByRole("link", { name: "View the App page on GitHub" })).toHaveAttribute(
    "href", "https://github.com/apps/cipool-demo",
  );
});

test("P2: App creation reaches the controller, which refuses without App credentials", async ({ page }) => {
  await page.goto("/integrations/");
  const panel = page.getByRole("complementary", { name: "GitHub App details" });
  const form = panel.getByRole("form", { name: "Create the GitHub App" });
  const permissionToggle = form.getByRole("button", { name: "View App permissions" });
  await permissionToggle.focus();
  await page.keyboard.press("Enter");
  const expandedPermissions = form.getByRole("button", { name: "Hide permissions" });
  await expect(expandedPermissions).toHaveAttribute("aria-expanded", "true");
  await expect(form.getByRole("region", { name: "GitHub App permission details" })).toContainText("Administration (repository)");
  await expect(form.getByRole("region", { name: "GitHub App permission details" })).toContainText("Plan: read");
  // Anchored: the owner field's name starts with "App owner" (its helper text follows), and the visibility choice's
  // label mentions "App owner" later in its text, so an unanchored match finds two fields.
  await form.getByLabel(/^App owner/).fill("alice");
  await form.getByLabel("App name").fill("cipool-e2e");
  const sent = page.waitForRequest((r) => r.url().endsWith("/api/v1/github-app") && r.method() === "POST");
  await form.getByRole("button", { name: "Create on GitHub" }).click();
  // The default visibility is private (CRED-06); the request carries it explicitly.
  expect((await sent).postDataJSON()).toEqual({ owner: "alice", name: "cipool-e2e", organization: false, visibility: "private" });
  await expect(form.getByRole("alert")).toHaveText("GitHub App authentication is unavailable on this controller.");
});

test("P2: usage sign-in reaches the controller, which refuses without App credentials", async ({ page }) => {
  // The preview has no App, so it never asks for a sign-in. Offer it in this browser only; the POST goes to the
  // real controller, which must refuse it.
  await page.route("**/api/v1/integrations", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    body.github.accounts[0].next_action = "authorize_billing";
    await route.fulfill({ response, json: body });
  });
  await page.goto("/integrations/");
  const panel = page.getByRole("complementary", { name: "GitHub App details" });
  const billingPermission = panel.getByRole("button", { name: "View billing permission" }).first();
  await billingPermission.focus();
  await page.keyboard.press("Enter");
  await expect(panel.getByRole("button", { name: "Hide permissions" })).toHaveAttribute("aria-expanded", "true");
  await expect(panel.getByRole("region", { name: "Billing permission details" })).toContainText("Plan");
  const sent = page.waitForResponse((r) => r.url().endsWith("/api/v1/github-billing"));
  await panel.getByRole("button", { name: "Allow usage read" }).first().click();
  expect((await sent).status()).toBe(400);
  await expect(panel.getByText("GitHub App authentication is unavailable on this controller.")).toBeVisible();
});

test("P4: Integrations groups connectors and switches the detail panel", async ({ page }) => {
  await page.goto("/integrations/");
  for (const name of ["GitHub", "Compute", "Alerts and observability", "Optional and planned"])
    await expect(page.getByRole("heading", { name, exact: true })).toBeVisible();
  await page.getByRole("button", { name: /Runner image/ }).click();
  await expect(page.getByRole("complementary", { name: "Runner image details" })).toBeVisible();
});

test("Recommendations list each account's advice and change nothing", async ({ page, guard }) => {
  await page.goto("/recommendations/");
  await expect(page.getByText(/Advice only\./)).toBeVisible();
  const alice = page.getByRole("region", { name: "alice" });
  await expect(alice.getByRole("list", { name: "alice: Move to the pool" })).toContainText("CI › Unit tests");
  await expect(alice.getByRole("list", { name: "alice: Move to the pool" })).toContainText(/set job “Unit tests” to read CI_RUNNER/);
  await expect(alice.getByRole("list", { name: "alice: Keep hosted" })).toContainText("heavy: p90");
  await expect(alice.getByRole("list", { name: "alice: Already on the pool" })).toContainText("Integration tests");
  const bob = page.getByRole("region", { name: "bob" });
  await expect(bob.getByRole("list", { name: "bob: Keep hosted" })).toContainText("runs on macOS");
  await expect(bob.getByRole("list", { name: "bob: Not enough data" })).toContainText("Lint");
  await page.getByRole("button", { name: "Last 30 days" }).click();
  await expect(page.getByText(/^Last 30 days:/)).toBeVisible();
  expect(guard).toHaveLength(0);
});

test("P3: the Tailscale picker opens worker settings without changing admission", async ({ page, guard }) => {
  test.skip(process.env.CIPOOL_E2E_SCENARIO === "empty", "Requires the fleet worker fixture");
  await page.route("**/api/v1/onboarding", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    for (const step of body.steps) {
      if (step.id === "add_worker") step.state = "active";
      else if (step.state === "active" || step.id === "review_routing") step.state = "todo";
    }
    await route.fulfill({ response, json: body });
  });
  await page.route("**/api/v1/state", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    const spare = body.machines.find((machine: { name: string }) => machine.name === "spare");
    spare.kind = "ssh";
    await route.fulfill({ response, json: body });
  });
  await page.goto("/get-started/");
  const step = page.locator('[aria-current="step"]');
  const disclosure = step.getByText("Choose a Tailscale peer", { exact: true });
  await disclosure.focus();
  await page.keyboard.press("Enter");
  const peers = step.getByRole("combobox", { name: "Tailscale peer" });
  await expect(peers.getByRole("option")).toHaveText(["Select a peer", "spare · Online"]);
  await peers.selectOption("spare");
  await expect(peers).toHaveValue("spare");
  await expect(step.getByText(/Last seen online/)).toBeVisible();
  const configure = step.getByRole("link", { name: "Configure spare" });
  await configure.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/workers\/#worker-spare$/);
  const worker = page.locator("#worker-spare");
  await expect(worker.getByRole("button", { name: "Check connection to spare" })).toBeVisible();
  await expect(worker).toBeInViewport();
  await expect(worker).toBeFocused();
  expect(guard).toHaveLength(0);
});
