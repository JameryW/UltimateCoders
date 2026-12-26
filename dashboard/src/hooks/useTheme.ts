import { useState, useEffect, useCallback } from "react";
import {
  applyDocumentTheme,
  loadThemePreference,
  saveThemePreference,
  type Theme,
} from "@/lib/themePreference";

export type { Theme } from "@/lib/themePreference";

/**
 * Dashboard theme hook — dark is the default for every first visit,
 * regardless of the operating system colour scheme. The explicit
 * `暗色 / 亮色` switch persists its choice in localStorage under
 * `uc_dashboard_theme`; storage failures fall back to dark.
 */
export function useTheme() {
  const [theme, setThemeState] = useState<Theme>(loadThemePreference);

  useEffect(() => {
    applyDocumentTheme(theme);
  }, [theme]);

  const setTheme = useCallback((next: Theme) => {
    saveThemePreference(next);
    setThemeState(next);
    applyDocumentTheme(next);
  }, []);

  const toggleTheme = useCallback(() => {
    setTheme(theme === "dark" ? "light" : "dark");
  }, [theme, setTheme]);

  return { theme, setTheme, toggleTheme };
}
