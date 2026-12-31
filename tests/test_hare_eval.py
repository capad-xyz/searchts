import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import hare_eval  # noqa: E402
import hare_r1  # noqa: E402

CASE = {"id": "c1", "pr": 7, "head": "abc", "expect": [
    {"path": "scripts/a.py", "line": 40, "words": ["memory", "stream"], "what": "reads a whole log", "by": "x"},
    {"path": "AGENTS.md", "words": ["pending"], "what": "old rule", "by": "y"}]}
CLEAN = {"id": "c2", "pr": 8, "head": "def", "clean": True, "expect": []}


def test_findings_are_read_in_both_shapes_and_scored_against_the_key() -> None:
    fs = hare_eval.findings_of({"findings": [
        {"sev": "real", "path": "./scripts/a.py", "line": 50, "issue": "Reads the whole log into memory."},
        {"sev": "skip", "loc": "AGENTS.md:3", "issue": "Says a pending check means hold."},
        {"sev": "real", "path": "scripts/a.py", "line": 400, "issue": "memory, but far away"},
        "not a finding"]})
    assert [f["path"] for f in fs] == ["scripts/a.py", "AGENTS.md", "scripts/a.py"] and fs[1]["line"] == 3
    s = hare_eval.score(CASE, fs)
    assert s["caught"] == ["real", "skip"] and s["false_reals"] == 0 and s["reals"] == 2
    assert hare_eval.score(CLEAN, fs)["false_reals"] == 2  # every real on a clean case is a false alarm
    assert not hare_eval.matches(CASE["expect"][0], {"path": "scripts/b.py", "line": 40, "text": "memory"})


def test_run_builds_the_real_prompt_and_asks_each_provider_in_both_modes(monkeypatch) -> None:
    """Drives the real run() with only the network faked: GitHub and the model call."""
    def api(method, path, token, body=None, accept="application/vnd.github+json"):
        if "compare/main..." in path:
            return {"merge_base_commit": {"sha": "base1"}}
        if "compare/base1..." in path:
            return "diff --git a/scripts/a.py b/scripts/a.py\n+x = 1\n"
        if "/contents/" in path:
            raise RuntimeError("404")
        return {"title": "t", "body": "b"}

    calls = []

    def call(base, key, model, messages, opts, timeout=0):
        calls.append((model, opts))
        assert messages[0]["content"] == hare_r1.SYSTEM and "+x = 1" in messages[1]["content"]
        return json.dumps({"summary": "s", "findings": [{"sev": "real", "path": "scripts/a.py", "line": 41, "issue": "streams nothing, holds it in memory"}]})

    monkeypatch.setattr(hare_r1, "github_api", api)
    rows = hare_eval.run([CASE, CLEAN], ["openrouter", "groq"], ["off", "max"], {"openrouter": "k1", "groq": "k2"}, "t", "o", "r", call=call, pause=lambda s: None)
    assert len(rows) == 8 and {r["mode"] for r in rows} == {"off", "max"}
    assert {r["provider"] for r in rows} == {"openrouter", "groq"}
    first = next(r for r in rows if r["case"] == "c1")
    assert first["caught"] == ["real", ""] and not first["error"]
    assert any(opts != calls[0][1] for _, opts in calls)  # thinking on changes what is sent
    md = hare_eval.render(rows, [CASE, CLEAN], "2026-10-05")
    assert "| openrouter |" in md and "reads a whole log (x)" in md and "\u2014" not in md
    assert "## Models" in md and "## Results" in md
    assert "| Role | Model | Effort | Purpose |" in md
    assert "| reviewer | `openrouter:nvidia/nemotron-3-ultra-550b-a55b:free` | off | reviewed historical PR cases with the off request shape and graph off; scoring was deterministic |" in md
    s = {(x["provider"], x["mode"]): x for x in hare_eval.summarize(rows)}
    assert s[("groq", "max")]["caught_real"] == 1 and s[("groq", "max")]["false_reals"] == 1


def test_model_tables_follow_the_contribution_standard_and_handle_no_calls() -> None:
    models = hare_eval.render_models([
        {"provider": "openrouter", "model": "nvidia/nemotron-3-ultra-550b-a55b:free", "mode": "max", "graph": "on"},
        {"provider": "openrouter", "model": "nvidia/nemotron-3-ultra-550b-a55b:free", "mode": "effort", "graph": "off"},
    ])
    assert "| Role | Model | Effort | Purpose |" in models
    assert "| reviewer | `openrouter:nvidia/nemotron-3-ultra-550b-a55b:free` | max |" in models
    assert "| reviewer | `openrouter:nvidia/nemotron-3-ultra-550b-a55b:free` | high |" in models
    assert "not always the strongest level" in models
    assert "falls back to the high effort shape" in models
    assert "no control where it cannot be disabled" in models
    empty = hare_eval.render_models([])
    assert "| ran | none, scripts/hare_eval.py | n/a | built the deterministic report; no model calls ran |" in empty


def test_a_provider_with_an_empty_default_model_is_skipped_not_called(monkeypatch) -> None:
    monkeypatch.setattr(hare_r1, "github_api", _gh)
    asked: list[tuple[str, str]] = []

    def call(base, key, model, messages, opts, timeout=0):
        asked.append((base, model))
        return json.dumps({"summary": "s", "findings": []})

    assert hare_eval.first_model("nous") == ""
    rows = hare_eval.run(
        [CASE], ["nous", "groq"], ["off", "max"], {"nous": "nk", "groq": "gk"}, "t", "o", "r",
        call=call, pause=lambda s: None,
    )
    assert len(rows) == 2 and {r["provider"] for r in rows} == {"groq"}
    assert [model for _, model in asked] == [hare_r1.HARE_GROQ_DEFAULT, hare_r1.HARE_GROQ_DEFAULT]
    asked.clear()
    rows = hare_eval.run(
        [CASE], ["nous"], ["off"], {"nous": "nk"}, "t", "o", "r",
        call=call, pause=lambda s: None, models={"nous": "upstage/solar-mini-4-5:free"},
    )
    assert len(rows) == 1 and rows[0]["provider"] == "nous" and rows[0]["model"] == "upstage/solar-mini-4-5:free"
    assert asked == [(hare_r1.NOUS_BASE, "upstage/solar-mini-4-5:free")]


def test_a_failed_case_or_call_is_reported_not_fatal(monkeypatch) -> None:
    monkeypatch.setattr(hare_r1, "github_api", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    rows = hare_eval.run([CASE], ["groq"], ["off"], {"groq": "k"}, "t", "o", "r", call=lambda *a, **k: "", pause=lambda s: None)
    assert rows[0]["error"].startswith("case: down")


def test_the_answer_key_parses_and_every_case_names_files_and_words() -> None:
    cases = json.loads((Path(__file__).resolve().parents[1] / "docs" / "hare-eval-cases.json").read_text())["cases"]
    assert len(cases) >= 10 and any(c.get("clean") for c in cases)
    for c in cases:
        for e in c["expect"]:
            assert e["path"] and e["words"] and e["what"], c["id"]


def _gh(method, path, token, body=None, accept="application/vnd.github+json"):
    if "compare/main..." in path:
        return {"merge_base_commit": {"sha": "base1"}}
    if "compare/base1..." in path:
        return "diff --git a/scripts/a.py b/scripts/a.py\n+x = 1\n"
    if "/contents/" in path:
        raise RuntimeError("404")
    return {"title": "t", "body": "b"}


def test_a_refused_run_is_no_answer_not_a_miss() -> None:
    """A rate-limited provider used to look blind: its errored runs added to the
    expected count with nothing caught."""
    ok = {"case": "c1", "provider": "groq", "model": "m", "mode": "off", "seconds": 1, "reasoning_tokens": 0, "caught": ["real", ""], "false_reals": 0, "error": ""}
    refused = dict(ok, case="c3", caught=["", ""], error="HTTP 413 too large")
    s = hare_eval.summarize([ok, refused])[0]
    assert (s["answered"], s["runs"], s["caught_real"], s["expected"]) == (1, 2, 1, 2)


def test_a_rate_limit_waits_a_daily_quota_stops_and_a_deadline_still_reports(monkeypatch) -> None:
    monkeypatch.setattr(hare_r1, "github_api", _gh)
    good = json.dumps({"summary": "s", "findings": []})
    waits: list[float] = []
    tries = {"n": 0}

    def busy_twice(base, key, model, messages, opts, timeout=0):
        tries["n"] += 1
        if tries["n"] <= 2:
            raise RuntimeError("HTTP 429: rate limit, tokens per minute")
        return good

    rows = hare_eval.run([CASE], ["groq"], ["off"], {"groq": "k"}, "t", "o", "r", call=busy_twice, pause=waits.append)
    assert not rows[0]["error"] and tries["n"] == 3 and waits[:2] == [20, 60]

    asked: list[str] = []

    def out_for_today(base, key, model, messages, opts, timeout=0):
        asked.append(model)
        raise RuntimeError("HTTP 429: Rate limit exceeded: free-models-per-day")

    rows = hare_eval.run([CASE, CLEAN], ["openrouter"], ["off", "max"], {"openrouter": "k"}, "t", "o", "r", call=out_for_today, pause=lambda s: None)
    assert len(asked) == 1 and len(rows) == 4  # asked once; the other three runs are skipped, not retried
    assert all(r["error"].startswith("daily quota") for r in rows)

    ticks = iter([0, 0, 999999, 999999])
    rows = hare_eval.run([CASE, CLEAN], ["groq"], ["off"], {"groq": "k"}, "t", "o", "r", call=lambda *a, **k: good,
                         pause=lambda s: None, deadline_s=60, clock=lambda: next(ticks))
    assert rows[0]["case"] == "c1" and rows[-1]["case"] == "deadline" and "not run" in rows[-1]["error"]
    assert "stopped at the 1-minute deadline" in hare_eval.render(rows, [CASE, CLEAN], "2026-10-05")


def test_the_graph_is_sent_when_on_and_measured_apart(monkeypatch, tmp_path) -> None:
    """graphs=off,on runs every case both ways; the on run's prompt carries the
    graph filled to that provider's budget, read from a checkout of the case's base."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "b.py").write_text("from a import load_rows\nload_rows()\n")
    monkeypatch.setattr(hare_r1, "github_api", _gh)

    def gh_with_def(method, path, token, body=None, accept="application/vnd.github+json"):
        if "compare/base1..." in path:
            return "diff --git a/scripts/a.py b/scripts/a.py\n@@ -1 +1 @@\n+def load_rows():\n"
        return _gh(method, path, token, body, accept)

    monkeypatch.setattr(hare_r1, "github_api", gh_with_def)
    monkeypatch.setattr(hare_eval, "case_root", lambda base: str(tmp_path))
    sent: dict[str, str] = {}

    def call(base, key, model, messages, opts, timeout=0):
        sent.setdefault("on" if "## Elsewhere in the repo" in messages[1]["content"] else "off", messages[1]["content"])
        return json.dumps({"summary": "s", "findings": []})

    rows = hare_eval.run([CASE], ["groq"], ["off"], {"groq": "k"}, "t", "o", "r", call=call, pause=lambda s: None, graphs=["off", "on"])
    assert [r["graph"] for r in rows] == ["off", "on"] and set(sent) == {"off", "on"}
    assert "scripts/b.py" in sent["on"] and "scripts/b.py" not in sent["off"]
    assert {(s["graph"]) for s in hare_eval.summarize(rows)} == {"off", "on"}
    md = hare_eval.render(rows, [CASE], "2026-10-05")
    assert "| Graph |" in md and "groq think off graph on" in md

    monkeypatch.setattr(hare_eval, "case_root", lambda base: None)
    rows = hare_eval.run([CASE], ["groq"], ["off"], {"groq": "k"}, "t", "o", "r", call=call, pause=lambda s: None, graphs=["on"])
    assert rows[0]["error"].startswith("no checkout") and hare_eval.summarize(rows)[0]["expected"] == 0


def test_case_root_checks_out_the_base_for_real(tmp_path, monkeypatch) -> None:
    """Hare on #291: the other test fakes case_root. This one runs it against a
    real repo: the worktree holds the base, not the head, and is reused."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (repo / "a.py").write_text("x = 1\n")
    git("add", "a.py")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (repo / "a.py").write_text("x = 2\n")
    git("commit", "-qam", "head")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(hare_eval.tempfile, "gettempdir", lambda: str(tmp_path))
    root = hare_eval.case_root(base)
    assert root is not None and (Path(root) / "a.py").read_text() == "x = 1\n"
    assert hare_eval.case_root(base) == root
    assert hare_eval.case_root("0" * 40) is None


def test_the_eval_prefers_its_own_keys() -> None:
    """A long eval on the live keys starved Hare's own reviews (2026-10-05). Each
    provider key prefers HARE_EVAL_KEY_* and falls back to the shared secret."""
    import yaml

    wf = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github" / "workflows" / "hare-eval.yml").read_text())
    env = {k: v for step in wf["jobs"]["eval"]["steps"] for k, v in (step.get("env") or {}).items()}
    for p in ("GROQ", "GEMINI", "NOUS", "OR"):
        assert env[f"SEARCHTS_HARE_API_KEY_{p}"] == f"${{{{ secrets.HARE_EVAL_KEY_{p} || secrets.SEARCHTS_HARE_API_KEY_{p} }}}}"


def test_every_mode_the_workflow_offers_is_a_mode_the_eval_runs() -> None:
    """The modes input defaults to a list, and a name in it that is not in
    hare_eval.MODES is dropped silently, so the default ran half of what it said:
    `off,on` ran only `off` once `on` stopped being a mode (#359). Both the
    default and the words the description offers are checked, because a reader
    types what the description says."""
    import yaml

    wf = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github" / "workflows" / "hare-eval.yml").read_text())
    modes_input = wf[True]["workflow_dispatch"]["inputs"]["modes"]
    offered = [m.strip() for m in modes_input["default"].split(",")]
    assert offered, "the modes input has no default, so a hand run measures nothing"
    for name in offered:
        assert name in hare_eval.MODES, f"{name!r} is not a mode; the eval drops it and runs the rest"
    for name in re.findall(r"\b(?:off|effort|budget|max|on)\b", modes_input["description"]):
        assert name in hare_eval.MODES, f"the description offers {name!r}, which is not a mode"


def test_a_mode_the_eval_does_not_know_is_named_not_dropped_silently(capsys, tmp_path, monkeypatch) -> None:
    """A dropped mode is how `off,on` measured only `off` and said nothing."""
    assert "on" not in hare_eval.MODES  # the mode that started this
    # --out goes to tmp_path: main() writes docs/hare-eval-<date>.{json,md} and
    # a test has no business dropping a report into the repo's docs/.
    # Building a case reads the PR from api.github.com; offline, it is the
    # reported-not-fatal failure run() already handles.
    def offline(*args, **kwargs):
        raise RuntimeError("offline in tests")

    monkeypatch.setattr(hare_eval, "build_case", offline)
    hare_eval.main([
        "--modes", "off,on",
        "--providers", "",
        "--cases", "docs/hare-proof-cases.json",
        "--out", str(tmp_path),
        "--no-catalog",  # the catalog is a live /models call; not what this pins
    ])
    out = capsys.readouterr().out
    assert "on" in out and "not a mode" in out


def test_finding_severity_and_filing_are_scored_apart() -> None:
    """One number was doing three jobs, and a correct finding filed against a
    neighbouring file read as a run that found nothing.

    #248 is the case that proved it: the model named both ground-truth issues,
    one as `skip` and one against AGENTS.md instead of the workflow, and scored
    zero. `found` asks whether the issue was named; `caught` keeps the old
    strict reading; `misfiled` is the bucket that used to vanish.
    """
    case = {"id": "x", "expect": [{"path": "scripts/ledger.py", "words": ["anchor", "header"], "fate": "real"}]}
    # Only the misfiled one, plus an unrelated real finding.
    s = hare_eval.score(case, [
        {"sev": "real", "path": "AGENTS.md", "line": 26, "text": "the header still says AGENTS.md"},
        {"sev": "real", "path": "scripts/hare_r1.py", "line": 9, "text": "unrelated thing"},
    ])
    assert s["n_found"] == 1, "the misfiled finding was found, it just landed on the wrong file"
    assert s["n_caught_real"] == 0, "nothing was both correct and filed where the key says"
    assert s["n_misfiled"] == 1
    assert s["unexpected"] == 1, "the real finding naming nothing in the key is a column, not noise"

    # The same issue, graded skip in the right file: found, not escalated.
    graded = hare_eval.score(case, [
        {"sev": "skip", "path": "scripts/ledger.py", "line": 1, "text": "apply_rules anchors the header"},
    ])
    assert graded["n_found"] == 1 and graded["n_caught_real"] == 0 and graded["n_misfiled"] == 0


def test_the_known_wrong_finding_is_never_credited_even_when_named() -> None:
    """#258 is in the key because the owner judged it wrong. A matcher loose
    enough to credit it would buy a win with a known false positive."""
    case = {"id": "258", "expect": [{"path": "tests/test_hare_r1.py", "words": ["four hops", "three calls"], "fate": "wrong"}]}
    as_real = [{"sev": "real", "path": "tests/test_hare_r1.py", "line": 10, "text": "three calls but four hops"}]
    as_skip = [{"sev": "skip", "path": "tests/test_hare_r1.py", "line": 10, "text": "three calls but four hops"}]
    assert hare_eval.score(case, as_real)["n_caught_real"] == 1, "the strict match still counts, so the trap is visible"
    assert hare_eval.score(case, as_skip)["n_found"] == 1, "named, and correctly not escalated"
    assert hare_eval.score(case, as_skip)["n_caught_real"] == 0
