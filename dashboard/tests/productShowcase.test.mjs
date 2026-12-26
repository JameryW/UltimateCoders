import assert from "node:assert/strict";
import { existsSync, readFileSync, statSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { PRODUCT_SCREENSHOTS, wrapShowcaseIndex } from "../src/lib/productShowcase.ts";
import { PRODUCT_PAGE_COPY } from "../src/lib/productPageCopy.ts";

const here = dirname(fileURLToPath(import.meta.url));
const dashboardRoot = join(here, "..");
const publicRoot = join(dashboardRoot, "public");

test("the product tour carries every feature capture and its optimized assets", () => {
  const ids = PRODUCT_SCREENSHOTS.map((shot) => shot.id);
  assert.deepEqual(ids, [
    "realtime-click",
    "realtime-guard",
    "operator-login",
    "login-feedback",
    "command-center",
  ]);
  assert.equal(new Set(ids).size, ids.length);
  assert.equal(new Set(PRODUCT_SCREENSHOTS.map((shot) => shot.src)).size, PRODUCT_SCREENSHOTS.length);
  assert.equal(new Set(PRODUCT_SCREENSHOTS.map((shot) => shot.thumb)).size, PRODUCT_SCREENSHOTS.length);

  for (const shot of PRODUCT_SCREENSHOTS) {
    assert.ok(shot.title.length >= 4, `${shot.id} needs a title`);
    assert.ok(shot.subtitle.length >= 8, `${shot.id} needs a subtitle`);
    assert.ok(shot.description.length >= 30, `${shot.id} needs an operator-facing description`);
    assert.ok(shot.alt.length >= 18, `${shot.id} needs descriptive alt text`);
    assert.ok(shot.points.length >= 2, `${shot.id} should list feature highlights`);
    assert.ok(shot.tag.length >= 5, `${shot.id} needs a category tag`);

    for (const asset of [shot.src, shot.thumb]) {
      assert.match(asset, /^\/showcase\/[a-z0-9-]+\.webp$/);
      const file = join(publicRoot, asset.replace(/^\//, ""));
      assert.ok(existsSync(file), `missing gallery asset: ${asset}`);
      assert.ok(statSync(file).size > 2_000, `${asset} looks empty`);
      assert.ok(statSync(file).size < 220_000, `${asset} should stay optimized for the product page`);
    }
  }
});

test("each capture describes a distinct real product capability", () => {
  const tags = PRODUCT_SCREENSHOTS.map((shot) => shot.tag);
  assert.deepEqual(tags, ["实时决策 · 定位", "实时决策 · 安全", "访问控制 · 登录", "访问控制 · 校验", "指挥中心 · 概览"]);
  for (const shot of PRODUCT_SCREENSHOTS) {
    assert.doesNotMatch(shot.description, /UcStudio-2026|lorem|placeholder/i, `${shot.id} must not carry demo-only credentials or filler`);
    for (const text of [shot.tag, shot.title, shot.subtitle, shot.description, shot.alt, ...shot.points]) {
      assert.match(text, /[\u3400-\u9fff]/, `${shot.id} has an untranslated label: ${text}`);
    }
  }
});

test("every capture and gallery control is available in Chinese and English", () => {
  const { zh, en } = PRODUCT_PAGE_COPY;
  assert.deepEqual(Object.keys(zh.tourScreenshotCopy), PRODUCT_SCREENSHOTS.map((shot) => shot.id));
  assert.deepEqual(Object.keys(en.tourScreenshotCopy), PRODUCT_SCREENSHOTS.map((shot) => shot.id));
  const cjk = /[\u3400-\u9fff]/;
  for (const shot of PRODUCT_SCREENSHOTS) {
    for (const language of ["zh", "en"]) {
      const localized = PRODUCT_PAGE_COPY[language].tourScreenshotCopy[shot.id];
      assert.ok(localized.title.length >= 4, `${language}/${shot.id} needs a title`);
      assert.ok(localized.description.length >= 30, `${language}/${shot.id} needs a description`);
      assert.ok(localized.points.length >= 2, `${language}/${shot.id} needs highlights`);
      assert.ok(localized.alt.length >= 18, `${language}/${shot.id} needs localized alt text`);
      if (language === "zh") assert.match(localized.alt, cjk, `Chinese gallery ${shot.id} needs Chinese alt text`);
    }
    for (const field of ["tag", "title", "subtitle", "description", "alt"]) {
      const english = en.tourScreenshotCopy[shot.id][field];
      assert.doesNotMatch(english, cjk, `English gallery ${shot.id}.${field} leaks Chinese`);
      assert.notEqual(english, zh.tourScreenshotCopy[shot.id][field], `English gallery ${shot.id}.${field} was not translated`);
    }
    for (const point of en.tourScreenshotCopy[shot.id].points) {
      assert.doesNotMatch(point, cjk, `English gallery ${shot.id} highlight leaks Chinese`);
    }
  }
  assert.equal(zh.tour.railTitle, "全部截图");
  assert.equal(en.tour.railTitle, "All screens");
  assert.equal(en.tour.railCountSuffix, " captures · real interfaces");
  assert.equal(en.showcase.metaCountSuffix, " feature screenshots");
});

test("gallery navigation wraps in both directions", () => {
  const last = PRODUCT_SCREENSHOTS.length - 1;
  assert.equal(wrapShowcaseIndex(0, 1), 1);
  assert.equal(wrapShowcaseIndex(last, 1), 0);
  assert.equal(wrapShowcaseIndex(0, -1), last);
  assert.equal(wrapShowcaseIndex(2, -1), 1);
  assert.equal(wrapShowcaseIndex(2, PRODUCT_SCREENSHOTS.length), 2);
});

test("the product page mounts the tour and keeps every destination addressable", () => {
  const homePage = readFileSync(join(dashboardRoot, "src", "pages", "HomePage.tsx"), "utf8");
  const homeCss = readFileSync(join(dashboardRoot, "src", "styles", "homeRedesign.css"), "utf8");
  const tourCss = readFileSync(join(dashboardRoot, "src", "styles", "productTour.css"), "utf8");
  const tour = readFileSync(join(dashboardRoot, "src", "components", "home", "ProductTour.tsx"), "utf8");
  assert.match(homePage, /import \{ ProductTour \} from "@\/components\/home\/ProductTour"/);
  assert.match(homePage, /<ProductTour language=\{language\} \/>/);
  assert.match(homePage, /import "\.\.\/styles\/homeRedesign\.css"/);
  assert.match(homePage, /id="home-showcase"/);
  assert.equal(PRODUCT_PAGE_COPY.zh.navLabels[1], "产品实景");
  assert.equal(PRODUCT_PAGE_COPY.en.navLabels[1], "Product tour");
  assert.match(homePage, /\{PRODUCT_SCREENSHOTS\.length\}\{copy\.showcase\.metaCountSuffix\}/, "gallery count must be derived from data");
  assert.match(tour, /PRODUCT_PAGE_COPY\[language\]\.tourScreenshotCopy/);
  assert.match(tour, /pt-lang-\$\{language\}/);
  assert.match(tour, /labels\.railTitle/);
  assert.match(homeCss, /\.home-page \.home-agent-mode-grid \{[\s\S]*?grid-template-columns: repeat\(4, minmax\(0, 1fr\)\)/);
  assert.match(tourCss, /\.pt-rail \{[\s\S]*?flex: 1 1 auto/);
  assert.match(tourCss, /prefers-reduced-motion: reduce/);
});
