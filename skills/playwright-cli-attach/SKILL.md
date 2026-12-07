---
name: playwright-cli-attach
description: Attach Playwright CLI to an authenticated Chrome or Edge profile with the Playwright browser extension. Use when asked to use an existing browser session or given a PLAYWRIGHT_MCP_EXTENSION_TOKEN, especially for signed-in GitHub flows, app installation, OAuth callbacks, and settings pages.
---

# Attach Playwright CLI to an existing browser

Use the browser surface requested by the user and follow the host's browser tool rules. An extension pairing token belongs to the Playwright extension connection. For a fresh browser, use `playwright-cli open`.

## Attach and confirm the profile

1. Run `playwright-cli --help attach` and `playwright-cli list`. A named CLI session already attached to the requested profile can be reused. An empty CLI list says nothing about whether Chrome is open or signed in.
2. Run the attach command from a private working directory outside the project. The CLI can save snapshots and console logs in `.playwright-cli/` in its working directory. Supply the existing pairing token through the command environment. If the token is still needed, use the host's private secret input. Avoid printing it, saving it in a config file, or adding it to command arguments.

   ```sh
   PLAYWRIGHT_MCP_EXTENSION_TOKEN="$pairing_token" \
     playwright-cli attach --extension=chrome --session=browser-task
   playwright-cli -s=browser-task tab-list
   ```

   The installed CLI supported `attach --extension` even though `open --extension` was unsupported. Trust the installed command's help when versions differ. A new attached session can start at `about:blank` in the authenticated profile.
3. Confirm the active account before any account-scoped write. For GitHub, navigate the task tab to `https://github.com/settings/profile` and check the signed-in account against the supplied owner. Where available, compare `meta[name="user-login"]` to the expected login in the page and return only a boolean. Otherwise use the account menu. If sign-in, 2FA, or an account switch is needed, let the user complete it in the browser and then recheck identity.

## Work through the flow

- Use `playwright-cli -s=browser-task find 'Control label'` or a fresh `snapshot` to get refs. Prefer role and accessible-name locators when they are stable. If the control has a visible label without an accessible name, use the snapshot ref for that control. Refresh refs after navigation, a new snapshot, or a rerender that replaces the element.
- Fill the source app's form. Inspect the destination after a redirect or new tab. For a manifest or OAuth flow, verify the destination domain and the account named on the confirmation before committing the requested action.
- Verify the result at both ends. Check the destination setting after reload, then check the source app's persisted state or read-only API. For a localhost callback, preserve the source app's host and port throughout the flow.
- Capture only the evidence needed for the result. Callback URLs, device codes, browser storage, cookies, and raw network logs can contain credentials. Report only the resulting status or callback path without its query. Remove task-generated sensitive captures from the scratch directory.
- If the CLI attaches to the wrong profile, detach that named session and use the intended profile before retrying. Close task-created tabs or detach only the named session when done, subject to the user's request to keep it for the next step. Preserve other tabs, browser profiles, and sessions.

### Device authorization without leaking codes

- Confirm the signed-in account before using a device code. Use `tab-list`, select the intended tab, and take a fresh
  `snapshot` before interacting; navigation or a tab switch invalidates old element references.
- Treat device codes like credentials. Do not print them with `eval`, leave them in page snapshots, or paste them into
  chat. Keep the owner in the signed-in GitHub session and have them enter the code there. If the code would need to
  move between isolated sessions, stop and have the owner enter it directly; do not stage it in a terminal, process
  argument, or chat.
- After approval or denial, verify only the resulting status in the source app. Remove task-generated page and console
  captures that may contain codes or callback state. Close only the task-created tab or named session.

For the CIPool GitHub App flow and acceptance checks, read [CIPool operations](../cipool-ops/SKILL.md).
