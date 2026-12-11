import { useEffect, useState } from "react";
import { getStoredToken } from "@/hooks/useAuth";

interface WiringRow {
  id: string;
  ledger: string;
  surface: string;
  module: string;
  env: string;
  flags: string[];
  requires: string[];
  events: string[];
  summary: string;
  state: "on" | "blocked" | "off";
  missing: string[];
}

interface WiringResponse {
  count: number;
  on: number;
  blocked: number;
  off: number;
  wirings: WiringRow[];
}

const stateClass: Record<WiringRow["state"], string> = {
  on: "text-green-400",
  blocked: "text-yellow-400",
  off: "text-[var(--text-muted)]",
};

/**
 * Pure render of the wiring inventory.  No fetch, no effects, so the SSR
 * test can assert exactly what an operator sees.
 */
export function WiringStatusList({ data }: { data: WiringResponse }) {
  return (
    <section className="mb-2" aria-label="Execution wirings">
      <div className="flex items-center justify-between mb-1">
        <p className="text-xs font-medium text-[var(--text-secondary)]">Execution wirings</p>
        <span className="text-[10px] text-[var(--text-muted)]">
          {data.on} on · {data.blocked} blocked · {data.off} off
        </span>
      </div>
      <div className="max-h-64 overflow-y-auto space-y-1 rounded border border-[var(--border-color)] p-2">
        {data.wirings.map((wiring) => (
          <div
            key={wiring.id}
            className="text-[10px] leading-snug"
            title={wiring.summary}
          >
            <div className="flex items-center gap-2">
              <span className={`font-medium ${stateClass[wiring.state]}`}>
                {wiring.state}
              </span>
              <span className="text-[var(--text-primary)]">
                {wiring.ledger} {wiring.id}
              </span>
              <span className="text-[var(--text-muted)]">{wiring.surface}</span>
              <span className="ml-auto font-mono text-[var(--text-secondary)]">
                {wiring.flags.join(" + ")}
              </span>
            </div>
            {wiring.missing.length > 0 && (
              <div className="text-yellow-400/80">
                missing: {wiring.missing.join(", ")}
              </div>
            )}
            {wiring.events.length > 0 && (
              <div className="text-[var(--text-muted)]">
                events: {wiring.events.join(", ")}
              </div>
            )}
          </div>
        ))}
      </div>
    </section>
  );
}

/**
 * Read-only execution-wiring inventory: which ledger upgrades have live
 * callers, the flags that arm them, and why a flag is blocked.  Same payload
 * as `python -m ultimate_coders.agent.wiring_status` / GET
 * `/dashboard/api/wiring`; a failed fetch says so instead of inventing state.
 */
export function WiringStatusPanel() {
  const [data, setData] = useState<WiringResponse | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    const headers: Record<string, string> = { Accept: "application/json" };
    const token = getStoredToken();
    if (token) headers.Authorization = `Bearer ${token}`;

    fetch("/dashboard/api/wiring", { headers, signal: controller.signal })
      .then((response) => (response.ok ? response.json() : null))
      .then((payload) => {
        if (controller.signal.aborted) return;
        if (payload && Array.isArray(payload.wirings)) {
          setData(payload as WiringResponse);
          setFailed(false);
        } else {
          setFailed(true);
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, []);

  if (failed) {
    return (
      <p className="text-xs text-[var(--text-muted)]">
        Wiring status unavailable (dashboard auth or API unreachable).
      </p>
    );
  }
  if (data === null) {
    return <p className="text-xs text-[var(--text-muted)]">Loading execution wirings…</p>;
  }

  return <WiringStatusList data={data} />;
}
