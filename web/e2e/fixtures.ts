// Shared test fixture: every page records its writes and fails the test if one lacks the X-CiPool header, if a
// page throws, or if the browser logs an error (a CSP violation shows up here too).
import { expect, test as base, type Locator, type Page, type Request } from "@playwright/test";

export const DRY_RUN = "Dry run: the controller records this, but starts no runners and changes nothing on GitHub.";

export const test = base.extend<{ guard: Request[] }>({
  guard: [
    async ({ page }, use) => {
      const writes: Request[] = [];
      const errors: string[] = [];
      page.on("request", (r) => {
        if (r.method() === "POST" && new URL(r.url()).pathname.startsWith("/api/")) writes.push(r);
      });
      page.on("pageerror", (e) => errors.push(e.message));
      page.on("console", (m) => {
        // Requests the controller refuses on purpose (a 400 the test expects) log as failed resources; ignore those.
        if (m.type() === "error" && !m.text().startsWith("Failed to load resource")) errors.push(m.text());
      });
      await use(writes);
      for (const w of writes) expect(w.headers()["x-cipool"], `${w.url()} sends X-CiPool`).toBe("1");
      expect(errors, "browser errors").toEqual([]);
    },
    { auto: true },
  ],
});

export { expect };

/** Wait for the screen's status line to report `text` (writes report there). */
export async function reported(page: Page, text: string | RegExp) {
  await expect(page.getByRole("main").getByRole("status").filter({ hasText: text })).toBeVisible();
}

/** A list row (`li`) by its heading. */
export const row = (page: Page, name: string, level = 2): Locator =>
  page.getByRole("listitem").filter({ has: page.getByRole("heading", { level, name, exact: true }) });

export async function noHorizontalScroll(page: Page) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow, "horizontal overflow in px").toBeLessThanOrEqual(0);
}

/** Open a folded `details` section by its summary text; leave it open if it already is. */
export async function unfold(scope: Locator, summary: string) {
  const details = scope.locator("details").filter({ has: scope.page().getByText(summary, { exact: true }) });
  if ((await details.getAttribute("open")) === null) await details.getByText(summary, { exact: true }).click();
}
