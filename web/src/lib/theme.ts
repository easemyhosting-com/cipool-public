export const THEME_STORAGE_KEY = "cipool.theme";

export function parseTheme(value: string | undefined): "system" | "light" | "dark" {
  return value === "light" || value === "dark" ? value : "system";
}

// Apply the saved choice before the static dashboard paints.
export const restoreThemeScript = `
  try {
    const theme = localStorage.getItem(${JSON.stringify(THEME_STORAGE_KEY)});
    if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;
  } catch {}
`;
