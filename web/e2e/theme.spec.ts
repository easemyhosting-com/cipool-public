import { expect, noHorizontalScroll, test } from "./fixtures";

test("theme choices stay reachable and persist on a short desktop viewport", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 470 });
  await page.emulateMedia({ colorScheme: "light" });
  await page.goto("/");
  await page.addStyleTag({ content: "html { font-size: 20px; }" });

  const sidebar = page.getByRole("complementary");
  const theme = sidebar.getByRole("group", { name: "Theme" });
  const html = page.locator("html");
  const dark = theme.getByRole("radio", { name: "Dark" });
  const light = theme.getByRole("radio", { name: "Light" });
  const system = theme.getByRole("radio", { name: "System" });
  const systemLabel = theme.getByText("System", { exact: true });

  await expect(system).toBeChecked();
  await systemLabel.scrollIntoViewIfNeeded();
  await expect(systemLabel).toBeInViewport({ ratio: 1 });
  expect(await sidebar.evaluate((element) => element.scrollTop)).toBeGreaterThan(0);
  await noHorizontalScroll(page);

  await theme.getByText("Dark", { exact: true }).click();
  await expect(html).toHaveCSS("background-color", "rgb(14, 22, 33)");
  await page.reload();
  await expect(dark).toBeChecked();
  await expect(html).toHaveCSS("background-color", "rgb(14, 22, 33)");

  await dark.press("ArrowLeft");
  await expect(light).toBeChecked();
  await page.emulateMedia({ colorScheme: "dark" });
  await expect(html).toHaveCSS("background-color", "rgb(241, 244, 248)");

  await systemLabel.click();
  await expect(system).toBeChecked();
  await expect(html).toHaveCSS("background-color", "rgb(14, 22, 33)");
  await page.emulateMedia({ colorScheme: "light" });
  await expect(html).toHaveCSS("background-color", "rgb(241, 244, 248)");
});
