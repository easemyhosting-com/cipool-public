import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "./api";
import type { InvitationPreview } from "./collaborator-invitations";
import { fakeController } from "@/test/controller";

const approved: InvitationPreview = {
  recipient: "example-user",
  grants: [{ repo: "example/one", role: "read" }, { repo: "example/two", role: "write" }],
  preview: "preview-token",
};
const first = { ...approved.grants[0], outcome: "granted" };
const second = { ...approved.grants[1], outcome: "skipped", detail: "Batch stopped" };

afterEach(() => vi.unstubAllGlobals());

describe("applyInvitations result coverage", () => {
  it.each([
    { name: "is missing an approved grant", results: [first] },
    { name: "includes an extra grant", results: [first, second, { ...first, repo: "example/three" }] },
    { name: "includes an unknown repository", results: [first, { ...second, repo: "example/three" }] },
    { name: "includes a different role", results: [first, { ...second, role: "read" }] },
    { name: "duplicates a grant", results: [first, first] },
  ])("rejects a report that $name", async ({ results }) => {
    const { routes } = fakeController();
    routes["/api/v1/collaborator-invitations"] = { body: { results } };
    await expect(api.applyInvitations(approved)).rejects.toThrow("CIPool could not confirm the result.");
  });

  it("accepts a complete report in any order", async () => {
    const { routes } = fakeController();
    const report = { results: [second, first] };
    routes["/api/v1/collaborator-invitations"] = { body: report };
    await expect(api.applyInvitations(approved)).resolves.toEqual(report);
  });
});
