/**
 * Memory-bridge preview contract.
 *
 * Tool results used to cut content with a silent `.slice(0, N)`, so the model
 * could not tell "this is all there was" from "the rest was dropped" and had
 * no way to ask for the missing part. These checks pin the recoverable-marker
 * behaviour: short text is untouched, long text keeps its head plus an
 * explicit marker naming the limit, the dropped count, and how to recover.
 *
 * Run: bun test src/orchestrator/memory-bridge.test.ts
 */

import { describe, expect, it } from "bun:test";
import {
	MEMORY_EXCERPT_CHARS,
	SEARCH_SNIPPET_CHARS,
	excerptWithMarker,
	filterScopedMemoryResults,
	formatMemorySearchLine,
	formatSearchResultLine,
	mixuaFilterContext,
} from "./memory-bridge";

describe("excerptWithMarker", () => {
	it("returns short text untouched", () => {
		expect(excerptWithMarker("short", 200, "read it")).toBe("short");
		expect(excerptWithMarker("exactly", 7, "read it")).toBe("exactly");
	});

	it("keeps the head and names the limit, the loss, and the way back", () => {
		const text = "x".repeat(500);
		const out = excerptWithMarker(text, 200, "call uc_memory again");
		expect(out.startsWith("x".repeat(200))).toBe(true);
		expect(out).toContain("truncated: 200/500 chars shown, 300 omitted");
		expect(out).toContain("call uc_memory again");
		expect(out.length).toBeGreaterThan(200);
	});
});

describe("result line formatting", () => {
	it("marks a cut memory entry instead of silently slicing it", () => {
		const line = formatMemorySearchLine({
			content: "y".repeat(MEMORY_EXCERPT_CHARS + 25),
			score: 0.87,
		});
		expect(line.startsWith("[0.87] ")).toBe(true);
		expect(line).toContain(`truncated: ${MEMORY_EXCERPT_CHARS}/`);
		expect(line).toContain("omitted");
	});

	it("leaves a short memory entry intact", () => {
		expect(formatMemorySearchLine({ content: "a fact", score: 0.5 })).toBe("[0.50] a fact");
	});

	it("marks a cut code snippet with the file path and score", () => {
		const line = formatSearchResultLine({
			filePath: "src/app.ts",
			snippet: "z".repeat(SEARCH_SNIPPET_CHARS + 10),
			score: 0.4,
		});
		expect(line.startsWith("src/app.ts (score=0.40): ")).toBe(true);
		expect(line).toContain(`truncated: ${SEARCH_SNIPPET_CHARS}/`);
		expect(line).toContain("open the file at that path");
	});
});

describe("MixUA scope filtering", () => {
	const results = [
		{ content: "low user memory", score: 0.9, tags: ["mixua:scope=user", "mixua:risk=low", "mixua:user=alice"] },
		{ content: "matching user memory", score: 0.8, tags: ["mixua:scope=user", "mixua:risk=high", "mixua:user=alice"] },
		{ content: "untagged legacy", score: 0.7, tags: [] },
	];

	it("does nothing without a configured context", () => {
		expect(mixuaFilterContext({})).toBeNull();
		expect(filterScopedMemoryResults(results, null)).toBe(results);
	});

	it("filters identity mismatch and low-risk shortcuts for a high-risk task", () => {
		const context = mixuaFilterContext({
			UC_MIXUA_SCOPE_GUARD: "1",
			UC_MIXUA_USER_ID: "alice",
			UC_MIXUA_AGENT_ID: "agent-1",
			UC_MIXUA_RISK_TIER: "high",
		});
		expect(context).not.toBeNull();
		expect(filterScopedMemoryResults(results, context).map((r) => r.content)).toEqual([
			"matching user memory",
			"untagged legacy",
		]);
	});

	it("accepts the Python writer's UC_MEMORY env and uc.* tags", () => {
		const context = mixuaFilterContext({
			UC_MIXUA_SCOPE_GUARD: "1",
			UC_MEMORY_USER_ID: "alice",
			UC_MEMORY_AGENT_ID: "agent-1",
			UC_MEMORY_RISK: "high",
		});
		expect(context).toEqual({ userId: "alice", agentId: "agent-1", riskTier: 2 });
		const canonical = [
			{ content: "low user memory", score: 0.9, tags: ["uc.scope=user", "uc.risk=low", "uc.user=alice"] },
			{ content: "matching user memory", score: 0.8, tags: ["uc.scope=user", "uc.risk=high", "uc.user=alice"] },
			{ content: "untagged legacy", score: 0.7, tags: [] },
		];
		expect(filterScopedMemoryResults(canonical, context).map((r) => r.content)).toEqual([
			"matching user memory",
			"untagged legacy",
		]);
		// Canonical uc.* risk wins over a contradictory legacy mixua:* tag.
		const mixed = [
			{
				content: "mixed tags",
				score: 0.8,
				tags: ["mixua:scope=user", "mixua:risk=low", "mixua:user=alice", "uc.scope=user", "uc.risk=high", "uc.user=alice"],
			},
		];
		expect(filterScopedMemoryResults(mixed, context).map((r) => r.content)).toEqual(["mixed tags"]);
	});
});
