import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { IntegrationsSchema, type GitHubAccount, type IntegrationsResponse } from "@/lib/types";

let billingError: unknown = null;
let modeError: unknown = null;
const calls: { kind: string; body: unknown }[] = [];

vi.mock("@/lib/api", () => ({
  api: {
    startBilling: vi.fn(async (owner: string) => {
      calls.push({ kind: "billing", body: owner });
      if (billingError) throw billingError;
      return { url: "https://github.com/login/device", code: "QRST-5678" };
    }),
    setUsageMode: vi.fn(async (body: unknown) => {
      calls.push({ kind: "mode", body });
      if (modeError) throw modeError;
      return { ok: true };
    }),
  },
}));

const { GitHubPanel, AccountRow } = await import("./GitHubPanel");

const INSTALL = "https://github.com/apps/pool-app/installations/new";

const account = (over: Partial<GitHubAccount> = {}): GitHubAccount => ({
  login: "acme", private_repos: 3, repo_access: true, app_access: false, billing_authorized: false, remaining_minutes: 100,
  usage_mode: "auto", usage_source: null, pool_minutes: 0, pool_saved_usd: 0, next_action: null, ...over,
});

const data = (over: Partial<IntegrationsResponse["github"]> = {}, billing: IntegrationsResponse["billing_setup"] = {}): IntegrationsResponse => ({
  integrations: [],
  github: { configured: true, slug: "pool-app", app_owner: null, app_owner_type: null, install_url: INSTALL, accounts: [account()], ...over },
  billing_setup: billing,
});

beforeEach(() => {
  calls.length = 0;
  billingError = null;
  modeError = null;
});

function chip(row: HTMLElement, label: string) {
  return within(row).getByText(label).nextElementSibling?.textContent;
}

describe("GitHubPanel header and links", () => {
  it("offers App creation when the App is not created", () => {
    render(<GitHubPanel data={data({ configured: false, slug: "", install_url: null, accounts: [] })} onClose={() => {}} onChanged={() => {}} />);
    expect(screen.getByText("Not created yet")).toBeInTheDocument();
    expect(screen.getByRole("form", { name: "Create the GitHub App" })).toBeInTheDocument();
    expect(screen.queryByText("Accounts")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Copy install link/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /View the App page on GitHub/ })).not.toBeInTheDocument();
  });

  it("shows the slug, repository access count and install links once configured", async () => {
    const onClose = vi.fn();
    render(<GitHubPanel data={data({ accounts: [account(), account({ login: "beta", repo_access: false })] })} onClose={onClose} onChanged={() => {}} />);
    expect(screen.getByText("pool-app")).toBeInTheDocument();
    expect(screen.getByText("The controller has verified App access for 0 of 2 known accounts.")).toBeInTheDocument();
    expect(screen.getByText("Repository access is available for 1 account through the App or another credential.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Install this App on GitHub/ })).toHaveAttribute("href", INSTALL);
    expect(screen.getByRole("link", { name: /View the App page on GitHub/ })).toHaveAttribute("href", "https://github.com/apps/pool-app");
    await userEvent.click(screen.getByRole("button", { name: "Close details" }));
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("shows the recorded GitHub owner", () => {
    render(<GitHubPanel data={data({ app_owner: "example-org", app_owner_type: "organization" })} onClose={() => {}} onChanged={() => {}} />);
    expect(screen.getByText("Owned by organization @example-org")).toBeInTheDocument();
  });

  it("hides the App link when configured without a slug", () => {
    render(<GitHubPanel data={data({ slug: "" })} onClose={() => {}} onChanged={() => {}} />);
    expect(screen.queryByRole("link", { name: /View the App page on GitHub/ })).not.toBeInTheDocument();
  });

  it("tolerates a missing billing_setup block", () => {
    // Older controllers omitted the block entirely; decode that wire payload as the API client does.
    const { billing_setup: _omitted, ...wire } = data();
    expect("billing_setup" in wire).toBe(false);
    const d = IntegrationsSchema.parse(JSON.parse(JSON.stringify(wire)));
    expect(d.billing_setup).toEqual({});
    render(<GitHubPanel data={d} onClose={() => {}} onChanged={() => {}} />);
    expect(screen.getByRole("button", { name: /Estimate from job history/ })).toBeEnabled();
  });
});

describe("copying the install link", () => {
  it("copies to the clipboard and confirms", async () => {
    const user = userEvent.setup();
    render(<GitHubPanel data={data({ accounts: [account({ repo_access: false, next_action: "install_app" })] })} onClose={() => {}} onChanged={() => {}} />);
    await user.click(screen.getByRole("button", { name: "Copy install link" }));
    expect(await navigator.clipboard.readText()).toBe(INSTALL);
    expect(screen.getByRole("status")).toHaveTextContent("Install link copied. Send it to the account owner.");
  });

  it("shows the link to copy by hand when the clipboard is unavailable", async () => {
    const user = userEvent.setup();
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValueOnce(new Error("denied"));
    render(<GitHubPanel data={data()} onClose={() => {}} onChanged={() => {}} />);
    await user.click(screen.getByRole("button", { name: /Copy install link for another account/ }));
    expect(screen.getByRole("status")).toHaveTextContent(`Copy this link: ${INSTALL}`);
  });
});

describe("billing sign-in", () => {
  it("does not show a device code until the controller reports the sign-in pending", async () => {
    const onChanged = vi.fn();
    render(<GitHubPanel data={data({ accounts: [account({ next_action: "authorize_billing" })] })} onClose={() => {}} onChanged={onChanged} />);
    const permissions = screen.getByRole("button", { name: "View billing permission" });
    await userEvent.click(permissions);
    expect(screen.getByRole("region", { name: "Billing permission details" })).toHaveTextContent("Plan");
    await userEvent.click(screen.getByRole("button", { name: "Allow usage read" }));
    expect(calls).toEqual([{ kind: "billing", body: "acme" }]);
    expect(onChanged).toHaveBeenCalledOnce();
    expect(screen.queryByText("QRST-5678")).not.toBeInTheDocument();
  });

  it("restores the device code from polled controller status", () => {
    render(<GitHubPanel data={data({}, { owner: "acme", pending: true, user_code: "ABCD-1234", verification_url: "https://github.com/login/device" })} onClose={() => {}} onChanged={() => {}} />);
    expect(screen.getByText("ABCD-1234")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "GitHub's device page" })).toHaveAttribute("href", "https://github.com/login/device");
  });

  it("shows the controller's billing message when nothing is pending", () => {
    render(<GitHubPanel data={data({}, { message: "Usage read for acme was approved." })} onClose={() => {}} onChanged={() => {}} />);
    expect(screen.getByRole("status")).toHaveTextContent("Usage read for acme was approved.");
  });

  it("hides the message and locks actions while a sign-in is pending", () => {
    render(<GitHubPanel data={data({ accounts: [account({ next_action: "authorize_billing" })] }, { pending: true, message: "stale" })} onClose={() => {}} onChanged={() => {}} />);
    expect(screen.queryByText("stale")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Allow usage read" })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Estimate from job history/ })).toBeDisabled();
  });

  it.each([
    [new Error("Device Flow is disabled for this App."), "Device Flow is disabled for this App."],
    ["boom", "Could not start the usage sign-in."],
  ])("reports a failed start (%s)", async (thrown, message) => {
    billingError = thrown;
    const onChanged = vi.fn();
    render(<GitHubPanel data={data({ accounts: [account({ next_action: "authorize_billing" })] })} onClose={() => {}} onChanged={onChanged} />);
    await userEvent.click(screen.getByRole("button", { name: "Allow usage read" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(onChanged).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Allow usage read" })).toBeEnabled();
  });
});

describe("usage mode", () => {
  it("switches an estimated account back to exact usage", async () => {
    const onChanged = vi.fn();
    render(<GitHubPanel data={data({ accounts: [account({ usage_mode: "estimate" })] })} onClose={() => {}} onChanged={onChanged} />);
    await userEvent.click(screen.getByRole("button", { name: "Use exact usage (owner signs in)" }));
    expect(calls).toEqual([{ kind: "mode", body: { login: "acme", mode: "auto" } }]);
    expect(await screen.findByRole("status")).toHaveTextContent("acme will use exact usage once its owner allows the read-only sign-in.");
    expect(onChanged).toHaveBeenCalledOnce();
  });

  it.each([
    [new Error("Unknown account."), "Unknown account."],
    [42, "Could not change the usage mode."],
  ])("reports a failed mode change (%s)", async (thrown, message) => {
    modeError = thrown;
    render(<GitHubPanel data={data()} onClose={() => {}} onChanged={() => {}} />);
    await userEvent.click(screen.getByRole("button", { name: /Estimate from job history/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
  });

  it("explains the next setup step and links to installation while App access is unverified", () => {
    render(<GitHubPanel data={data({ accounts: [account({ repo_access: false })] })} onClose={() => {}} onChanged={() => {}} />);
    expect(screen.getByText(/No App token has been verified yet/)).toHaveTextContent("Device Flow");
    expect(screen.getByRole("link", { name: /Install this App on GitHub/ })).toHaveAttribute("href", INSTALL);
    expect(screen.queryByRole("form")).not.toBeInTheDocument();
  });

  it("offers no mode switch before the App is configured", () => {
    render(<GitHubPanel data={data({ configured: false })} onClose={() => {}} onChanged={() => {}} />);
    expect(screen.queryByRole("button", { name: /Estimate from job history/ })).not.toBeInTheDocument();
  });
});

describe("AccountRow", () => {
  const noop = () => {};
  const row = (a: GitHubAccount, extra: Partial<Parameters<typeof AccountRow>[0]> = {}) =>
    render(<ul><AccountRow account={a} busy={false} onAuthorize={noop} onCopyInstall={noop} onSetMode={noop} {...extra} /></ul>).container;

  it("labels repository access and exact usage", () => {
    const el = row(account({ billing_authorized: true, app_access: true }));
    expect(within(el).getByText("3 private repos · App access verified")).toBeInTheDocument();
    expect(within(el).getByText("AC")).toBeInTheDocument();
    expect(chip(el, "Repos")).toBe("ok");
    expect(chip(el, "Usage")).toBe("exact");
  });

  it("does not label fallback repository access as an App installation", () => {
    const el = row(account({ repo_access: true, app_access: false }));
    expect(within(el).getByText("3 private repos · other credential")).toBeInTheDocument();
    expect(within(el).queryByText(/App access verified/)).not.toBeInTheDocument();
  });

  it("flags usage as needed when repos are readable but billing is not", () => {
    expect(chip(row(account()), "Usage")).toBe("needed");
  });

  it("shows estimated usage for estimate mode", () => {
    expect(chip(row(account({ usage_mode: "estimate" })), "Usage")).toBe("estimated");
  });

  it("shows placeholders and no mode switch when the App is not installed", () => {
    const el = row(account({ login: "--", repo_access: false }));
    expect(within(el).getByText("No repository access")).toBeInTheDocument();
    expect(within(el).getByText("?")).toBeInTheDocument();
    expect(chip(el, "Repos")).toBe("—");
    expect(chip(el, "Usage")).toBe("—");
    expect(within(el).queryByRole("button")).not.toBeInTheDocument();
  });

  it("omits the install button when there is no install link", () => {
    const el = row(account({ repo_access: false, next_action: "install_app" }), { onCopyInstall: null });
    expect(within(el).queryByRole("button", { name: /Copy install link/ })).not.toBeInTheDocument();
  });

  it("calls onAuthorize with the login", async () => {
    const onAuthorize = vi.fn();
    const el = row(account({ next_action: "authorize_billing" }), { onAuthorize });
    await userEvent.click(within(el).getByRole("button", { name: "Allow usage read" }));
    expect(onAuthorize).toHaveBeenCalledWith("acme");
  });
});

describe("GitHubPanel pending billing without an owner", () => {
  it("shows the wait but no sign-in code when the controller names no owner", () => {
    render(<GitHubPanel data={data({}, { pending: true, user_code: "ABCD-1234", verification_url: "https://github.com/login/device" })}
      onClose={() => {}} onChanged={() => {}} />);
    expect(screen.getByRole("status")).toHaveTextContent("Waiting for GitHub approval for the account.");
    expect(screen.queryByText("ABCD-1234")).not.toBeInTheDocument();
  });
});
