import assert from "node:assert/strict";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const dashboardRoot = join(dirname(fileURLToPath(import.meta.url)), "..");

test("non-coding submit sends agent_kind to the dashboard REST composer", async () => {
  const vite = await createServer({
    root: dashboardRoot,
    server: { middlewareMode: true },
    appType: "custom",
  });
  const originalFetch = globalThis.fetch;
  const originalStorage = globalThis.localStorage;
  const calls = [];
  const storage = new Map([["uc_dashboard_token", "secret-token"]]);
  globalThis.localStorage = {
    getItem: (key) => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: (key) => storage.delete(key),
    clear: () => storage.clear(),
    key: (index) => [...storage.keys()][index] ?? null,
    get length() {
      return storage.size;
    },
  };
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    return new Response(
      JSON.stringify({
        success: true,
        task_id: "task-personal",
        status: "submitted",
        subtask_count: 0,
        subtasks: [],
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  };
  try {
    const { submitNonCodingTask } = await vite.ssrLoadModule("/src/hooks/useGrpcWeb.ts");
    const result = await submitNonCodingTask("Plan my week", "", "personal");

    assert.equal(result.success, true);
    assert.equal(result.taskId, "task-personal");
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, "/dashboard/api/tasks/submit");
    assert.equal(calls[0].init.method, "POST");
    assert.equal(calls[0].init.headers.Authorization, "Bearer secret-token");
    assert.deepEqual(JSON.parse(calls[0].init.body), {
      description: "Plan my week",
      project_id: "",
      agent_kind: "personal",
    });
  } finally {
    globalThis.fetch = originalFetch;
    globalThis.localStorage = originalStorage;
    await vite.close();
  }
});

test("dashboard composer renders every built-in agent mode", async () => {
  const vite = await createServer({
    root: dashboardRoot,
    server: { middlewareMode: true },
    appType: "custom",
  });
  try {
    const React = await import("react");
    const { renderToStaticMarkup } = await import("react-dom/server");
    const { TasksPanel } = await vite.ssrLoadModule("/src/components/panels/TasksPanel.tsx");
    const html = renderToStaticMarkup(
      React.createElement(TasksPanel, {
        data: { available: true, tasks: [], total: 0, status_counts: {}, pending_task_count: 0 },
        interactionLog: {},
        grpcSubmitTask: async () => ({ success: true, taskId: "t", status: "submitted", subtaskCount: 0, subtasks: [] }),
        onSelectTask: () => {},
        showInlineDetail: false,
      }),
    );
    assert.match(html, /aria-label="Agent kind"/);
    for (const label of ["Coding", "Personal", "Research", "Automation"]) {
      assert.match(html, new RegExp(`>${label}</option>`));
    }
  } finally {
    await vite.close();
  }
});
