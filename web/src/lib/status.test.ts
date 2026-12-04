import { describe, expect, it } from "vitest";
import { ConnectionResultSchema, ConnectorStatusSchema } from "./types";
import { CONNECTION, GROUPS, STATUS, WORKER_NAME, plural, workerNameFromHost } from "./status";

describe("status tables", () => {
  it("label every connector status and connection result", () => {
    for (const s of ConnectorStatusSchema.options) expect(STATUS[s].label).toBeTruthy();
    for (const r of ConnectionResultSchema.options) expect(CONNECTION[r].message).toMatch(/\.$/);
    expect(CONNECTION.ready.ok).toBe(true);
    expect(ConnectionResultSchema.options.filter((r) => CONNECTION[r].ok)).toEqual(["ready"]);
  });

  it("orders groups GitHub, compute, observability, optional", () => {
    expect(GROUPS.map((g) => g.id)).toEqual(["github", "compute", "observability", "optional"]);
  });
});

describe("plural", () => {
  it("handles one and many", () => {
    expect(plural(1, "slot")).toBe("1 slot");
    expect(plural(0, "slot")).toBe("0 slots");
    expect(plural(4, "worker")).toBe("4 workers");
  });
});

describe("workerNameFromHost", () => {
  it.each([
    ["build-box.tailnet.example", "build-box"],
    ["  studio-mini  ", "studio-mini"],
    ["192.0.2.10", "192-0-2-10"],
    ["192.0.2.11", "192-0-2-11"],
    ["-weird_host.example", "weird_host"],
    ["bad host!.example", "bad-host-"],
  ])("%s → %s", (host, name) => {
    expect(workerNameFromHost(host)).toBe(name);
  });

  it("produces names the controller accepts", () => {
    expect(WORKER_NAME.test(workerNameFromHost("build-box.example"))).toBe(true);
    expect(WORKER_NAME.test(workerNameFromHost(""))).toBe(false);
    expect(workerNameFromHost("a".repeat(80)).length).toBe(63);
  });
});
