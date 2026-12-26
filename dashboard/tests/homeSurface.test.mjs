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
  assert.match(homePage, /自动刷新已暂停/, "a stopped loop may not claim auto refresh");
  assert.match(
    homePage,
    /canRefresh && mode !== "stalled" \? "刷新" : "重试"/,
    "the button must say retry when it is the only way to recover",
  );
  assert.doesNotMatch(homePage, /shouldStopPolling\(/, "the loop is governed by the mode, not two stops");
});

test("every nav destination exists in the markup", () => {
  const ids = [...homePage.matchAll(/\{\s*id:\s*"(home-[a-z-]+)",\s*label:/g)].map((match) => match[1]);
  assert.ok(ids.length >= 4, `expected the nav section table, found ${ids.length} entries`);
  for (const id of ids) {
    assert.ok(homePage.includes(`id="${id}"`), `nav points at #${id} but nothing carries that id`);
  }
  assert.match(homePage, /aria-current=/, "the scroll-spy must expose the active section");
});

test("the product page presents general agent modes alongside coding", () => {
  assert.match(homePage, /id="home-agent-modes"/);
  assert.match(homePage, /AGENT_MODES/);
  assert.match(homePage, /一套系统，[\s\S]*连接每一层能力/);
  assert.match(homePage, /通用智能体基础设施/);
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
    /primaryIsDashboard \? "打开实时面板" : "查看执行闭环"/,
    "the inline dashboard link must stay conditional on the probe verdict",
  );
  const liveClaims = homePage.match(/"打开实时面板"/g) ?? [];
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
  assert.match(homePage, /showcaseMetrics\(workflow\.length\)/, "metrics follow the workflow array");
  assert.doesNotMatch(homePage, /countWord\(/, "the Chinese product page must not print English number words");
  assert.match(homePage, /chineseCount\(systemLayers\.length\)/, "the sentence follows the layer array");
  assert.match(
    homePage,
    /joinChinese\(systemLayers\.map\(\(layer\) => layer\.summary\)\)/,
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

test("the product page copy is consistently Chinese", () => {
  assert.match(homePage, /document\.documentElement\.lang = "zh-CN"/);
  for (const oldEnglishCopy of [
    "From intent to",
    "observable execution.",
    "Skip to content",
    "One system.",
    "Every layer connected.",
    "See every surface.",
    "Then watch it think.",
    "A visible path from",
    "Every step,",
    "Designed for the work",
    "Turn the next idea",
    "READY WHEN YOU ARE",
    "Open live dashboard",
    "Open operations dashboard",
    "refresh replay",
  ]) {
    assert.ok(!homePage.includes(oldEnglishCopy), `untranslated product-page copy: ${oldEnglishCopy}`);
  }
});
