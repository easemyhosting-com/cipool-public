import { expect, test } from "./fixtures";

test.skip((process.env.CIPOOL_E2E_SCENARIO ?? "fleet") !== "fleet", "Uses the synthetic fleet's invitation endpoints.");

// A retry reuses the preview server: forget invitations an earlier attempt sent through this test-only fixture route
// (tests/preview_dashboard.py). The controller keeps refusing repositories with pending invitations.
test.beforeEach(async ({ request }) => {
  expect((await request.post("/__fixture__/collaborator-invitations/reset", { headers: { "X-CiPool": "1" } })).ok()).toBe(true);
});

test.afterEach(async ({ request }) => {
  expect((await request.post("/__fixture__/collaborator-invitations/reset", { headers: { "X-CiPool": "1" } })).ok()).toBe(true);
});

test("reviews exact roles, cancels, refuses drift, and reports partial invitations", async ({ page, request, guard }) => {
  const endpoint = "/api/v1/collaborator-invitations";
  const repoChanges = { headers: { "X-CiPool": "1" } };
  await page.goto("/repositories/");
  const panel = page.getByRole("region", { name: "Collaborator invitations" });
  const choose = async () => {
    // After a failed apply the panel offers "Start another invitation batch" instead of "Choose repositories".
    await panel.getByRole("button", { name: /^(Choose repositories|Start another invitation batch)$/ }).click();
    await expect(panel.getByRole("button", { name: "Preview invitations" })).toBeDisabled();
    await expect(panel.getByRole("combobox", { name: "alice/web" })).toHaveCount(0);
    await expect(panel.getByRole("combobox", { name: "bob/docs" })).toHaveCount(0);
    // Cached owner type can be stale, so Read may appear for a personal repository. The live preview rejects it.
    await expect(panel.getByRole("combobox", { name: "bob/worker" }).getByRole("option", { name: "Read" })).toHaveCount(1);
    await panel.getByRole("combobox", { name: "alice/api" }).selectOption("read");
    await panel.getByRole("combobox", { name: "bob/worker" }).selectOption("write");
    await panel.getByRole("button", { name: "Preview invitations" }).click();
    await expect(panel.getByText("alice/api · Read")).toBeVisible();
    await expect(panel.getByText("bob/worker · Write")).toBeVisible();
  };

  await choose();
  await panel.getByRole("button", { name: "Cancel" }).click();
  await expect(panel.getByRole("status")).toHaveText("Canceled. No invitations sent.");
  expect(guard.filter((r) => new URL(r.url()).pathname === endpoint).map((r) => r.postDataJSON().action ?? "preview"))
    .toEqual(["preview", "cancel"]);

  await choose();
  try {
    expect((await request.post("/api/v1/repo", { ...repoChanges, data: { full_name: "bob/worker", enabled: false } })).ok()).toBe(true);
    await panel.getByRole("button", { name: "Send invitations" }).click();
    await expect(panel.getByRole("alert")).toContainText("No invitations sent.");
  } finally {
    expect((await request.post("/api/v1/repo", { ...repoChanges, data: { full_name: "bob/worker", enabled: true } })).ok()).toBe(true);
  }

  await choose();
  await panel.getByRole("button", { name: "Send invitations" }).click();
  const results = panel.getByRole("list", { name: "Invitation results" });
  await expect(results).toContainText("alice/api · Read · Invited, awaiting acceptance (#1)");
  await expect(results).toContainText("bob/worker · Write · Failed · HTTP 422");
});
