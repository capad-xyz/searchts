#!/usr/bin/env python3
"""Hare's eval: old PRs with known answers, run through selected provider
models using explicit reasoning modes. Posts nothing anywhere.

Modes are `off`, `effort`, `budget` and `max`. `off` asks for reasoning off
where supported and sends no control where it cannot be disabled. `effort` and
`budget` force one bounded shape each: high effort clamped to the model's
published levels, or a token budget where the model supports one and otherwise
the high effort shape. `max` mirrors production: the model's catalog default
effort when published, otherwise the provider fallback level. Every run keeps
its raw answer under `--raw-dir` so a row in the report can be checked against
what the model said.

Each review is built the way hare_r1 builds one: SYSTEM, build_user, the PR's
diff at the commit that was reviewed, AGENTS.md at that commit and HARE.md at
its merge base, with no ledger, so lessons learned later cannot leak in. Each
provider's first model answers once per mode (or `--repeat` times). Findings
are scored against docs/hare-eval-cases.json:

- caught: a finding names the expected file (and a line within 25, when the
  case gives one) and its text carries one of the case's words. Caught as a
  real finding counts apart from caught only as a skip.
- false real: a real finding on a case marked clean.

Run where the keys are: .github/workflows/hare-eval.yml, which opens a PR with
docs/hare-eval-<date>.md and .json.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hare_graph  # noqa: E402
import hare_r1  # noqa: E402

PROVIDERS = ("openrouter", "nous", "groq", "gemini", "zen")
KEY_ENV = {
    "groq": "SEARCHTS_HARE_API_KEY_GROQ",
    "gemini": "SEARCHTS_HARE_API_KEY_GEMINI",
    "nous": "SEARCHTS_HARE_API_KEY_NOUS",
    "openrouter": "SEARCHTS_HARE_API_KEY_OR",
    "zen": "SEARCHTS_HARE_API_KEY_ZEN",
}
DEFAULTS = {
    "groq": hare_r1.HARE_GROQ_DEFAULT,
    "gemini": hare_r1.HARE_GEMINI_DEFAULT,
    "nous": hare_r1.HARE_NOUS_DEFAULT,
    "openrouter": hare_r1.HARE_OR_DEFAULT,
    "zen": hare_r1.HARE_ZEN_DEFAULT,
}
# The same words the real run gives the model about CI.
CHECKS_TXT = (
    "Not shown to you. The Action reads CI once, right before the note posts, and reports it in the CI and "
    "Verdict lines. Do not judge CI or tell anyone to wait for it."
)
LINE_SLACK = 25
# `off` asks for reasoning off where supported. `effort` and `budget` are the
# two bounded shapes, measured apart because the docs are silent on sending both
# and the first proof run found the token budget returning nothing. `max` is
# production: the model's catalog default effort when published, otherwise the
# provider fallback level, with no reasoning budget.
MODES = ("off", "effort", "budget", "max")
MODE_LEVEL = {"off": "none", "effort": "high", "budget": "high", "max": ""}
MODE_SHAPE = {"off": "auto", "effort": "effort", "budget": "budget", "max": "auto"}


def first_model(provider: str) -> str:
    return DEFAULTS[provider].split(",")[0].strip()


def _file(owner: str, repo: str, path: str, ref: str, token: str) -> str:
    try:
        f = hare_r1.github_api("GET", f"/repos/{owner}/{repo}/contents/{path}?ref={ref}", token)
        return base64.b64decode(f.get("content") or "").decode("utf-8", errors="replace")
    except Exception:
        return ""


def case_root(base: str) -> str | None:
    """A read-only checkout of the case's base commit for the graph, the way a
    real run has the PR's base checked out. A git worktree shares objects with
    the eval's own clone (the workflow fetches full history). None if it fails."""
    path = Path(tempfile.gettempdir()) / f"hare-eval-{base[:12]}"
    if path.exists():
        return str(path)
    try:
        subprocess.run(["git", "worktree", "add", "--detach", str(path), base], check=True, capture_output=True, timeout=120)
        return str(path)
    except Exception as e:
        print(f"hare eval: no checkout of {base[:12]}, so no graph for that case: {str(e)[:100]}")
        return None


def build_case(owner: str, repo: str, case: dict[str, Any], token: str, with_graph: bool = False) -> dict[str, Any]:
    """The messages a real run would have sent for this PR at this commit."""
    pr = hare_r1.github_api("GET", f"/repos/{owner}/{repo}/pulls/{case['pr']}", token)
    cmp = hare_r1.github_api("GET", f"/repos/{owner}/{repo}/compare/main...{case['head']}", token)
    base = str((cmp.get("merge_base_commit") or {}).get("sha") or "main")
    diff = str(
        hare_r1.github_api(
            "GET", f"/repos/{owner}/{repo}/compare/{base}...{case['head']}", token, accept="application/vnd.github.v3.diff"
        )
    )
    agents = _file(owner, repo, "AGENTS.md", case["head"], token) or "(AGENTS.md unread)"
    hare_md = _file(owner, repo, "HARE.md", base, token)
    user = hare_r1.build_user(
        agents, str(pr.get("title") or ""), str(pr.get("body") or ""), diff, CHECKS_TXT, "", [], "", "", hare_md
    )
    root = case_root(base) if with_graph else None
    return {
        "messages": [{"role": "system", "content": hare_r1.SYSTEM}, {"role": "user", "content": user}],
        "diff_chars": len(diff),
        "graph": hare_graph.uses(root, diff) if root else None,
    }


def messages_for(built: dict[str, Any], graph: str, provider: str) -> list[dict[str, Any]]:
    """What one hop is sent: the case's messages, plus the graph filled to that
    provider's budget when the graph is on, exactly as hare_r1 does."""
    msgs: list[dict[str, Any]] = built["messages"]
    if graph != "on" or not built.get("graph"):
        return msgs
    more = hare_graph.section(built["graph"], hare_graph.budget_for(provider))
    return msgs if not more else [msgs[0], {"role": "user", "content": f"{msgs[1]['content']}\n\n{more}"}]


def _norm(path: Any) -> str:
    p = str(path or "").strip()
    while p.startswith("./"):
        p = p[2:]
    return p


def findings_of(parsed: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The model's findings as path, line, sev and searchable text."""
    out: list[dict[str, Any]] = []
    for f in (parsed or {}).get("findings") or []:
        if not isinstance(f, dict):
            continue
        path, line = _norm(f.get("path")), f.get("line")
        if not path and f.get("loc"):
            p, _, ln = str(f["loc"]).partition(":")
            path, line = _norm(p), ln
        try:
            line = int(line) if line not in (None, "") else None
        except (TypeError, ValueError):
            line = None
        text = " ".join(str(f.get(k) or "") for k in ("issue", "short", "change"))
        out.append({"sev": str(f.get("sev") or "").lower(), "path": path, "line": line, "text": text})
    return out


def words_match(expect: dict[str, Any], f: dict[str, Any]) -> bool:
    """The finding's text names the issue, whatever file it is filed against.

    Split out from `matches` because a model that finds the right thing and
    blames the neighbouring file was scored as a total miss. On #248 it named
    both ground-truth issues and scored zero: one filed as `skip`, one filed
    against `AGENTS.md` instead of the workflow. Both were found.
    """
    text = str(f.get("text") or "").lower()
    return any(str(w).lower() in text for w in expect.get("words") or [])


def path_ok(expect: dict[str, Any], f: dict[str, Any]) -> bool:
    """The finding is filed at the file, and near the line, the answer key says."""
    want, got = _norm(expect.get("path")), f.get("path") or ""
    if not got or not (got == want or got.endswith("/" + want) or want.endswith("/" + got)):
        return False
    line = expect.get("line")
    if line and f.get("line") and abs(int(line) - int(f["line"])) > LINE_SLACK:
        return False
    return True


def matches(expect: dict[str, Any], f: dict[str, Any]) -> bool:
    """Found AND filed in the right place: the strict reading, unchanged."""
    return path_ok(expect, f) and words_match(expect, f)


def score(case: dict[str, Any], fs: list[dict[str, Any]]) -> dict[str, Any]:
    """Score a run, keeping three things apart that used to be one number.

    `found` is detection: did the model name the issue at all. `caught` is
    detection AND severity agreement AND the right file. Between them sits
    `misfiled`, found but filed against a neighbouring file. A run that finds
    everything and files it wrongly is not a run that found nothing, and
    reading it as one is how "0 of 4" came to mean "does not detect".

    `unexpected` counts real findings that name nothing in the key. Those are
    not automatically wins - #258 is in the key precisely because its finding
    is wrong - but they are the only record of what the model actually looks
    at, and the key is a list of nine things from one day in October.
    """
    caught: list[str] = []
    found: list[bool] = []
    misfiled: list[bool] = []
    for e in case.get("expect") or []:
        strict = [f for f in fs if matches(e, f)]
        loose = [f for f in fs if words_match(e, f)]
        found.append(bool(loose))
        misfiled.append(bool(loose) and not bool(strict))
        caught.append("real" if any(h["sev"] == "real" for h in strict) else ("skip" if strict else ""))
    reals = sum(1 for f in fs if f["sev"] == "real")
    expectations = case.get("expect") or []
    # Unexpected is per finding, not per run: a real finding is unexpected when
    # it names none of this case's expected issues. A run-wide `named` flag
    # would silently drop every unmatched finding as soon as one expectation
    # was hit, which is the opposite of what this column is for.
    unexpected = [
        f for f in fs
        if f["sev"] == "real" and not any(words_match(e, f) for e in expectations)
    ]
    return {
        "caught": caught,
        "found": found,
        "misfiled": misfiled,
        "n_found": sum(found),
        "n_caught_real": sum(c == "real" for c in caught),
        "n_misfiled": sum(misfiled),
        "unexpected": len(unexpected),
        "unexpected_paths": sorted({f["path"] for f in unexpected if f["path"]}),
        "reals": reals,
        "findings": len(fs),
        "false_reals": reals if case.get("clean") else 0,
    }


# Free tiers say no in two ways. A per-minute limit (HTTP 429, "rate limit",
# Groq's tokens per minute) clears in a minute: wait and ask again. A per-day
# quota (OpenRouter's free-models-per-day, Gemini's PerDay, Groq's RPD or TPD)
# does not clear during a run: stop asking that provider.
RATE = re.compile(r"\b429\b|rate.?limit|too many requests", re.I)
DAILY = re.compile(r"per.?day|daily|PerDay|\bRPD\b|\bTPD\b", re.I)
WAITS = (20, 60)
# One call's ceiling. A reasoning hop that is going to think for ten minutes has
# to be told so on purpose, not by accident: a run that mixes modes cannot
# afford the slow shape at the production 600 s, or the whole matrix is gated on
# the slowest cell. Overridable so a proof run can say what it allowed.
CALL_TIMEOUT_S = int(os.environ.get("HARE_EVAL_TIMEOUT_S", "300"))


class QuotaGone(RuntimeError):
    """The provider's daily quota is spent; the run stops asking it."""


def _ask(call: Callable[..., str], pause: Callable[[float], None], base: str, key: str, model: str,
         messages: list[dict[str, Any]], opts: dict[str, Any]) -> str:
    for attempt in range(len(WAITS) + 1):
        try:
            return call(base, key, model, messages, opts, timeout=CALL_TIMEOUT_S)
        except Exception as e:
            text = str(e)
            if DAILY.search(text):
                raise QuotaGone(text) from e
            if attempt < len(WAITS) and RATE.search(text):
                pause(WAITS[attempt])
                continue
            raise
    raise RuntimeError("unreachable")


def run(
    cases: list[dict[str, Any]],
    providers: list[str],
    modes: list[str],
    keys: dict[str, str],
    token: str,
    owner: str,
    repo: str,
    call: Callable[..., str] = hare_r1.chat_complete,
    pause: Callable[[float], None] = time.sleep,
    repeat: int = 1,
    deadline_s: float = 0,
    clock: Callable[[], float] = time.time,
    graphs: list[str] | None = None,
    caps: hare_r1.Caps | None = None,
    catalog: dict[str, dict[str, Any]] | None = None,
    raw_dir: Path | None = None,
    models: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """deadline_s > 0 stops starting new calls after that many seconds, so the
    report is still written before the job's own timeout kills everything.

    `caps` and `catalog` are the same objects production passes, so a mode here
    sends the same request body a live hop would. `raw_dir` writes every answer
    and every error to disk, because a number in a report that cannot be checked
    against what the model actually said is a claim, not a measurement.
    """
    graphs = graphs or ["off"]
    caps = caps or hare_r1.Caps()
    # `models` picks the exact slug per provider. Without it the eval takes each
    # provider's first pin, which is one dead pin away from an empty column:
    # a run where the head of a chain 400s everywhere proves nothing about the
    # other hops behind it. A provider with no pin and no override has no model,
    # so it is left out of the chain rather than called with an empty slug.
    picked = {p: (models or {}).get(p) or first_model(p) for p in PROVIDERS}
    rows: list[dict[str, Any]] = []
    started = clock()
    spent: set[str] = set()
    if raw_dir is not None:
        raw_dir.mkdir(parents=True, exist_ok=True)
    for case in cases:
        if deadline_s and clock() - started > deadline_s:
            rows.append({"case": "deadline", "pr": 0, "provider": "-", "model": "-", "mode": "-",
                         "error": f"stopped at the {round(deadline_s / 60)}-minute deadline; this case and the ones after it were not run"})
            break
        try:
            built = build_case(owner, repo, case, token, with_graph="on" in graphs)
        except Exception as e:  # a case that cannot be built is reported, not fatal
            rows.append({"case": case["id"], "pr": case["pr"], "provider": "-", "model": "-", "mode": "-", "error": f"case: {str(e)[:120]}"})
            continue
        for mode, graph in [(m, g) for m in modes for g in graphs]:
            chain = hare_r1.build_provider_chain(
                {p: keys.get(p, "") if p in providers else "" for p in PROVIDERS},
                {p: [picked[p]] if p in providers and picked[p] else [] for p in PROVIDERS},
                caps=caps,
                catalog=catalog,
                level=MODE_LEVEL.get(mode, ""),
                shape=MODE_SHAPE.get(mode, "auto"),
            )
            for name, base, key, model, opts in chain:
                for attempt in range(max(1, repeat)):
                    hare_r1.LAST_USAGE.clear()
                    hare_r1.CAP_EVENTS.clear()
                    t0, err, parsed, raw = time.time(), "", None, ""
                    try:
                        if name in spent:
                            raise QuotaGone("skipped: this provider's daily quota ran out earlier in the run")
                        if graph == "on" and built.get("graph") is None:
                            raise RuntimeError("no checkout of the base, so no graph to send")
                        raw = _ask(call, pause, base, key, model, messages_for(built, graph, name), opts)
                        parsed = hare_r1.extract_json(raw)
                        if parsed is None:
                            err = "no JSON in the answer"
                    except QuotaGone as e:
                        spent.add(name)
                        err = f"daily quota: {str(e)[:150]}"
                    except hare_r1.RateLimited as e:
                        err = f"rate limited: {str(e)[:150]}"
                        spent.add(name)
                    except Exception as e:
                        err = str(e)[:600]
                    usage = dict(hare_r1.LAST_USAGE)
                    if raw_dir is not None:
                        _write_raw(raw_dir, case, name, model, mode, graph, attempt, opts, raw, err, usage,
                                   dict(hare_r1.LAST_STREAM))
                    fs = findings_of(parsed)
                    rows.append(
                        {
                            "case": case["id"],
                            "pr": case["pr"],
                            "provider": name,
                            "model": model,
                            "mode": mode,
                            "graph": graph,
                            "seconds": round(time.time() - t0, 1),
                            "error": err,
                            "diff_chars": built["diff_chars"],
                            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                            "answer_tokens": int(usage.get("completion_tokens") or 0),
                            "reasoning_tokens": int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0),
                            "request_options": opts,
                            "caps_fired": list(hare_r1.CAP_EVENTS),
                            **score(case, fs),
                            "raw_findings": fs,
                        }
                    )
                    pause(4)
    return rows


def _write_raw(
    raw_dir: Path,
    case: dict[str, Any],
    provider: str,
    model: str,
    mode: str,
    graph: str,
    attempt: int,
    opts: dict[str, Any],
    raw: str,
    err: str,
    usage: dict[str, Any],
    stream: dict[str, Any] | None = None,
) -> None:
    """One file per run: what was asked, what came back, and what it cost.

    The report's numbers are claims until a reader can open the answer that
    produced them. Nothing here is a secret: no key, no header, just the request
    options and the model's own words.
    """
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{case['id']}__{provider}__{model}__{mode}__g{graph}__{attempt}")
    body = {
        "case": case["id"],
        "pr": case["pr"],
        "provider": provider,
        "model": model,
        "mode": mode,
        "graph": graph,
        "attempt": attempt,
        "request_options": opts,
        "error": err,
        "usage": usage,
        "stream": stream or {},
        "answer": raw,
    }
    try:
        (raw_dir / f"{name}.json").write_text(json.dumps(body, indent=1), encoding="utf-8")
    except OSError as e:  # a proof that cannot be checked is worth saying out loud
        print(f"hare eval: could not write {name}: {str(e)[:100]}")


def summarize(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for r in rows:
        if r.get("provider") in (None, "-"):
            continue
        groups.setdefault((r["provider"], r["model"], r["mode"], r.get("graph", "off")), []).append(r)
    out = []
    for (provider, model, mode, graph), rs in sorted(groups.items()):
        ok = [r for r in rs if not r.get("error")]
        secs = [r["seconds"] for r in ok]
        reasoning = [r["reasoning_tokens"] for r in ok]
        out.append(
            {
                "provider": provider,
                "model": model,
                "mode": mode,
                "graph": graph,
                "runs": len(rs),
                "answered": len(ok),
                # Catches count over answered runs only: a run a provider refused
                # (rate limit, quota, too large, timeout) is no answer, not a miss.
                "expected": sum(len(r.get("caught") or []) for r in ok),
                "caught_real": sum(c == "real" for r in ok for c in r.get("caught") or []),
                "caught_any": sum(bool(c) for r in ok for c in r.get("caught") or []),
                "false_reals": sum(int(r.get("false_reals") or 0) for r in ok),
                "median_s": statistics.median(secs) if secs else None,
                "median_reasoning": statistics.median(reasoning) if reasoning else None,
                "caps_fired": [e for r in rs for e in (r.get("caps_fired") or [])],
            }
        )
    return out


def render_models(rows: list[dict[str, Any]]) -> str:
    """One standard Models row per provider/model/request mode and graph mode."""
    efforts = {"off": "off", "effort": "high", "budget": "high", "max": "max"}
    models = sorted(
        {
            (str(r["provider"]), str(r["model"]), str(r["mode"]), str(r.get("graph", "off")))
            for r in rows
            if r.get("provider") not in (None, "-") and r.get("model") not in (None, "-")
        }
    )
    lines = [
        "## Models",
        "",
        "Effort is the eval request mode. `off` asks for reasoning off where supported and sends no control where it cannot be disabled (Gemini). "
        "`effort` sends the high effort shape, clamped to the model's published levels. "
        "`budget` sends a token budget where the model supports `reasoning.max_tokens` and otherwise falls back to the high effort shape. "
        "`max` sends the model's catalog default effort when published, otherwise the provider fallback level, so it is not always the strongest level.",
        "",
        "| Role | Model | Effort | Purpose |",
        "| --- | --- | --- | --- |",
    ]
    if not models:
        lines.append("| ran | none, scripts/hare_eval.py | n/a | built the deterministic report; no model calls ran |")
    for provider, model, mode, graph in models:
        purpose = f"reviewed historical PR cases with the {mode} request shape and graph {graph}; scoring was deterministic"
        lines.append(f"| reviewer | `{provider}:{model}` | {efforts.get(mode, mode)} | {purpose} |")
    return "\n".join(lines)


def render(rows: list[dict[str, Any]], cases: list[dict[str, Any]], built: str) -> str:
    def cell(v: Any) -> str:
        return "-" if v is None else str(v)

    lines = [
        f"# Hare eval, {built}",
        "",
        "Old PRs with confirmed issues, each selected provider model, and the requested reasoning modes and graph settings. Built by "
        "`scripts/hare_eval.py` in `.github/workflows/hare-eval.yml`; nothing was posted. Each cell is one run, so treat "
        "a difference of one or two catches as noise. The answer key is `docs/hare-eval-cases.json`. A real finding on a PR "
        "judged clean is usually a false alarm, but it may be something every reviewer missed, so check those by hand. "
        "Catches count over answered runs only; a run with no answer (rate limit, quota, too large, timeout) is listed "
        "under Errors, not counted as a miss.",
        "",
        "Reasoning modes: `off` asks for reasoning off where supported and sends no control where it cannot be disabled (Gemini); "
        "`effort` sends the high effort shape clamped to the model's published levels; "
        "`budget` sends a token budget where the model supports `reasoning.max_tokens` and otherwise falls back to the high effort shape; "
        "`max` sends the model's catalog default effort when published, otherwise the provider fallback level. "
        "Every answer is written under the raw directory the run names, so a row here can be checked against what the model actually said.",
        "",
        render_models(rows),
        "",
        "## Results",
        "",
        "| Provider | Model | Thinking | Graph | Answered | Caught as real | Caught at all | Reals on clean PRs (check by hand) | Median s | Median reasoning tokens | Caps that fired |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for s in summarize(rows):
        fired = ", ".join(sorted(set(s["caps_fired"]))) or "-"
        lines.append(
            f"| {s['provider']} | `{s['model']}` | {s['mode']} | {s['graph']} | {s['answered']} of {s['runs']} | {s['caught_real']} of {s['expected']} "
            f"| {s['caught_any']} of {s['expected']} | {s['false_reals']} | {cell(s['median_s'])} | {cell(s['median_reasoning'])} | {fired} |"
        )
    combos = sorted({(r["provider"], r["mode"], r.get("graph", "off")) for r in rows if r.get("provider") not in (None, "-")})
    lines += ["", "## Per expected issue", "", "real = caught as a real finding, skip = caught only as a skip, miss = not caught, err = no answer.", ""]
    lines.append("| Case | Issue | " + " | ".join(f"{p} think {m} graph {g}" for p, m, g in combos) + " |")
    lines.append("| --- | --- | " + " | ".join("---" for _ in combos) + " |")
    for case in cases:
        for i, e in enumerate(case.get("expect") or []):
            cells = []
            for p, m, g in combos:
                r = next((x for x in rows if x["case"] == case["id"] and x.get("provider") == p and x.get("mode") == m and x.get("graph", "off") == g), None)
                if r is None:
                    cells.append(" ")
                elif r.get("error"):
                    cells.append("err")
                else:
                    cells.append((r.get("caught") or [""] * (i + 1))[i] or "miss")
            lines.append(f"| {case['id']} | {e['what']} ({e.get('by', '')}) | " + " | ".join(cells) + " |")
    errors = [r for r in rows if r.get("error")]
    if errors:
        lines += ["", "## Errors", ""]
        lines += [f"- {r['case']} {r.get('provider')} {r.get('mode')}: {r['error']}" for r in errors]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cases", default="docs/hare-eval-cases.json")
    ap.add_argument("--only", default="", help="case ids, comma separated; empty runs all")
    ap.add_argument("--providers", default="openrouter,nous,groq,gemini")
    ap.add_argument("--modes", default="off,max", help="thinking modes: off, on, max")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--out", default="docs")
    ap.add_argument("--graphs", default="on", help="the codebase graph: off, on, or off,on to compare")
    ap.add_argument("--deadline-min", type=float, default=240, help="stop starting calls after this many minutes (the job allows 300)")
    ap.add_argument("--raw-dir", default="", help="write every answer and error here, one file per run")
    ap.add_argument("--budget", type=int, default=0, help="reasoning token budget per call; 0 keeps the production default")
    ap.add_argument("--no-catalog", action="store_true", help="skip the /models lookups and use the pinned effort table")
    ap.add_argument("--model", action="append", default=[], help="provider:slug to use instead of that provider's first pin")
    args = ap.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "")
    owner, _, repo = os.environ.get("GITHUB_REPOSITORY", "capad-xyz/searchts").partition("/")
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))["cases"]
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    if only:
        cases = [c for c in cases if c["id"] in only]
    providers = [p.strip() for p in args.providers.split(",") if p.strip() in PROVIDERS]
    modes = [m.strip() for m in args.modes.split(",") if m.strip() in MODES]
    # A mode that is not in MODES used to be dropped without a word, so a run
    # asked for `off,on` measured only `off` and said nothing (#359). Name what
    # was dropped instead, the way a provider with no key is named above.
    dropped = [m.strip() for m in args.modes.split(",") if m.strip() and m.strip() not in MODES]
    if dropped:
        print(f"hare eval: not a mode, skipped: {', '.join(dropped)} (modes are {', '.join(MODES)})")
    keys = {p: os.environ.get(KEY_ENV[p], "") for p in PROVIDERS}
    missing = [p for p in providers if not keys.get(p)]
    if missing:
        print(f"hare eval: no key for {', '.join(missing)}; those providers are skipped")
    caps = hare_r1.Caps.from_env()
    if args.budget > 0:
        caps = caps.override({"reasoning_budget": args.budget})
    catalog: dict[str, dict[str, Any]] = {}
    if not args.no_catalog:
        for provider, base in (("nous", hare_r1.NOUS_BASE), ("openrouter", hare_r1.OR_BASE)):
            for slug, entry in hare_r1.fetch_reasoning_catalog(base).items():
                catalog.setdefault(slug, entry)
    rows = run(cases, providers, modes, keys, token, owner, repo, repeat=args.repeat, deadline_s=args.deadline_min * 60,
               graphs=[g.strip() for g in args.graphs.split(",") if g.strip() in ("off", "on")] or ["on"],
               caps=caps, catalog=catalog,
               raw_dir=Path(args.raw_dir) if args.raw_dir else None,
               models={m.split(":", 1)[0].strip(): m.split(":", 1)[1].strip()
                       for m in args.model if ":" in m})
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"hare-eval-{day}.json").write_text(json.dumps({"built": day, "rows": rows}), encoding="utf-8")
    (out / f"hare-eval-{day}.md").write_text(render(rows, cases, day), encoding="utf-8")
    print(f"hare eval: {len(rows)} runs -> {out}/hare-eval-{day}.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
