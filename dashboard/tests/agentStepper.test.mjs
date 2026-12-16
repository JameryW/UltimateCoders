import assert from "node:assert/strict";
import { test } from "node:test";

import { AgentStepper, agentEventsFromTaskEvents } from "../src/lib/agentStepper.ts";

function event(seq, kind, summary = `e${seq}`) {
	return { seq, kind, summary, diff: `diff-${seq}` };
}

test("starts paused", () => {
	const stepper = new AgentStepper();
	assert.equal(stepper.state, "paused");
});

test("resume and pause transition", () => {
	const stepper = new AgentStepper();
	stepper.resume();
	assert.equal(stepper.state, "running");
	stepper.pause();
	assert.equal(stepper.state, "paused");
});

test("breakpoint pauses a running machine", () => {
	const stepper = new AgentStepper();
	assert.equal(stepper.addBreakpoint("before_tool_call"), true);
	assert.equal(stepper.addBreakpoint("before_tool_call"), false);
	stepper.resume();
	const result = stepper.ingest(event(1, "before_tool_call"));
	assert.equal(result.pausedByBreakpoint, true);
	assert.equal(result.state, "paused");
});

test("after-tool-call creates parented shadow commits", () => {
	const stepper = new AgentStepper();
	const first = stepper.ingest(event(1, "after_tool_call")).commit;
	const second = stepper.ingest(event(2, "after_tool_call")).commit;
	assert.equal(first.parent, null);
	assert.equal(second.parent, first.id);
	assert.equal(stepper.commits.length, 2);
});

test("step runs one event then pauses", () => {
	const stepper = new AgentStepper();
	assert.equal(stepper.step(), true);
	assert.equal(stepper.state, "stepping");
	const result = stepper.ingest(event(1, "before_llm_query"));
	assert.equal(result.state, "paused");
	assert.equal(stepper.step(), true);
});

test("breakpoints can be removed", () => {
	const stepper = new AgentStepper();
	stepper.addBreakpoint("after_llm_query");
	assert.deepEqual(stepper.breakpoints, ["after_llm_query"]);
	assert.equal(stepper.removeBreakpoint("after_llm_query"), true);
	assert.deepEqual(stepper.breakpoints, []);
});

test("hot edits are bounded and replaceable", () => {
	const stepper = new AgentStepper(8, 8, 1);
	stepper.hotEdit("prompt", "new");
	stepper.hotEdit("prompt", "newer");
	assert.equal(stepper.overrides.length, 1);
	assert.equal(stepper.overrides[0].value, "newer");
	assert.throws(() => stepper.hotEdit("tool.args", "x"), /capacity/);
	assert.throws(() => stepper.hotEdit(" ", "x"), /must not be empty/);
});

test("event capacity is enforced", () => {
	const stepper = new AgentStepper(1, 8, 8);
	stepper.ingest(event(1, "before_llm_query"));
	assert.throws(() => stepper.ingest(event(2, "before_llm_query")), /capacity/);
});

test("commit capacity is enforced", () => {
	const stepper = new AgentStepper(8, 1, 8);
	stepper.ingest(event(1, "after_tool_call"));
	assert.throws(() => stepper.ingest(event(2, "after_tool_call")), /capacity/);
});

test("empty summary is rejected", () => {
	const stepper = new AgentStepper();
	assert.throws(
		() => stepper.ingest({ seq: 1, kind: "before_tool_call", summary: " " }),
		/must not be empty/,
	);
});

test("dashboard task events map to stepper events without inventing tools", () => {
	const events = agentEventsFromTaskEvents([
		{ type: "tool_call", data: { tool_name: "read_file" } },
		{ type: "tool_result", data: { diff: "diff --git a/x b/x", is_error: false } },
		{ type: "subtask_progress", data: { phase: "thinking" } },
		{ type: "tool_result", data: { is_error: true } },
	]);
	assert.deepEqual(events.map((event) => event.kind), [
		"before_tool_call",
		"after_tool_call",
		"after_tool_call",
	]);
	assert.equal(events[0].summary, "read_file");
	assert.equal(events[1].diff, "diff --git a/x b/x");
	assert.equal(events[2].summary, "tool result (error)");
});

test("mapped events create shadow commits in the stepper", () => {
	const stepper = new AgentStepper();
	for (const event of agentEventsFromTaskEvents([
		{ type: "tool_call", data: { tool_name: "write_file" } },
		{ type: "tool_result", data: {} },
	])) {
		stepper.ingest(event);
	}
	assert.equal(stepper.commits.length, 1);
	assert.equal(stepper.commits[0].summary, "tool result");
});
