import assert from "node:assert/strict";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const dashboardRoot = join(dirname(fileURLToPath(import.meta.url)), "..");

/**
 * The wiring panel is the visible half of GET /dashboard/api/wiring.  A pure
 * render pins what an operator sees: state counts, ledger/surface identity,
 * the arming flags, missing prerequisites and contributed events.
 */
test("the wiring list renders state counts, flags and missing prerequisites", async () => {
  const vite = await createServer({ server: { middlewareMode: true }, appType: "custom" });
  try {
    const { WiringStatusList } = await vite.ssrLoadModule(
      "/src/components/panels/WiringStatusPanel.tsx",
    );
    const html = renderToStaticMarkup(
      React.createElement(WiringStatusList, {
        data: {
          count: 2,
          on: 1,
          blocked: 1,
          off: 0,
          wirings: [
            {
              id: "shift-guard",
              ledger: "#26",
              surface: "harness",
              module: "ultimate_coders.agent.shift_guard",
              env: "UC_SHIFT_GUARD",
              flags: ["UC_SHIFT_GUARD"],
              requires: [],
              events: ["shift_block"],
              summary: "Freezes writes after a workspace shift.",
              state: "on",
              missing: [],
            },
            {
              id: "history-context",
              ledger: "#30",
              surface: "harness",
              module: "ultimate_coders.agent.history_context",
              env: "UC_HISTORY_CONTEXT",
              flags: ["UC_HISTORY_CONTEXT", "UC_CHRONOS_PR_GRAPH"],
              requires: ["UC_CHRONOS_PR_GRAPH"],
              events: ["history_context"],
              summary: "Mines git history into context cards.",
              state: "blocked",
              missing: ["UC_CHRONOS_PR_GRAPH"],
            },
          ],
        },
      }),
    );

    assert.match(html, /Execution wirings/);
    assert.match(html, /1 on · 1 blocked · 0 off/);
    assert.match(html, /#26/);
    assert.match(html, /shift-guard/);
    assert.match(html, /UC_SHIFT_GUARD/);
    assert.match(html, /#30/);
    assert.match(html, /missing: UC_CHRONOS_PR_GRAPH/);
    assert.match(html, /events: history_context/);
  } finally {
    await vite.close();
  }
});
