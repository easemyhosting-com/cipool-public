import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { UNCONFIRMED_INVITATION_RESULT } from "@/lib/collaborator-invitations";
import { fakeController, stateFixture } from "@/test/controller";
import { CollaboratorInvitations } from "./CollaboratorInvitations";
import RepositoriesPage from "./page";

const path = "/api/v1/collaborator-invitations";
const unconfirmedSessionKey = "cipool.unconfirmedCollaboratorInvitation";
const organization = { repo: "alice/api", github_id: 101, roles: ["read", "write"] };
const personal = { repo: "bob/worker", github_id: 102, roles: ["write"] };
const candidates = { recipient: "main-user", max_grants: 5, repositories: [organization, personal] };
const preview = {
  recipient: "main-user",
  grants: [{ repo: "alice/api", role: "read" }, { repo: "bob/worker", role: "write" }],
  preview: "preview-token",
};
let controller: ReturnType<typeof fakeController>;

beforeEach(() => {
  sessionStorage.removeItem(unconfirmedSessionKey);
  controller = fakeController();
  controller.routes[path] = { body: candidates };
});
afterEach(() => {
  sessionStorage.removeItem(unconfirmedSessionKey);
  vi.unstubAllGlobals();
});

const button = (name: string) => screen.getByRole("button", { name });
const choose = () => userEvent.click(button("Choose repositories"));
const selectRole = (repo: string, role: string) => userEvent.selectOptions(screen.getByRole("combobox", { name: repo }), role);

async function review() {
  await choose();
  await selectRole("alice/api", "read");
  await selectRole("bob/worker", "write");
  controller.routes[path] = { body: preview };
  await userEvent.click(button("Preview invitations"));
  await screen.findByText("alice/api · Read");
}

describe("optional collaborator invitations", () => {
  it("appears on the repository page only when the recipient is configured", async () => {
    const first = render(<RepositoriesPage />);
    await screen.findByRole("heading", { name: "alice" });
    expect(screen.queryByRole("region", { name: "Collaborator invitations" })).not.toBeInTheDocument();
    first.unmount();

    controller.routes["/api/v1/state"] = { body: { ...stateFixture(), main_account: "main-user" } };
    render(<RepositoriesPage />);
    expect(await screen.findByRole("region", { name: "Collaborator invitations" })).toBeInTheDocument();
    expect(controller.posts).toEqual([]);
  });

  it("shows an empty candidate list and no write controls", async () => {
    controller.routes[path] = { body: { ...candidates, repositories: [] } };
    render(<CollaboratorInvitations />);
    await choose();
    expect(await screen.findByRole("heading", { name: "Choose repositories" })).toHaveFocus();
    expect(screen.getByText("No admitted private repositories are available for invitations.")).toBeVisible();
    expect(button("Preview invitations")).toBeDisabled();
    await userEvent.click(button("Cancel"));
    expect(document.activeElement).toBe(button("Choose repositories"));
    expect(controller.posts).toEqual([]);
  });

  it("requires a deliberate role, enforces the batch limit, and can unselect", async () => {
    controller.routes[path] = { body: { ...candidates, max_grants: 1 } };
    render(<CollaboratorInvitations />);
    await choose();
    expect(button("Preview invitations")).toBeDisabled();
    await selectRole("alice/api", "read");
    expect(button("Preview invitations")).toBeEnabled();
    await selectRole("bob/worker", "write");
    expect(button("Preview invitations")).toBeDisabled();
    expect(screen.getByText("Select up to 1 repositories per batch.")).toBeVisible();
    await selectRole("bob/worker", "");
    controller.routes[path] = { body: { ...preview, grants: preview.grants.slice(0, 1) } };
    await userEvent.click(button("Preview invitations"));
    expect(await screen.findByText("alice/api · Read")).toBeVisible();
    expect(screen.queryByText("bob/worker · Write")).not.toBeInTheDocument();
    expect(controller.posts.map((post) => post.body)).toEqual([{ grants: [{ repo: "alice/api", github_id: 101, role: "read" }] }]);
  });

  it("clears a preview error when a repository role changes", async () => {
    render(<CollaboratorInvitations />);
    await choose();
    await selectRole("alice/api", "read");
    controller.routes[path] = { body: { error: "Scope changed. No invitations sent." }, status: 409 };
    await userEvent.click(button("Preview invitations"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Scope changed. No invitations sent.");

    await selectRole("alice/api", "write");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("focuses the review heading after preview", async () => {
    render(<CollaboratorInvitations />);
    await review();
    expect(document.activeElement).toBe(screen.getByRole("heading", { name: "Review the GitHub access changes for main-user." }));
  });

  it("cancels a preview and restores focus to Choose repositories without applying", async () => {
    render(<CollaboratorInvitations />);
    await review();
    expect(screen.getByText("bob/worker · Write")).toBeVisible();
    controller.routes[path] = { body: { ok: true } };
    await userEvent.click(button("Cancel"));
    expect(await screen.findByText("Canceled. No invitations sent.")).toBeVisible();
    expect(document.activeElement).toBe(button("Choose repositories"));
    expect(screen.queryByRole("button", { name: "Send invitations" })).not.toBeInTheDocument();
    expect(controller.posts).toMatchObject([
      { url: path, body: { grants: [{ repo: "alice/api", github_id: 101, role: "read" }, { repo: "bob/worker", github_id: 102, role: "write" }] } },
      { url: path, body: { action: "cancel", preview: "preview-token" }, headers: { "X-CiPool": "1" } },
    ]);
  });

  it("keeps Cancel available after a network failure and closes after a successful retry", async () => {
    render(<CollaboratorInvitations />);
    await review();
    vi.mocked(fetch).mockRejectedValueOnce(new TypeError("network unavailable"));
    await userEvent.click(button("Cancel"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not complete the request.");
    expect(button("Cancel")).toBeEnabled();
    expect(button("Send invitations")).toBeDisabled();
    expect(screen.getByRole("heading", { name: "Review the GitHub access changes for main-user." })).toBeVisible();

    controller.routes[path] = { body: { ok: true } };
    await userEvent.click(button("Cancel"));
    expect(await screen.findByText("Canceled. No invitations sent.")).toBeVisible();
    expect(button("Choose repositories")).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();
    expect(controller.posts.slice(1).map(({ body }) => body)).toEqual([{ action: "cancel", preview: "preview-token" }]);
  });

  it("returns to selection with a notice when a cancel finds the preview already consumed", async () => {
    render(<CollaboratorInvitations />);
    await review();
    controller.routes[path] = { body: candidates };
    vi.mocked(fetch).mockResolvedValueOnce(new Response(JSON.stringify({ error: "Preview already used or expired." }), { status: 409 }));
    await userEvent.click(button("Cancel"));

    expect(await screen.findByText("This review is no longer available. Choose repositories again.")).toBeVisible();
    expect(await screen.findByRole("heading", { name: "Choose repositories" })).toHaveFocus();
    expect(screen.getByRole("combobox", { name: "alice/api" })).toHaveValue("");
    expect(screen.queryByRole("button", { name: "Send invitations" })).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("clears an expired review when the candidate refetch fails, and Choose repositories retries only that request", async () => {
    render(<CollaboratorInvitations />);
    await review();
    vi.mocked(fetch)
      .mockResolvedValueOnce(new Response(JSON.stringify({ error: "Preview already used or expired." }), { status: 409 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ error: "Inventory is locked. Try again later." }), { status: 503 }));
    await userEvent.click(button("Cancel"));

    expect(await screen.findByRole("alert")).toHaveTextContent("Inventory is locked. Try again later.");
    expect(screen.queryByText("alice/api · Read")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Send invitations" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /Review the GitHub access changes|Reviewed GitHub access changes/ })).not.toBeInTheDocument();

    const callsBeforeRetry = vi.mocked(fetch).mock.calls.length;
    controller.routes[path] = { body: candidates };
    await userEvent.click(button("Choose repositories"));
    expect(await screen.findByRole("heading", { name: "Choose repositories" })).toHaveFocus();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    const retryCalls = vi.mocked(fetch).mock.calls.slice(callsBeforeRetry);
    expect(retryCalls).toHaveLength(1);
    expect(String(retryCalls[0]?.[0])).toBe(path);
    expect(retryCalls[0]?.[1]?.method ?? "GET").toBe("GET");
    expect(controller.posts.map(({ body }) => body.action)).toEqual([undefined]);
  });

  it("focuses the submitted heading while the apply is pending", async () => {
    render(<CollaboratorInvitations />);
    await review();
    vi.mocked(fetch).mockReturnValueOnce(new Promise<Response>(() => {}));
    button("Send invitations").focus();
    await userEvent.keyboard("{Enter}");

    expect(await screen.findByText("Working…")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Send invitations" })).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Reviewed GitHub access changes for main-user." })).toHaveFocus();
  });

  it("applies only the preview token and reports each result", async () => {
    render(<CollaboratorInvitations />);
    await review();
    controller.routes[path] = { body: { results: [
      { repo: "alice/api", role: "read", outcome: "invited", invitation: 1 },
      { repo: "bob/worker", role: "write", outcome: "failed", detail: "HTTP 422" },
    ] } };
    expect(screen.getByText(/Enterprise Managed User in the same enterprise/)).toBeVisible();
    await userEvent.click(button("Send invitations"));
    expect(await screen.findByRole("list", { name: "Invitation results" }))
      .toHaveTextContent("alice/api · Read · Invited, awaiting acceptance (#1)");
    expect(screen.getByText("bob/worker · Write · Failed · HTTP 422")).toBeVisible();
    expect(document.activeElement).toBe(screen.getByRole("heading", { name: "GitHub access results for main-user." }));
    expect(controller.posts[1]?.body).toEqual({ action: "apply", preview: "preview-token" });
    controller.routes[path] = { body: candidates };
    await userEvent.click(button("Start another invitation batch"));
    expect(await screen.findByRole("heading", { name: "Choose repositories" })).toHaveFocus();
    expect(button("Preview invitations")).toBeDisabled();
  });

  it("distinguishes a direct grant from an invitation that needs acceptance", async () => {
    render(<CollaboratorInvitations />);
    await review();
    controller.routes[path] = { body: { results: [
      { repo: "alice/api", role: "read", outcome: "granted" },
      { repo: "bob/worker", role: "write", outcome: "unconfirmed", detail: "GitHub did not confirm the approved access." },
    ] } };
    await userEvent.click(button("Send invitations"));
    const results = await screen.findByRole("list", { name: "Invitation results" });
    expect(screen.getByText("main-user")).toBeVisible();
    expect(results).toHaveTextContent("alice/api · Read · Access granted");
    expect(results).not.toHaveTextContent("awaiting acceptance");
    expect(screen.getByText("bob/worker · Write · Unconfirmed · GitHub did not confirm the approved access.")).toBeVisible();
    const toCheck = screen.getByRole("list", { name: "Repositories to check" });
    expect(toCheck).toHaveTextContent("bob/worker");
    expect(toCheck).not.toHaveTextContent("alice/api");
    expect(button("Start another invitation batch")).toBeDisabled();
    expect(JSON.parse(sessionStorage.getItem(unconfirmedSessionKey) ?? "null")).toMatchObject({
      recipient: "main-user", repositories: ["bob/worker"],
    });
  });

  it("displays a scope conflict and discards the spent preview", async () => {
    render(<CollaboratorInvitations />);
    await review();
    controller.routes[path] = { body: { error: "Scope changed. No invitations sent." }, status: 409 };
    await userEvent.click(button("Send invitations"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Scope changed. No invitations sent.");
    expect(screen.getByText("main-user")).toBeVisible();
    expect(screen.getByText("alice/api · Read")).toBeVisible();
    expect(screen.getByText("bob/worker · Write")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Send invitations" })).not.toBeInTheDocument();
  });

  it("focuses the retained review heading after a failed apply", async () => {
    render(<CollaboratorInvitations />);
    await review();
    controller.routes[path] = { body: { error: "Scope changed. No invitations sent." }, status: 409 };
    button("Send invitations").focus();
    await userEvent.keyboard("{Enter}");

    expect(await screen.findByRole("alert")).toHaveTextContent("Scope changed. No invitations sent.");
    expect(screen.getByRole("heading", { name: "Reviewed GitHub access changes for main-user." })).toHaveFocus();
  });

  it("reports a non-JSON 503 apply response as unconfirmed", async () => {
    render(<CollaboratorInvitations />);
    await review();
    vi.mocked(fetch).mockResolvedValueOnce(new Response("<html>Service unavailable</html>", {
      status: 503,
      headers: { "Content-Type": "text/html" },
    }));
    await userEvent.click(button("Send invitations"));
    expect(await screen.findByRole("alert")).toHaveTextContent(UNCONFIRMED_INVITATION_RESULT);
    expect(screen.queryByRole("button", { name: "Send invitations" })).not.toBeInTheDocument();
  });

  it("retains the original scope after the main account is removed and requires acknowledgement", async () => {
    const { rerender } = render(<CollaboratorInvitations />);
    await review();
    vi.mocked(fetch).mockRejectedValueOnce(new TypeError("apply response lost"));
    await userEvent.click(button("Send invitations"));
    expect(await screen.findByText(UNCONFIRMED_INVITATION_RESULT)).toBeVisible();
    expect(button("Start another invitation batch")).toBeDisabled();

    rerender(<CollaboratorInvitations accountConfigured={false} />);
    expect(screen.getByRole("alert")).toHaveTextContent("Recipient: main-user");
    expect(screen.getByRole("list", { name: "Repositories to check" })).toHaveTextContent("alice/api");
    expect(screen.getByRole("list", { name: "Repositories to check" })).toHaveTextContent("bob/worker");
    expect(button("Start another invitation batch")).toBeDisabled();

    rerender(<CollaboratorInvitations />);
    await userEvent.click(button("Acknowledge unconfirmed result"));
    expect(button("Start another invitation batch")).toHaveFocus();
    expect(screen.queryByText(UNCONFIRMED_INVITATION_RESULT)).not.toBeInTheDocument();
    controller.routes[path] = { body: candidates };
    await userEvent.click(button("Start another invitation batch"));
    expect(await screen.findByRole("heading", { name: "Choose repositories" })).toBeVisible();
  });

  it("restores unconfirmed scope after a same-tab reload without storing the preview token", async () => {
    const first = render(<CollaboratorInvitations />);
    await review();
    vi.mocked(fetch).mockRejectedValueOnce(new TypeError("apply response lost"));
    await userEvent.click(button("Send invitations"));
    expect(await screen.findByText(UNCONFIRMED_INVITATION_RESULT)).toBeVisible();
    const saved = sessionStorage.getItem(unconfirmedSessionKey);
    expect(JSON.parse(saved ?? "null")).toMatchObject({ recipient: "main-user", repositories: ["alice/api", "bob/worker"] });
    expect(saved).not.toContain("preview-token");

    first.unmount();
    render(<CollaboratorInvitations />);
    expect(await screen.findByText(UNCONFIRMED_INVITATION_RESULT)).toBeVisible();
    expect(screen.getByText("Recipient: main-user")).toBeVisible();
    expect(screen.getByRole("list", { name: "Repositories to check" })).toHaveTextContent("alice/api");
    expect(button("Choose repositories")).toBeDisabled();

    await userEvent.click(button("Acknowledge unconfirmed result"));
    expect(sessionStorage.getItem(unconfirmedSessionKey)).toBeNull();
    expect(screen.queryByText(UNCONFIRMED_INVITATION_RESULT)).not.toBeInTheDocument();
    expect(button("Choose repositories")).toBeEnabled();
  });

  it("keeps a legacy unconfirmed warning visible when session storage cannot save its batch ID", async () => {
    sessionStorage.setItem(unconfirmedSessionKey, JSON.stringify({
      recipient: "main-user", repositories: ["alice/api"],
    }));
    const originalSetItem = Storage.prototype.setItem;
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
      if (key === unconfirmedSessionKey) throw new DOMException("Storage is full", "QuotaExceededError");
      originalSetItem.call(this, key, value);
    });
    const view = render(<CollaboratorInvitations />);
    expect(await screen.findByText(UNCONFIRMED_INVITATION_RESULT)).toBeVisible();
    expect(screen.getByText("Recipient: main-user")).toBeVisible();
    expect(screen.getByRole("list", { name: "Repositories to check" })).toHaveTextContent("alice/api");
    view.unmount();
    setItem.mockRestore();
  });

  it("keeps completed results when the account is removed during apply", async () => {
    const { rerender } = render(<CollaboratorInvitations />);
    await review();
    let finishApply!: (response: Response) => void;
    vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve) => { finishApply = resolve; }));
    await userEvent.click(button("Send invitations"));
    rerender(<CollaboratorInvitations accountConfigured={false} />);
    finishApply(new Response(JSON.stringify({ results: [
      { repo: "alice/api", role: "read", outcome: "granted" },
      { repo: "bob/worker", role: "write", outcome: "invited", invitation: 12 },
    ] }), { status: 200 }));
    expect(await screen.findByRole("list", { name: "Invitation results" })).toHaveTextContent("Access granted");
    expect(button("Start another invitation batch")).toBeDisabled();
  });

  it.each(["success", "unconfirmed"] as const)(
    "does not let an older %s apply replace a newer batch record", async (olderOutcome) => {
      const first = render(<CollaboratorInvitations />);
      await review();
      let finishOlder!: (response: Response) => void;
      vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve) => { finishOlder = resolve; }));
      await userEvent.click(button("Send invitations"));
      first.unmount();

      const second = render(<CollaboratorInvitations />);
      expect(await screen.findByText(UNCONFIRMED_INVITATION_RESULT)).toBeVisible();
      await userEvent.click(button("Acknowledge unconfirmed result"));
      controller.routes[path] = { body: candidates };
      await review();
      let finishNewer!: (response: Response) => void;
      vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve) => { finishNewer = resolve; }));
      await userEvent.click(button("Send invitations"));
      const newerRecord = JSON.parse(sessionStorage.getItem(unconfirmedSessionKey) ?? "null");
      expect(newerRecord.batchId).toBeTruthy();

      if (olderOutcome === "success") {
        finishOlder(new Response(JSON.stringify({ results: [
          { repo: "alice/api", role: "read", outcome: "granted" },
          { repo: "bob/worker", role: "write", outcome: "invited", invitation: 12 },
        ] }), { status: 200 }));
      } else {
        finishOlder(new Response("<html>Unavailable</html>", {
          status: 503, headers: { "Content-Type": "text/html" },
        }));
      }
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(JSON.parse(sessionStorage.getItem(unconfirmedSessionKey) ?? "null")).toEqual(newerRecord);

      finishNewer(new Response("<html>Unavailable</html>", {
        status: 503, headers: { "Content-Type": "text/html" },
      }));
      expect(await screen.findByText(UNCONFIRMED_INVITATION_RESULT)).toBeVisible();
      expect(JSON.parse(sessionStorage.getItem(unconfirmedSessionKey) ?? "null")).toMatchObject({
        batchId: newerRecord.batchId, recipient: "main-user", repositories: ["alice/api", "bob/worker"],
      });
      second.unmount();
    },
  );

  it.each(["success", "unconfirmed"] as const)(
    "does not steal Search repositories focus when an apply finishes (%s)", async (outcome) => {
      render(<>
        <input type="search" aria-label="Search repositories" />
        <CollaboratorInvitations />
      </>);
      await review();
      const dispatch = vi.mocked(fetch).getMockImplementation();
      if (!dispatch) throw new Error("The fake controller fetch handler is missing.");
      let finishApply!: (response: Response) => void;
      const applyResponse = new Promise<Response>((resolve) => { finishApply = resolve; });
      vi.mocked(fetch).mockImplementationOnce((input, init) => {
        const body = JSON.parse(String(init?.body ?? "{}"));
        if (body.action === "apply") return applyResponse;
        return dispatch(input, init);
      });

      await userEvent.click(button("Send invitations"));
      expect(await screen.findByText("Working…")).toBeVisible();
      const search = screen.getByRole("searchbox", { name: "Search repositories" });
      search.focus();
      if (outcome === "success") {
        finishApply(new Response(JSON.stringify({ results: [
          { repo: "alice/api", role: "read", outcome: "granted" },
          { repo: "bob/worker", role: "write", outcome: "invited", invitation: 12 },
        ] }), { status: 200 }));
        await screen.findByRole("list", { name: "Invitation results" });
      } else {
        finishApply(new Response("<html>Unavailable</html>", {
          status: 503, headers: { "Content-Type": "text/html" },
        }));
        await screen.findByText(UNCONFIRMED_INVITATION_RESULT);
      }
      expect(search).toHaveFocus();
    },
  );

  it("reports an unrecognized apply result as unconfirmed", async () => {
    render(<CollaboratorInvitations />);
    await review();
    controller.routes[path] = { body: { ok: true } };
    await userEvent.click(button("Send invitations"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Check pending invitations and access in GitHub before retrying.");
    expect(screen.getByText("main-user")).toBeVisible();
    expect(screen.getByText("alice/api · Read")).toBeVisible();
    expect(screen.getByText("bob/worker · Write")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Send invitations" })).not.toBeInTheDocument();
  });

  it("shows the existing error banner when an approved grant is missing from the report", async () => {
    render(<CollaboratorInvitations />);
    await review();
    controller.routes[path] = { body: { results: [{ repo: "alice/api", role: "read", outcome: "granted" }] } };
    await userEvent.click(button("Send invitations"));
    expect(await screen.findByRole("alert")).toHaveTextContent("CIPool could not confirm the result.");
    expect(screen.queryByRole("list", { name: "Invitation results" })).not.toBeInTheDocument();
  });

  it("reports an unavailable candidate request", async () => {
    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockRejectedValue(new TypeError("network unavailable")));
    render(<CollaboratorInvitations />);
    await choose();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not complete the request.");
    expect(controller.posts).toEqual([]);
  });
});
