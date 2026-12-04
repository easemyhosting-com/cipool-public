import { describe, expect, it } from "vitest";
import fixture from "@/test/fixtures/recommendations.json";
import { advice, byAccount } from "./recommend";
import { RecommendationsSchema } from "./types";

const data = RecommendationsSchema.parse(fixture);

describe("recommendations", () => {
  it("parses the captured controller response", () => {
    expect(data.window.label).toBe("month to date");
    expect(new Set(data.recommendations.map((r) => r.recommendation))).toEqual(
      new Set(["pool", "keep_hosted", "already_pool", "insufficient_data"]));
  });

  it("rejects an unknown verdict", () => {
    const broken = structuredClone(fixture);
    broken.recommendations[0]!.recommendation = "move";
    expect(RecommendationsSchema.safeParse(broken).success).toBe(false);
  });

  it("groups rows per account and keeps accounts with no history", () => {
    const accounts = byAccount(data);
    expect(accounts.map((a) => a.owner)).toEqual(["alice", "bob", "carol"]);
    const alice = accounts[0]!;
    expect(alice.groups.pool.map((r) => r.job)).toEqual(["Unit tests"]);
    expect(alice.groups.keep_hosted.map((r) => r.job)).toEqual(["Browser suite"]);
    expect(alice.groups.already_pool.map((r) => r.job)).toEqual(["Integration tests"]);
    expect(alice.saved_minutes).toBe(27);
    expect(accounts[2]!.groups.pool).toEqual([]);
  });

  it("tells the owner what to change, never that CIPool changes it", () => {
    const [pool] = byAccount(data)[0]!.groups.pool;
    expect(advice(pool!)).toMatch(/set job “Unit tests” to read `CI_RUNNER` in `runs-on`/);
    const macos = byAccount(data)[1]!.groups.keep_hosted[0]!;
    expect(advice(macos)).toBe("Leave `runs-on` as it is: runs on macOS.");
  });
});
