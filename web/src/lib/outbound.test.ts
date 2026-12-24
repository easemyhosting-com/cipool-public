import { describe, expect, it } from "vitest";
import { machine } from "@/test/factories";
import { healthNotes, machineState } from "./operations";
import { headroom } from "./overview";
import { isOutboundName, isOutboundWorker, minutesLeft, outboundRepos, outboundState, processorLabel, requestKind, sessionLabel } from "./outbound";
import { repo } from "@/test/factories";

describe("worker names", () => {
  it("accepts letters, digits and inner hyphens, up to 40 characters", () => {
    for (const name of ["office-mac", "A", "lab2", "a".repeat(40)]) expect(isOutboundName(name)).toBe(true);
  });

  it("rejects empty names, a leading hyphen, other characters and names over 40", () => {
    for (const name of ["", "-bad", "has space", "bad_name", "dot.name", "a".repeat(41)]) expect(isOutboundName(name)).toBe(false);
  });
});

describe("session and status text", () => {
  it("says how long the session has left in plain words", () => {
    expect(sessionLabel(7 * 3600)).toBe("Connected, 7 h left");
    expect(sessionLabel(1800)).toBe("Connected, 30 min left");
    expect(sessionLabel(20)).toBe("Connected, 1 min left");
    expect(sessionLabel(0)).toBe("Not connected");
    expect(sessionLabel(-5)).toBe("Not connected");
  });

  it("describes a waiting request's remaining time and its kind", () => {
    expect(minutesLeft(540)).toBe("9 min");
    expect(minutesLeft(1)).toBe("1 min");
    expect(requestKind({ first: true })).toBe("New worker");
    expect(requestKind({ first: false })).toBe("Wants to connect again");
  });

  it("names the processor family, with a fallback for an unknown value", () => {
    expect(processorLabel("x64")).toBe("Intel or AMD (x64)");
    expect(processorLabel("arm64")).toBe("Arm (arm64)");
    expect(processorLabel("")).toBe("Unknown");
    expect(processorLabel("riscv64")).toBe("riscv64");
  });

  it("gives an outbound worker a state from its session, after draining and pause", () => {
    const base = { enabled: 1, slots: 1, runners: [] };
    expect(outboundState(base, false)).toEqual({ label: "Not connected", tone: "neutral" });
    expect(outboundState(base, true)).toEqual({ label: "Ready", tone: "ok" });
    expect(outboundState({ ...base, slots: 0 }, true)).toEqual({ label: "Zero slots", tone: "neutral" });
    expect(outboundState({ ...base, runners: [{ name: "r", repo: "", state: "busy", wait_reason: "" }] }, true)).toEqual({ label: "In use", tone: "ok" });
    expect(outboundState({ ...base, enabled: 0 }, true)).toEqual({ label: "Paused", tone: "neutral" });
    expect(outboundState({ ...base, enabled: 0, runners: [{ name: "r", repo: "", state: "busy", wait_reason: "" }] }, true)).toEqual({ label: "Draining", tone: "warn" });
  });

  it("recognises an outbound worker by its kind or its backend type", () => {
    expect(isOutboundWorker({ kind: "outbound", backend: null })).toBe(true);
    expect(isOutboundWorker({ kind: "ssh", backend: { type: "outbound", namespace: null, measures_headroom: false } })).toBe(true);
    expect(isOutboundWorker({ kind: "ssh", backend: null })).toBe(false);
  });
});

describe("repositories a worker can be given", () => {
  it("offers only enabled private repositories", () => {
    const repos = [
      repo({ full_name: "acme/web", enabled: 1, private: 1 }),
      repo({ full_name: "acme/public", enabled: 1, private: 0 }),
      repo({ full_name: "acme/off", enabled: 0, private: 1 }),
    ];
    expect(outboundRepos(repos)).toEqual(["acme/web"]);
  });
});

describe("a lent computer that is switched off", () => {
  const off = machine({ name: "laptop", kind: "outbound", enabled: 1, online: 0, slots: 1, silent: true, failed_probes_1h: 9,
    backend: { type: "outbound", namespace: null, measures_headroom: false } });

  it("is not shown as a fault on any page", () => {
    expect(healthNotes(off, 1000)).toEqual([]);
    expect(machineState(off, { now: 1000, freshness_s: 60 })).toEqual({ label: "Not connected", tone: "neutral" });
    expect(headroom(off, 1000, 60)).toBe("Not measured · one job at a time");
  });
});
