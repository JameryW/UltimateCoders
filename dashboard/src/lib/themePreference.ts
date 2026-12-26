/** Shared dark/light preference for the operations dashboard.
 *
 *  Dark is always the first-visit default, independent of the OS colour
 *  scheme. Only an explicit, valid browser choice switches the theme, and that
 *  choice is remembered under the existing `uc_dashboard_theme` key so
 *  existing light/dark preferences continue to work.
 */

export type Theme = "dark" | "light";

export const THEME_STORAGE_KEY = "uc_dashboard_theme";

type ThemeStorage = Pick<Storage, "getItem" | "setItem">;

/** Anything other than an explicit "light" choice starts in dark mode. */
export function parseStoredTheme(value: string | null | undefined): Theme {
  return value === "light" ? "light" : "dark";
}

/** Read the browser preference, failing safe to dark when storage is blocked. */
export function loadThemePreference(storage?: ThemeStorage | null): Theme {
  try {
    const target = storage === undefined ? window.localStorage : storage;
    return parseStoredTheme(target?.getItem(THEME_STORAGE_KEY));
  } catch {
    return "dark";
  }
}

/** Persist the chosen theme; storage failures never block this session. */
export function saveThemePreference(theme: Theme, storage?: ThemeStorage | null): void {
  try {
    const target = storage === undefined ? window.localStorage : storage;
    target?.setItem(THEME_STORAGE_KEY, theme);
  } catch {
    /* private mode / blocked storage: keep the in-memory theme */
  }
}

/** Apply the theme before paint (bootstrap) and on every explicit choice. */
export function applyDocumentTheme(theme: Theme): void {
  if (typeof document === "undefined") return;
  document.documentElement.setAttribute("data-theme", theme);
  document.documentElement.style.colorScheme = theme;
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", theme === "light" ? "#eef3f3" : "#0b1218");
}
