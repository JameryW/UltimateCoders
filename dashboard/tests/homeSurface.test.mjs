/**
 * Structural guards for the deployed showcase page.
 *
 * The bug this file exists for: `dashboard/src/index.css` pinned the document
 * with `body { overflow: hidden }`. <html> is `overflow: visible`, so body's
 * value propagates to the viewport and the ~3700px product overview could not be
 * scrolled by wheel or touch on https://agents.jameryw.dev (measured with CDP wheel
 * events: scrollY stayed 0). The page also mounted `useGrpcWeb` unconditionally,
 * so the static showcase retried a Gateway stream that does not exist there.
 *
 * These assertions read the sources rather than a browser so they run in the
 * normal `node --test` job and fail the moment either regression returns.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import {
  PRODUCT_LANGUAGE_STORAGE_KEY,
  PRODUCT_PAGE_COPY,
  persistProductLanguage,
  readStoredProductLanguage,
  systemMapLayerCount,
  systemMapSentence,
} from "../src/lib/productPageCopy.ts";

const here = dirname(fileURLToPath(import.meta.url));
const css = readFileSync(join(here, "..", "src", "index.css"), "utf8");
const homePage = readFileSync(join(here, "..", "src", "pages", "HomePage.tsx"), "utf8");

/** Body of the first rule whose selector list is exactly `selector`. */
function ruleBody(source, selector) {
  const marker = `${selector} {`;
  const start = source.indexOf(`\n${marker}`);
  assert.notEqual(start, -1, `missing rule: ${selector}`);
  const open = source.indexOf("{", start);
  let depth = 0;
  for (let index = open; index < source.length; index += 1) {
    const char = source[index];
    if (char === "{") depth += 1;
    else if (char === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(open + 1, index);
    }
  }
  throw new Error(`unterminated rule: ${selector}`);
}

test("the document is scrollable: body must not pin the viewport", () => {
  const body = ruleBody(css, "body");
  assert.match(body, /margin: 0/, "matched the wrong rule");
  assert.doesNotMatch(body, /overflow:\s*hidden/, "body must not pin the viewport (breaks wheel/touch scrolling)");
  assert.doesNotMatch(body, /overflow-y:\s*hidden/, "body must not pin the viewport vertically");
  assert.match(body, /overflow-x:\s*hidden/, "sideways overflow should still be clamped");
});

test("the operations shell still pins the document for itself", () => {
  const shell = ruleBody(css, "body:has(.terminal-app)");
  assert.match(shell, /overflow:\s*hidden/, "the terminal shell relies on a pinned document");
});

test(".home-page scrolls with the document instead of trying to be the scroller", () => {
  const page = ruleBody(css, ".home-page");
  assert.doesNotMatch(page, /overflow-y:\s*auto/, "a content-sized element cannot be its own scroller");
  assert.doesNotMatch(page, /overflow:\s*hidden/, "overflow: hidden would clip the sticky header");
  assert.match(page, /overflow-x:\s*clip/, "clip keeps the glows in without creating a scroll container");
  assert.match(page, /min-height:\s*100dvh/, "mobile browsers need the dynamic viewport unit");
});

test("smooth scrolling is declared on the element that actually scrolls", () => {
  const page = ruleBody(css, ".home-page");
  assert.doesNotMatch(page, /scroll-behavior/, "scroll-behavior on a non-scrolling element does nothing");
  const html = ruleBody(css, "html:has(.home-page)");
  assert.match(html, /scroll-behavior:\s*smooth/);
});

test("the sticky showcase header, progress bar and skip link exist", () => {
  const topbar = ruleBody(css, ".home-topbar");
  assert.match(topbar, /position:\s*sticky/);
  assert.match(topbar, /top:\s*0/);
  assert.match(ruleBody(css, ".home-scroll-progress"), /transform:\s*scaleX\(0\)/);
  assert.match(ruleBody(css, ".home-skip-link"), /position:\s*fixed/);
  // Anchored sections must clear the sticky header.
  const section = ruleBody(css, ".home-section");
  const margin = /scroll-margin-top:\s*(\d+)px/.exec(section);
  assert.ok(margin, "sections need a scroll-margin-top");
  assert.ok(Number(margin[1]) >= 64, `scroll-margin-top ${margin[1]}px is smaller than the header`);
});

test("the phone nav no longer hides links with nth-child arithmetic", () => {
  assert.ok(
    !css.includes(".home-nav-link:not(:last-child)"),
    "the old rule silently hid the wrong link as soon as one was added",
  );
  assert.ok(!css.includes(".home-nav-link:nth-last-child("), "same fragile pattern");
});

test("the overview never opens a Gateway stream before probing one exists", () => {
  assert.doesNotMatch(
    homePage,
    /useGrpcWeb\(\{\s*enabled:\s*true/,
    "the showcase may be static; gate the hook on the probe verdict",
  );
  assert.match(homePage, /enabled:\s*probe === "reachable"/);
  assert.match(homePage, /from "@\/lib\/homeRuntime"/);
  assert.match(homePage, /probeGateway\(/, "the probe is the only way to enable live traffic");
  assert.match(homePage, /pollingActive\(mode\)/, "the poll loop must key on the mode");
  assert.match(homePage, /\[mode, refreshRuntime\]/, "the loop must restart when the mode recovers");
  assert.match(homePage, /nextPollDelay\(/);
});

test("the card stops claiming a transport that stopped answering", () => {
  // A stalled Gateway used to keep the SYNCING badge forever with no poll loop
  // running; the page has to say so and offer the retry that revives the loop.
  assert.match(homePage, /mode === "stalled"/, "the card must render the stalled verdict");
  assert.match(homePage, /copy\.runtime\.pausedNote/, "a stopped loop may not claim auto refresh");
  assert.equal(PRODUCT_PAGE_COPY.zh.runtime.pausedNote, "自动刷新已暂停");
  assert.equal(PRODUCT_PAGE_COPY.en.runtime.pausedNote, "auto refresh paused");
  assert.match(
    homePage,
    /canRefresh && mode !== "stalled" \? copy\.runtime\.refresh : copy\.runtime\.retry/,
    "the button must say retry when it is the only way to recover",
  );
  assert.doesNotMatch(homePage, /shouldStopPolling\(/, "the loop is governed by the mode, not two stops");
});

test("every nav destination exists in the markup", () => {
  const table = homePage.match(/const NAV_SECTION_IDS = \[([\s\S]*?)\] as const;/)?.[1] ?? "";
  const ids = [...table.matchAll(/"(home-[a-z-]+)"/g)].map((match) => match[1]);
  assert.ok(ids.length >= 4, `expected the nav section table, found ${ids.length} entries`);
  assert.equal(ids.length, PRODUCT_PAGE_COPY.zh.navLabels.length);
  assert.equal(ids.length, PRODUCT_PAGE_COPY.en.navLabels.length);
  for (const id of ids) {
    assert.ok(homePage.includes(`id="${id}"`), `nav points at #${id} but nothing carries that id`);
  }
  assert.match(homePage, /aria-current=/, "the scroll-spy must expose the active section");
});

test("the product page presents general agent modes alongside coding", () => {
  assert.match(homePage, /id="home-agent-modes"/);
  assert.match(homePage, /AGENT_MODES/);
  assert.match(homePage, /copy\.capabilities\.paragraph/);
  assert.equal(PRODUCT_PAGE_COPY.zh.capabilities.line1, "一套系统，");
  assert.equal(PRODUCT_PAGE_COPY.zh.capabilities.line2, "连接每一层能力。");
  assert.match(PRODUCT_PAGE_COPY.zh.capabilities.paragraph, /通用智能体基础设施/);
  assert.equal(PRODUCT_PAGE_COPY.en.capabilities.line1, "One system.");
  assert.equal(PRODUCT_PAGE_COPY.en.capabilities.line2, "Every layer connected.");
});

test("the skip link and its target exist", () => {
  assert.match(homePage, /className="home-skip-link"/);
  assert.match(homePage, /href="#home-content"/);
  assert.match(homePage, /id="home-content"/);
});

test("the page never claims a live dashboard the host may not have", () => {
  // The static showcase used to end with "real Gateway connection · live task
  // events" and a primary button straight into a shell that can only be OFFLINE.
  assert.ok(
    !homePage.includes("real Gateway connection"),
    "that claim is false on a static host; the CTA note comes from the probe verdict",
  );
  assert.match(homePage, /showcasePrimaryCta/, "the CTA must be derived from the runtime mode");
  assert.match(homePage, /href=\{primaryCta\.href\}/, "both CTAs must use the derived destination");
  assert.match(homePage, /\{primaryCta\.note\}/, "the CTA note must be the derived explanation");
  assert.match(
    homePage,
    /primaryIsDashboard \? copy\.scenarios\.inlineDashboard : copy\.scenarios\.inlineWorkflow/,
    "the inline dashboard link must stay conditional on the probe verdict",
  );
  assert.equal(PRODUCT_PAGE_COPY.zh.scenarios.inlineDashboard, "打开实时面板");
  assert.equal(PRODUCT_PAGE_COPY.en.scenarios.inlineDashboard, "Open live dashboard");
  const liveClaims = homePage.match(/copy\.scenarios\.inlineDashboard/g) ?? [];
  assert.equal(
    liveClaims.length,
    1,
    "the claim may exist only inside the conditional, never as a second bare occurrence",
  );
});

test("every number and count the page prints is derived from the arrays", () => {
  // The arrays used to carry their own copy of the position (`index: "01"`,
  // `step: "01"`), the metric row hardcoded `<strong>05</strong>`, and the system
  // map heading hardcoded "Five layers." plus a hand-written list of the five
  // boundaries. Inserting a card would have left all of it lying.
  assert.doesNotMatch(homePage, /index: "0\d"/, "no hand-written card ordinal");
  assert.doesNotMatch(homePage, /step: "0\d"/, "no hand-written workflow ordinal");
  assert.doesNotMatch(homePage, /<strong>\d\d<\/strong>/, "no hardcoded summary number");
  assert.doesNotMatch(homePage, /Five layers\./, "the layer count must be spelled from the array");
  assert.doesNotMatch(homePage, /五个面板对应真实边界/, "the list must be joined from the data");
  assert.match(homePage, /showcaseMetrics\(workflow\.length, language\)/, "metrics follow the workflow array");
  assert.match(homePage, /systemMapLayerCount\(language, systemLayers\.length\)/, "the heading follows the layer array in both languages");
  assert.match(
    homePage,
    /systemMapSentence\(language, systemLayers\.map\(\(layer\) => layer\.summary\)\)/,
    "the boundary list is the layers' own summaries",
  );
  assert.ok(
    (homePage.match(/padOrdinal\(/g) ?? []).length >= 3,
    "capability, layer and workflow markers all derive their ordinal",
  );
  assert.match(homePage, /key=\{capability\.title\}/);
  assert.match(homePage, /key=\{layer\.title\}/);
  assert.match(homePage, /key=\{item\.title\}/);
});

test("the product page ships complete Chinese and English copy, defaulting to Chinese", () => {
  const { zh, en } = PRODUCT_PAGE_COPY;
  assert.equal(PRODUCT_LANGUAGE_STORAGE_KEY, "uc_product_language");
  assert.equal(readStoredProductLanguage(), "zh");
  assert.match(homePage, /document\.documentElement\.lang = language === "en" \? "en" : "zh-CN"/);
  assert.match(homePage, /aria-pressed=\{language === code\}/);
  assert.match(homePage, /persistProductLanguage\(nextLanguage\)/);
  assert.deepEqual(Object.keys(zh).sort(), Object.keys(en).sort());
  const shape = (value) => {
    if (Array.isArray(value)) return value.map(shape);
    if (value && typeof value === "object") {
      return Object.fromEntries(Object.keys(value).sort().map((key) => [key, shape(value[key])]));
    }
    return typeof value;
  };
  assert.deepEqual(shape(en), shape(zh), "both languages must carry the same copy shape");
  assert.match(zh.hero.line1, /从意图到/);
  assert.equal(en.hero.line1, "From intent to");
  assert.equal(en.hero.line2, "observable execution.");
  assert.equal(en.footer.left, "ULTIMATEAGENTS / PRODUCT OVERVIEW");
  assert.equal(en.capabilities.cards.length, zh.capabilities.cards.length);
  assert.equal(en.replay.status.completed, "Completed");
  assert.equal(zh.replay.status.completed, "已完成");
  assert.equal(en.navLabels[1], "Product tour");
  assert.equal(zh.navLabels[1], "产品实景");
  // English copy is genuinely English: only the explicit "中文" language-option label is CJK.
  const cjk = /[\u3400-\u9fff]/;
  const walk = (value, path) => {
    if (typeof value === "string") {
      if (path !== "languageZh" && !path.endsWith(".languageZh")) assert.doesNotMatch(value, cjk, `English copy leaks Chinese at ${path}: ${value}`);
    } else if (Array.isArray(value)) value.forEach((item, index) => walk(item, `${path}[${index}]`));
    else if (value && typeof value === "object") for (const [key, item] of Object.entries(value)) walk(item, path ? `${path}.${key}` : key);
  };
  walk(en, "");
  // English and Chinese must not silently collapse to the same marketing copy.
  assert.notEqual(en.hero.lede, zh.hero.lede);
  assert.notEqual(en.scenarios.items[0].detail, zh.scenarios.items[0].detail);
  assert.equal(systemMapSentence("zh", zh.systemMap.layers.map((layer) => layer.summary)), "五层能力对应真实边界：入口、控制、执行、上下文和事件。");
  assert.equal(systemMapSentence("en", en.systemMap.layers.map((layer) => layer.summary)), "Five layers map to real boundaries: Web interface, control plane, execution plane, knowledge plane and event plane.");
  assert.equal(systemMapLayerCount("zh", 5), "五");
  assert.equal(systemMapLayerCount("en", 5), "Five");
});

test("language persistence survives storage failures and keeps only supported values", () => {
  const original = globalThis.localStorage;
  const store = new Map();
  globalThis.localStorage = {
    getItem: (key) => store.get(key) ?? null,
    setItem: (key, value) => store.set(key, value),
    removeItem: (key) => store.delete(key),
  };
  try {
    assert.equal(readStoredProductLanguage(), "zh");
    persistProductLanguage("en");
    assert.equal(readStoredProductLanguage(), "en");
    assert.equal(store.get(PRODUCT_LANGUAGE_STORAGE_KEY), "en");
    store.set(PRODUCT_LANGUAGE_STORAGE_KEY, "fr");
    assert.equal(readStoredProductLanguage(), "zh");
  } finally {
    globalThis.localStorage = original;
  }
});
