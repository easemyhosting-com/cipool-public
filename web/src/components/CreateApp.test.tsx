import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import integrations from "@/test/fixtures/integrations.json";
import { fakeController, type Post, type Route } from "@/test/controller";

let routes: Record<string, Route>;
let posts: Post[];
let submitted: HTMLFormElement[];
beforeEach(() => {
  ({ routes, posts } = fakeController());
  routes["/api/v1/integrations"] = { body: structuredClone(integrations) };
  submitted = [];
  vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(function (this: HTMLFormElement) {
    submitted.push(this);
  });
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

const { CreateAppForm, ConnectGitHub } = await import("./CreateApp");
const { ActiveStep } = await import("./ActiveStep");

const MANIFEST = { name: "pool-app", url: "http://127.0.0.1:8080", redirect_url: "http://127.0.0.1:8080/github/app/callback" };

async function fill(owner: string, name: string) {
  await userEvent.type(screen.getByLabelText(/^App owner/), owner);
  await userEvent.type(screen.getByLabelText(/^App name/), name);
}

describe("GitHub App creation", () => {
  it("posts the manifest request with X-CiPool, then hands the manifest to GitHub in a form post", async () => {
    routes["/api/v1/github-app"] = { body: { url: "https://github.com/organizations/example-org/settings/apps/new?state=s1", manifest: MANIFEST } };
    render(<CreateAppForm />);
    const create = screen.getByRole("button", { name: "Create on GitHub" });
    expect(create).toBeDisabled();
    await fill("example-org", " pool-app ");
    await userEvent.click(screen.getByLabelText("An organization owns the App"));
    await userEvent.click(screen.getByLabelText(/Multiple account owners/));
    await userEvent.click(screen.getByLabelText(/Single owner \(private\)/));
    await userEvent.click(create);
    await waitFor(() => expect(submitted).toHaveLength(1));
    expect(posts).toEqual([{ url: "/api/v1/github-app", body: { owner: "example-org", name: "pool-app", organization: true, visibility: "private" },
      headers: expect.objectContaining({ "X-CiPool": "1" }) }]);
    const form = submitted[0]!;
    expect(form.method).toBe("post");
    expect(form.action).toBe("https://github.com/organizations/example-org/settings/apps/new?state=s1");
    const field = form.querySelector<HTMLInputElement>('input[name="manifest"]')!;
    expect(field.type).toBe("hidden");
    expect(JSON.parse(field.value)).toEqual(MANIFEST);
  });

  it("lets the operator select cross-account visibility and explains installation scope", async () => {
    routes["/api/v1/github-app"] = { body: { url: "https://github.com/settings/apps/new?state=s1", manifest: { ...MANIFEST, public: true } } };
    render(<CreateAppForm />);
    await fill("alice", "pool-app");
    expect(screen.getByText(/Each account owner separately selects the repositories/)).toBeInTheDocument();
    await userEvent.click(screen.getByLabelText(/Multiple account owners/));
    await userEvent.click(screen.getByRole("button", { name: "Create on GitHub" }));
    await waitFor(() => expect(submitted).toHaveLength(1));
    expect(posts[0]?.body).toMatchObject({ visibility: "public" });
    expect(JSON.parse(submitted[0]!.querySelector<HTMLInputElement>('input[name="manifest"]')!.value)).toMatchObject({ public: true });
  });

  it("rejects an invalid owner before calling the controller", async () => {
    render(<CreateAppForm />);
    await fill("-bad owner", "pool-app");
    expect(screen.getByRole("button", { name: "Create on GitHub" })).toBeDisabled();
    expect(posts).toHaveLength(0);
  });

  it("shows the controller's error and lets the owner retry", async () => {
    routes["/api/v1/github-app"] = { status: 400, body: { error: "A GitHub App is already configured." } };
    render(<CreateAppForm />);
    await fill("alice", "pool-app");
    await userEvent.click(screen.getByRole("button", { name: "Create on GitHub" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("A GitHub App is already configured.");
    expect(screen.getByRole("button", { name: "Create on GitHub" })).toBeEnabled();
    expect(submitted).toHaveLength(0);
  });

  it("offers creation in the Connect GitHub step until the App exists, then the install link", async () => {
    const { unmount } = render(<ActiveStep step={{ id: "connect_github", title: "Connect GitHub", state: "active", summary: "" }} onChanged={() => {}} />);
    expect(await screen.findByRole("form", { name: "Create the GitHub App" })).toBeInTheDocument();
    expect(screen.getByText("cipool app create")).toBeInTheDocument();
    unmount();
    const configured = structuredClone(integrations);
    routes["/api/v1/integrations"] = {
      body: { ...configured, github: { ...configured.github, configured: true, slug: "pool-app", app_owner: "example-org", app_owner_type: "organization", install_url: "https://github.com/apps/pool-app/installations/new" } },
    };
    render(<ConnectGitHub />);
    expect(await screen.findByRole("link", { name: "Install on an account" })).toHaveAttribute("href", "https://github.com/apps/pool-app/installations/new");
    expect(screen.getByText(/owned by organization @example-org/)).toBeInTheDocument();
    expect(screen.getByText(/enable/)).toHaveTextContent("Device Flow");
    expect(screen.queryByRole("form")).not.toBeInTheDocument();
  });

  it("reports when the App status can't be loaded", async () => {
    routes["/api/v1/integrations"] = { status: 500, body: { error: "database locked" } };
    render(<ConnectGitHub />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the GitHub App status: database locked");
    expect(within(document.body).queryByRole("form")).not.toBeInTheDocument();
  });
});
