import assert from "node:assert/strict";
import { test } from "node:test";

import {
  DASHBOARD_HREF,
  HOME_DOCUMENT_TITLE,
  RUNTIME_MAX_FAILURES,
  RUNTIME_POLL_INTERVAL_MS,
  RUNTIME_RETRY_BASE_MS,
  RUNTIME_RETRY_MAX_MS,
  WORKFLOW_HREF,
  chineseCount,
  classifyProbeResponse,
  countWord,
  formatSyncAge,
  homeDocumentTitle,
  joinChinese,
  nextPollDelay,
  padOrdinal,
  pollingActive,
  probeGateway,
  runtimeBadge,
  runtimeStatusLabel,
  showcaseMetrics,
  showcasePrimaryCta,
  showcaseRuntimeMode,
  shouldStopPolling,
  transportLabel,
} from "../src/lib/homeRuntime.ts";

test("only a 2xx JSON answer proves the Gateway is behind this host", () => {
  // The showcase may be published on a static host, where a SPA fallback answers
  // /dashboard/api/health with 200 text/html and a missing upstream answers 502.
  assert.equal(classifyProbeResponse(200, "application/json"), "reachable");
  assert.equal(classifyProbeResponse(200, "application/json; charset=utf-8"), "reachable");
  assert.equal(classifyProbeResponse(204, "application/json"), "reachable");
  assert.equal(classifyProbeResponse(200, "text/html"), "absent");
  assert.equal(classifyProbeResponse(200, null), "absent");
  assert.equal(classifyProbeResponse(502, "text/html"), "absent");
  assert.equal(classifyProbeResponse(401, "application/json"), "absent");
  assert.equal(classifyProbeResponse(0, null), "absent");
});

test("the runtime probe sends the stored bearer token once the dashboard is gated", async () => {
  const calls = [];
  const fetchImpl = async (path, init) => {
    calls.push({ path, init });
    return new Response("{}", { status: 200, headers: { "content-type": "application/json" } });
  };

  assert.equal(await probeGateway(fetchImpl, undefined, "s3cret"), "reachable");
  assert.equal(calls[0].path, "/dashboard/api/health");
  assert.equal(calls[0].init.headers.authorization, "Bearer s3cret");

  await probeGateway(fetchImpl, undefined, null);
  assert.equal(calls[1].init.headers.authorization, undefined);
});

test("the runtime card can only claim LIVE when the transport is up and nothing fails", () => {
  const cases = [
    // probe, connected, failures, mode
    ["probing", false, 0, "checking"],
    ["probing", true, 0, "checking"],
    ["absent", false, 0, "preview"],
    ["absent", true, 0, "preview"],
    ["reachable", true, 0, "live"],
    ["reachable", false, 0, "connecting"],
    ["reachable", true, 1, "connecting"],
    ["reachable", true, RUNTIME_MAX_FAILURES - 1, "connecting"],
    // The poll budget is spent and the loop stops: the card must stop saying
    // SYNCING, and it must not go back to claiming a connection.
    ["reachable", true, RUNTIME_MAX_FAILURES, "stalled"],
    ["reachable", false, RUNTIME_MAX_FAILURES, "stalled"],
    ["reachable", false, RUNTIME_MAX_FAILURES + 4, "stalled"],
  ];
  for (const [probe, connected, consecutiveFailures, expected] of cases) {
    assert.equal(
      showcaseRuntimeMode({ probe, connected, consecutiveFailures }),
      expected,
      `probe=${probe} connected=${connected} failures=${consecutiveFailures}`,
    );
  }
});

test("LIVE is unreachable without a connected transport", () => {
  for (const probe of ["probing", "absent", "reachable"]) {
    for (let failures = 0; failures <= RUNTIME_MAX_FAILURES + 1; failures += 1) {
      const mode = showcaseRuntimeMode({ probe, connected: false, consecutiveFailures: failures });
      assert.notEqual(mode, "live", `probe=${probe} failures=${failures}`);
    }
  }
});

test("every runtime mode has a distinct badge and a non-empty status label", () => {
  const modes = ["checking", "connecting", "live", "stalled", "preview"];
  const badges = modes.map((mode) => runtimeBadge(mode));
  const labels = modes.map((mode) => runtimeStatusLabel(mode));
  assert.equal(new Set(badges).size, modes.length, "badges must be distinguishable");
  assert.equal(new Set(labels).size, modes.length, "status labels must be distinguishable");
  for (const badge of badges) assert.equal(typeof badge, "string");
  for (const label of labels) assert.ok(label.length > 4, `label too short: ${label}`);
  // A preview must not claim a connection.
  assert.match(runtimeStatusLabel("preview"), /静态预览/);
  // A stalled Gateway is its own verdict, not "SYNCING" forever.
  assert.equal(runtimeBadge("stalled"), "离线");
  assert.match(runtimeStatusLabel("stalled"), /停止响应/);
  assert.doesNotMatch(runtimeStatusLabel("stalled"), /正在连接/);
});

test("the poll loop runs only in the modes that claim a transport", () => {
  assert.equal(pollingActive("live"), true);
  assert.equal(pollingActive("connecting"), true);
  assert.equal(pollingActive("stalled"), false);
  assert.equal(pollingActive("preview"), false);
  assert.equal(pollingActive("checking"), false);

  // Recovery path: the same host that went stalled comes back. The mode is the
  // only thing the loop keys on, so a successful retry must return to a polling
  // mode without any extra flag.
  const stalled = showcaseRuntimeMode({
    probe: "reachable",
    connected: true,
    consecutiveFailures: RUNTIME_MAX_FAILURES,
  });
  const recovered = showcaseRuntimeMode({ probe: "reachable", connected: true, consecutiveFailures: 0 });
  assert.equal(stalled, "stalled");
  assert.equal(recovered, "live");
  assert.equal(pollingActive(stalled), false);
  assert.equal(pollingActive(recovered), true);
});

test("every transport state has a label", () => {
  for (const state of ["connected", "connecting", "reconnecting", "error", "disconnected"]) {
    assert.match(transportLabel(state), /网关/);
  }
});

test("poll cadence backs off on failures and stops instead of retrying forever", () => {
  assert.equal(nextPollDelay(0), RUNTIME_POLL_INTERVAL_MS);
  assert.equal(nextPollDelay(-1), RUNTIME_POLL_INTERVAL_MS);
  assert.equal(nextPollDelay(1), RUNTIME_RETRY_BASE_MS);
  assert.equal(nextPollDelay(2), RUNTIME_RETRY_BASE_MS * 2);
  let previous = 0;
  for (let failures = 1; failures <= 12; failures += 1) {
    const delay = nextPollDelay(failures);
    assert.ok(delay > 0, `delay must stay positive at ${failures}`);
    assert.ok(delay >= previous, `delay must not shrink at ${failures}`);
    assert.ok(delay <= RUNTIME_RETRY_MAX_MS, `delay must respect the ceiling at ${failures}`);
    previous = delay;
  }
  assert.equal(nextPollDelay(12), RUNTIME_RETRY_MAX_MS);
});

test("polling stops at the failure threshold, never before it", () => {
  for (let failures = 0; failures < RUNTIME_MAX_FAILURES; failures += 1) {
    assert.equal(shouldStopPolling(failures), false, `must keep polling at ${failures}`);
  }
  for (const failures of [RUNTIME_MAX_FAILURES, RUNTIME_MAX_FAILURES + 1, 50]) {
    assert.equal(shouldStopPolling(failures), true, `must stop at ${failures}`);
  }
});

test("sync age is human readable and survives a backwards clock", () => {
  const now = 1_700_000_000_000;
  assert.equal(formatSyncAge(null, now), "等待首次同步");
  assert.equal(formatSyncAge(now, now), "刚刚");
  assert.equal(formatSyncAge(now - 3_000, now), "刚刚");
  assert.equal(formatSyncAge(now + 5_000, now), "刚刚", "future timestamp clamps");
  assert.equal(formatSyncAge(now - 12_000, now), "12 秒前");
  assert.equal(formatSyncAge(now - 59_000, now), "59 秒前");
  assert.equal(formatSyncAge(now - 65_000, now), "1 分钟前");
  assert.equal(formatSyncAge(now - 3_700_000, now), "1 小时前");
});

test("the overview owns the document title while it is mounted", () => {
  assert.match(HOME_DOCUMENT_TITLE, /UltimateAgents/);
  assert.match(HOME_DOCUMENT_TITLE, /通用智能体运行时/);
  assert.notEqual(HOME_DOCUMENT_TITLE, "UltimateAgents Dashboard", "that title names the operations shell");
});

test("the primary action never promises a dashboard this host cannot serve", () => {
  // Only a reachable Gateway (probe `reachable` -> live/connecting) may advertise
  // /dashboard: on the static showcase that route renders a shell pinned at
  // OFFLINE, so the CTA sends the visitor to the execution loop instead.
  for (const mode of ["live", "connecting"]) {
    const cta = showcasePrimaryCta(mode);
    assert.equal(cta.href, DASHBOARD_HREF, `${mode} must open the dashboard`);
    assert.match(cta.label, /运营面板/, `${mode} label must name the dashboard`);
    assert.ok(cta.note.length > 0, `${mode} still needs a one-line note`);
    assert.doesNotMatch(cta.note, /未连接网关/, `${mode} has a Gateway and must not claim otherwise`);
  }
  for (const mode of ["checking", "preview"]) {
    const cta = showcasePrimaryCta(mode);
    assert.equal(cta.href, WORKFLOW_HREF, `${mode} must not send the visitor to a dead shell`);
    assert.notEqual(cta.label, "", `${mode} needs a label`);
    assert.match(cta.note, /网关/, `${mode} must say why there is no dashboard`);
    assert.match(cta.note, /部署/, `${mode} must point at the deployment that does have one`);
  }
  const preview = showcasePrimaryCta("preview");
  assert.notEqual(preview.label, "打开运营面板");
  assert.notEqual(preview.href, DASHBOARD_HREF);

  // Stalled is not the no-Gateway case: this host answered the probe, so the
  // dashboard is the right destination — but the note may not borrow the
  // "connected" claim while nothing answers.
  const stalled = showcasePrimaryCta("stalled");
  assert.equal(stalled.href, DASHBOARD_HREF);
  assert.match(stalled.note, /停止响应/);
  assert.doesNotMatch(stalled.note, /未连接网关/);
  assert.notEqual(stalled.note, showcasePrimaryCta("live").note);
  assert.notEqual(stalled.note, showcasePrimaryCta("connecting").note);
});

test("ordinals are derived from the position, never hand-written", () => {
  assert.equal(padOrdinal(1), "01");
  assert.equal(padOrdinal(9), "09");
  assert.equal(padOrdinal(10), "10");
  assert.equal(padOrdinal(12), "12");
  for (const bad of [0, -1, 1.5, Number.NaN]) {
    assert.throws(() => padOrdinal(bad), RangeError, `${bad} is not a 1-based position`);
  }
});

test("counts are spelled from the number, not typed next to it", () => {
  assert.equal(countWord(0), "Zero");
  assert.equal(countWord(1), "One");
  assert.equal(countWord(5), "Five");
  assert.equal(countWord(12), "Twelve");
  assert.equal(countWord(13), "13", "past the spelling table digits are still honest");
  assert.equal(chineseCount(1), "一");
  assert.equal(chineseCount(5), "五");
  assert.equal(chineseCount(10), "十");
  assert.equal(chineseCount(11), "11");
  for (const bad of [-1, 2.5, Number.NaN]) {
    assert.throws(() => countWord(bad), RangeError, `countWord(${bad})`);
    assert.throws(() => chineseCount(bad), RangeError, `chineseCount(${bad})`);
  }
});

test("a Chinese list joins without a dangling separator", () => {
  assert.equal(joinChinese([]), "");
  assert.equal(joinChinese(["入口"]), "入口");
  assert.equal(joinChinese(["入口", "控制"]), "入口和控制");
  assert.equal(
    joinChinese(["入口", "控制", "执行", "上下文", "事件"]),
    "入口、控制、执行、上下文和事件",
  );
  assert.equal(joinChinese([" 入口 ", "", "  "]), "入口", "blank entries are skipped");
});

test("the summary numbers follow the workflow array", () => {
  const five = showcaseMetrics(5);
  assert.deepEqual(
    five.map((metric) => metric.value),
    ["01", "05", "∞", "24/7"],
  );
  assert.deepEqual(
    five.map((metric) => metric.label),
    ["编排层", "执行阶段", "工作节点扩展", "事件可观测性"],
  );
  // Adding a stage must move the summary with it, not leave `05` behind.
  assert.equal(showcaseMetrics(6)[1].value, "06");
  assert.equal(showcaseMetrics(10)[1].value, "10");
  // Only the countable slot moves: the other three are not rendered-item counts.
  assert.deepEqual(showcaseMetrics(7)[0], { value: "01", label: "编排层" });
  assert.deepEqual(showcaseMetrics(7)[2], { value: "∞", label: "工作节点扩展" });
  assert.deepEqual(showcaseMetrics(7)[3], { value: "24/7", label: "事件可观测性" });
  for (const bad of [0, -3, 2.5, Number.NaN]) {
    assert.throws(() => showcaseMetrics(bad), RangeError, `showcaseMetrics(${bad})`);
  }
});

test("runtime, CTA and metric helpers switch to complete English copy", () => {
  assert.equal(homeDocumentTitle("zh"), HOME_DOCUMENT_TITLE);
  assert.equal(homeDocumentTitle("en"), "UltimateAgents — general agent runtime");
  assert.equal(runtimeBadge("stalled", "en"), "OFFLINE");
  assert.equal(runtimeBadge("live", "zh"), "实时");
  assert.match(runtimeStatusLabel("stalled", "en"), /stopped answering/);
  assert.equal(transportLabel("connected", "en"), "Gateway transport connected");
  assert.equal(formatSyncAge(null, 0, "en"), "waiting for first sync");
  assert.equal(formatSyncAge(65_000, 130_000, "en"), "1m ago");
  const liveEn = showcasePrimaryCta("live", "en");
  assert.equal(liveEn.label, "Open operations dashboard");
  assert.equal(liveEn.href, DASHBOARD_HREF);
  const previewEn = showcasePrimaryCta("preview", "en");
  assert.equal(previewEn.href, WORKFLOW_HREF);
  assert.match(previewEn.note, /No Gateway on this host/);
  assert.equal(showcaseMetrics(5, "en")[1].value, "05");
  assert.deepEqual(showcaseMetrics(5, "en").map((metric) => metric.label), [
    "orchestration layer", "execution stages", "worker scale path", "event visibility",
  ]);
});
