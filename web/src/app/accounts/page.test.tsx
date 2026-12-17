import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fakeController, stateFixture, type Post, type Route } from "@/test/controller";

let routes: Record<string, Route>;
let posts: Post[];
beforeEach(() => ({ routes, posts } = fakeController()));
afterEach(() => vi.unstubAllGlobals());

const { default: AccountsPage } = await import("./page");

const section = async (login: string) => (await screen.findByRole("heading", { level: 2, name: login })).closest("section") as HTMLElement;

function withState(edit: (data: ReturnType<typeof stateFixture>) => void) {
  const data = stateFixture();
  edit(data);
  routes["/api/v1/state"] = { body: data };
}

const configured = (d: ReturnType<typeof stateFixture>) => {
  d.auth = { configured: true, slug: "pool-app", owners: { alice: { signed_in: true, expires_in_s: 3600, refreshable: true } }, billing_setup: {} } as typeof d.auth;
};

describe("Accounts page", () => {
  it("shows each account's type, access, usage, reserve, hysteresis and current target", async () => {
    withState(configured);
    render(<AccountsPage />);
    const alice = await section("alice");
    for (const text of ["Personal account", "Enabled", "Repository access works", "Signed in", "Pool"]) {
      expect(within(alice).getByText(text)).toBeInTheDocument();
    }
    expect(alice).toHaveTextContent("1,820of 2,000 min account usage");
    expect(alice).toHaveTextContent("Account usage comes from GitHub billing; public repositories are excluded when identifiable");
    expect(alice).toHaveTextContent("Private repo job history this month:");
    expect(alice).toHaveTextContent("180min left · at or below reserve");
    expect(within(alice).getByRole("meter", { name: "alice allowance used" })).toHaveAttribute("aria-valuenow", "1820");
    expect(within(await section("bob")).getByText("Estimated from job history")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Install the App on an account" })).toHaveAttribute("href", "https://github.com/apps/pool-app/installations/new");
    const appPermissions = screen.getByRole("button", { name: "View App permissions" });
    await userEvent.click(appPermissions);
    expect(screen.getByRole("region", { name: "GitHub App permission details" })).toHaveTextContent("Repository permissions apply only to repositories selected at installation");
    expect(screen.getByText(/Dry run\./)).toBeInTheDocument();
  });

  it("restores a pending device code after page reload from controller status", async () => {
    withState((d) => {
      configured(d);
      d.auth.billing_setup = { owner: "alice", pending: true, user_code: "ABCD-1234", verification_url: "https://github.com/login/device" } as typeof d.auth.billing_setup;
    });
    render(<AccountsPage />);
    const alice = await section("alice");
    expect(await within(alice).findByText("ABCD-1234")).toBeInTheDocument();
    expect(within(alice).getByRole("link", { name: "GitHub's device page" })).toHaveAttribute("href", "https://github.com/login/device");
  });

  it("tells organizations they never sign in and shows the billing note", async () => {
    withState((d) => {
      configured(d);
      d.owners = d.owners.map((o) => (o.login === "carol"
        ? { ...o, account_type: "organization", token_ok: 1, billing_note: "organization billing unreadable (HTTP 403): accept the permission" }
        : o)) as typeof d.owners;
    });
    render(<AccountsPage />);
    const carol = await section("carol");
    expect(within(carol).getByText("Organization")).toBeInTheDocument();
    expect(carol).toHaveTextContent("Organizations never sign in");
    expect(within(carol).getByText(/Organization Administration \(read\)/)).toBeInTheDocument();
    expect(within(carol).getByText(/organization billing unreadable/)).toBeInTheDocument();
    expect(within(carol).queryByRole("button", { name: /usage read|Sign in/ })).not.toBeInTheDocument();
  });

  it("starts the device-flow sign-in for a personal account", async () => {
    withState((d) => {
      configured(d);
      d.owners = d.owners.map((o) => (o.login === "carol" ? { ...o, enabled: 1, token_ok: 1 } : o)) as typeof d.owners;
    });
    routes["/api/v1/github-billing"] = { body: { url: "https://github.com/login/device", code: "ABCD-1234" } };
    render(<AccountsPage />);
    const carol = await section("carol");
    expect(within(carol).getByText("Sign-in needed")).toBeInTheDocument();
    const permissions = within(carol).getByRole("button", { name: "View billing permission" });
    await userEvent.click(permissions);
    expect(permissions).toHaveAttribute("aria-expanded", "true");
    expect(within(carol).getByRole("region", { name: "Billing permission details" })).toHaveTextContent("Plan");
    expect(within(carol).getByRole("region", { name: "Billing permission details" })).toHaveTextContent("Read");
    expect(within(carol).getByRole("region", { name: "Billing permission details" })).toHaveTextContent("cannot change billing or plans");
    // The controller reports the pending sign-in on the next poll.
    withState((d) => {
      configured(d);
      d.auth.billing_setup = { owner: "carol", pending: true, user_code: "ABCD-1234", verification_url: "https://github.com/login/device" } as typeof d.auth.billing_setup;
    });
    await userEvent.click(within(carol).getByRole("button", { name: "Allow usage read" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({ url: "/api/v1/github-billing", body: { owner: "carol" }, headers: { "X-CiPool": "1" } });
    expect(await within(await section("carol")).findByText("ABCD-1234")).toBeInTheDocument();
  });

  it("disables an account and saves only the changed limits", async () => {
    render(<AccountsPage />);
    const alice = await section("alice");
    await userEvent.click(within(alice).getByRole("button", { name: "Disable alice" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({ url: "/api/v1/owner", body: { login: "alice", enabled: false }, headers: { "X-CiPool": "1" } });
    expect(await screen.findByText(/alice disabled: its repositories stop routing\. Dry run/)).toBeInTheDocument();

    await userEvent.click(within(alice).getByText("Edit allowance, reserve and hysteresis"));
    const save = within(alice).getByRole("button", { name: "Save limits" });
    expect(save).toBeDisabled();
    const reserve = within(alice).getByLabelText(/^Reserve/);
    await userEvent.clear(reserve);
    await userEvent.type(reserve, "-5");
    expect(save).toBeDisabled();
    await userEvent.clear(reserve);
    await userEvent.type(reserve, "300");
    const allowance = within(alice).getByLabelText(/^Allowance/);
    await userEvent.clear(allowance);
    await userEvent.type(allowance, "3000");
    await userEvent.click(save);
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]!.body).toEqual({ login: "alice", allowance_minutes: 3000, reserve_minutes: 300 });
  });

  it("shows the controller's reason when a change is rejected", async () => {
    routes["/api/v1/owner"] = { status: 400, body: { error: "reserve_minutes must be 0-1000000" } };
    render(<AccountsPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Disable alice" }));
    expect(await screen.findByText("Not saved: reserve_minutes must be 0-1000000")).toBeInTheDocument();
  });

  it("handles no App, no accounts, live mode and load errors", async () => {
    routes["/api/v1/state"] = { body: { ...stateFixture(), live: true, owners: [] } };
    const { unmount } = render(<AccountsPage />);
    expect(await screen.findByText(/No GitHub App yet/)).toBeInTheDocument();
    expect(screen.getByText(/Live\./)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Install the App on an account" })).not.toBeInTheDocument();
    unmount();
    routes["/api/v1/state"] = { status: 500, body: { error: "database locked" } };
    render(<AccountsPage />);
    expect(await screen.findByText("Could not load accounts: database locked")).toBeInTheDocument();
  });
});
