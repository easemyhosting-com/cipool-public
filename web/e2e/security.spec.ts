// The real handler's write protections, exercised over HTTP against the preview controller.
import { expect, test } from "./fixtures";

const change = { full_name: "alice/web", priority: 1 };

test("refuses a write without the X-CiPool header", async ({ request }) => {
  const response = await request.post("/api/v1/repo", { data: change });
  expect(response.status()).toBe(403);
  expect(await response.json()).toEqual({ error: "missing X-CiPool header" });
});

test("refuses a write from another origin even with the header", async ({ request, baseURL }) => {
  const response = await request.post("/api/v1/repo", {
    headers: { "X-CiPool": "1", Origin: "http://attacker.example" }, data: change,
  });
  expect(response.status()).toBe(403);
  expect(await response.json()).toEqual({ error: "invalid dashboard origin" });
  // The same-origin header the browser sends is accepted.
  const ok = await request.post("/api/v1/repo", { headers: { "X-CiPool": "1", Origin: baseURL! }, data: { full_name: "alice/web" } });
  expect(ok.status()).toBe(200);
});

test("refuses a body that is not a JSON object", async ({ request }) => {
  const response = await request.post("/api/v1/repo", { headers: { "X-CiPool": "1", "Content-Type": "application/json" }, data: "[1]" });
  expect(response.status()).toBe(400);
  const state = await (await request.get("/api/v1/state")).json();
  expect(state.repos.find((r: { full_name: string }) => r.full_name === "alice/web").priority).not.toBe(1);
});

test("answers HEAD only for dashboard files", async ({ request }) => {
  expect((await request.head("/workers/")).status()).toBe(200);
  expect((await request.head("/api/v1/state")).status()).toBe(405);
});
