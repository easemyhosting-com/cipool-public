import { expect, row, test } from "./fixtures";
import { FleetStateSchema } from "../src/lib/types";

test("two controller polls preserve an unsaved repository edit at scale", async ({ page, request, guard }) => {
  test.skip(process.env.CIPOOL_E2E_SCENARIO !== "scale", "Uses the scale fixture");
  const baseline = await request.get("/api/v1/state");
  expect(baseline.ok()).toBe(true);
  const state = FleetStateSchema.parse(await baseline.json());
  expect(state.repos).toHaveLength(40);
  expect(state.queue.filter((job) => job.status === "queued")).toHaveLength(60);

  await page.goto("/repositories/");
  const repo = row(page, "alice/web", 3);
  await repo.getByText("Edit priority and caps", { exact: true }).press("Enter");
  const priority = repo.getByLabel("Priority");
  await priority.fill("8");
  await expect(priority).toBeFocused();
  const otherRepo = row(page, "alice/api", 3);
  const original = state.repos.find((repo) => repo.full_name === "alice/api");
  if (!original) throw new Error("The scale fixture is missing alice/api");
  const setOtherCap = (maxSlots: number) => request.post("/api/v1/repo", {
    headers: { "X-CiPool": "1" },
    data: { full_name: "alice/api", max_slots: maxSlots },
  });
  try {
    for (const cap of [11, 12]) {
      // The API request updates the fixture without triggering an immediate browser refresh.
      expect((await setOtherCap(cap)).ok()).toBe(true);
      await expect(otherRepo.getByRole("definition").getByText(String(cap), { exact: true })).toBeVisible();
      await expect(priority).toHaveValue("8");
      await expect(priority).toBeFocused();
    }
  } finally {
    expect((await setOtherCap(original.max_slots)).ok()).toBe(true);
  }
  expect(guard).toHaveLength(0);
});
