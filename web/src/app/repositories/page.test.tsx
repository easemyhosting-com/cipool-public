import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fakeController, stateFixture, type Post, type Route } from "@/test/controller";

let routes: Record<string, Route>;
let posts: Post[];
beforeEach(() => ({ routes, posts } = fakeController()));
afterEach(() => vi.unstubAllGlobals());

const { default: RepositoriesPage } = await import("./page");

const row = async (name: string) => (await screen.findByRole("heading", { level: 3, name })).closest("li") as HTMLElement;

function withState(edit: (data: ReturnType<typeof stateFixture>) => void) {
  const data = stateFixture();
  edit(data);
  routes["/api/v1/state"] = { body: data };
}

describe("Repositories page", () => {
  it("groups repositories by account with type, flags, route, priority and caps", async () => {
    withState((d) => {
      d.owners = d.owners.map((o) => (o.login === "bob" ? { ...o, account_type: "organization" } : o)) as typeof d.owners;
    });
    render(<RepositoriesPage />);
    const bob = (await screen.findByRole("heading", { level: 2, name: "bob" })).parentElement!;
    expect(bob).toHaveTextContent("Organization · 2 repositories");
    expect(screen.getByRole("heading", { level: 2, name: "alice" }).parentElement).toHaveTextContent("Personal account");
    const api = await row("alice/api");
    for (const text of ["Enabled", "Private", "Workflow verified", "Pool", "No cap"]) expect(within(api).getByText(text)).toBeInTheDocument();
    expect(within(api).getByText('["self-hosted", "fleet"]')).toBeInTheDocument();
    expect(within(await row("bob/worker")).getByText("Hosted")).toBeInTheDocument();
    expect(screen.getByText(/Dry run\./)).toBeInTheDocument();
  });

  it("disables and enables a repository with the X-CiPool header", async () => {
    render(<RepositoriesPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Disable alice/api" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({ url: "/api/v1/repo", body: { full_name: "alice/api", enabled: false }, headers: { "X-CiPool": "1" } });
    expect(await screen.findByText(/alice\/api disabled\. Dry run/)).toBeInTheDocument();
  });

  it("lets the operator explicitly disable and request hosted recovery", async () => {
    render(<RepositoriesPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Disable and restore hosted for alice/api" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({
      url: "/api/v1/repo",
      body: { full_name: "alice/api", enabled: false, restore_hosted: true },
      headers: { "X-CiPool": "1" },
    });
  });

  it("keeps hosted recovery available for a disabled pool repository without reopening admission", async () => {
    withState((d) => {
      d.repos = d.repos.map((r) => (r.full_name === "alice/api" ? { ...r, enabled: 0 } : r)) as typeof d.repos;
    });
    render(<RepositoriesPage />);
    const repo = within(await row("alice/api"));
    expect(repo.queryByRole("button", { name: "Enable alice/api" })).toBeInTheDocument();
    await userEvent.click(repo.getByRole("button", { name: "Restore hosted for alice/api" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({
      url: "/api/v1/repo",
      body: { full_name: "alice/api", enabled: false, restore_hosted: true },
      headers: { "X-CiPool": "1" },
    });
  });

  it("offers Confirm hosted only for a repository whose recovery is pending", async () => {
    render(<RepositoriesPage />);
    expect(within(await row("alice/api")).queryByRole("button", { name: "Confirm hosted for alice/api" })).not.toBeInTheDocument();
  });

  it("confirms a pending hosted recovery without re-admitting the repository", async () => {
    withState((d) => {
      d.repos = d.repos.map((r) => (r.full_name === "alice/api" ? { ...r, enabled: 0, recovery_pending: 1 } : r)) as typeof d.repos;
    });
    render(<RepositoriesPage />);
    await userEvent.click(within(await row("alice/api")).getByRole("button", { name: "Confirm hosted for alice/api" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({ url: "/api/v1/repo-confirm-hosted", body: { full_name: "alice/api" }, headers: { "X-CiPool": "1" } });
  });

  it("keeps public and archived repositories off the pool and explains unverified workflows", async () => {
    withState((d) => {
      d.repos = d.repos.map((r) =>
        r.full_name === "alice/web" ? { ...r, private: 0, enabled: 0 } : r.full_name === "bob/worker" ? { ...r, enabled: 0, workflow_verified: 0 } : r,
      ) as typeof d.repos;
    });
    render(<RepositoriesPage />);
    const web = await row("alice/web");
    expect(within(web).getByText("Public")).toBeInTheDocument();
    expect(within(web).getByText("Public repositories never use the pool.")).toBeInTheDocument();
    expect(within(web).getByRole("button")).toHaveAccessibleName("Restore hosted for alice/web");
    expect(within(web).queryByRole("button", { name: /^(Enable|Verify)/ })).not.toBeInTheDocument();
    expect(within(web).queryByText("Edit priority and caps")).not.toBeInTheDocument();
    const docs = await row("bob/docs");
    expect(within(docs).getByText("Archived repositories can't be enabled.")).toBeInTheDocument();
    const worker = await row("bob/worker");
    expect(within(worker).getByText(/Review this repository/)).toBeInTheDocument();
    await userEvent.click(within(worker).getByRole("button", { name: "Verify workflow for bob/worker" }));
    await waitFor(() => expect(posts[0]).toMatchObject({ body: { full_name: "bob/worker", workflow_verified: true } }));
    await userEvent.click(within(worker).getByRole("button", { name: "Enable bob/worker" }));
    await waitFor(() => expect(posts[1]).toMatchObject({ body: { full_name: "bob/worker", enabled: true } }));
  });

  it("shows how to restore access to a revoked repository and hides Enable", async () => {
    withState((d) => {
      d.repos = d.repos.map((r) => r.full_name === "alice/api" ? { ...r, enabled: 0, accessible: 0 } : r);
    });
    render(<RepositoriesPage />);
    const repo = within(await row("alice/api"));
    expect(repo.getByText(/Restore GitHub access/)).toBeInTheDocument();
    expect(repo.queryByRole("button", { name: "Enable alice/api" })).not.toBeInTheDocument();
  });

  it("saves only the changed priority and caps, and validates ranges", async () => {
    render(<RepositoriesPage />);
    const api = await row("alice/api");
    await userEvent.click(within(api).getByText("Edit priority and caps"));
    const save = within(api).getByRole("button", { name: "Save priority and caps" });
    expect(save).toBeDisabled();
    const priority = within(api).getByLabelText(/^Priority/);
    await userEvent.clear(priority);
    await userEvent.type(priority, "12");
    expect(within(api).getByText("Enter 0–9")).toBeInTheDocument();
    expect(save).toBeDisabled();
    await userEvent.clear(priority);
    await userEvent.type(priority, "7");
    const slots = within(api).getByLabelText(/^Max slots/);
    await userEvent.clear(slots);
    await userEvent.type(slots, "2");
    const minutes = within(api).getByLabelText(/^Expected minutes/);
    await userEvent.clear(minutes);
    await userEvent.type(minutes, "15");
    await userEvent.click(save);
    await waitFor(() => expect(posts).toHaveLength(1));
    // The save carries the GitHub ID the operator reviewed, so the server can refuse a replacement repository.
    expect(posts[0]!.body).toEqual({ full_name: "alice/api", priority: 7, max_slots: 2, expected_job_minutes: 15, github_id: null });
  });

  it("shows the controller's reason when a change is rejected", async () => {
    routes["/api/v1/repo"] = { status: 400, body: { error: "public repos are never allowed on the pool" } };
    render(<RepositoriesPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Disable alice/api" }));
    expect(await screen.findByText("Not saved: public repos are never allowed on the pool")).toBeInTheDocument();
  });

  it("searches, pages large accounts and lists repositories of accounts not yet connected", async () => {
    withState((d) => {
      const base = d.repos[0]!;
      d.repos = [
        ...d.repos,
        ...Array.from({ length: 20 }, (_, i) => ({ ...base, full_name: `alice/svc-${i}` })),
        { ...base, full_name: "dave/tool", owner: "dave", expected_job_minutes: null, concurrent_jobs: null },
      ] as typeof d.repos;
      d.owners = d.owners.map((o) => (o.login === "alice" ? { ...o, enabled: 0, token_ok: 0 } : o)) as typeof d.owners;
    });
    render(<RepositoriesPage />);
    const alice = (await screen.findByRole("heading", { level: 2, name: "alice" })).closest("section")!;
    expect(alice).toHaveTextContent("Account disabled · Repository access needs attention");
    expect(within(alice).getAllByRole("listitem")).toHaveLength(15);
    await userEvent.click(within(alice).getByRole("button", { name: "Show more from alice" }));
    expect(within(alice).getAllByRole("listitem")).toHaveLength(22);
    expect(screen.getByRole("heading", { level: 2, name: "dave" })).toBeInTheDocument();
    expect(within(await row("dave/tool")).getAllByText("–")).toHaveLength(2);

    const search = screen.getByRole("searchbox", { name: "Search repositories" });
    await userEvent.type(search, "svc-19");
    expect(screen.getAllByRole("heading", { level: 3 })).toHaveLength(1);
    await userEvent.clear(search);
    await userEvent.type(search, "nothing-here");
    expect(screen.getByText("No repositories match your search.")).toBeInTheDocument();
  });

  it("handles live mode, no repositories and load errors", async () => {
    routes["/api/v1/state"] = { body: { ...stateFixture(), live: true, repos: [] } };
    const { unmount } = render(<RepositoriesPage />);
    expect(await screen.findByText(/No repositories yet/)).toBeInTheDocument();
    expect(screen.getByText(/Live\./)).toBeInTheDocument();
    unmount();
    routes["/api/v1/state"] = { status: 500, body: { error: "database locked" } };
    render(<RepositoriesPage />);
    expect(await screen.findByText("Could not load repositories: database locked")).toBeInTheDocument();
  });
});
