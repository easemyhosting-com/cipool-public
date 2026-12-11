// The browser fetch is the one boundary stubbed here; payloads are real captured controller responses.
import { afterEach, describe, expect, it, vi } from "vitest";
import integrations from "@/test/fixtures/integrations.json";
import { ApiError, api, liveReadinessError } from "./api";
import { UNCONFIRMED_INVITATION_RESULT, type InvitationPreview } from "./collaborator-invitations";

const approved: InvitationPreview = {
  recipient: "main-user",
  grants: [{ repo: "example/app", role: "read" }],
  preview: "preview-token",
};

function respond(status: number, body: unknown) {
  const fetchMock = vi.fn<typeof fetch>(async () =>
    new Response(typeof body === "string" ? body : JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }),
  );
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

afterEach(() => vi.unstubAllGlobals());

describe("api client", () => {
  it("extracts only a valid readiness report from an API error", () => {
    const report = { repository: "example/app", worker: "worker-a", checks: [] };
    expect(liveReadinessError(new ApiError("refused", 409, { readiness: report }))).toEqual(report);
    expect(liveReadinessError(new ApiError("refused", 409, { readiness: { repository: 1 } }))).toBeNull();
    expect(liveReadinessError(new ApiError("refused", 409))).toBeNull();
    // A runtime array can have named properties even though JSON arrays cannot.
    expect(liveReadinessError(new ApiError("refused", 409, Object.assign([], { readiness: report })))).toBeNull();
    expect(liveReadinessError(new ApiError("refused", 409, "invalid body"))).toBeNull();
    expect(liveReadinessError(new ApiError("refused", 409, { error: "no report" }))).toBeNull();
    expect(liveReadinessError(new Error("network failure"))).toBeNull();
  });

  it("parses a valid response", async () => {
    respond(200, integrations);
    const data = await api.integrations();
    expect(data.integrations.length).toBeGreaterThan(5);
  });

  it("surfaces the controller's error message", async () => {
    respond(400, { error: "Total slots must be 1–32." });
    await expect(api.addWorker({ name: "b", host: "b.example", user: "u", slots: 99, class: "always_on" }))
      .rejects.toMatchObject({ name: "ApiError", message: "Total slots must be 1–32.", status: 400 });
  });

  it("falls back to the HTTP status when the body is not JSON", async () => {
    respond(502, "<html>bad gateway</html>");
    await expect(api.onboarding()).rejects.toThrow("Request failed (HTTP 502)");
  });

  it.each([
    [502, { message: "Upstream unavailable" }],
    [503, { message: "Upstream unavailable" }],
    [504, { message: "Upstream unavailable" }],
    [502, { error: "Bad gateway" }],
    [504, { error: "Gateway timeout" }],
  ])("reports HTTP %i with body %j as an unconfirmed apply", async (status, body) => {
    respond(status, body);
    await expect(api.applyInvitations(approved)).rejects.toThrow(UNCONFIRMED_INVITATION_RESULT);
  });

  it("preserves a controller JSON refusal on apply", async () => {
    respond(409, { error: "Preview expired, was canceled, or was already used." });
    await expect(api.applyInvitations(approved)).rejects.toMatchObject({
      name: "ApiError", status: 409, message: "Preview expired, was canceled, or was already used.",
    });
  });

  it.each([
    ["a network failure", new TypeError("network unavailable")],
    ["an abort", new DOMException("request aborted", "AbortError")],
  ])("reports %s as an unconfirmed apply", async (_cause, error) => {
    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockRejectedValueOnce(error));
    await expect(api.applyInvitations(approved)).rejects.toThrow(UNCONFIRMED_INVITATION_RESULT);
  });

  it("rejects a response that fails the schema", async () => {
    respond(200, { integrations: "nope" });
    const error = await api.integrations().catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(String(error)).toContain("doesn't understand");
  });

  it("sends writes as JSON with the X-CiPool header to /api/v1", async () => {
    const fetchMock = respond(200, { connection: "ready" });
    await api.checkMachine("box");
    const [url, init = {}] = fetchMock.mock.calls[0] ?? [];
    expect(url).toBe("/api/v1/check-machine");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("X-CiPool")).toBe("1");
    expect(JSON.parse(String(init.body))).toEqual({ name: "box" });
  });

  it("reads with no-store caching", async () => {
    const fetchMock = respond(200, integrations);
    await api.integrations();
    const [, init = {}] = fetchMock.mock.calls[0] ?? [];
    expect(init.cache).toBe("no-store");
    expect(init.method).toBeUndefined();
  });

  it("posts each write to its endpoint with the expected body", async () => {
    const fetchMock = respond(200, { ok: true });
    await api.discover();
    await api.addWorker({ name: "box", host: "box.example", user: "ci", slots: 3, class: "opportunistic" });
    await api.enableMachine({ name: "box", slots: 3 });
    await api.setUsageMode({ login: "acme", mode: "estimate" });
    await api.setUsageMode({ login: "acme", mode: "auto" });
    const sent = fetchMock.mock.calls.map(([url, init]) => [url, JSON.parse(String(init?.body))]);
    expect(sent).toEqual([
      ["/api/v1/discover", {}],
      ["/api/v1/add-worker", { name: "box", host: "box.example", user: "ci", slots: 3, class: "opportunistic" }],
      ["/api/v1/machine", { name: "box", enabled: true, slots: 3 }],
      ["/api/v1/owner", { login: "acme", usage_mode: "estimate" }],
      ["/api/v1/owner", { login: "acme", usage_mode: "auto" }],
    ]);
  });

  it("starts billing and App creation and returns the parsed result", async () => {
    let fetchMock = respond(200, { url: "https://github.com/login/device", code: "ABCD-1234" });
    await expect(api.startBilling("acme")).resolves.toEqual({ url: "https://github.com/login/device", code: "ABCD-1234" });
    expect(JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body))).toEqual({ owner: "acme" });

    fetchMock = respond(200, { url: "https://github.com/settings/apps/new", manifest: { name: "pool" } });
    await expect(api.startApp({ owner: "acme", name: "pool", organization: true }))
      .resolves.toEqual({ url: "https://github.com/settings/apps/new", manifest: { name: "pool" } });
    expect(fetchMock.mock.calls[0]?.[0]).toBe("/api/v1/github-app");
    expect(JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body))).toEqual({ owner: "acme", name: "pool", organization: true });
  });

  it("loads the fleet state", async () => {
    respond(200, { now: 1, live: false, owners: [], machines: [], queue: [], plan: [], alerts: [], freshness_s: 45 });
    await expect(api.state()).resolves.toMatchObject({ now: 1, owners: [] });
  });

  it("ignores a non-string error field and falls back to the status", async () => {
    respond(500, { error: { code: 1 } });
    await expect(api.state()).rejects.toMatchObject({ message: "Request failed (HTTP 500)", status: 500 });
  });
});
