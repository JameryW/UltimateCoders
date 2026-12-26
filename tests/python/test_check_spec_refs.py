"""Synthetic-corpus tests for scripts/check-spec-refs.py (#675 slice C).

`scripts/**` is in no CI workflow's `paths`, so this guard (and its exemption
tables) could rot without anything noticing.  These tests pin the mechanism that
stops the tables from becoming a silent blanket, and
`.github/workflows/ci-scripts.yml` runs them -- that workflow deliberately has NO
`paths` filter, which is the right shape for a corpus that is every `*.md` under
`.trellis/spec/**` and (since T41 / #691) `docs/**`.

Three properties of the guard shape this harness:

* its filename has a hyphen, so it cannot be imported by name -- load it with
  ``importlib.util.spec_from_file_location``;
* ``ROOT`` / ``SPEC_ROOTS`` are module-level constants read at call time, so a
  synthetic corpus is built by monkeypatching those two (plus clearing
  ``_ACK_CACHE``, which memoises the per-spec banner reads).  ``SPEC_ROOTS`` is a
  TUPLE since T41 (#691), so a synthetic corpus can exercise both namespaces;
* it has no import-time side effects (the scan runs under
  ``if __name__ == "__main__"``), so importing it is safe.

Census note (governance PR01–PR06): the docs under `docs/governance/` are
citation-dense by design (every claim names its file), so adding them moved the
real-corpus census from 130 refs / 508 mentions to 321 refs / 686 mentions, and
shifted the composite pins below (historically OK 224 / STALE 25 / AMBIGUOUS 72;
T18c re-measure: OK 224 / STALE 24 / AMBIGUOUS 72, with calibers 219 named /
160 diverging, 189 line-unchecked / 124 unanchored / 59 symbol-anchored).  Those
pins were re-measured alongside the docs they describe — the mechanism
tests above are untouched.

The last three tests run against the *real* repo.  They are the enforceable
half of the decision made in #675 slice C: the dangling *count* stays advisory
(a mention is not a reference), but the repo asserts its own state -- every
dangling mention is either fixed or carries a documented reason.
"""

from __future__ import annotations

import importlib.util
import pathlib
import re
import subprocess
import sys

import pytest

GUARD_PATH = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "check-spec-refs.py"

ALPHA = "backend/alpha-spec.md"
ALPHA_PATH = ".trellis/spec/backend/alpha-spec.md"


def _load_guard():
    spec = importlib.util.spec_from_file_location("check_spec_refs_under_test", GUARD_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_files(root: pathlib.Path, files: dict[str, str]) -> None:
    """Write bytes, not text: `Path.write_text(newline=...)` needs Python 3.10 and
    the CI matrix still includes 3.9, while the default would translate newlines
    and leave a `\\r` on every line the guard then reads as prose."""
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body.encode("utf-8"))


@pytest.fixture
def guard(tmp_path):
    """The guard pointed at an empty synthetic repo, with both tables detached."""
    module = _load_guard()
    module.ROOT = tmp_path
    # BOTH roots (T41 / #691).  They live under tmp_path so the real repository is
    # never read, and they are separate NAMESPACES: `_short_of` strips exactly one
    # prefix, and the isolation tests below pin that a rule cannot cross over.
    module.SPEC_ROOTS = (tmp_path / ".trellis" / "spec", tmp_path / "docs")
    module._ACK_CACHE.clear()
    module.MENTION_EXEMPT = ()
    module.SUBJECT_REMOVED = {}
    for root in module.SPEC_ROOTS:
        root.mkdir(parents=True, exist_ok=True)
    return module


def _dangling_rows(module):
    return [
        r for r in module.collect() if r["kind"] == "mention" and r["verdict"] == module.DANGLING
    ]


# --------------------------------------------------------------------------
# Invariant 3 -- a bare wildcard is file-wide in disguise
# --------------------------------------------------------------------------


def test_bare_wildcard_pattern_is_reported(guard):
    guard.MENTION_EXEMPT = ((ALPHA, "*", 1, "looks narrow but is not"),)
    _write_files(guard.ROOT, {ALPHA_PATH: "See `ghost.rs`.\n"})
    problems = guard.exemption_self_check(guard.collect())
    assert any("bare wildcard" in p for p in problems)
    # ...and it is NOT also reported as a dead rule (the elif, not two ifs).
    assert not any("matches nothing" in p for p in problems)


# --------------------------------------------------------------------------
# Invariant 4 -- a rule must not be broader than its own reason
# --------------------------------------------------------------------------


def test_pattern_wider_than_its_reason_is_reported(guard):
    """`ghost.*` is not a bare wildcard, so invariant 3 cannot see it -- yet it
    swallows a second mention the rule's reason does not cover.  Measured as
    ablation M3 in T26; this is the hole slice C was blocked on."""
    guard.MENTION_EXEMPT = ((ALPHA, "ghost.*", 1, "one illustrative path"),)
    _write_files(guard.ROOT, {ALPHA_PATH: "See `ghost.rs` and `ghost.py`.\n"})
    problems = guard.exemption_self_check(guard.collect())
    assert any("hit count drifted" in p for p in problems)
    assert not any("bare wildcard" in p for p in problems)


def test_declared_count_must_match_the_corpus(guard):
    guard.MENTION_EXEMPT = ((ALPHA, "ghost.rs", 9, "nine is a lie"),)
    _write_files(guard.ROOT, {ALPHA_PATH: "See `ghost.rs`.\n"})
    problems = guard.exemption_self_check(guard.collect())
    assert any("declares 9 mention(s) but matches 1" in p for p in problems)


# --------------------------------------------------------------------------
# Invariant 1 -- a rule that exempts nothing is a false claim
# --------------------------------------------------------------------------


def test_dead_rule_is_reported_without_a_second_count_complaint(guard):
    guard.MENTION_EXEMPT = ((ALPHA, "never-mentioned.rs", 1, "stale claim"),)
    _write_files(guard.ROOT, {ALPHA_PATH: "See `ghost.rs`.\n"})
    problems = guard.exemption_self_check(guard.collect())
    assert any("matches nothing" in p for p in problems)
    assert not any("hit count drifted" in p for p in problems)


# --------------------------------------------------------------------------
# Invariant 2 -- a file-level exemption must be declared by the spec itself
# --------------------------------------------------------------------------


def test_subject_removed_banner_controls_the_exemption(guard):
    guard.SUBJECT_REMOVED = {ALPHA: ("abc1234", "subject removed in abc1234")}

    # Without the banner the exemption is withheld, and the self-check says why.
    _write_files(guard.ROOT, {ALPHA_PATH: "See `ghost.rs`.\n"})
    rows = guard.collect()
    dangling = [r for r in rows if r["kind"] == "mention" and r["verdict"] == guard.DANGLING]
    assert len(dangling) == 1
    assert guard._mention_exemption(dangling[0]["spec"], dangling[0]["ref"]) is None
    assert any("banner missing" in p for p in guard.exemption_self_check(rows))

    # With it, the same mention is exempt and the tables are consistent again.
    guard._ACK_CACHE.clear()
    _write_files(guard.ROOT, {ALPHA_PATH: "See `ghost.rs`.\n\nRemoved in abc1234.\n"})
    assert guard.exemption_self_check(guard.collect()) == []
    assert guard._mention_exemption(ALPHA_PATH, "ghost.rs") is not None


def test_subject_removed_naming_a_missing_spec_is_reported(guard):
    guard.SUBJECT_REMOVED = {"backend/never-existed.md": ("abc1234", "gone")}
    problems = guard.exemption_self_check(guard.collect())
    assert any("does not exist" in p for p in problems)


# --------------------------------------------------------------------------
# The two mention verdicts are distinguishable ONLY by `verdict`
# --------------------------------------------------------------------------


def test_ambiguous_and_dangling_are_distinct_verdicts(guard):
    """Both have `target is None`, so filtering on the target conflates them.

    That was the T25 triage bug: `not row["target"]` yielded 68 rows while the
    guard reported 47, because the extra 21 were ambiguous (a basename that
    matches several files) rather than dangling.
    """
    _write_files(
        guard.ROOT,
        {
            ALPHA_PATH: "See `dup.rs` and `ghost.rs`.\n",
            "crates/one/dup.rs": "fn one() {}\n",
            "crates/two/dup.rs": "fn two() {}\n",
        },
    )
    mentions = {r["ref"]: r for r in guard.collect() if r["kind"] == "mention"}
    assert mentions["dup.rs"]["verdict"] == guard.MENTION_AMBIGUOUS
    assert mentions["ghost.rs"]["verdict"] == guard.DANGLING
    assert mentions["dup.rs"]["target"] is None
    assert mentions["ghost.rs"]["target"] is None
    assert mentions["dup.rs"]["candidates"]
    assert mentions["ghost.rs"]["candidates"] == []
    # The distinction that matters for triage: only one of them is dangling.
    assert [r["ref"] for r in _dangling_rows(guard)] == ["ghost.rs"]


def test_an_untriaged_dangling_mention_is_not_a_problem(guard):
    """The guard never fails on a mention -- `unclassified` is a summary count."""
    _write_files(guard.ROOT, {ALPHA_PATH: "See `ghost.rs`.\n"})
    rows = guard.collect()
    dangling = _dangling_rows(guard)
    assert len(dangling) == 1
    assert guard._mention_exemption(dangling[0]["spec"], "ghost.rs") is None
    assert guard.exemption_self_check(rows) == []


# --------------------------------------------------------------------------
# Extensions the corpus actually uses must be visible (measured, not assumed)
# --------------------------------------------------------------------------


def test_mjs_and_jsonl_citations_count_as_mentions(guard):
    """A citation the suffix list does not know is not a citation at all.

    Measured on the real corpus before this test: `dashboard/tests/
    contextManifests.test.mjs` was named in docs/agent-os-architecture.md and
    the census did not move, because `mjs` was in no suffix list -- the row
    never existed, so nothing could go stale and no pin could notice. Same
    shape for the Trellis `*.jsonl` ledgers. Dropping either suffix from
    MENTION_PATH_RE reddens this test.
    """
    _write_files(
        guard.ROOT,
        {
            ALPHA_PATH: "See `helper.test.mjs` and `ledger.jsonl`.\n",
            "dashboard/tests/helper.test.mjs": "export {};\n",
            ".trellis/tasks/ledger.jsonl": "{}\n",
        },
    )
    mentions = {r["ref"]: r for r in guard.collect() if r["kind"] == "mention"}
    assert set(mentions) == {"helper.test.mjs", "ledger.jsonl"}
    for ref, row in mentions.items():
        assert row["verdict"] == guard.MENTION_OK, ref


def test_a_mjs_line_pointer_is_a_reference_not_prose(guard):
    """`x.mjs:3` must enter the line-numbered pipeline, or its line cannot age.

    Before `mjs` was added to REF_RE the span matched nothing at all -- not a
    reference (no line check), and MENTION_PATH_RE rejects `:`, so it also was
    not a mention. A stale line number in such a citation was undetectable.
    """
    _write_files(
        guard.ROOT,
        {
            ALPHA_PATH: "See `helper.test.mjs:3` for the assertion.\n",
            "dashboard/tests/helper.test.mjs": "one\ntwo\nthree\n",
        },
    )
    refs = [r for r in guard.collect() if r["kind"] == "ref"]
    assert [r["ref"] for r in refs] == ["helper.test.mjs"]
    assert refs[0]["start"] == 3
    assert refs[0]["verdict"] == "OK"


def test_a_lock_suffix_is_still_not_a_path(guard):
    """Deliberate non-addition, pinned so it cannot drift in by accident.

    Prose quotes Rust lock-taking as `task_store.lock` (and calls it as
    `task_store.lock()`); teaching the suffix list `lock` would manufacture a
    phantom mention of `task_store.lock` out of ordinary code text -- one more
    dangling row for the exemption table to explain. The exclusion is a
    decision, and decisions that live only in a comment are the ones undone by
    the next well-meaning edit. Adding `lock` to MENTION_PATH_RE reddens this.
    """
    _write_files(
        guard.ROOT,
        {ALPHA_PATH: "Hold `task_store.lock` while writing.\n"},
    )
    assert [r for r in guard.collect() if r["kind"] == "mention"] == []


# --------------------------------------------------------------------------
# A bold span is an anchor only when the span IS an identifier (T24; pinned T29)
# --------------------------------------------------------------------------


def test_bold_prose_is_not_a_symbol_anchor(guard):
    """`**...**` counts as a symbol anchor only when the span itself is a name.

    T24 (slice B) tightened this from "any bold span" to identifier-exact and
    measured the corpus effect (`STALE 27 -> 26`, `OK 113 -> 114`).  Until T29
    nothing pinned it: reverting the filter left all 11 tests green while the real
    corpus silently regained a false STALE (`89 ok / 1 stale` -> `88 ok / 2
    stale`).  This test is that pin.

    Mechanism being pinned: the guard picks the symbol whose definition sits
    *closest* to the referenced line, so one prose word that happens to be a
    defined name elsewhere in the target file is enough to drag the row out of its
    range -- and a pointer at a location must not go STALE off prose.  `GhostThing`
    is deliberately undefined in the target, so under the tightening the row has no
    resolvable symbol at all (OK); the loose form resolves the prose word `delete`
    at line 40, i.e. 38 lines away (STALE).
    """
    spec_line = "See `crates/one/target.py:2` -- **Handling `GhostThing` when delete runs**."

    # The tightened semantics, asserted directly on the anchor set.
    symbols = guard._symbols_on(spec_line)
    assert "GhostThing" in symbols, "the tick span must still be an anchor"
    assert "delete" not in symbols, "prose inside a bold span is not an anchor"

    target = "\n".join(["# filler"] * 39 + ["def delete():", "    pass"])
    _write_files(
        guard.ROOT,
        {
            "crates/one/target.py": target,
            ".trellis/spec/backend/bold-spec.md": spec_line + "\n",
        },
    )

    rows = [r for r in guard.collect() if r["kind"] == "ref"]
    assert len(rows) == 1
    row = rows[0]
    assert row["target"] == "crates/one/target.py"
    assert row["symbol"] is None, "the prose word must not become the row's symbol"
    assert row["verdict"] == "OK", "no resolvable symbol -> no offset -> OK"


# --------------------------------------------------------------------------
# Two roots (T41 / #691)
#
# The ticket's whole content is scope, so every test here is about the SECOND
# root: that it reaches the verdict (A/B/C), that it is what makes A/B/C
# visible rather than incidental (D, the necessary-condition proof), that the
# two namespaces cannot cover for one another (E), and that a rule written for
# the docs namespace is corpus-checked like any other (F).
# --------------------------------------------------------------------------


def test_both_roots_are_scanned(guard):
    """A spec under `docs/` must produce rows, and the rows must say which root."""
    _write_files(
        guard.ROOT,
        {
            "crates/one/target.py": "def f():\n    return 1\n",
            ".trellis/spec/backend/spec.md": "see `crates/one/target.py:1`\n",
            "docs/architecture/note.md": "see `crates/one/target.py:2`\n",
        },
    )
    rows = [r for r in guard.collect() if r["kind"] == "ref"]
    assert {r["spec"] for r in rows} == {
        ".trellis/spec/backend/spec.md",
        "docs/architecture/note.md",
    }, rows
    assert {r["verdict"] for r in rows} == {"OK"}, rows


def test_docs_reference_with_a_wrong_directory_is_structural(guard):
    """Ablation A -- the shape that was actually broken in the real repo
    (`uc-types/src/agent.rs` where the file lives at `crates/uc-types/src/agent.rs`)."""
    _write_files(
        guard.ROOT,
        {
            "crates/one/target.py": "x = 1\n",
            "docs/architecture/note.md": "see `one/target.py:1`\n",
        },
    )
    rows = [r for r in guard.collect() if r["kind"] == "ref"]
    assert [r["verdict"] for r in rows] == ["PATH_FORM"], rows


def test_docs_reference_past_the_end_is_structural(guard):
    """Ablation B."""
    _write_files(
        guard.ROOT,
        {
            "crates/one/target.py": "x = 1\n",
            "docs/architecture/note.md": "see `crates/one/target.py:99`\n",
        },
    )
    rows = [r for r in guard.collect() if r["kind"] == "ref"]
    assert [r["verdict"] for r in rows] == ["OUT_OF_RANGE"], rows


def test_docs_reference_to_a_nonexistent_file_is_structural(guard):
    """Ablation C."""
    _write_files(
        guard.ROOT,
        {
            "docs/architecture/note.md": "see `crates/one/ghost.py:1`\n",
        },
    )
    rows = [r for r in guard.collect() if r["kind"] == "ref"]
    assert [r["verdict"] for r in rows] == ["MISSING_FILE"], rows


def test_the_docs_root_is_what_makes_those_visible(guard):
    """Ablation D -- the necessary-condition proof.

    The same corpus, with the second root removed, reports NOTHING.  Without
    this, A/B/C could be passing on some incidental property of the fixture
    (e.g. the guard reading a directory it was not asked to read).
    """
    _write_files(
        guard.ROOT,
        {
            "crates/one/target.py": "x = 1\n",
            "docs/architecture/note.md": (
                "a `one/target.py:1`\nb `crates/one/target.py:99`\nc `crates/one/ghost.py:1`\n"
            ),
        },
    )
    with_docs = [r["verdict"] for r in guard.collect() if r["kind"] == "ref"]
    assert with_docs == ["PATH_FORM", "OUT_OF_RANGE", "MISSING_FILE"], with_docs

    guard.SPEC_ROOTS = (guard.ROOT / ".trellis" / "spec",)
    without_docs = [r for r in guard.collect() if r["kind"] == "ref"]
    assert without_docs == [], without_docs


def test_a_short_name_cannot_serve_two_namespaces(guard):
    """Ablation E -- namespace isolation.

    A rule is keyed by the path RELATIVE TO ITS ROOT, which was unambiguous with
    one root.  With two, the same short can exist under each, and a rule written
    for one would silently fire in the other.  Asserted against the corpus.
    """
    _write_files(
        guard.ROOT,
        {
            "crates/one/target.py": "x = 1\n",
            ".trellis/spec/guides/twin.md": "see `crates/one/target.py`\n",
            "docs/guides/twin.md": "see `crates/one/target.py`\n",
        },
    )
    problems = guard.exemption_self_check(guard.collect())
    assert any("not namespace-unique" in p for p in problems), problems
    assert any("guides/twin.md" in p for p in problems), problems


def test_a_docs_rule_is_corpus_checked_like_any_other(guard):
    """Ablation F -- the rule added for `docs/agents/domain.md` is not a blanket.

    It carries a declared hit count, so when its mentions stop matching the rule
    is reported dead/drifted rather than quietly widening.
    """
    guard.MENTION_EXEMPT = (("agents/domain.md", "CONTEXT.md", 2, "fixture rule"),)
    _write_files(
        guard.ROOT,
        {
            "docs/agents/domain.md": "read `CONTEXT.md`, `CONTEXT.md` and `CONTEXT.md`\n",
        },
    )
    problems = guard.exemption_self_check(guard.collect())
    assert any("hit count drifted" in p for p in problems), problems
    assert any("declares 2" in p for p in problems), problems


def test_real_corpus_docs_root_is_live():
    """The second root is not decorative in the real repo.

    `docs/` contributes specs to the corpus, CONTEXT.md mentions resolve to the
    T19-seeded root authority (0 dangling), and the exemption tables stay in sync.
    """
    guard = _load_guard()
    rows = guard.collect()
    docs_specs = sorted({r["spec"] for r in rows if r["spec"].startswith("docs/")})
    assert len(docs_specs) >= 6, docs_specs
    assert guard.exemption_self_check(rows) == []

    context_dangling = [
        r for r in rows if r["ref"] == "CONTEXT.md" and r["verdict"] == guard.DANGLING
    ]
    context_resolved = [
        r for r in rows if r["ref"] == "CONTEXT.md" and r["verdict"] == guard.MENTION_OK
    ]
    # T19 seeded root CONTEXT.md: prior domain.md / D9 / map dangling mentions resolve.
    assert context_dangling == []
    assert len(context_resolved) >= 6, context_resolved


# --------------------------------------------------------------------------
# The real corpus
# --------------------------------------------------------------------------


def test_real_corpus_exemption_tables_are_in_sync():
    """Every documented rule still matches, and every banner is still declared."""
    guard = _load_guard()
    assert guard.exemption_self_check(guard.collect()) == []


def test_real_corpus_has_no_untriaged_dangling_mention():
    """The repo's own claim, deliberately not a property of the tool.

    A new dangling mention fails here on purpose: the fix is a one-line reasoned
    rule, and the failure mode being avoided is an untriaged pointer that
    nobody notices.  Measured 2026-09-17 (T26): 47 dangling -> 41 exempt, 0
    unclassified.
    """
    guard = _load_guard()
    unclassified = [
        (r["spec"], r["spec_line"], r["ref"])
        for r in _dangling_rows(guard)
        if guard._mention_exemption(r["spec"], r["ref"]) is None
    ]
    assert unclassified == []


def test_repo_index_is_built_from_git_not_from_the_filesystem():
    """The index must not see files git does not track.

    Regression for the defect CI caught on this ticket's first run: the index
    was an `os.walk`, so `.codex/config.toml` -- gitignored by `.gitignore:90`
    and therefore absent from a fresh checkout -- resolved this repo's only
    `config.toml` mention on a developer machine while CI reported it dangling.
    One commit, two answers.

    Honest limit: this comparison can only FAIL where such a local file exists.
    In CI's fresh checkout an `os.walk` returns the same set as git, so this test
    would have passed there even with the bug -- the untriaged-mention test above
    is the one CI sees.
    """
    guard = _load_guard()
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=str(guard.ROOT), capture_output=True)
    if listed.returncode != 0:
        pytest.skip("not a git checkout")
    tracked = {rel for rel in listed.stdout.decode("utf-8").split("\0") if rel}
    indexed = {p for paths in guard._repo_index().values() for p in paths}
    assert sorted(indexed - tracked) == [], "index sees files git does not track"


# --------------------------------------------------------------------------
# Unanchored references (T42 / #692)
#
# A located reference is verifiable only through one of the two advisory
# anchors: the symbol named on the spec line, or the code the line quotes.
# 53 of the 130 references have NEITHER, so their line number is
# unfalsifiable by construction -- measured 2026-09-20: mutating all 60
# (pre-repair) to a different in-range value left the output byte-identical,
# 0/60.
#
# A: the census is reported.  B: the necessary-condition proof -- the
# mutation really is invisible.  C: the positive control -- the same mutation
# IS visible when an anchor exists, so B cannot pass on a no-op mutation.
# D: the caliber is `best is None`, not "no symbol on the line".  E: a
# `path:line` span is a pointer, not quoted code (the false CONTENT_MISMATCH).
# --------------------------------------------------------------------------


def _shape(module):
    """Every field of a reference except the line number itself.

    Both calibers are in here (T43 / #693): a `_shape` comparison is what
    proves a line-number mutation invisible, and it must therefore be able
    to see a change in either one.
    """
    return [
        (
            r["spec"],
            r["spec_line"],
            r["ref"].split(":")[0],
            r["verdict"],
            r["symbol"],
            r["def_line"],
            r["offset"],
            r["unanchored"],
            r["line_unchecked"],
            r["content_candidate_count"],
        )
        for r in module.collect()
        if r["kind"] == "ref"
    ]


def test_a_located_reference_with_nothing_to_check_is_reported(guard):
    """Ablation A -- the "line names nothing" half of the caliber.

    The span is nothing but a path carrying a line number, so the extractor
    declines it outright (T44/#694 -- before that, what saved this row was the
    directory part defeating IDENT_RE, which is exactly why the bare-basename
    shape behaved differently; contrast D).  A and D together are what
    separates the two candidate calibers: a wrong one spelled "the line
    names a symbol" reds D but leaves A green, while a flag that is never
    set reds both -- measured as M1/M2 in the ablation run.
    """
    _write_files(
        guard.ROOT,
        {
            "crates/one/target.py": "import os\ndef run_loop():\n    return 1\n",
            ".trellis/spec/backend/spec.md": "see `crates/one/target.py:2` for the loop\n",
        },
    )
    assert guard._symbols_on("see `crates/one/target.py:2` for the loop") == []
    rows = [r for r in guard.collect() if r["kind"] == "ref"]
    assert [r["verdict"] for r in rows] == ["OK"], rows
    assert [r["unanchored"] for r in rows] == [True], rows
    # It is the *silence* that makes it unanchored, not a failure: neither
    # advisory fires for it, which is the whole point of the flag.
    assert [r["content_candidate_count"] for r in rows] == [0], rows
    assert [r["symbol"] for r in rows] == [None], rows


def test_moving_the_line_number_is_invisible_without_an_anchor(guard):
    """Ablation B -- the necessary-condition proof.

    The claim "its line number cannot be verified" is structural only if the
    mutation is genuinely invisible.  Without this, A could be passing on a
    fixture where the guard never reads the line number at all.
    """
    spec = ".trellis/spec/backend/spec.md"
    _write_files(
        guard.ROOT,
        {
            "crates/one/worker.py": "import os\ndef run_loop():\n    return 1\n",
            spec: "see `worker.py:2` for the loop\n",
        },
    )
    first = _shape(guard)
    _write_files(guard.ROOT, {spec: "see `worker.py:3` for the loop\n"})
    assert _shape(guard) == first


def test_the_same_mutation_is_visible_once_an_anchor_exists(guard):
    """Ablation C -- the positive control for B.

    Same corpus shape and the same one-token mutation, but the line now names
    a symbol that has a definition.  The reference moves OK -> STALE, so the
    guard does read line numbers and B\'s silence is about the missing anchor.
    Real-corpus counterpart (measured 2026-09-20): the same mutation moved the
    stale count 7 -> 6.
    """
    spec = ".trellis/spec/backend/spec.md"
    body = (
        "# one\n# two\n# three\n# four\n# five\n# six\n# seven\n"
        "# eight\n# nine\ndef run_loop():\n    return 1\n# twelve\n"
    )
    _write_files(
        guard.ROOT, {"crates/one/worker.py": body, spec: "see `worker.py:10-12` (`run_loop`)\n"}
    )
    inside = [
        (r["verdict"], r["offset"], r["unanchored"]) for r in guard.collect() if r["kind"] == "ref"
    ]
    _write_files(guard.ROOT, {spec: "see `worker.py:2-4` (`run_loop`)\n"})
    outside = [
        (r["verdict"], r["offset"], r["unanchored"]) for r in guard.collect() if r["kind"] == "ref"
    ]
    assert inside == [("OK", None, False)], inside
    assert outside == [("STALE", 8, False)], outside


def test_a_symbol_with_no_definition_still_counts_as_unanchored(guard):
    """Ablation D -- the caliber, asserted directly.

    The line DOES name a symbol: `never_defined` is an ordinary identifier, not
    a path token, so the extractor keeps it -- and nothing in the repo defines
    it.  A caliber spelled as "the spec line names no symbol" would report
    False here and silently drop every such reference from the census.

    T44/#694 rewrote this fixture.  It used to rest on a *phantom*: `worker`,
    bitten out of the path token `worker.py:2`, also had no definition.  That is
    precisely the shape this ticket removed, so the distinction has to be built
    from a real identifier now -- which is the more honest fixture anyway, since
    81 of the 130 real reference lines name something with no definition
    anywhere.  Quoting it in bold rather than in backticks is load-bearing: a
    `_`-bearing inline span would also become a *content candidate*, and the
    line would stop being unanchored for an unrelated reason.
    """
    assert guard._symbols_on("see `worker.py:2` for **never_defined**") == ["never_defined"]
    _write_files(
        guard.ROOT,
        {
            "crates/one/worker.py": "import os\ndef run_loop():\n    return 1\n",
            ".trellis/spec/backend/spec.md": "see `worker.py:2` for **never_defined**\n",
        },
    )
    rows = [r for r in guard.collect() if r["kind"] == "ref"]
    assert [r["unanchored"] for r in rows] == [True], rows
    assert [r["symbol"] for r in rows] == [None], rows
    assert [r["content_candidate_count"] for r in rows] == [0], rows


def test_a_path_pointer_is_a_pointer_not_quoted_code(guard):
    """Ablation E -- the false CONTENT_MISMATCH source (#692).

    Both parsers declined this shape for the wrong reason: the suffix test
    sees `.md:134` (not a code extension) and PATH_SPAN_RE did not list `md`,
    so a `path:line` POINTER reached the content-candidate branch as if it
    were quoted code and could never occur in the target.  Real corpus effect:
    `1 of 134 have no matching quoted content`, on `p2-recon.md:67`.
    """
    assert pathlib.PurePath("guide.md:134").suffix == ".md:134"
    assert guard.PATH_SPAN_RE.fullmatch(".trellis/spec/guides/guide.md:134")
    assert guard.PATH_SPAN_RE.fullmatch("crates/one/worker.py:2-4")
    matched, candidates = guard._content_anchor(
        "see `worker.py:2` cf `.trellis/spec/guides/guide.md:134`", "x = 1\n"
    )
    assert candidates == [], candidates
    assert matched is None


def test_a_doc_pointer_on_the_line_does_not_fake_a_content_mismatch(guard):
    """Ablation E, end to end: the advisory itself must stay silent."""
    _write_files(
        guard.ROOT,
        {
            "crates/one/worker.py": "import os\ndef run_loop():\n    return 1\n",
            "docs/architecture/note.md": (
                "see `crates/one/worker.py:2` as written in `docs/guides/other.md:9`\n"
            ),
        },
    )
    rows = [r for r in guard.collect() if r["kind"] == "ref"]
    assert [r["content_candidate_count"] for r in rows] == [0], rows
    assert [r["content_ok"] for r in rows] == [True], rows


def test_real_corpus_unanchored_census_is_reported():
    """The count this ticket is about, measured on the real corpus.

    Moving any of these changes this number in the same commit, which is the
    only thing keeping it from being a comment.  Each repair decrements it:
    60 pre-repair -> 57 (one false content candidate removed) -> 53 (the four
    symbol anchors below).
    """
    guard = _load_guard()
    rows = guard.collect()
    refs = [r for r in rows if r["kind"] == "ref"]
    assert len(refs) == 320, len(refs)
    assert sum(1 for r in refs if r["unanchored"]) == 124
    # 271 -> 275 across the P2-baseline window (re-measured 9be830df -> HEAD
    # on the red-main repair ticket, keyed on spec+line+ref then re-checked by
    # (ref, verdict) multiset to survive P2's +2 line shift in
    # agent-capability-spec.md): +3 from the new runtime-policy-spec.md:5,6,7
    # (p2-policy doc, worker-service spec, agent-capability spec -- all
    # backticked) and +1 from agent-capability-spec.md's new backticked
    # runtime-policy-spec.md link. worker-service-spec.md's two added
    # runtime-policy links are plain markdown (not backticked), so the guard
    # never sees them -- net 0 there. All four are MENTION_RESOLVED, so the
    # unclassified count is untouched.
    # Architecture refresh removes three duplicate backticked launcher paths
    # (run-omp.sh, run-gateway.sh, run-cluster.sh) from docs/architecture.md:
    # 275 -> 272; the launch commands remain documented in both READMEs.
    # 278 -> 285 -> 290 -> 291 -> 290 -> 291 -> 297 -> 305 -> 308 -> 309 -> 322
    # -> 324 -> 325 -> 326 -> 328 -> 331 -> 334 -> 336. The 334 -> 336 move is
    # the model-routing section naming routing.py and its test. (Both resolve
    # only once tracked: the guard indexes with `git ls-files`, so an
    # untracked routing.py shows as dangling until the commit lands.)
    # The 331 -> 334 move is the
    # budget section naming budget.py and its test (twice: section + F7 row).
    # The 328 -> 331 move is the contract section naming contract.py and its
    # test (twice: section + F6 row).
    # The 326 -> 328 move is the progress-detector section naming progress.py
    # and its test. The 325 -> 326 move is the
    # outbox-identity test named in the same doc section. The 324 -> 325 is the
    # workspace branch-push test. The
    # 322 -> 324 move is the effect-ledger section naming effect_ledger.py
    # and its arbiter test. The 309 -> 322 move is that
    # doc's first landing, which backtick-names eleven existing files --
    # runtime_state.py and test_merge_arbiter.py twice each. All are
    # MENTION_RESOLVED, so the unclassified count is untouched.
    # The move before that is the DeepSeek Search/Fetch OMP tools note in
    # omp-tools-spec.md (deepseek-web-bridge / deepseek_web). The 305 -> 308
    # move is the hy-memory cognitive-memory backend doc (docs/hy-memory.md),
    # which backtick-names three implementation files (sandbox.py,
    # docker/docker-compose.dsec.yml as the compose-merge precedent, and
    # tests/python/test_hy_memory_integration.py); all three are
    # MENTION_RESOLVED, so the unclassified count is untouched.
    # The move before that is
    # the dsec DeepSeek sandbox environment doc (docs/dsec-sandbox.md), which
    # backtick-names its eight implementation files (sandbox_dsec.py,
    # harness_deepseek.py, sandbox.py, registry.py,
    # docker/docker-compose.dsec.yml, run-dsec.sh,
    # tests/python/test_dsec_sandbox_env.py, test_sandbox_env_allowlist.py).
    # All eight are MENTION_RESOLVED, so the unclassified count is untouched.
    # Earlier moves: the
    # implementable uc-metainfer/1 contract doc (docs/metainfer-service-contract.md),
    # which names the four endpoints' consuming modules and its own test file,
    # plus the link to it from docs/inference-infra.md; the
    # typing rules in type-safety.md; gotcha/convention sections 7a/7b in
    # inference-infra-spec.md (service_contract.py, runner.py, resources.py,
    # crates/uc-types/src/error.rs, the component-guidelines path); the
    # "Toolchain Lockstep With CI" section in quality-guidelines.md (ci-rust.yml
    # and the two files holding the tonic::Status rule); and the real-GPU
    # evidence section in docs/metainfer-reliability-verification.md. Every one
    # is MENTION_RESOLVED (the guard reports 0 unclassified), so the unclassified
    # count is untouched. Upstream file paths are named WITHOUT their extension
    # so the guard resolves them against this repo rather than calling them
    # dangling -- `test_app_core` rather than `metainfer/server/tests/...py`.
    # The context-compiler risk slice added two more resolved mentions: the
    # §6 increment note names tests/python/test_context_compiler.py and
    # tests/python/test_model_routing.py (both exist, so still 0 unclassified),
    # which moved the census 336 -> 338. The manifest-outbox slice added two
    # more (python/ultimate_coders/context_outbox.py and
    # tests/python/test_context_outbox.py, both resolved): 338 -> 340. The
    # cache-affinity slice named tests/python/test_context_compiler.py again
    # in its §6 note (already counted once, now twice): 340 -> 341. The
    # task-wide manifest scan named
    # tests/python/test_dashboard_context_manifests.py in the same note
    # (resolved): 341 -> 342. The dashboard panel slice named
    # dashboard/src/components/panels/ContextManifestPanel.tsx (resolved):
    # 342 -> 343. Its test file dashboard/tests/contextManifests.test.mjs was
    # at that point INVISIBLE to this census -- `mjs` was in no suffix list,
    # which is exactly how the gap surfaced: a doc named a real file and the
    # count did not move. Teaching the regexes `mjs` and `jsonl` (the Trellis
    # ledgers being the other real extension in the same condition) made both
    # citations count: 343 -> 345, both resolved. The mechanism is pinned by
    # test_mjs_and_jsonl_citations_count_as_mentions, and the non-addition of
    # `lock` by test_a_lock_suffix_is_still_not_a_path. The manifest recency
    # read (ContextManifestOutbox.recent / order=recent) named
    # tests/python/test_context_outbox.py a second time in the same §6 note
    # (already counted once, now twice): 345 -> 346, resolved. The
    # window-vs-total note named dashboard/tests/contextManifests.test.mjs a
    # second time: 346 -> 347, resolved.
    # Agent Trust/Eval wayfinder docs (assessment + map + D1–D8) add 39
    # resolved/exempt path mentions under docs/architecture/agent-trust-eval/
    # (347 -> 386). D2 names the agent-generated correctness harness without a
    # path-shaped backtick so it does not open an untriaged dangling mention;
    # unclassified stays 0.
    # D4–D8 decided: map Decisions so far cites routing.py once more (386 -> 387),
    # still resolved; unclassified stays 0.
    # P0 spec + tickets/01–06 add zero path-shaped backticks (module/interface
    # names only); mention census stays 387, unclassified stays 0.
    # T1 eval_role: inference-infra-spec §7-eval-role names test_eval_role.py and
    # test_inference_oracle.py (387 -> 389), both resolved; unclassified stays 0.
    # T2 report uplift: §7-report-uplift adds three mentions including two
    # runtime report.json names (exempt) (389 -> 392); unclassified stays 0.
    # T3 independent re-eval: §7-independent-reeval names
    # test_independent_reeval.py and test_inference_reliability.py
    # (392 -> 394), both resolved; unclassified stays 0.
    # T4 dual-gate: §7-dual-gate names test_dual_gate_accept.py
    # (394 -> 395), resolved; unclassified stays 0.
    # T5 completion_conditions: completion-conditions-spec + ticket 05 status
    # name contract.py, completion_conditions.py, and the two seam tests
    # (395 -> 400), all resolved once the new module/test are tracked;
    # unclassified stays 0.
    # T6 completion adapters: completion-conditions-spec names
    # test_completion_adapters.py (400 -> 401), resolved; unclassified stays 0.
    # T7 approx rank-agreement: §7-approx-rank-agreement names
    # test_approx_rank_agreement.py (401 -> 402), resolved; unclassified stays 0.
    # T8 approx prune: §7-approx-prune names metainfer_service/execution.py and
    # test_approx_prune.py (402 -> 404), both resolved; unclassified stays 0.
    # T9 typed reviewers: typed-review-spec + ticket 09 status name
    # python/ultimate_coders/agent/typed_review.py, review.py,
    # tests/python/test_typed_reviewers.py, and the full module path again
    # (404 -> 408), all resolved; unclassified stays 0.
    # T10 reviewer CV thresholds: typed-review-spec regeneration + ticket 10
    # status name typed_review_thresholds.py, the schema fixture, the new
    # test module, and short typed_review.py (408 -> 413), all resolved;
    # unclassified stays 0.
    # T11 hy-memory supersede: hy-memory-supersede-spec.md names hy_memory.py,
    # engine_mcp.py, test_hy_memory_supersede.py, and
    # test_hy_memory_integration.py; docs/hy-memory.md adds the new supersede
    # test path (413 -> 418), all resolved; unclassified stays 0.
    # T12 hy-memory auto-context: hy-memory-auto-context-spec.md names
    # hy_memory.py, context_compiler.py, worker.py,
    # test_hy_memory_auto_context.py, test_hy_memory_supersede.py, and
    # test_hy_memory_integration.py; docs/hy-memory.md adds the auto-context
    # test path (418 -> 425), all resolved; unclassified stays 0.
    # T13 stall signal surface: stall-redispatch-spec.md names
    # stall_redispatch.py, worker.py, progress.py (×5 short),
    # test_stall_signal_surface.py, and test_progress_detector.py
    # (425 -> 436), all resolved; unclassified stays 0.
    # T14 same-contract redispatch: stall-redispatch-spec.md adds
    # orchestrator.py and test_stall_agent_redispatch.py; ticket 14 status
    # names stall_redispatch.py and progress.py (436 -> 440), all resolved;
    # unclassified stays 0.
    # T15 NetworkMode real enforcement: network-mode-spec.md names
    # network_mode.py, sandbox.py, test_network_mode_enforce.py (×2),
    # ticket 15, spec-p2.md, and D8; ticket 15 status names the module,
    # sandbox.py, and the test (440 -> 450), all resolved; unclassified stays 0.
    # T16 default-offline allowlist: network-mode-spec.md adds
    # sandbox_dsec.py, nats_worker.py, worker.py, test_network_allowlist.py
    # (×2), and ticket 16; ticket 16 status names test_network_allowlist.py
    # (450 -> 457), all resolved; unclassified stays 0.
    # T17 Landlock FS: landlock-fs-spec.md names landlock.py, sandbox.py,
    # test_landlock_fs.py (×2), network-mode-spec.md, ticket 17, spec-p2,
    # D8; ticket 17 status names landlock.py, sandbox.py, test_landlock_fs.py;
    # network-mode-spec cross-link; dsec-sandbox posture note
    # (457 -> 470), all resolved; unclassified stays 0.
    # P3 D9/D10 decisions: D9 cites docs/agents/domain.md + CONTEXT.md×3;
    # map cites CONTEXT.md; D10 cites check-readme-ci-table.py +
    # verify-sse-latency.py (470 -> 477); CONTEXT.md dangling exempt; unclassified 0.
    # T19 CONTEXT ontology loader: seed CONTEXT.md resolves prior dangling
    # CONTEXT mentions; ontology-loader-spec + ticket 19 status name
    # ontology.py, CONTEXT.md, test_ontology_loader.py; backend index + map
    # cite CONTEXT.md / ontology surfaces (477 -> 492), all resolved or still
    # triaged; unclassified stays 0.
    # T20 ontology MCP read-only: ontology-loader-spec MCP splice + ticket 20
    # landing notes name engine_mcp.py, ontology.py, test_ontology_mcp.py
    # (and related CONTEXT / ontology surfaces) (492 -> 500 on T20 alone).
    # T21 docs numeric pin CI: map + ticket 21 landing names the manifest,
    # checker, test, and workflow (492 -> 500 on T21 alone). Merged:
    # 492 + 8 + 8 = 508, all resolved; unclassified stays 0.
    # 2026-11-05: the PR01 state-machine note added two prose path mentions
    # (`server.rs`, the documented `task-submit:` key prefix) that are not
    # references -- mentions are advisory and neither is a `path:line`.
    # 2026-11-07: V8 upgrade wayfinder + Decision Record P0 (assessment/map/
    # D1–D6/spec/tickets/ADR/decision_record.py + tests + decision-record-spec)
    # add resolved path mentions (689 -> 712); unclassified stays 0.
    # 2026-11-07 later: V8 P1 MetaInfer EffectLedger receipts (D7/spec-p1/
    # tickets 04–06 + test_metainfer_effects.py + inference-infra notes)
    # (712 -> 720); unclassified stays 0.
    # 2026-11-07 P2: coding Champion/Challenger (D8/spec-p2/tickets 07–09 +
    # coding_challenger.py + coding-challenger-spec) (720 -> 731).
    # 2026-11-07 P3: replan proposal T18a (D9/spec-p3/tickets 10–12 +
    # test_replan_proposal.py + governance notes) (731 -> 738).
    # Plus replan-proposal-spec.md path mentions (738 -> 745).
    # 2026-11-07 P4: graph cutover runbook + dry-run (D6/D10/spec-p4/
    # tickets 13–15 + graph-cutover-runbook-spec + readiness script/tests)
    # (745 -> 768); unclassified stays 0.
    # 2026-11-07 P5: MVP closeout (D11 / map Later → trust-eval ticket 18)
    # (768 -> 769); unclassified stays 0.
    # 2026-11-07 T18b: replan execute checklist (D12 / spec-t18b / tickets
    # 17–18 + replan-execute-checklist-spec.md naming proactive_service.rs /
    # proactive.rs) (769 -> 775); unclassified stays 0.
    # 2026-11-07 T18c: durable replan accounting (D13/spec-t18c/tickets 19–20 +
    # replan-accounting-spec.md) (775 -> 783).
    # 2026-11-08 T18d: replan execute readiness (D14/spec-t18d/tickets 21–22 +
    # runbook + dry-run + replan-execute-readiness-spec.md path mentions)
    # (783 -> 801); unclassified stays 0.
    # 2026-11-08 T18 precursor closeout (D15/spec-t18-closeout backticks map.md)
    # (801 -> 802); unclassified stays 0.
    # 2026-11-08 P6 MetaInfer kill/control receipts (D16/spec-p6/tickets 24–25 +
    # inference-infra flag note + agent-os §5/§7) (802 -> 808); unclassified
    # stays 0. Refs/OK/STALE/calibers unchanged: the new prose names paths
    # without `path:line` pointers.
    # 2026-11-08 P7 local tool receipts (D17/spec-p7/tickets 26–27 + agent-os §5
    # + architecture.md/D5 notes) (808 -> 814); unclassified stays 0. Refs stay
    # unchanged for the same reason.
    # 2026-11-08 P8 confirmed effects for the watchdog (D18/spec-p8/tickets
    # 28–29 + agent-os §5 + PR06 §6.5) (814 -> 821); unclassified stays 0.
    # 2026-11-08 P9 Decision Record dashboard trail (D19/spec-p9/tickets 30–31 +
    # the dashboard lib/panel/test names + map/agent-os/assessment/architecture)
    # (821 -> 838); unclassified stays 0. Refs stay unchanged: the new prose
    # names paths without `path:line` pointers.
    # 2026-11-08 P10 decisions trail paging (D20/spec-p10/tickets 32–33 +
    # map/agent-os/assessment/architecture/D19 note) (838 -> 843); unclassified
    # stays 0.
    # 2026-11-09 P11 decisions trail subtask scope (D21/spec-p11/tickets 34–35 +
    # map/agent-os/assessment/architecture/D19 note) (843 -> 846); unclassified
    # stays 0.
    # 2026-11-09 trust-eval P4 workload role (D11/spec-p4/tickets 23–24 +
    # agent-trust-eval map + agent-os §5) (846 -> 851); unclassified stays 0.
    # 2026-11-09 trust-eval P5 label boundary (D12/spec-p5/tickets 25–26 +
    # agent-trust-eval map + agent-os §5) (851 -> 857); unclassified stays 0.
    # 2026-11-09 workload role checkpoint provenance (T27/spec-p4 note +
    # ticket 27 + agent-os §5) (857 -> 859); unclassified stays 0.
    # 2026-11-09 label provenance at registration (T28/spec-p5 note + ticket 28 +
    # agent-os §5) (859 -> 862); unclassified stays 0.
    # 2026-11-09 MetaInfer receipt settlement (T36/D16 note + ticket 36 + v8 map +
    # agent-os §5) (862 -> 868); unclassified stays 0.
    # 2026-11-09 reconcile leases (T37/spec-p1 + ticket 37 + v8 map + agent-os §5)
    # (868 -> 870); unclassified stays 0.
    # 2026-11-09 reconcile fencing (T38/spec-p1 + ticket 38 + v8 map) (870 -> 874);
    # unclassified stays 0.
    # 2026-11-09 merge receipt branch scope (D22/spec-p12/tickets 39–40 + v8 map +
    # D18 note + agent-os §5) (874 -> 878); unclassified stays 0.
    # 2026-11-09 worker effect scope test (ticket 41 + v8 map P8 line) (878 -> 879);
    # unclassified stays 0.
    # 2026-11-09 receipts/reconcile docs (ticket 42 + v8 map P12 line + architecture.md
    # + inference-infra.md) (879 -> 885); unclassified stays 0.
    # 2026-11-09 receipts read surface (D23/spec-p13/tickets 43–44 + v8 map +
    # inference-infra.md + agent-os §5) (885 -> 890); unclassified stays 0.
    # 2026-11-09 receipt queue view (D24/spec-p14/tickets 45–46 + v8 map +
    # agent-os §5) (890 -> 897); unclassified stays 0.
    # 2026-11-09 cursor parity + view addressability (T47/ticket 47 + spec-p13 line
    # + v8 map) (897 -> 901); unclassified stays 0.
    # 2026-11-09 NATS retry robustness (T48/ticket 48 + v8 map follow-up line)
    # (901 -> 903); unclassified stays 0.
    # 2026-11-09 async task hygiene guard (T49/guard script + test + ticket 49 +
    # v8 map follow-up line) (903 -> 906); unclassified stays 0.
    # 2026-11-09 subprocess timeouts (T50/guard script + test + ticket 50 +
    # workflow + README + v8 map line) (906 -> 913); unclassified stays 0.
    # 2026-11-09 exception swallow reasons (T51/guard + test + ticket 51 +
    # workflow + README + v8 map line) (913 -> 918); unclassified stays 0.
    # 2026-11-09 receipts auth over HTTP (T52/ticket 52 + v8 map line + spec-p13
    # note) (918 -> 919); unclassified stays 0.
    # 2026-11-09 shortcut hints (T53/ticket 53 + v8 map line + lib/component refs)
    # (919 -> 924); unclassified stays 0.
    # 2026-11-09 NATS publisher follows its client (T54/ticket 54 + v8 map line +
    # test refs) (924 -> 928); unclassified stays 0.
    # 2026-11-09 reconcile claim concurrency (T55/ticket 55 + v8 map line + test
    # refs) (928 -> 930); unclassified stays 0.
    # 2026-11-10 arbiter ledger survives a transient failure (T56/ticket 56 +
    # v8 map line + test refs) (930 -> 932); unclassified stays 0.
    # 2026-11-10 claim held elsewhere (T57/ticket 57 + v8 map line + arbiter and
    # workspace test refs) (932 -> 937); unclassified stays 0.
    # 2026-11-11 operator settlement backend identity (T58/ticket 58 + v8 map line
    # + settle-path test refs) (937 -> 940); unclassified stays 0.
    # 2026-11-11 protoc install steps removed (T59/ticket 59 + v8 map line + the
    # build.rs reference in the ticket) (940 -> 941); unclassified stays 0.
    # 2026-11-12 workspace recovery tested (T60/ticket 60 + v8 map line + the
    # test file's own refs) (941 -> 945); unclassified stays 0.
    # 2026-11-13 concurrency cap claimed (T61/ticket 61 + v8 map line) (945 ->
    # 947); unclassified stays 0.
    # 2026-11-13 token buckets cannot be poisoned (T62/ticket 62 + v8 map line)
    # (947 -> 949); unclassified stays 0.
    # 2026-11-13 pathless repo reindex (T63/ticket 63 + v8 map line + the indexer
    # test refs) (949 -> 951); unclassified stays 0.
    # 2026-11-14 streaming sandbox deadline (T64/ticket 64 + v8 map line + the
    # test file's own refs) (951 -> 954); unclassified stays 0.
    # 2026-11-14 Windows tree kill (T65/ticket 65 + v8 map line + the test file's
    # own refs) (954 -> 957); unclassified stays 0.
    # 2026-11-14 workspace git timeout (T66/ticket 66 + v8 map line + the test
    # file's own refs) (957 -> 961); unclassified stays 0.
    # 2026-11-14 cleanup reports real removals (T67/ticket 67 + v8 map line + the
    # test file's own refs) (961 -> 964); unclassified stays 0.
    # 2026-11-14 unconfirmed delivery is not success (T68/ticket 68 + v8 map line
    # + the test file's own refs) (964 -> 967); unclassified stays 0.
    # 2026-11-14 one push status vocabulary (T69/ticket 69 + v8 map line + the
    # vocabulary module and the test file's own refs) (967 -> 975); unclassified
    # stays 0.
    # 2026-11-14 showcase scrolls and says what it is (T70/ticket 70 + v8 map
    # line + the homeRuntime module and the two new test files' own refs)
    # (975 -> 981); unclassified stays 0.
    # 2026-11-14 the showcase stops advertising a dashboard it cannot serve
    # (T71/ticket 71 + v8 map line + the CTA derivation cited by the ticket and
    # its tests) (981 -> 989); unclassified stays 0.
    # 2026-11-15 the showcase's numbers come from its arrays (T72/ticket 72 + v8
    # map line + the derivation helpers cited by the ticket and its tests)
    # (989 -> 994); unclassified stays 0.
    # 2026-11-15 the runtime card stops claiming a transport that stopped
    # answering (T73/ticket 73 + v8 map line + the new mode, badge, label,
    # polling gate and CTA note cited by the ticket and its tests)
    # (994 -> 998); unclassified stays 0.
    # 2026-11-17 observed test execution diagnostic names
    # acceptance/test_execution.py in the v10 map row and paragraph
    # (1408 -> 1410); all resolved, unclassified stays 0.
    # V10 #17 cumulative regression names orchestrator.py and worker.py in
    # the map row/paragraph (1410 -> 1413); all resolved, unclassified 0.
    # V10 #9 prefix-cache measurement names harness_local_loop.py in the map
    # row (1413 -> 1414); resolved, unclassified 0.
    # The mutation-augmentation CLI adds its module path to the v10 map row
    # (1414 -> 1415); resolved, unclassified 0.
    # The Rust gateway boundary row names crates/uc-grpc/src/server.rs
    # (1415 -> 1416); resolved, unclassified 0.
    # The gateway cumulative-regression sentence names the server.rs caller
    # (1416 -> 1417); resolved, unclassified 0.
    # V11-V29 architecture maps add module, test, dashboard and verification
    # mentions across the remaining ledger periods (1417 -> 1669, after the
    # deferred AgentStepperPanel mention was made prose); all resolve and the
    # unclassified count stays 0.
    # T70 (hy-memory read-side channels) added the read-supersede and
    # context-compiler test rows to docs/hy-memory.md's test table
    # (1669 -> 1671); resolved, unclassified 0.
    # The V29 #133 wiring note names memory.py and the two write methods
    # (1671 -> 1673); resolved, unclassified 0.
    # The V29 #26 wiring note names snapshot_workspace (1673 -> 1674);
    # resolved, unclassified 0.
    # The V13 #40 wiring note names completion_review.py, CompletionReviewGate
    # and workspace_diff (1674 -> 1676); resolved, unclassified 0.
    # The V18 #70 wiring note names probe_brief.py and UC_PROBE_BRIEF
    # (1676 -> 1678); resolved, unclassified 0.
    # The V21 #89 wiring note names requirement_audit.py,
    # _verify_output_requirements and UC_REQUIREMENT_AUDIT (1678 -> 1680).
    # The V20 #80 wiring note names state_ledger.py, UC_STATE_LEDGER and
    # StateLedger (1680 -> 1682).
    # The V19 #74 wiring note names plan_reuse.py, UC_PLAN_REUSE and
    # _recovery_context_block (1682 -> 1684), then the V29 #135 focus
    # context wiring added its module, test, and map mention (1684 -> 1686),
    # and the V29 #138 rubric wiring added two more (1686 -> 1688), and the
    # V10 #30 history wiring added its module and test (1688 -> 1690).
    # V24 #104 added its test, and V24 #105 names the engine MCP seam, its
    # adapter and the PyO3 binding (1690 -> 1693). V24 #103 names its Rust
    # binding, harness projector and module row (1693 -> 1696). V27 #122 names
    # its Rust binding and Python adapter (1696 -> 1698).
    # The V22 #94 and V14 #46 wiring notes name their adapters and seams
    # (1698 -> 1699); all resolve, unclassified 0.
    # The memory provenance contract draft names the MCP memory seam and the
    # store paths (1699 -> 1701); all resolve, unclassified 0.
    # The phase-1b note names the provenance module and its test
    # (1701 -> 1703); all resolve, unclassified 0.
    # The V28 #129 Rust recall filter names crates/uc-engine/src/memory/mod.rs
    # (1703 -> 1704); resolved, unclassified 0.
    # The V21 #85 vulnerability guard map row names crates/uc-python/src/vuln_guard.rs
    # (1704 -> 1705); resolved, unclassified 0.
    # The V28 #130 dual-rule map row names crates/uc-python/src/dual_rule.rs
    # (1705 -> 1706); resolved, unclassified 0.
    # The V22 #95 monitor firewall map row names crates/uc-python/src/monitor_firewall.rs
    # (1706 -> 1707); resolved, unclassified 0.
    # The V27 #125 token heat map row names crates/uc-python/src/token_heat.rs
    # (1707 -> 1708); resolved, unclassified 0.
    # The V26 #119 seam guard map row names crates/uc-python/src/seam_guard.rs
    # (1708 -> 1709); resolved, unclassified 0.
    # The V23 #99 PRISM map row names crates/uc-python/src/prism_agentcap.rs
    # (1709 -> 1710); resolved, unclassified 0.
    # The V23 #98 germline MCP map row names crates/uc-python/src/germline_mcp.rs
    # (1710 -> 1711); resolved, unclassified 0.
    # The V21 #90 continuous benchmark map row names crates/uc-python/src/continuous_bench.rs
    # (1711 -> 1712); resolved, unclassified 0.
    # The V19 #77 Argus/PMG map row names crates/uc-python/src/argus_pmg.rs
    # (1712 -> 1713); resolved, unclassified 0.
    # The V20 #79 harness awareness map row names crates/uc-python/src/harness_awareness.rs
    # (1713 -> 1714); resolved, unclassified 0.
    # The V29 #136 subagent safety barrier map row names
    # crates/uc-python/src/subagent_safety_barrier.rs
    # (1714 -> 1715); resolved, unclassified 0.
    # The V20 #81 MemSidecar map row names crates/uc-python/src/mem_sidecar.rs
    # (1715 -> 1716); resolved, unclassified 0.
    # The V23 #97 Tenon residency map row names crates/uc-python/src/tenon_residency.rs
    # (1716 -> 1717); resolved, unclassified 0.
    # The V12 #33 Soei ledger row replaces crates/uc-engine/src/lib.rs with
    # crates/uc-python/src/soei_ledger.rs; census stays 1717, unclassified 0.
    # The V28 #128 KV budgeter row adds crates/uc-python/src/kv_metastability.rs
    # (1717 -> 1718); resolved, unclassified 0.
    assert sum(1 for r in rows if r["kind"] == "mention") == 1718


def test_real_corpus_has_no_false_content_mismatch():
    """`1 of 134` -> `0` (T42/#692).

    Honest limit, measured: reverting ONLY the regex no longer reproduces
    the symptom, because this fix's own docstring in the guard quotes the
    example `md:134`, and that substring then satisfies the same content
    test -- the prose that documents the defect masks it.  So this pin is
    reddened by a corpus mutation (a quoted token that stops occurring in
    its target), while the regex revert is pinned by the synthetic
    mechanism test above.
    """
    guard = _load_guard()
    bad = [
        (r["spec"], r["spec_line"], r["ref"])
        for r in guard.collect()
        if r["kind"] == "ref" and not r["content_ok"]
    ]
    assert bad == []


def test_real_corpus_repaired_references_carry_their_symbol():
    """The four corpus repairs are live and load-bearing.

    Each row used to be unanchored.  Asserting the symbol AND its definition
    line (not merely "no longer unanchored") pins that the anchor is the one
    the edit meant: a line number that drifts out of the range turns these
    STALE, which is precisely the judgement that did not exist before.

    The `hook-guidelines.md:109` row is the one that keeps moving, and each
    move was a real repair rather than a pin bump. It used to name
    `orchestrator.py:149-161, refresh_heartbeat` for a `write_memory`
    best-effort pattern that no longer exists in that file at all -- the row had
    drifted from "slightly late" to "citing code that is not there". It now
    names the site that actually does it, `worker.py:1478-1532, _save_checkpoint`,
    and the range covers the definition so the anchor holds. The model-routing
    slice moved the definition from 1369 to 1427 (per-attempt routing and the
    failure-action gates landed above it); the context-compiler risk slice
    moved it again, 1427 -> 1433 (the attempt-0 route now runs before context
    compilation so its risk sizes the budget allocation); the manifest-outbox
    slice moved it a third time, 1433 -> 1457 (`_record_context_manifest`
    landed just above `_is_inference`), the manifest-attempt slice moved
    it a fourth, 1457 -> 1465 (the writer's docstring now states the attempt
    identity it used to hardcode away), and the T12 hy-memory auto-context
    slice moved it a fifth, 1465 -> 1478 (optional coding-memory inject landed
    above the checkpoint helpers), and the T13 stall-signal surface slice
    moved it a sixth, 1478 -> 1489 (`build_stall_signal` attach on progress
    stop landed above the checkpoint helpers), and the T14 same-contract
    redispatch slice moved it a seventh, 1489 -> 1498 (`contract_digest` on
    stall_signal + `result.stall_signal` attach landed above the checkpoint
    helpers), and the T16 allowlist default slice moved it an eighth,
    1498 -> 1504 (`resolve_network_default` on Worker SandboxConfig landed
    above the checkpoint helpers). The V8 Decision Record slice moved it
    again, 1550 -> 1650 (`_record_decision_start` / `_record_decision_terminal`
    and their early-failure call sites landed above the checkpoint helpers;
    the earlier 1504 pin had already drifted to 1550 with intervening
    governance/worker growth). The spec's cited range and this pin were
    re-measured together, not guessed. P7 (D17) moved it 1650 -> 1655: the
    terminal write gained the workspace summary (+5 lines above the helpers).
    P8 (D18) moved it 1655 -> 1685: `confirmed_effect_ids_for` landed above the
    checkpoint helpers (+30 lines). T68 moved it 1685 -> 1713: `_delivery_verdict`
    landed above them too (+28 lines). T69 moved it 1713 -> 1715: the delivery
    gate now imports the shared `push_status` vocabulary (+2 lines). V10 moved
    it 2425 -> 2450: `_drift_hints` and the drift-advisor event parser landed
    above the checkpoint helpers; the cited range 2420-2500 still covers the
    definition. The ExecCritic test-artifact gate moved it 2450 -> 2486:
    `_exec_critic_preflight` and its worker integration landed above the
    checkpoint helpers; the cited range still covers the definition. The
    mandate-envelope preflight moved it 2486 -> 2492: the fail-closed worker
    entry check landed above the checkpoint helpers; the cited range still
    covers the definition. The V9 credential-lease consumer moved it
    2492 -> 2533: the pre-issued lease preflight landed above the checkpoint
    helpers; the spec citation and pin were re-measured to 2533-2587. The V9
    trajectory-export consumer moved it 2537 -> 2557: the TITO exporter and
    its worker integration landed above the checkpoint helpers; the spec
    citation and pin were re-measured to 2557-2611. The AgentRadio NATS
    outbound publish moved it 2557 -> 2585: `_publish_radio` landed above the
    checkpoint helper; the spec citation and pin were re-measured to
    2585-2639. The inbound AgentRadio spool moved it 2585 -> 2591: the spool
    routing landed above the checkpoint helper; the citation and pin were
    re-measured to 2591-2645. T70 (UC memory channels) moved it 2591 -> 2604:
    per-channel compile and retry evidence promotion landed above the
    checkpoint helpers (+13 lines), and the cited range 2591-2645 still covers
    the definition. The repo-wide hardening review moved it 2604 -> 2719, the
V19 #74 wiring moved it to 2752, and the V29 #135 wiring moved it to 2813:
    credential-lease/radio/checkpoint guards landed above `_save_checkpoint`,
    and the spec citation and pin were re-measured to 2813-2873. The V22 #94
    case-safeguard wiring moved it 2813 -> 2874 (the guard helper and prompt
    prelude landed above the checkpoint helpers); the citation and pin were
    re-measured to 2874-2934. The V10 SWE-Doctor retry diagnosis moved it
    2874 -> 2877 (the diagnosis renderer landed above the checkpoint helpers);
    the citation and pin were re-measured to 2877-2937. The V21 #85 vulnerability
    guard helper moved it 2877 -> 2904 (the guard constants and methods landed
    above the checkpoint helpers); the citation and pin were re-measured to
    2904-2964. The V15 #52 SWE-Gate worker helper moved it 2904 -> 2920; the
    citation and pin were re-measured to 2920-2980. The V22 #95 monitor firewall
    worker helper moved it 2920 -> 2938; the citation and pin were re-measured
    to 2938-2998. The architecture-audit gate/focus/telemetry hardening moved it
    2938 -> 2956; the citation and pin were re-measured to 2956-3016.
    Agent-mode profile resolution moved it 2956 -> 3007; the citation and pin
    were re-measured to 3007-3067.
    """
    guard = _load_guard()
    want = {
        (".trellis/spec/backend/database-guidelines.md", 64): (
            "crates/uc-engine/src/memory/short_term.rs",
            "ShortTermMemory",
            36,
        ),
        (".trellis/spec/backend/database-guidelines.md", 131): (
            "crates/uc-engine/src/memory/short_term.rs",
            "list_keys",
            302,
        ),
        (".trellis/spec/frontend/hook-guidelines.md", 19): (
            "crates/uc-engine/src/events.rs",
            "AgentEventType",
            35,
        ),
        (".trellis/spec/frontend/hook-guidelines.md", 109): (
            "python/ultimate_coders/agent/worker.py",
            "_save_checkpoint",
            3007,
        ),
    }
    rows = [
        r for r in guard.collect() if r["kind"] == "ref" and (r["spec"], r["spec_line"]) in want
    ]
    got = {(r["spec"], r["spec_line"]): (r["target"], r["symbol"], r["def_line"]) for r in rows}
    assert got == want
    assert [r["unanchored"] for r in rows] == [False] * 4, rows


def test_real_corpus_line_one_pointers_are_gone():
    """`types.py:1` x4 were pointers at line 1, not references.

    Line 1 of each file is an import, so a `:1` pointer can never be anchored
    and claims nothing checkable.  The four spans lost their line number and
    became mentions, where "the file is gone" is still caught (asserted in
    the type-safety spec: all four resolve as mentions now).
    """
    guard = _load_guard()
    pointers = [
        (r["spec"], r["ref"])
        for r in guard.collect()
        if r["kind"] == "ref"
        and r["start"] == 1
        and r["ref"].split(":")[0] in {"types.py", "memory.py", "query.py", "config.py"}
    ]
    assert pointers == []
    resolved = [
        (r["spec_line"], r["ref"], r["verdict"])
        for r in guard.collect()
        if r["kind"] == "mention" and r["spec"] == ".trellis/spec/frontend/type-safety.md"
    ]
    assert (26, "python/ultimate_coders/agent/types.py", "MENTION_RESOLVED") in resolved
    assert (26, "python/ultimate_coders/config.py", "MENTION_RESOLVED") in resolved


# --------------------------------------------------------------------------
# Line-checkable references: `unanchored` is a subset (T43 / #693)
# A: a content anchor alone leaves the line number unchecked -- the shape T42's
#    count excluded while its wording claimed it.  B: the necessary-condition
#    proof for that wider tier.  C: the positive control, same fixture, one
#    symbol named.  D: the real-corpus census and the nesting between the two
#    calibers.  E: the printed number must be the wider one.
# --------------------------------------------------------------------------


def test_a_content_anchor_alone_leaves_the_line_number_unchecked(guard):
    """Ablation A -- the shape the narrow caliber excluded.

    The spec line quotes `UC_CAP_BROWSER`, which does occur in the target, so
    `content_candidate_count == 1` and T42's caliber reports `unanchored` False.
    But `_content_anchor` is a *file-level* substring test, so the line number
    is still compared against nothing: this row has an anchor AND an
    unverifiable line number at the same time.  The quoted token has to be one
    that is NOT also a symbol with a definition -- `run_loop` would become a
    symbol anchor and the row would stop demonstrating anything.
    """
    spec = ".trellis/spec/backend/spec.md"
    _write_files(
        guard.ROOT,
        {
            "crates/one/worker.py": "import os\n\n\ndef run_loop():\n    return UC_CAP_BROWSER\n",
            spec: "see `worker.py:2` for `UC_CAP_BROWSER`\n",
        },
    )
    rows = [r for r in guard.collect() if r["kind"] == "ref"]
    assert [
        (
            r["verdict"],
            r["content_candidate_count"],
            r["content_ok"],
            r["symbol"],
            r["unanchored"],
            r["line_unchecked"],
        )
        for r in rows
    ] == [("OK", 1, True, None, False, True)], rows


def test_moving_the_line_number_stays_invisible_with_only_a_content_anchor(guard):
    """Ablation B -- the necessary-condition proof for the wider tier.

    Same fixture shape and same one-token mutation as T42's test B, but the line
    also quotes code that is present.  T42's caliber calls this row anchored;
    the mutation is nevertheless invisible, which is the whole reason the
    reported number had to change.  Without this, `line_unchecked` could be a
    flag that is merely set more often.
    """
    spec = ".trellis/spec/backend/spec.md"
    _write_files(
        guard.ROOT,
        {
            "crates/one/worker.py": "import os\n\n\ndef run_loop():\n    return UC_CAP_BROWSER\n",
            spec: "see `worker.py:5` for `UC_CAP_BROWSER`\n",
        },
    )
    first = _shape(guard)
    _write_files(guard.ROOT, {spec: "see `worker.py:4` for `UC_CAP_BROWSER`\n"})
    assert _shape(guard) == first


def test_the_same_fixture_is_visible_once_a_symbol_is_named(guard):
    """Ablation C -- the positive control for B, on the identical corpus.

    Only the spec line differs: it now names `run_loop`, whose definition line
    the target contains.  The identical mutation moves the row OK -> STALE, so
    B's silence is about the missing anchor and not about a dead mutation.
    """
    spec = ".trellis/spec/backend/spec.md"
    _write_files(
        guard.ROOT,
        {
            "crates/one/worker.py": "import os\n\n\ndef run_loop():\n    return UC_CAP_BROWSER\n",
            spec: "see `worker.py:4` (`run_loop`) for `UC_CAP_BROWSER`\n",
        },
    )
    inside = [
        (r["verdict"], r["offset"], r["unanchored"], r["line_unchecked"])
        for r in guard.collect()
        if r["kind"] == "ref"
    ]
    _write_files(guard.ROOT, {spec: "see `worker.py:5` (`run_loop`) for `UC_CAP_BROWSER`\n"})
    outside = [
        (r["verdict"], r["offset"], r["unanchored"], r["line_unchecked"])
        for r in guard.collect()
        if r["kind"] == "ref"
    ]
    assert inside == [("OK", None, False, False)], inside
    assert outside == [("STALE", -1, False, False)], outside


def test_real_corpus_line_unchecked_census_is_reported():
    """The number this ticket is about, measured on the real corpus.

    T42 reported 53 of 130 under a sentence that read "so a changed line number
    cannot be detected".  53 is only the tier with no anchor at all; the
    property belongs to the 104 with no *positional* anchor, and only the 17
    with a symbol anchor have a checked line number.  Moving any of these
    numbers is a same-commit change.
    """
    guard = _load_guard()
    refs = [r for r in guard.collect() if r["kind"] == "ref"]
    located = [r for r in refs if r["verdict"] in ("OK", "STALE")]
    assert len(refs) == 320, len(refs)
    assert len(located) == 248, len(located)
    assert sum(1 for r in located if r["line_unchecked"]) == 189
    assert sum(1 for r in located if r["unanchored"]) == 124
    assert sum(1 for r in located if r["symbol"] is not None) == 59


def test_the_two_calibers_are_nested_and_their_difference_is_content_only():
    """The nesting, plus the difference pinned by its *defining* property.

    "The sets differ" alone would pass for any pair; the subset direction alone
    would pass if `unanchored` were empty; a bare count alone would pass for a
    wrong predicate that happens to move the same number of rows.  So the 51
    are pinned by what makes them the difference: no symbol anchor, at least one
    content candidate, verdict OK.
    """
    guard = _load_guard()
    located = [r for r in guard.collect() if r["kind"] == "ref" and r["verdict"] in ("OK", "STALE")]
    leaked = [
        (r["spec"], r["spec_line"]) for r in located if r["unanchored"] and not r["line_unchecked"]
    ]
    assert leaked == [], leaked
    diff = [r for r in located if r["line_unchecked"] and not r["unanchored"]]
    assert len(diff) == 65, len(diff)
    assert [(r["symbol"], r["content_candidate_count"] > 0, r["verdict"]) for r in diff] == [
        (None, True, "OK")
    ] * len(diff)


def _run_guard(*args):
    """The guard as CI runs it, so the wording comes from the real entry
    point rather than from a helper that could drift from it."""
    proc = subprocess.run(
        [sys.executable, str(GUARD_PATH), *args],
        cwd=str(GUARD_PATH.parents[1]),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


def test_the_summary_number_is_the_wider_one():
    """Ablation E1 -- the defect WAS a wording over-claim, so pin the number.

    T42's summary printed 53 next to "so a changed line number cannot be
    detected".  The number beside that claim is now 104 of 121 located.
    """
    out = _run_guard()
    claim = [line.strip() for line in out.splitlines() if "unchecked line number" in line]
    assert len(claim) == 2, claim  # the advisory and the summary line
    assert claim[1].startswith("189 of 248"), claim[1]
    assert "have NO checkable anchor" not in out


def test_the_default_advisory_reports_the_wider_number():
    """Ablation E2 -- the advisory line is separate code from the summary.

    It is the half a reader sees without `--audit`, and it must carry both
    numbers: the property and the tier.
    """
    out = _run_guard()
    advisory = [
        line
        for line in out.splitlines()
        if line.startswith("ADVISORY:") and "unchecked line number" in line
    ]
    assert len(advisory) == 1, advisory
    assert advisory[0].startswith("ADVISORY: 189 of 248"), advisory[0]
    assert "(124 of them have no anchor at all" in advisory[0], advisory[0]


def test_the_audit_list_marks_the_anchor_free_tier():
    """Ablation E3 -- one row per counted reference, with the 53 marked.

    Counting the rows pins that the list and the count have one source;
    counting the marks pins that the narrower tier is still visible inside
    the wider one.
    """
    out = _run_guard("--audit")
    head = "have an UNCHECKED LINE NUMBER"
    assert out.count(head) == 1
    rest = out.split(head, 1)[1].split("\n", 1)[1]
    rows = [line for line in rest.split("ADVISORY", 1)[0].splitlines() if line.strip()]
    assert len(rows) == 189, len(rows)
    assert sum(1 for line in rows if "<- no anchor at all" in line) == 124


def test_an_ambiguous_row_is_never_anchored(guard):
    """The flags are located-only by construction, and that is pinned HERE.

    An AMBIGUOUS row is the only shape that could have leaked into the
    census, and it cannot: the anchor block sits inside `structural is
    None`, and a `suffix_ambiguous` row skips it entirely.  So such a row
    has `content_candidate_count` 0 even though its line quotes code (which
    also means the quoted-code-absent advisory cannot fire for it) and both
    flags are False.  T43/#693 removed the explicit `and verdict in {\"OK\",
    \"STALE\"}` fence T42 had put on both fields, after measuring it to be a
    no-op -- it could not fire, because the assignment it guards is already
    unreachable from an AMBIGUOUS verdict.  This test keeps that construction
    from regressing.
    """
    _write_files(
        guard.ROOT,
        {
            "crates/one/dup.py": "SOME_TOKEN = 1\n",
            "crates/two/dup.py": "SOME_TOKEN = 2\n",
            ALPHA_PATH: "see `dup.py:1` for `SOME_TOKEN`\n",
        },
    )
    rows = [r for r in guard.collect() if r["kind"] == "ref"]
    assert [
        (
            r["verdict"],
            r["content_candidate_count"],
            r["content_ok"],
            r["unanchored"],
            r["line_unchecked"],
        )
        for r in rows
    ] == [("AMBIGUOUS", 0, True, False, False)], rows


# --------------------------------------------------------------------------
# One "is this a path?" question, one predicate (T44 / #694)
#
# `_symbols_on` used to ask `suffix in CODE_EXT`, which a `path:line` span
# defeats -- `PurePath("worker.py:524").suffix` is `.py:524`, not a code
# extension -- so the span survived and the split produced `worker`, `types`,
# `step_condition` ... as PHANTOM symbols named after files.  `_content_anchor`
# asked `PATH_SPAN_RE or suffix in CODE_EXT`, and T42 had already taught
# PATH_SPAN_RE the `path[:line]` shape.  Two answers to one question.
#
# Measured on the pre-fix tree (`5ee7be2`): 89 of 130 reference lines carried a
# phantom, 115-122 (row, word, target) triples depending on the calibre, and 0
# of them was a definition in its own target.  That is why no VERDICT moves --
# and why a verdict-level test here would have been vacuous, on the fixed code
# and on the broken code alike.
#
# A: the predicate is one function.  B: the bite is gone, and a mixed span
# keeps its real anchor.  C: the two consumers agree -- with the non-emptiness
# assertion that makes agreement mean something.  D: the corpus moves exactly
# where predicted and nowhere else.  E: the hazard tripwire, computed without
# the fixed extractor.
# --------------------------------------------------------------------------


def test_the_path_predicate_is_one_function():
    """Ablation A -- one predicate, two consumers, or they drift apart again.

    Structural rather than behavioural, and deliberately so: the behavioural
    difference is invisible on the corpus (no phantom ever became a `best`), so
    a test that only compared outcomes would pass against the broken code.
    T42 is the precedent -- it fixed the content-anchor side, wrote the reason
    down, and left this side asking the narrower question.
    """
    source = GUARD_PATH.read_text(encoding="utf-8")
    assert source.count("def _is_path_span(span: str) -> bool:") == 1
    # Each half of the question is stated exactly once, inside it.  These
    # anchors are the *code* forms on purpose: the prose form
    # `PATH_SPAN_RE.match(span)` also occurs in the predicate's own docstring,
    # so the first version of this test counted 2 and failed on its own prose.
    assert source.count("pathlib.PurePath(span).suffix in CODE_EXT") == 1
    assert source.count("return bool(PATH_SPAN_RE.match(span)) or") == 1
    assert source.count("if _is_path_span(span):") >= 2


def test_the_predicate_keeps_both_halves_of_the_question(guard):
    """Ablation A2 -- the `path[:line]` half is what T42 contributed.

    Dropping `PATH_SPAN_RE` from the shared predicate (M2) leaves the suffix
    test, which is exactly the narrower question that caused the defect; these
    two shapes are the ones that separate them.  `.py:524` is not a code
    extension, which is the whole mechanism.
    """
    assert pathlib.PurePath("worker.py:524").suffix == ".py:524"
    assert pathlib.PurePath("worker.py:524").suffix not in guard.CODE_EXT
    assert guard._is_path_span("worker.py:524")
    assert guard._is_path_span("crates/one/worker.py:2-4")
    assert guard._is_path_span("guide.md:134")
    assert guard._is_path_span("docs/architecture/note.md")
    # ...and it is not so wide that a real anchor is swallowed
    assert not guard._is_path_span("Task.to_dict")
    assert not guard._is_path_span("prev.summary")


def test_a_path_pointer_yields_no_symbol_at_all(guard):
    """Ablation B -- the bite itself, at the unit level.

    Four `path:line` shapes that used to yield a word named after the file,
    plus the bare basename (already handled before T44), plus the mixed span
    that must NOT lose its real anchor: only the path token's own words go.
    """
    for shape in [
        "worker.py:524",
        "sandbox.py:354",
        "step_condition.py:1-26",
        "worker.py:1487-1500",
        "worker.py",
    ]:
        assert guard._symbols_on(f"see `{shape}`") == [], shape
    assert guard._symbols_on("`Task.to_dict` (`types.py:67-80`)") == ["Task", "to_dict"]


def test_both_consumers_agree_on_a_shape_table(guard):
    """Ablation C -- agreement, plus the non-emptiness that makes it mean
    something.

    "The two agree" is satisfied by two implementations that both decline
    everything, so the table has to contain shapes that are not paths and the
    symbol extractor has to actually return something for them.  Every shape
    carries one of `_` `.` `=` `"` -- the pre-filter `_content_anchor` applies
    before the question is ever asked -- so this tests the predicate rather
    than the pre-filter.
    """
    shapes = [
        "worker.py:524",
        "crates/one/worker.py:2-4",
        "guide.md:134",
        "types.py",
        "Task.to_dict",
        "prev.files.contains",
        "abort_on_failure=True",
        'prev.summary.contains("text")',
    ]
    kept: list[str] = []
    for shape in shapes:
        line = f"see `{shape}`"
        by_symbols = guard._symbols_on(line) == []
        _, candidates = guard._content_anchor(line, "nothing here\n")
        by_content = candidates == []
        assert by_symbols == by_content, (shape, by_symbols, by_content)
        if not by_symbols:
            kept.append(shape)
    assert len(kept) >= 4, kept


def _corpus_calibers(module):
    """(lines that name anything, of those, lines that anchor nothing).

    The guard uses the spec line but never exposes its text, so this re-reads
    it the way `collect()` does (`split("\\n")`, index `spec_line - 1`).
    """
    cache: dict[str, list[str]] = {}
    named = diverging = 0
    for row in module.collect():
        if row["kind"] != "ref":
            continue
        path = row["spec"]
        if path not in cache:
            cache[path] = (
                (module.ROOT / path).read_text(encoding="utf-8", errors="replace").split("\n")
            )
        if not module._symbols_on(cache[path][row["spec_line"] - 1]):
            continue
        named += 1
        if row["symbol"] is None:
            diverging += 1
    return named, diverging


def test_real_corpus_moves_only_where_predicted():
    """Ablation D -- the corpus effect, which is NOT in the verdicts.

    Removing the phantoms cannot move a verdict: `best` needs a definition and
    none of the phantom words ever was one.  What it moves is the answer to
    "does this line name anything at all" -- 115 -> 98 -- and the divergence
    from the "the line names no symbol" caliber, 98 -> 81.  The 17 rows that
    stop diverging are the ones whose only named words were phantoms, i.e. the
    17 that made T43's stated reason for its caliber load-bearing at all.
    """
    guard = _load_guard()
    rows = [r for r in guard.collect() if r["kind"] == "ref"]
    # 2026-11-05: the E2E follow-up fixed the human-tier gate gap and rewrote
    # runbook §10.1 around the fix, so the corpus moved back down: the two
    # `path:line` citations the earlier record had added there
    # (`worker_service.rs:777`, `policy.rs:252-344`) are gone, and one pr03
    # acceptance-row citation (`worker_service.rs:745-752`) was replaced with
    # prose. Rows 323 -> 320, located 250 -> 248, OK 225 -> 223, AMBIGUOUS 73 ->
    # 72, unanchored 125 -> 124, line_unchecked 191 -> 189, content-only diff
    # 66 -> 65. Mentions 687 -> 688: the new test-name citations are prose.
    assert len(rows) == 320, len(rows)
    # ...and the two calibers move with the corpus for the same reason: the
    # removed §10.1 citations each named a symbol on their line, so both counts
    # drop by two, (221, 162) -> (219, 160).
    assert _corpus_calibers(guard) == (219, 160)
    # and the sides this ticket must NOT move, asserted in the same breath
    # (OK / STALE deliberately NOT moved on the red-main repair ticket).
    # The architecture branch's counts are stated explicitly, not tolerated as a
    # range, so a future movement is still visible. Measured on either side of
    # the MetaInfer reliability work (merge-base 2b22e9ad -> this branch):
    # OK 114 -> 112, STALE 7 -> 9, AMBIGUOUS unchanged at 9. The two rows that
    # moved are BOTH historical assessment anchors that drifted as the
    # implementation grew, and neither is repaired here on purpose -- retyping a
    # line number into a point-in-time report would falsify the record:
    #   docs/architecture/durable-runtime-p2-recon.md:23 -> graph_store.rs
    #     `steps_payload` (definition 2530 -> 2722)
    #   docs/architecture/durable-runtime-migration-assessment.md:121 ->
    #     types.py `SubtaskResult` (a third target row now resolves)
    # The contrast matters: those two are left drifted on purpose, but a LIVE
    # spec citation broken by a change is repaired in the same change. The
    # hook-guidelines.md:109 row drifted out of range when a helper was added
    # above `refresh_heartbeat` and was then found to be citing a `write_memory`
    # pattern that no longer exists in that file at all -- it now names
    # `worker.py:1369-1422, _save_checkpoint`, which is where the best-effort
    # persistence actually lives. That repair is what keeps OK at 112.
    # 2026-11-07 T18c: WorkCase.replans_used + proactive_service accounting
    # shifted a live workcase citation back into range (OK 223 -> 224,
    # STALE 25 -> 24); rows / AMBIGUOUS / calibers unchanged.
    # V11-V29 maps move one path:line row from STALE to OK (OK 224 -> 225,
    # STALE 24 -> 23).
    assert sum(1 for r in rows if r["verdict"] == "OK") == 225
    assert sum(1 for r in rows if r["verdict"] == "STALE") == 23
    assert sum(1 for r in rows if r["verdict"] == "AMBIGUOUS") == 72
    assert sum(1 for r in rows if r["symbol"] is not None) == 59
    assert sum(1 for r in rows if r["unanchored"]) == 124
    assert sum(1 for r in rows if r["line_unchecked"]) == 189


_PATH_TOKEN_RE = re.compile(
    r"[\w./\\:-]+\.(?:py|rs|ts|tsx|js|jsx|proto|toml|yml|yaml|json|sql|sh|md)"
    r"(?::\d+(?:\s*[-\u2013]\s*\d+)?)?"
)


def _path_words(module, line):
    """Words a naive extractor takes out of a path token on this line.

    Deliberately NOT `module._symbols_on`: after T44 that function declines
    these spans outright, so a tripwire computed from it would be empty by
    construction and could never fire.

    The calibre is the WIDEST of the three measured on the pre-fix tree: every
    span source `_symbols_on` reads (inline code, bold, heading), the path
    token matched *anywhere* inside the span rather than only when the span is
    nothing but a path, and no subtraction of words that are also named
    legitimately elsewhere on the line.  Measured: 122 triples here, against
    115 under "the span is nothing but a path" (the pre-fix extractor's own
    answer) and 115 under "strip the path spans, subtract what remains".  Those
    two agree *in total* while differing in composition by five rows each way,
    so that agreement is a coincidence -- and a tripwire wants the wider one.
    """
    spans = re.findall(r"`([^`\n]+)`", line)
    spans += re.findall(r"\*\*([^*\n]+)\*\*", line)
    heading = re.match(r"^\s{0,3}#{1,6}\s+(.*?)\s*$", line)
    if heading:
        spans.append(heading.group(1))
    words: list[str] = []
    for span in spans:
        for token in _PATH_TOKEN_RE.findall(span.strip()):
            for part in re.split(r"[.\s()\[\],=:]+", token):
                if (
                    len(part) > 3
                    and module.IDENT_RE.fullmatch(part)
                    and part not in module.SYMBOL_STOPWORDS
                    and part not in words
                ):
                    words.append(part)
    return words


def test_no_path_word_is_ever_a_definition_in_its_own_target():
    """Ablation E -- the tripwire for the hazard this ticket defuses.

    The phantom words were harmless for a *contingent* reason: none of them
    happened to be a definition in its own target file.  That is one `def` away
    from breaking -- injecting `def worker` into `worker.py` turns 28 rows from
    OK into a false STALE -- so the precondition is what gets pinned, and it
    has to be computed without the fixed extractor or it would be vacuous.

    Not self-referential: `_definitions` is read from the target body the same
    way `collect()` reads it, and the positive control is a word that IS a
    definition (`SubtaskResult` in `agent.rs`), so a `_definitions` that
    returned nothing would fail this test rather than pass it.
    """
    guard = _load_guard()
    control = guard._definitions(
        (guard.ROOT / "crates/uc-types/src/agent.rs")
        .read_bytes()
        .decode("utf-8", "replace")
        .split("\n")
    )
    assert "SubtaskResult" in control, sorted(control)[:5]

    cache: dict[str, list[str]] = {}
    triples: list[tuple[str, str, bool]] = []
    for row in guard.collect():
        if row["kind"] != "ref" or not row["target"]:
            continue
        path = row["spec"]
        if path not in cache:
            cache[path] = (
                (guard.ROOT / path).read_text(encoding="utf-8", errors="replace").split("\n")
            )
        words = _path_words(guard, cache[path][row["spec_line"] - 1])
        if not words:
            continue
        definitions = guard._definitions(
            (guard.ROOT / row["target"]).read_bytes().decode("utf-8", "replace").split("\n")
        )
        triples.extend((word, row["target"], word in definitions) for word in words)
    # 207 after the 2026-11-05 E2E follow-up: the citations that moved the
    # corpus (above) were the only ones still carrying a path-shaped word on
    # those lines; the tripwire's own population shrank with them.
    assert len(triples) == 207, len(triples)  # measured, and non-empty
    hits = [(word, target) for word, target, hit in triples if hit]
    assert hits == [], hits
