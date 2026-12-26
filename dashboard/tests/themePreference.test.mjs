import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";
import {
  THEME_STORAGE_KEY,
  loadThemePreference,
  parseStoredTheme,
  saveThemePreference,
} from "../src/lib/themePreference.ts";

function memoryStorage(initial = null) {
  let value = initial;
  return {
    getItem(key) {
      return key === THEME_STORAGE_KEY ? value : null;
    },
    setItem(key, next) {
      if (key === THEME_STORAGE_KEY) value = next;
    },
  };
}

test("dashboard theme defaults to dark with no stored or valid choice", () => {
  assert.equal(THEME_STORAGE_KEY, "uc_dashboard_theme");
  assert.equal(parseStoredTheme(null), "dark");
  assert.equal(parseStoredTheme(undefined), "dark");
  assert.equal(parseStoredTheme("dark"), "dark");
  assert.equal(parseStoredTheme("sepia"), "dark");
  assert.equal(parseStoredTheme("light"), "light");
  assert.equal(loadThemePreference(memoryStorage(null)), "dark");
  assert.equal(loadThemePreference(memoryStorage("light")), "light");
  assert.equal(loadThemePreference(memoryStorage("dark")), "dark");
});

test("theme persistence survives blocked storage and saves explicit choices", () => {
  const broken = {
    getItem() { throw new Error("storage disabled"); },
    setItem() { throw new Error("storage disabled"); },
  };
  assert.equal(loadThemePreference(broken), "dark");
  assert.doesNotThrow(() => saveThemePreference("light", broken));
  assert.doesNotThrow(() => loadThemePreference(null));

  const storage = memoryStorage(null);
  saveThemePreference("light", storage);
  assert.equal(storage.getItem(THEME_STORAGE_KEY), "light");
  assert.equal(loadThemePreference(storage), "light");
  saveThemePreference("dark", storage);
  assert.equal(loadThemePreference(storage), "dark");
});

test("bootstrap and dashboard expose an explicit dark/light switch, not OS-driven default", () => {
  const read = (relative) => readFileSync(new URL(relative, import.meta.url), "utf8");
  const main = read("../src/main.tsx");
  const hook = read("../src/hooks/useTheme.ts");
  const view = read("../src/components/terminal/TerminalDashboard.tsx");
  const html = read("../index.html");
  const css = read("../src/styles/dashboardPolish.css");
  const baseCss = read("../src/index.css");

  assert.match(html, /<html[^>]*data-theme="dark"/);
  assert.match(main, /applyDocumentTheme\(loadThemePreference\(\)\)/);
  assert.doesNotMatch(main, /prefers-color-scheme/);
  assert.doesNotMatch(hook, /prefers-color-scheme/);
  assert.match(view, /className="terminal-theme-switch" role="group" aria-label="界面主题"/);
  assert.match(view, /aria-pressed=\{theme === "dark"\}/);
  assert.match(view, /aria-pressed=\{theme === "light"\}/);
  assert.match(view, /onClick=\{\(\) => chooseTheme\("dark"\)\}[^>]*title="暗色主题"/);
  assert.match(view, /onClick=\{\(\) => chooseTheme\("light"\)\}[^>]*title="亮色主题"/);
  assert.doesNotMatch(view, /className="terminal-theme-toggle"/);
  assert.match(css, /\.terminal-app \.terminal-theme-switch\s*\{/);
  assert.match(css, /\.terminal-app \.terminal-theme-option\.is-active\s*\{/);
  assert.match(css, /@media \(max-width: 620px\)[\s\S]*?\.terminal-app \.terminal-theme-switch\s*\{/);
  // Offline brand text stays amber in light mode instead of painting the
  // online gradient behind non-transparent text.
  assert.match(baseCss, /\.terminal-app\[data-theme="light"\] \.terminal-brand:not\(\.offline\) strong/);
});
