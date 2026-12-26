"""Tests for scripts/check-line-endings.py.

T40 / #690.  Five tracked files had working-tree copies that mixed CRLF and lone
LF (7149 lone LFs in total) while nothing in the repo noticed.  The detector
already existed -- `check-journal-ledger.py` computes `crlf` and `lone_lf` for
every journal -- but it is scoped to journals and explicitly "printed, never a
verdict".  The gap was scope and armament, not knowledge.

MEASURED, NOT ASSUMED
---------------------
"git cannot see line endings" is only half the story, and the first half is
misleading.  Measured on the five files:

  * `git diff` / `git diff --cached` are empty for a line-ending-only residue --
    the clean filter normalises both sides, so the CONTENT layer can never see it.
  * `git status --porcelain` reported the mixed files as CLEAN (their stat cache
    matched).  After normalising them it reported ` M` -- with `git diff` still
    empty, `git diff-files --raw` showing an all-zero destination sha, and
    `git update-index --refresh` saying "needs update".  One `git add` then staged
    nothing and cleared the report.

So `git status` carries no information about line endings in either direction, and
"the working tree is clean" is not a content judgment.  `test_real_repo_is_reconciled`
therefore pins the guard, not `git status`.

WHY THIS IS NOT DECORATION
--------------------------
`check-tasks-refs-selftest.py` records that a CRLF mutation there was attempted
twice and removed twice -- that guard is EOL-robust by construction, so there was
nothing to pin.  This guard is the opposite: the property provably failed on five
real files, and every judgment below is reddened by something.

Sandbox fixtures deliberately include a binary file (with a NUL byte, and CRLF
bytes inside it -- exactly the false positive the classifier prevents) and a
gitlink, so no branch of `tracked_files()` or `is_binary()` is left unreached.
"""

from __future__ import annotations

import importlib.util
import pathlib
import re
import shutil
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[2]
GUARD = REPO / "scripts" / "check-line-endings.py"
PY = sys.executable

# Every message the guard can report.  J1 is a family: a scan that saw nothing is
# not a pass, and a classifier that stopped classifying would report PNG bytes as
# mixed line endings, so both halves are pinned separately.
JUDGMENTS = {
    "non-vacuity-files": "tracked file(s) (expected >=",
    "non-vacuity-binary": "no binary file was skipped",
    "index-mixed": "index blob mixes line endings",
    "worktree-mixed": "working tree mixes line endings",
}

PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\r\n\x00"
GITLINK_SHA = "a" * 40


def git(sb: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(sb), *args], capture_output=True)


def build_sandbox(tmp_path: pathlib.Path, name: str = "sb") -> pathlib.Path:
    """A standalone git repo shaped like the real one, with the guard inside it.

    The guard derives its root from `__file__/../..`, so copying the script to
    `<sandbox>/scripts/` is all it takes -- there is no test-only hook in the
    production code.  `core.autocrlf` is forced off so the sandbox has one
    meaning on every machine.
    """
    sb = tmp_path / name
    (sb / "scripts").mkdir(parents=True)
    shutil.copy2(GUARD, sb / "scripts" / GUARD.name)
    assert git(sb, "init", "-q").returncode == 0
    git(sb, "config", "core.autocrlf", "false")

    (sb / "docs").mkdir()
    (sb / "docs" / "readme.md").write_bytes(b"# hi\n\nbody\n")
    (sb / "docs" / "mixed.txt").write_bytes(b"a\nb\n")
    (sb / "assets").mkdir()
    (sb / "assets" / "logo.png").write_bytes(PNG_BYTES)
    assert git(sb, "add", "-A").returncode == 0
    # A gitlink is a commit, not a blob, so `:<path>` cannot read it as content.
    r = git(sb, "update-index", "--add", "--cacheinfo", f"160000,{GITLINK_SHA},vendor/dep")
    assert r.returncode == 0, r.stderr
    return sb


def run(sb: pathlib.Path) -> tuple[int, str]:
    r = subprocess.run([PY, str(sb / "scripts" / GUARD.name)], capture_output=True, cwd=str(sb))
    return r.returncode, r.stdout.decode("utf-8", "replace")


def problems(out: str) -> list[str]:
    return [line[len("FAIL: ") :].strip() for line in out.splitlines() if line.startswith("FAIL: ")]


def make_worktree_mixed(sb: pathlib.Path, rel: str) -> None:
    """Overwrite the WORKING TREE copy with mixed endings, leaving the index LF.

    The file is deliberately NOT re-added.  With `core.autocrlf=false` (the sandbox
    setting, so it means the same thing on every machine) `git add` copies bytes
    verbatim, which would put a mixed blob in the index too and redden J2 as well --
    destroying the independence of the two judgments.  With `core.autocrlf=true`
    `git add` would normalise and hide the very mixture under test.
    """
    p = sb / rel
    assert p.is_file(), f"{rel} must already be tracked"
    blob_before = git(sb, "cat-file", "blob", f":{rel}").stdout
    assert b"\r" not in blob_before, f"{rel}: the fixture should start LF-only"
    p.write_bytes(b"one\r\ntwo\nthree\r\n")
    assert git(sb, "cat-file", "blob", f":{rel}").stdout == blob_before, (
        f"{rel}: the index blob must be untouched"
    )


def inject_mixed_index_blob(sb: pathlib.Path, rel: str) -> None:
    """Put a MIXED blob straight into the index, bypassing the clean filter.

    This is the only way to prove judgment J2 can fail: `git add` would normalise
    a mixed working-tree file to LF, so a mixed index blob cannot be produced the
    ordinary way.
    """
    blob = b"alpha\r\nbeta\ngamma\r\n"
    sha = (
        subprocess.run(
            ["git", "-C", str(sb), "hash-object", "-w", "--stdin"],
            input=blob,
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )
    r = git(sb, "update-index", "--add", "--cacheinfo", f"100644,{sha},{rel}")
    assert r.returncode == 0, r.stderr


def test_real_repo_is_reconciled() -> None:
    """The guard passes on the real repo, and says what it looked at.

    The two PROPERTIES are pinned exactly.  `binary skipped: 9` is the classifier's
    verdict on a fixed asset set (7 PNG + 2 MP4 -- the same nine git calls `-text`)
    and `gitlink(s) skipped: 1` is the vendored submodule.  Neither moves when a
    ticket adds text files, so they are the honest non-vacuity pin.

    The file COUNTS do move -- every ticket adds tracked files -- so they are pinned
    as the current ticket's pair of reachable states, the way
    `test_check_tasks_refs.py` pins its corpus: T41 added no tracked file in its
    implementation commit, so 1840/1831 is its pre-archive state as well as T40's
    post-archive one, and its archive commit -- four task files -- moved it to
    1844/1835.  T42 added no tracked file in ITS implementation commit (the guard,
    its test and three spec files are all modifications), so 1844/1835 is its
    pre-archive state too, and T42's archive commit -- four task files -- moved it to
    1848/1839.  T43 is that shape a third time: no tracked file in its
    implementation commit (the guard, its test and one doc are modifications), so
    1848/1839 is its pre-archive state as well, and its archive commit -- four task
    files -- moves it to 1852/1843, which is T44's pre-archive state as well: T44 adds
    no tracked file in its implementation commit either (the guard and its test are
    both modifications), so its archive commit -- four task files -- moves it to
    1856/1847.

    Repair (red main, 2026-09-23) is that shape a fourth time, but the window holds
    FOUR tickets, not one. The repair edits themselves add no tracked file
    (journal-3.md, the recon doc and the pin test files are all modifications), so
    1887/1878 is the pre-commit state, and committing this ticket's own five task
    files (prd, research notes, implement/check jsonl, task.json -- all text) moves
    it to 1892/1883. The +31 since T44's 1856/1847 is confirmed per added file
    (`git diff --diff-filter=A --name-only d48edaf HEAD` = exactly 31), not read off
    the total: P2's work commit adds 7 (runtime-policy-spec.md, runtime_metrics.rs,
    the runtime_report example + its integration test, review.py,
    test_review_policy.py, durable-runtime-p2-policy.md), the four archive commits
    add 7 + 6 + 5 + 5 task files, and the live-roster work commit adds
    dispatch_live_roster.rs -- 7 + 23 + 1 = 31, all text (binary skipped still 9,
    gitlink(s) still 1, so the non-vacuity pins below are untouched).

    The current index has 1892 tracked blobs: 1883 text and 9 binary, plus one
    gitlink. The Dashboard cleanup adds ten text files and removes two text
    files, giving 1900/1891 after commit. Both reachable pairs keep the binary
    and gitlink classification pinned. Any other count needs investigation.
    """
    r = subprocess.run([PY, str(GUARD)], capture_output=True, cwd=str(REPO))
    out = r.stdout.decode("utf-8", "replace")
    assert r.returncode == 0, f"guard failed on the real repo:\n{out}"
    assert "binary skipped: 9, gitlink(s) skipped: 1" in out, (
        f"the binary/gitlink classification has moved; got:\n{out}"
    )
    m = re.search(r"tracked file\(s\): (\d+), text scanned: (\d+)", out)
    assert m, f"the guard must report how much it looked at; got:\n{out}"
    # Dashboard cleanup deletes the browser TUI page and its test while adding
    # the Dashboard API image, local Compose override, replacement route test,
    # and two event-view files: ten additions minus two deletions.
    # Worker coding agent support adds seven text files to the guarded scan.
    # MetaInfer adds 27 text files: inference package (10), adapter (1), tests (4),
    # domain docs/spec (2), task artifacts (8), and local tracker artifacts (2).
    # Local deployment verification adds 16 text files: task artifacts (5),
    # Cargo.lock (1), Rust live checks (3), dashboard helpers/tests (4),
    # deployment probe (1), Python regression (1), and report (1).
    assert (int(m.group(1)), int(m.group(2))) in {
        (1957, 1948),  # README architecture sources added seven text files.
        (1972, 1963),  # Runtime repair, fault tests and task/tracker evidence: 15 text files.
        (1991, 1982),  # MetaInfer architecture R1-R8: 12 new sources, 4 task artifacts, 2 specs.
        (1992, 1983),  # The implementable uc-metainfer/1 service contract doc.
        (1995, 1986),  # Worker plan/intent continuation adds three task artifacts.
        (1997, 1988),  # Curated implement/check context adds two task artifacts.
        (2001, 1992),  # Live SSE gate, regression tests, report and raw measurement evidence.
        (2013, 2004),  # Contained service (7), OCI image, gate/test, deployment guide and receipts.
        (2017, 2008),  # Candidate publisher, regressions and portable GPU preflight evidence.
        (2022, 2013),  # Native Ollama, GPU attestation and tests: five text files.
        (2023, 2014),  # Harness diagnostics add one text research document.
        (2029, 2020),  # dsec DeepSeek sandbox environment: six new text files.
        (2034, 2025),  # hy-memory backend: five new text files.
        (2046, 2037),  # DeepSeek Search/Fetch: client, tools, OMP bridge, tests, docs/task.
        (2050, 2041),  # journal-fix task archive moved the tracked/text counts.
        (2053, 2044),  # Agent OS design doc + context compiler + its tests.
        (2056, 2047),  # Effect ledger module plus its two test files.
        (2057, 2048),  # Workspace branch-push effect tests.
        (2058, 2049),  # Outbox logical-identity tests.
        (2060, 2051),  # Progress detector module and its tests.
        (2062, 2053),  # Contract versioning module and its tests.
        (2064, 2055),  # Task budget ledger module and its tests.
        (2066, 2057),  # Model routing module and its tests: two text files.
        (2068, 2059),  # Context manifest outbox module and its tests: two text files.
        (2069, 2060),  # The dashboard read surface for context manifests: one test file.
        (2072, 2063),  # Context manifest dashboard panel: lib, panel and its .mjs tests.
        (2073, 2064),  # journal-4.md opened at the 2000-line rollover.
        (2083, 2074),  # Agent Trust/Eval wayfinder: assessment + map + D1–D8 (10 text).
        (2087, 2078),  # CI-fix Trellis task artifacts for that wayfinder PR (4 text).
        (2091, 2082),  # D4–D8 decision recording Trellis task artifacts (4 text).
        (2098, 2089),  # P0 spec + six tickets (map modified): seven new text files.
        (2102, 2093),  # P0-spec Trellis task artifacts (4 text) on top of docs-only.
        (2107, 2098),  # T1 eval_role: test_eval_role.py + Trellis task artifacts (5 text).
        (2111, 2102),  # T1 CI-fix Trellis task artifacts (4 text).
        (2116, 2107),  # T2 report uplift: test_report_uplift.py + Trellis task (5 text).
        (2121, 2112),  # T3 independent reeval: test + Trellis task artifacts (5 text).
        (2126, 2117),  # T4 dual-gate accept: test + Trellis task artifacts (5 text).
        (2133, 2124),  # T5 completion_conditions: module + test + spec + Trellis task (7 text).
        (2138, 2129),  # T6 completion adapters: test + Trellis task artifacts (5 text).
        (2145, 2136),  # P1 spec + tickets 07–12 (7 text); T6 task archived (rename).
        (2151, 2142),  # T7 approx rank-agreement: module + test + Trellis task (6 text).
        (2156, 2147),  # T8 approx prune: test_approx_prune.py + Trellis task (5 text).
        (2163, 2154),  # T9 typed reviewers: module + test + spec + Trellis task (7 text).
        (2170, 2161),  # T10 CV thresholds: module + test + fixture + Trellis task (7 text).
        (2176, 2167),  # T11 hy-memory supersede: spec + test + Trellis task (6 text).
        (2182, 2173),  # T12 hy-memory auto-context: spec + test + Trellis task (6 text).
        (2189, 2180),  # P2 spec + tickets 13–18 (7 text); T12 task archived (rename).
        (2196, 2187),  # T13 stall signal: module + test + spec + Trellis task (7 text).
        (2202, 2193),  # T14 agent redispatch: test + Trellis task (6 text); T13 archived.
        (2210, 2201),  # T15 NetworkMode: module + test + spec + Trellis task; T14 archived.
        (2216, 2207),  # T16 allowlist: test + Trellis task; T15 archived.
        (2221, 2212),  # T17 pre-stage working tree (docs/map edits already tracked).
        (2224, 2215),  # T17 Landlock FS: landlock.py + test + landlock-fs-spec.md.
        (2231, 2222),  # P3 D9/D10 decisions + Trellis grounding task.
        (2236, 2227),  # P3 spec + tickets 19–22 (5 text); fog-decisions task archived.
        (2245, 2236),  # T19 ontology loader: CONTEXT.md + module + test + spec + task.
        (2251, 2242),  # T20 ontology MCP: test + Trellis task; T19 archived.
        (2254, 2245),  # T21 docs numeric pins: manifest + checker + test + workflow + task.
        (2260, 2251),  # T20∪T21 merge: both ticket file sets on main.
        (2265, 2256),  # Dashboard command-center Trellis task artifacts.
        (2266, 2257),  # Command-center executable frontend spec added.
        (2267, 2258),  # taskProgress.ts (+1 text) moved the census.
        (2268, 2259),  # MCP stdio helper (mcp_stdio.py) adds one text file.
        (2270, 2261),  # Dashboard deep-link helper + its node test (2 text files).
        (2271, 2262),  # Public robots.txt for SEO/Lighthouse (+1 text file).
        (2272, 2263),  # Ctrl+K command palette component (+1 text file).
        # Governance plane (PR01–PR06): uc-types/uc-engine/uc-grpc governance
        # modules, gRPC services + integration test, gateway boot helper, Python
        # trigger/attention/proactive packages, dashboard routers + panel, docs.
        # The PR01 consumer-confirmation test adds one text file.
        (2364, 2355),
        (1892, 1883),
        (1900, 1891),
        (1907, 1898),
        (1934, 1925),
        (1950, 1941),
        (2356, 2347),  # docs/agent-runtime-limits.md adds one text file.
        (2386, 2377),  # V8 upgrade wayfinder + Decision Record P0 (+ tests/spec).
        (2397, 2388),  # V8 P1 MetaInfer EffectLedger receipts (+ trellis task).
        (2410, 2401),  # V8 P2 coding Champion/Challenger (+ trellis task/spec).
        (2421, 2412),  # V8 P3 replan proposal only (T18a / D9).
        (2422, 2413),  # V8 P3 + replan-proposal-spec.md
        (2432, 2423),  # V8 P4 scaffolding (archive P3 / open P4 task) before artifacts.
        (2436, 2427),  # V8 P4 runbook + dry-run script + test + graph-cutover-runbook-spec.
        (2444, 2435),  # V8 P5 MVP closeout scaffolding (D11/spec-p5/ticket 16 + trellis task).
        (2453, 2444),  # T18b replan execute checklist (D12) + backend spec
        (2454, 2445),  # T18b + line-ending pin row
        (2463, 2454),  # T18c replan accounting (D13) + backend spec
        (2464, 2455),  # T18c + line-ending pin row
        (2473, 2464),  # T18d scaffolding (D14/spec/tickets + trellis task)
        (2477, 2468),  # T18d runbook + dry-run + test + backend spec
        (2485, 2476),  # T18 precursor closeout scaffolding (D15/spec/ticket 23 + trellis task)
        (2489, 2480),  # V8 P6 MetaInfer kill/control receipts (D16/spec-p6/tickets 24–25)
        (2493, 2484),  # V8 P7 local tool receipts (D17/spec-p7/tickets 26–27)
        (2497, 2488),  # V8 P8 confirmed effects for the watchdog (D18/spec-p8/tickets 28–29)
        (2504, 2495),  # V8 P9 decision trail (D19/spec-p9/tickets 30–31 + dashboard)
        (2508, 2499),  # V8 P10 decisions trail paging (D20/spec-p10/tickets 32–33)
        (2512, 2503),  # V8 P11 decisions trail subtask scope (D21/spec-p11/tickets 34–35)
        (2516, 2507),  # trust-eval P4 workload role (D11/spec-p4/tickets 23–24)
        (2522, 2513),  # trust-eval P5 label boundary (D12/spec-p5/tickets 25–26 + module)
        (2524, 2515),  # T27 workload role checkpoint (ticket 27 + resume test)
        (2525, 2516),  # T28 label provenance at registration (ticket 28)
        (2527, 2518),  # T36 MetaInfer receipt settlement (ticket 36 + settlement test)
        (2528, 2519),  # T37 reconcile leases (ticket 37)
        (2529, 2520),  # T38 reconcile fencing (ticket 38)
        (2533, 2524),  # V8 P12 merge receipt branch scope (D22/spec-p12/tickets 39–40)
        (2535, 2526),  # T41 worker effect scope test (ticket 41 + scope test)
        (2536, 2527),  # T42 receipts/reconcile docs (ticket 42)
        (2541, 2532),  # V8 P13 receipts read surface (D23/spec-p13/tickets 43–44)
        (2548, 2539),  # V8 P14 receipt queue view (D24/spec-p14/tickets 45–46 + dashboard)
        (2549, 2540),  # T47 cursor parity + view addressability (ticket 47)
        (2550, 2541),  # T48 NATS retry robustness (ticket 48)
        (2553, 2544),  # T49 async task hygiene guard (script + test + ticket)
        (2556, 2547),  # T50 subprocess timeouts (guard script + test + ticket)
        (2559, 2550),  # T51 exception swallow reasons (guard + test + ticket)
        (2560, 2551),  # T52 receipts auth over HTTP (ticket 52)
        (2561, 2552),  # T53 shortcut hints (ticket 53)
        (2562, 2553),  # T54 NATS publisher follows its client (ticket 54)
        (2564, 2555),  # T55 reconcile claim concurrency (test + ticket)
        (2565, 2556),  # T56 arbiter ledger survives a transient failure (ticket)
        (2567, 2558),  # T57 claim held elsewhere (test + ticket)
        (2568, 2559),  # T58 operator settlement backend identity (ticket)
        (2569, 2560),  # T59 protoc install resilience (ticket)
        (2571, 2562),  # T60 workspace recovery tested (test + ticket)
        (2572, 2563),  # T61 concurrency cap claimed (ticket)
        (2573, 2564),  # T62 token buckets cannot be poisoned (ticket)
        (2574, 2565),  # T63 pathless repo reindex (ticket)
        (2576, 2567),  # T64 streaming sandbox deadline (test + ticket)
        (2578, 2569),  # T65 Windows tree kill (test + ticket)
        (2580, 2571),  # T66 workspace git timeout (test + ticket)
        (2582, 2573),  # T67 cleanup reports real removals (test + ticket)
        (2584, 2575),  # T68 unconfirmed delivery is not success (test + ticket)
        (2587, 2578),  # T69 push status vocabulary (module + test + ticket)
        (2591, 2582),  # T70 showcase scroll (module + 2 tests + ticket)
        (2592, 2583),  # T71 showcase CTA honesty (ticket only)
        (2593, 2584),  # T72 showcase counts follow the data (ticket only)
        (2594, 2585),  # T73 stalled runtime card (ticket only)
        (2692, 2683),  # V9 architecture modules, tests and map (22 new text files).
        (2736, 2727),  # V10 phases 2–4 modules, tests, docs and dashboard assets (44 text files).
        (2738, 2729),  # #11 orchestrator trajectory collector + test + map row.
        (2740, 2731),  # #20 TRACE runtime collector + test + map row.
        (2742, 2733),  # #21 observed test execution module + test + map row.
        (2743, 2734),  # #24 Linux cgroup guard module + map update.
        (2744, 2735),  # #17 cumulative-regression gate + its orchestrator test.
        (2746, 2737),  # Mutation-augmentation CLI + its test.
        (2748, 2739),  # UC memory read-side supersede filter + TS excerpt test (+2 text).
        (2969, 2960),  # V11-V29 ledger modules, tests, maps and dashboard assets.
        (2971, 2962),  # V29 #137 wiring: OverServe guard module + its test.
        (2972, 2963),  # V29 #133 wiring: memory recall journal + its test.
        (2973, 2964),  # V29 #26 wiring: workspace snapshot + shift guard test.
        (2977, 2968),  # V13 #40 wiring: completion review module + its test.
        (2979, 2970),  # V18 #70 wiring: PROBE failure brief module + its test.
        (2981, 2972),  # V21 #89 wiring: requirement audit module + its test.
        (2983, 2974),  # V20 #80 wiring: state ledger module + its test.
        (2985, 2976),  # V19 #74 wiring: plan reuse module + its test.
    (2987, 2978),  # V29 #135 wiring: focus context module + its test.
    (2989, 2980),  # V29 #138 wiring: rubric audit module + its test.
    (2991, 2982),  # V10 #30 wiring: history context module + its test.
    (2993, 2984),  # 3.9 compatibility guard + its test.
    (2995, 2986),  # Test temp-dir guard + its test.
    (2997, 2988),  # Opt-in wiring inventory module + its test.
    (2998, 2989),  # V24 #104 adaptive code-view wiring test.
    (3001, 2992),  # V24 #105 PlanTERS fence binding, adapter and its test.
    (3002, 2993),  # V24 #108 cache-graft wiring test.
    (3003, 2994),  # V24 #107 diff-bisect wiring test.
    (3005, 2996),  # V24 #103 KV binding + harness projector.
    (3006, 2997),  # V16 #56 decomposition re-anchoring test.
    (3008, 2999),  # V27 #122 mandate binding + harness adapter.
    (3009, 3000),  # V14 #45 residual-audit wiring test.
    (3010, 3001),  # V13 #39 RepoAtlas wiring test.
    (3011, 3002),  # V23 #101 skill-intent wiring test.
    (3012, 3003),  # Dashboard wiring API test.
    (3013, 3004),  # Dashboard wiring status panel.
    (3014, 3005),  # Dashboard wiring panel SSR test.
    (3015, 3006),  # V22 #91 ParallACT wiring test.
    (3016, 3007),  # V18 #67 chain-scope audit test.
    (3017, 3008),  # Wiring coverage report test.
    (3018, 3009),  # V22 #94 CASE safeguard wiring test.
    (3020, 3011),  # V14 #46 RepoNorm adapter and its wiring test.
    (3022, 3013),  # Wiring triage table and its test.
    (3023, 3014),  # Memory provenance contract draft.
    (3024, 3015),  # MCP memory tag round-trip test.
    (3026, 3017),  # Memory provenance module and its test.
    (3027, 3018),  # V19 #73 CodeSpec coverage test.
    (3028, 3019),  # V23 #100 Shadow MCP polling test.
    (3028, 3019),  # V23 #100 shadow-router polling guard test.
    (3029, 3020),  # V27 #123 stateful PTC plan-tool test.
    (3031, 3022),  # V27 #126 clarification adapter and its test.
    (3033, 3024),  # V25 #110 MEMOIR tracker and its test.
    (3034, 3025),  # V23 #100 SODS route-gate test.
    (3035, 3026),  # V27 #123 stateful-PTC program-executor test.
    (3037, 3028),  # V16 #55 AIG taint guard PyO3 binding and wiring test.
    (3039, 3030),  # V21 #85 vulnerability guard PyO3 binding and wiring test.
    (3041, 3032),  # V28 #130 dual rule auditor PyO3 binding and wiring test.
    (3042, 3033),  # Library-only external-boundary inventory document.
    (3044, 3035),  # V15 #52 SWE-Gate PyO3 binding and wiring test.
    (3046, 3037),  # V22 #95 monitor firewall PyO3 binding and wiring test.
    (3049, 3040),  # V16 #57 TokenCast PyO3 binding, adapter, and wiring test.
    (3051, 3042),  # V16 #60 expert rubric PyO3 binding and wiring test.
    (3054, 3045),  # V27 #125 token heat PyO3 binding, adapter, and wiring test.
    (3056, 3047),  # V26 #119 seam guard PyO3 binding and wiring test.
    (3059, 3050),  # V23 #99 PRISM AgentCap binding, adapter, and wiring test.
    (3062, 3053),  # V23 #98 germline MCP binding, adapter, and wiring test.
    (3065, 3056),  # V21 #90 continuous benchmark binding, adapter, and test.
    (3067, 3058),  # V19 #77 Argus/PMG binding and wiring test.
    (3069, 3060),  # V20 #79 harness awareness binding and wiring test.
    (3071, 3062),  # V29 #136 subagent safety barrier binding and wiring test.
    (3074, 3065),  # V20 #81 MemSidecar binding, adapter, and wiring test.
    (3076, 3067),  # V23 #97 Tenon residency binding and wiring test.
    (3078, 3069),  # V12 #33 Soei ledger binding and wiring test.
    (3080, 3071),  # V28 #128 KV metastability binding and wiring test.
    (3082, 3073),  # Architecture audit regressions: redaction and git-timeout tests.
    (3086, 3077),  # Agent modes: profile module, docs, dashboard catalogue and tests.
    (3087, 3078),  # Agent modes: dashboard REST/selector interaction test.
    (2975, 2966),  # Merge of origin/main hardening (2 upstream text files).
    }, f"the scan size has moved: {(m.group(1), m.group(2))}; update the pair"
    assert "line endings check passed." in out, out


def test_no_tracked_file_mixes_line_endings() -> None:
    """The five files T40 normalised stay normalised, checked at the byte level.

    T40's violation was **mixed** endings within a file. That is the property
    pinned here, and it is the property `check-line_endings.py` itself judges --
    its module docstring is explicit that it "judges only 'mixed', never 'which
    ending'", because "this machine checks out CRLF while CI checks out LF, so a
    'must be LF' rule would be wrong here and would have to be relaxed there".

    An earlier version of this test additionally required the *working tree*
    copy to be LF-only. That contradicted the guard beside it and was fragile in
    exactly the way the guard warns about: with `core.autocrlf = true` and no
    `.gitattributes`, any `git checkout` re-materialises these files as CRLF and
    the assertion fires on a clean tree with a clean index -- measured on
    2026-10-04 after switching branches, four of the five were CRLF in the work
    tree while every index blob stayed LF. A test that goes red on the machine's
    normal git behaviour is not evidence.

    So the two halves now state two different, both real, properties:
    the working tree must not MIX endings (the ticket), and the committed form
    must be CR-free (what travels, and what CI checks out).
    """
    targets = [
        "dashboard/index.html",
        "dashboard/src/grpc/engine_pb.ts",
        "packages/uc-orchestrator/src/grpc/engine_pb.ts",
        "tests/python/test_dashboard_metrics.py",
        "tests/python/test_worker_capabilities.py",
    ]
    for rel in targets:
        data = (REPO / rel).read_bytes()
        crlf = data.count(b"\r\n")
        lone_lf = data.count(b"\n") - crlf
        bare_cr = data.count(b"\r") - crlf
        assert not (crlf and lone_lf), f"{rel}: mixed endings ({crlf} CRLF, {lone_lf} lone LF)"
        assert bare_cr == 0, f"{rel}: {bare_cr} bare CR(s) that are no line ending at all"
    # The committed form is the platform-independent half: `core.autocrlf`
    # normalises CRLF on `git add`, so a working-tree assertion alone cannot see
    # a CRLF blob. Generated protobuf files legitimately differ from their
    # checked-in content after a schema change; their invariant here is that the
    # BLOB is CR-free, which holds for all five.
    for rel in targets:
        blob = subprocess.run(
            ["git", "-C", str(REPO), "cat-file", "blob", f":{rel}"], capture_output=True, check=True
        ).stdout
        assert b"\r" not in blob, f"{rel}: a CR came back in the index blob"


def test_every_judgment_is_pinned_by_a_mutation(tmp_path) -> None:
    sb = build_sandbox(tmp_path)
    rc, out = run(sb)
    assert rc == 0, f"sandbox baseline must be green:\n{out}"
    assert "binary skipped: 1" in out and "gitlink(s) skipped: 1" in out, out

    # A: a working-tree file mixes endings while its index blob is LF.
    make_worktree_mixed(sb, "docs/mixed.txt")
    rc, out = run(sb)
    assert rc != 0, out
    msgs = problems(out)
    assert any(JUDGMENTS["worktree-mixed"] in m and "docs/mixed.txt" in m for m in msgs), msgs
    assert not any(JUDGMENTS["index-mixed"] in m for m in msgs), (
        "a mixed WORKING TREE must not be reported as a mixed INDEX blob"
    )

    # B: a mixed blob in the index, bypassing the clean filter.
    sb_b = build_sandbox(tmp_path, "sb_b")
    inject_mixed_index_blob(sb_b, "docs/readme.md")
    rc, out = run(sb_b)
    assert rc != 0, out
    msgs = problems(out)
    assert any(JUDGMENTS["index-mixed"] in m and "docs/readme.md" in m for m in msgs), msgs
    assert not any(JUDGMENTS["worktree-mixed"] in m for m in msgs), (
        "an LF-only working tree must not be reported as mixed"
    )

    # C: no binary file left to skip -- the classifier silently stopped working.
    sb_c = build_sandbox(tmp_path, "sb_c")
    assert git(sb_c, "rm", "--cached", "-q", "assets/logo.png").returncode == 0
    (sb_c / "assets" / "logo.png").unlink()
    rc, out = run(sb_c)
    assert rc != 0, out
    assert any(JUDGMENTS["non-vacuity-binary"] in m for m in problems(out)), out

    # D: an index that tracks nothing -- a scan of zero files is not a pass.
    sb_d = tmp_path / "sb_d"
    (sb_d / "scripts").mkdir(parents=True)
    shutil.copy2(GUARD, sb_d / "scripts" / GUARD.name)
    assert git(sb_d, "init", "-q").returncode == 0
    rc, out = run(sb_d)
    assert rc != 0, out
    assert any(JUDGMENTS["non-vacuity-files"] in m for m in problems(out)), out


def _load(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_binary_classification_has_both_directions() -> None:
    """`is_binary` is what keeps PNG/MP4 bytes out of the line-ending judgments.

    Without a negative control, an `is_binary` that always returned True would skip
    every file and the guard would pass on an empty scan; one that always returned
    False would report the CRLF bytes inside `PNG_BYTES` as a mixed file.  Both
    directions are pinned, and the fixture is the real shape: a PNG header contains
    CRLF and a NUL.
    """
    guard = _load(GUARD, "check_line_endings")
    assert guard.is_binary(PNG_BYTES) is True
    assert guard.is_binary(b"plain text\n") is False
    assert guard.is_binary(b"") is False

    assert guard.endings(b"a\r\nb\r\n") == (2, 0)
    assert guard.endings(b"a\nb\n") == (0, 2)
    assert guard.endings(b"a\r\nb\n") == (1, 1)
    assert guard.endings(PNG_BYTES) == (2, 1)


def test_the_classification_agrees_with_git_eol(tmp_path) -> None:
    """Two implementations of the same contract must agree AND be non-empty.

    `git ls-files --eol` reports its own `i/` and `w/` verdicts; this guard computes
    them from bytes.  Asserting only agreement would be satisfied by two broken
    implementations that both said "uniform" -- T39's lesson -- so the table must
    also contain both verdicts before the comparison means anything.
    """
    sb = build_sandbox(tmp_path)
    make_worktree_mixed(sb, "docs/mixed.txt")
    inject_mixed_index_blob(sb, "docs/readme.md")

    raw = git(sb, "ls-files", "--eol", "-z", "--cached").stdout
    git_view: dict[str, tuple[str, str]] = {}
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        meta, _, path = entry.partition(b"\t")
        cols = meta.split()
        assert len(cols) == 3, meta
        git_view[path.decode("utf-8")] = (cols[0].decode(), cols[1].decode())

    # Load the SANDBOX copy: `REPO` is derived from `__file__`, so loading the real
    # repo's script here would enumerate the real repo while the git view below came
    # from the sandbox -- two different corpora compared against each other.
    guard = _load(sb / "scripts" / GUARD.name, "check_line_endings_sandbox")
    paths, gitlinks = guard.tracked_files()
    blobs = guard.index_blobs(paths)
    assert gitlinks == 1, f"the sandbox fixture should carry one gitlink: {gitlinks}"

    verdicts = set()
    for rel in paths:
        cols = git_view.get(rel)
        assert cols is not None, f"{rel}: git ls-files --eol did not see it"
        blob = blobs[rel]
        if blob is None or guard.is_binary(blob):
            assert "-text" in cols[0], f"{rel}: git does not call it binary: {cols}"
            continue
        i_crlf, i_lone = guard.endings(blob)
        mine_i = bool(i_crlf and i_lone)
        if (sb / rel).is_file():
            disk = (sb / rel).read_bytes()
            if not guard.is_binary(disk):
                w_crlf, w_lone = guard.endings(disk)
                mine_w = bool(w_crlf and w_lone)
            else:
                continue
        else:
            continue
        verdicts |= {mine_i, mine_w}
        assert mine_i is (cols[0] == "i/mixed"), (
            f"{rel}: index verdict {cols[0]} but bytes say mixed={mine_i}"
        )
        assert mine_w is (cols[1] == "w/mixed"), (
            f"{rel}: worktree verdict {cols[1]} but bytes say mixed={mine_w}"
        )

    assert verdicts == {True, False}, f"the table is vacuous: only {verdicts}"
