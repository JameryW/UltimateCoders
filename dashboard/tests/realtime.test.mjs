import assert from "node:assert/strict";
import { test } from "node:test";
import {
  PRESET_PROMPTS,
  buildDecideRequest,
  decisionActionHint,
  decisionActionLabel,
  decisionPipeline,
  decisionStatusText,
  describeFallback,
  describeIntent,
  formatAgeMs,
  formatCommand,
  formatDuration,
  formatLatency,
  formatPercent,
  formatVram,
  gatewayStatusText,
  parseApiError,
  parseDecision,
  parseRealtimeOverview,
  parseSessions,
  quantizationLabel,
} from "../src/lib/realtime.ts";

const DECISION_CLICK = {
  decision_id: "dec-abc123",
  model: "valen-cua-preview-v2",
  action: "click",
  intent: "new_instruction",
  confidence: 0.9857,
  intent_confidence: 0.9857,
  intent_threshold: 0.15,
  target_query: "外观",
  target: { bbox: [0.0347, 0.2775, 0.1382, 0.3441], point: [0.0864, 0.3108], confidence: 0.5942 },
  pixel: { x: 111, y: 223 },
  min_click_confidence: 0.25,
  fallback_reason: null,
  latency_ms: 742.6,
  commands: [
    { type: "computer.move", x: { absolute: 111 }, y: { absolute: 223 } },
    { type: "computer.click", button: "left" },
  ],
  image: { source: "image", original_size: [1280, 720], model_size: [1024, 576] },
  usage: { input_tokens: 812 },
};

const DECISION_LABEL = {
  ...DECISION_CLICK,
  decision_id: "dec-guard",
  action: "label",
  target: {
    bbox: [0.43, 0.38, 0.52, 0.44],
    point: [0.48, 0.41],
    confidence: 0.013,
  },
  pixel: null,
  fallback_reason: "low_grounding_confidence",
  commands: [
    { type: "computer.label", text: "Decision: low target confidence (1%); click not issued" },
  ],
};

test("overview parser projects live gateway and decision health", () => {
  const overview = parseRealtimeOverview({
    checked_at: "2026-12-26T05:00:00+00:00",
    gateway: {
      configured_url: "http://127.0.0.1:50052",
      reachable: true,
      status: "ok",
      transport: "webrtc",
      sessions: 1,
      max_sessions: 64,
    },
    decision: {
      configured_url: "http://127.0.0.1:8088",
      reachable: true,
      loaded: true,
      status: "ok",
      model: "valen-cua-preview-v2",
      device: "cuda:0",
      gpu: "NVIDIA GeForce RTX 4060 Laptop GPU",
      quantization: "4bit",
      vram_allocated_gib: 3.096,
      vram_total_gib: 7.996,
      max_image_edge: 1024,
      min_click_confidence: 0.25,
      min_intent_confidence: 0.15,
      load_seconds: 33.635,
      warmup_seconds: 4.098,
    },
  });
  assert.equal(overview.gateway.reachable, true);
  assert.equal(overview.gateway.sessions, 1);
  assert.equal(overview.decision.model, "valen-cua-preview-v2");
  assert.equal(overview.decision.vramAllocatedGib, 3.096);
  assert.equal(overview.decision.maxImageEdge, 1024);
  assert.equal(overview.checkedAt, "2026-12-26T05:00:00+00:00");
  assert.match(gatewayStatusText(overview.gateway), /1 \/ 64 会话/);
  assert.match(decisionStatusText(overview.decision), /valen-cua-preview-v2 · 就绪/);

  assert.throws(() => parseRealtimeOverview(null), /格式无效/);
});

test("overview parser keeps unreachable services explicit", () => {
  const overview = parseRealtimeOverview({
    gateway: { reachable: false, error: "connection refused", configured_url: "http://gw:50052" },
    decision: { reachable: false, error: "timed out" },
  });
  assert.equal(overview.gateway.reachable, false);
  assert.equal(overview.decision.reachable, false);
  assert.match(gatewayStatusText(overview.gateway), /离线 · connection refused/);
  assert.match(decisionStatusText(overview.decision), /离线 · timed out/);
  assert.equal(decisionStatusText({ ...overview.decision, reachable: true, loaded: false }), "服务在线 · 模型未加载");
});

test("decision parser validates click commands and metadata", () => {
  const decision = parseDecision(DECISION_CLICK);
  assert.equal(decision.action, "click");
  assert.equal(decision.decisionId, "dec-abc123");
  assert.deepEqual(decision.target?.bbox, [0.0347, 0.2775, 0.1382, 0.3441]);
  assert.deepEqual(decision.pixel, { x: 111, y: 223 });
  assert.equal(decision.commands.length, 2);
  assert.equal(decision.inputTokens, 812);
  assert.deepEqual(decision.image?.originalSize, [1280, 720]);
  assert.equal(decisionActionLabel(decision.action), "执行点击");
  assert.equal(decisionActionHint(decision), "computer.move (111, 223) → computer.click left");

  const stages = decisionPipeline(decision);
  assert.equal(stages.length, 5);
  assert.equal(stages[0].note, "1280 × 720");
  assert.equal(stages[1].note, "新指令 · 99%");
  assert.match(stages[3].note, /通过 · 定位 ≥ 25%/);
  assert.equal(stages[4].note, "computer.move → computer.click");
});

test("label fallback does not claim a click and exposes guard reasons", () => {
  const decision = parseDecision(DECISION_LABEL);
  assert.equal(decision.action, "label");
  assert.equal(decision.pixel, null);
  assert.equal(decisionActionLabel(decision.action), "仅显示提示");
  assert.match(decisionActionHint(decision), /click not issued/);
  assert.equal(describeFallback(decision.fallbackReason), "目标定位置信度不足");
  const stages = decisionPipeline(decision);
  assert.equal(stages[2].tone, "guard");
  assert.equal(stages[3].tone, "guard");
  assert.match(stages[3].note, /目标定位置信度不足/);
  assert.equal(stages[4].note, "computer.label");
});

test("decision parser rejects missing commands or unknown actions", () => {
  assert.throws(() => parseDecision({ ...DECISION_CLICK, action: "hangup" }), /action/);
  assert.throws(() => parseDecision({ ...DECISION_CLICK, commands: [] }), /没有可用命令/);
  assert.throws(() => parseDecision({ ...DECISION_CLICK, commands: [{ nope: true }] }), /没有可用命令/);
  assert.throws(() => parseDecision("not-json-object"), /格式无效/);
  const minimal = parseDecision({ ...DECISION_CLICK, target: null, image: null, usage: null });
  assert.equal(minimal.target, null);
  assert.equal(minimal.image, null);
  assert.equal(minimal.inputTokens, null);
});

test("sessions parser normalizes live monitor rows", () => {
  const sessions = parseSessions({
    sessions: [
      {
        id: "sess-1",
        state: "active",
        connection_state: "connected",
        instruction_version: 2,
        pending_results: 1,
        safety_active: false,
        age_ms: 10400,
        stats: { instructions_received: 2, commands_issued: 3, frames_received: 44 },
        media: { video_packets_in: 60, audio_packets_in: 120, data_messages_in: 5 },
      },
      { nope: true },
    ],
  });
  assert.equal(sessions.length, 1);
  assert.equal(sessions[0].stats.commandsIssued, 3);
  assert.equal(sessions[0].media.audioPacketsIn, 120);
  assert.equal(formatAgeMs(sessions[0].ageMs), "10s");
  assert.equal(formatAgeMs(65_000), "1m 5s");
  assert.deepEqual(parseSessions({ sessions: "bad" }), []);
});

test("api error parser handles decision, FastAPI and fallback shapes", () => {
  assert.deepEqual(
    parseApiError({ error: { code: "decision_timeout", message: "slow" } }, 504),
    { code: "decision_timeout", message: "slow" },
  );
  assert.deepEqual(parseApiError({ detail: "Unauthorized" }, 401), {
    code: "unauthorized",
    message: "Unauthorized",
  });
  assert.deepEqual(parseApiError({ detail: { message: "bad frame" } }, 400), {
    code: "request_failed",
    message: "bad frame",
  });
  assert.deepEqual(parseApiError("oops", 500), { code: "request_failed", message: "HTTP 500" });
});

test("formatters describe model footprint and commands", () => {
  assert.equal(quantizationLabel("4bit"), "4-bit NF4");
  assert.equal(quantizationLabel("weird"), "weird");
  assert.equal(describeIntent("correction"), "修正指令");
  assert.equal(describeIntent("pause"), "暂停");
  assert.equal(formatPercent(0.5942), "59%");
  assert.equal(formatPercent(null), "—");
  assert.equal(formatLatency(742.6), "743 ms");
  assert.equal(formatLatency(1234), "1.23 s");
  assert.equal(formatLatency(null), "—");
  assert.equal(formatDuration(4.098), "4.1 s");
  assert.equal(formatDuration(0.712), "712 ms");
  assert.equal(
    formatVram({
      vramAllocatedGib: 3.096,
      vramTotalGib: 7.996,
    }),
    "3.10 / 8.0 GiB",
  );
  assert.equal(formatVram({ vramAllocatedGib: null, vramTotalGib: null }), "—");
  assert.deepEqual(formatCommand({ type: "computer.move", x: { absolute: 111 }, y: { relative: -4 } }), {
    kind: "computer.move",
    detail: "x abs 111 · y rel -4",
  });
  assert.deepEqual(formatCommand({ type: "computer.click", button: "left" }), {
    kind: "computer.click",
    detail: "button left",
  });
  assert.deepEqual(formatCommand({ type: "computer.label", text: "Decision: background (96%)" }), {
    kind: "computer.label",
    detail: "Decision: background (96%)",
  });
  assert.deepEqual(buildDecideRequest("  Click Save  ", "AAAA"), {
    instruction: "Click Save",
    image_base64: "AAAA",
  });
});

test("preset prompts cover positive, grounding, background and pause scenarios", () => {
  assert.ok(PRESET_PROMPTS.length >= 5);
  const prompts = PRESET_PROMPTS.map((preset) => preset.prompt);
  assert.ok(prompts.some((prompt) => prompt.includes("点击 外观")));
  assert.ok(prompts.some((prompt) => prompt.includes("Save")));
  assert.ok(prompts.some((prompt) => prompt.includes("不存在")));
  assert.ok(prompts.some((prompt) => prompt.includes("weather")));
  assert.ok(prompts.some((prompt) => prompt.includes("暂停")));
  assert.equal(new Set(PRESET_PROMPTS.map((preset) => preset.id)).size, PRESET_PROMPTS.length);
});
