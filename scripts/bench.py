#!/usr/bin/env python3
"""justn-bench: personal harness x model benchmark runner.

Stdlib only. Runs agents through brgr, grades deterministically, appends one
JSON line per run to results.jsonl, and pivots the file for comparison.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import fcntl
import fnmatch
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TASKS_DIR = Path(os.environ.get("JUSTN_BENCH_TASKS", ROOT / "tasks"))
HOME = Path(os.environ.get("JUSTN_BENCH_HOME", Path.home() / ".agents" / "bench"))
RESULTS = HOME / "results.jsonl"
WORK = HOME / "work"
CACHE = HOME / "cache"
# on another machine (a VM), task repos live under this dir by basename instead of their recorded path
REPOS_DIR = os.environ.get("JUSTN_BENCH_REPOS")
# languages whose grading builds are heavy: graded one at a time across all bench processes
SERIAL_LANGS = set(filter(None, os.environ.get("JUSTN_BENCH_SERIAL_LANGS", "rust,swift,kotlin,java,other").split(",")))
LANGS = ("rust", "ts", "go", "swift", "python", "kotlin", "java", "other")
# runs whose 1-minute load average per CPU exceeded this are left out of wall-time stats
LOAD_LIMIT = float(os.environ.get("JUSTN_BENCH_LOAD_LIMIT", "1.5"))

# failures that say nothing about the model: excluded from pass rates and retried by --skip-done
INFRA_KINDS = ("launch", "empty", "env", "infra")
_record_lock = threading.Lock()

KINDS = ("bugfix", "feature", "review", "explore", "ui")
VARIANTS = ("loose", "mid", "strict")  # mid: names the scope/interface, no cause or solution hints (optional per task)
# prompt-style modifiers: `--variant strict+verify,loose+plan+verify`
MODS = {
    "plan": ("prefix", "먼저 관련 코드를 읽고 원인과 수정 계획을 3줄 이내로 정리한 다음 작업해.\n\n"),
    "verify": ("suffix", "\n\n작업이 끝나면 관련 테스트와 빌드를 직접 실행해서 통과하는 걸 확인하고 끝내."),
    "minimal": ("suffix", "\n\n요청과 관련 없는 코드는 건드리지 말고 필요한 최소한만 수정해."),
    "ctx": ("suffix", "\n\n이 저장소의 기존 코드 스타일과 패턴을 따르고, 비슷한 기존 구현이 있으면 그걸 참고해."),
}
# USD per 1M tokens (input, output, cache_read); list prices, rough. Matched by substring, first hit wins.
PRICES = [
    ("haiku-5-5", (0.1, 0.5, 0.01)), ("haiku", (0.1, 0.5, 0.01)),
    ("sonnet-5-5", (2, 10, 0.1)), ("sonnet", (2, 10, 0.1)),
    ("opus-5-5", (4, 20, 0.2)),
    ("gpt-6-luna", (0.1, 0.5, 0.01)), ("gpt-5.6-luna", (0.2, 1.2, 0.02)),
    ("gpt-6.1-terra", (1, 5, 0.05)), ("gpt-6.1-sol", (2, 10, 0.1)), ("gpt-6-sol", (2, 10, 0.2)),
    ("glm-5.3-flash", (0.15, 0.5, 0.03)), ("glm-5.3", (1.4, 4.4, 0.26)),
    ("deepseek-v4.1-flash", (0.22, 0.66, 0.01)), ("deepseek-v4-flash", (0.14, 0.28, 0.03)),
    ("deepseek-v4-pro", (1.32, 3.96, 0.04)),
    ("grok-4.7", (2, 6, 0.5)), ("grok-4.6", (2, 6, 0.3)),
    ("gemini-3.8-flash", (0.75, 3.75, 0.08)), ("gemini-3-8-flash", (0.75, 3.75, 0.08)),
    ("lightning", (1, 5, 0.1)), ("swe-2", (0, 0, 0)),
]


def price_for(model):
    m = (model or "").lower()
    return next((p for k, p in PRICES if k in m), None)


def est_usd(row):
    p, t = price_for(row.get("model")), row.get("tokens") or {}
    if not p or not isinstance(t.get("output"), int):
        return None
    return (t.get("input", 0) * p[0] + t["output"] * p[1] + t.get("cache_read", 0) * p[2]) / 1e6


def build_prompt(task, variant):
    base, *mods = variant.split("+")
    prompt = task["prompts"][base]
    for m in mods:
        where, text = MODS[m]
        prompt = text + prompt if where == "prefix" else prompt + text
    return prompt
TEST_PATTERNS = (
    "*_test.go", "*_test.rs", "tests/*", "*/tests/*", "*.test.ts", "*.test.tsx",
    "*.spec.ts", "*.spec.tsx", "*__tests__*", "test_*.py", "*_test.py",
    "Tests/*", "*/Tests/*", "*Tests/*.swift", "*Test.kt", "*Test.java", "*Tests.kt", "src/test/*", "*/src/test/*",
)


# ---------- small helpers ----------

def sh(cmd, cwd=None, check=True, timeout=None, capture=True):
    r = subprocess.run(
        cmd, cwd=cwd, shell=isinstance(cmd, str), text=True, timeout=timeout,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
    )
    if check and r.returncode != 0:
        raise SystemExit(f"command failed ({r.returncode}): {cmd}\n{r.stdout or ''}")
    return r


def git(args, cwd, check=True):
    return sh(["git", *args], cwd=cwd, check=check).stdout.strip()


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_task(task_id):
    p = TASKS_DIR / task_id / "task.json"
    if not p.exists():
        raise SystemExit(f"unknown task: {task_id}")
    return json.loads(p.read_text())


def all_tasks():
    return [json.loads(p.read_text()) for p in sorted(TASKS_DIR.glob("*/task.json"))]


def is_test_path(path):
    return any(fnmatch.fnmatch(path, pat) for pat in TEST_PATTERNS)


def repo_path(task):
    """The task's repo on this machine: its recorded path, else $JUSTN_BENCH_REPOS/<basename>."""
    p = Path(task["repo"])
    if not p.exists() and REPOS_DIR:
        p = Path(REPOS_DIR).expanduser() / p.name
    return p


def tests_hidden(task, override=None):
    """Hidden tests: the agent sees the base tree only; the graders' tests arrive at grading."""
    if task["kind"] == "feature":
        return True
    if task["kind"] != "bugfix":
        return False
    return override == "hidden" if override else bool(task.get("hide_tests"))


@contextlib.contextmanager
def heavy_lock(lang):
    """Serialize heavy grading builds (cargo, xcodebuild) across every bench process on this machine."""
    if lang not in SERIAL_LANGS:
        yield
        return
    (HOME / "locks").mkdir(parents=True, exist_ok=True)
    with open(HOME / "locks" / f"grade-{lang}.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def load_now():
    try:
        return round(os.getloadavg()[0] / (os.cpu_count() or 1), 2)
    except OSError:
        return None


def copy_tree(src, dst):
    """Copy-on-write where the filesystem allows it (APFS clone, reflink), symlinks kept as links."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["cp", "-cR", str(src), str(dst)] if sys.platform == "darwin" else \
        ["cp", "-a", "--reflink=auto", str(src), str(dst)]
    if subprocess.run(cmd, capture_output=True).returncode != 0:
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)


def setup_with_cache(task, dest):
    """Run setup_cmd, reusing its outputs across checkouts when the task declares setup_cache:
    {"key": [lockfiles], "paths": [globs the setup produces, e.g. "node_modules", "packages/*/node_modules"]}."""
    spec = task.get("setup_cache")
    if not spec:
        sh(task["setup_cmd"], cwd=dest, timeout=900)
        return
    h = hashlib.sha256(task["setup_cmd"].encode())
    for k in spec.get("key", []):
        f = dest / k
        h.update(f.read_bytes() if f.exists() else b"-")
    slot = CACHE / f"{repo_path(task).name}-{h.hexdigest()[:16]}"
    (CACHE).mkdir(parents=True, exist_ok=True)
    with open(CACHE / f"{slot.name}.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        if not (slot / ".complete").exists():
            sh(task["setup_cmd"], cwd=dest, timeout=900)
            shutil.rmtree(slot, ignore_errors=True)
            for pat in spec["paths"]:
                for p in glob.glob(str(dest / pat)):
                    rel = Path(p).relative_to(dest)
                    copy_tree(Path(p), slot / rel)
            slot.mkdir(parents=True, exist_ok=True)
            (slot / ".complete").write_text(now_iso())
            return
    for pat in spec["paths"]:
        for p in glob.glob(str(slot / pat)):
            rel = Path(p).relative_to(slot)
            if not (dest / rel).exists():
                copy_tree(Path(p), dest / rel)


def clone_at(repo, commit, dest):
    """Fresh clone of a local repo checked out at commit (detached)."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    sh(["git", "clone", "-q", "--no-hardlinks", str(repo), str(dest)])
    git(["checkout", "-q", "--detach", commit], dest)
    git(["config", "user.email", "bench@localhost"], dest)
    git(["config", "user.name", "justn-bench"], dest)
    return dest


def overlay_paths(dest, commit, paths):
    if paths:
        git(["checkout", commit, "--", *paths], dest)


def commit_all(dest, msg):
    git(["add", "-A"], dest)
    git(["commit", "-q", "--allow-empty", "-m", msg], dest)


def build_env(task):
    """Per-task build cache paths that grading reuses across runs. Test commands opt in by
    referencing them, e.g. xcodebuild -derivedDataPath "$BENCH_DD"."""
    dd = CACHE / "derived-data" / task["id"]
    dd.mkdir(parents=True, exist_ok=True)
    return {**os.environ, "BENCH_DD": str(dd)}


def run_tests(dest, cmd, timeout, env=None):
    """Run tests in their own process group; on timeout kill the group and anything still
    running from this checkout (test fixtures that detach would otherwise pile up)."""
    t = time.time()
    p = subprocess.Popen(cmd, cwd=dest, shell=True, text=True, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, start_new_session=True, env=env)
    try:
        out, _ = p.communicate(timeout=timeout)
        ok = p.returncode == 0
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
        subprocess.run(["pkill", "-9", "-f", str(dest)], check=False)
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.communicate(timeout=30)
        ok, out = False, "TIMEOUT"
    return ok, (out or "")[-4000:], int((time.time() - t) * 1000)


def prepare_state(task, dest, with_hidden_tests=False, tests=None):
    """Build the task's starting state in dest and return it.

    bugfix: base + the fix's tests, unless its tests are hidden (task hide_tests or tests="hidden").
    feature: base only (tests hidden until grading). with_hidden_tests overlays them anyway (gate).
    review/explore/ui: the tree that contains the commit itself.
    """
    start = task["solution_commit"] if task["kind"] in ("review", "explore", "ui") else task["base_commit"]
    clone_at(repo_path(task), start, dest)
    if task["kind"] in ("bugfix", "feature") and (with_hidden_tests or not tests_hidden(task, tests)):
        overlay_paths(dest, task["solution_commit"], task.get("test_paths", []))
    commit_all(dest, f"bench task state: {task['id']}")
    if task.get("setup_cmd"):
        # untracked by design: deps for grading only (brgr worktrees get tracked files)
        setup_with_cache(task, dest)
        with open(dest / ".git/info/exclude", "a") as f:
            f.write("node_modules\ntarget\n")
    return dest


# ---------- task add ----------

def cmd_task_add(a):
    repo = Path(a.repo).expanduser().resolve()
    sol = git(["rev-parse", a.commit], repo)
    base = git(["rev-parse", f"{sol}^"], repo)
    changed = git(["diff", "--name-only", base, sol], repo).splitlines()
    test_paths = a.test_path or [p for p in changed if is_test_path(p)]
    task = {
        "id": a.id, "kind": a.kind, "lang": a.lang, "repo": str(repo),
        "base_commit": base, "solution_commit": sol,
        "subject": git(["log", "-1", "--format=%s", sol], repo),
        "test_cmd": a.test_cmd, "test_paths": test_paths, "setup_cmd": a.setup_cmd,
        "timeout_s": a.timeout, "prompts": {"loose": a.loose, "strict": a.strict, **({"mid": a.mid} if a.mid else {})},
        "answer": {"must_mention": a.must_mention or [], "threshold": a.threshold},
        "added": now_iso(),
        **({"hide_tests": True} if a.hide_tests else {}),
        **({"set": a.set} if a.set else {}),
    }
    if a.kind in ("bugfix", "feature"):
        if not a.test_cmd or not test_paths:
            raise SystemExit("bugfix/feature need --test-cmd and test paths (auto-detected or --test-path)")
        gate = WORK / "_gate" / a.id
        prepare_state(task, gate, with_hidden_tests=True)
        fail_ok, fail_out, _ = run_tests(gate, a.test_cmd, a.timeout, env=build_env(task))
        clone_at(repo, sol, gate)
        if a.setup_cmd:
            sh(a.setup_cmd, cwd=gate, timeout=900)
        pass_ok, pass_out, _ = run_tests(gate, a.test_cmd, a.timeout, env=build_env(task))
        shutil.rmtree(gate, ignore_errors=True)
        if fail_ok or not pass_ok:
            print(f"gate FAILED: tests at task state passed={fail_ok} (want False), "
                  f"at solution passed={pass_ok} (want True)")
            print("--- task-state output ---\n" + fail_out[-1500:])
            print("--- solution output ---\n" + pass_out[-1500:])
            raise SystemExit(1)
        print("gate ok: fails at task state, passes at solution")
    elif a.kind in ("review", "explore") and not a.must_mention:
        raise SystemExit("review/explore need --must-mention (answer key)")
    d = TASKS_DIR / a.id
    if d.exists() and not a.force:
        raise SystemExit(f"task exists: {a.id} (use --force)")
    d.mkdir(parents=True, exist_ok=True)
    (d / "task.json").write_text(json.dumps(task, indent=2, ensure_ascii=False) + "\n")
    print(f"added {a.id} ({a.kind}, {len(test_paths)} test paths)")


def cmd_task_check(a):
    """Re-run the add gate on this machine through the real grading path: the unchanged task state
    must fail and the human solution (minus its tests) must pass. Use it on a new machine or VM."""
    bad = 0
    for t in select_tasks(a.task):
        if t["kind"] not in ("bugfix", "feature"):
            continue
        repo = repo_path(t)
        # not git(): its strip() would drop a trailing blank context line and corrupt the patch
        sol = sh(["git", "diff", "--binary", t["base_commit"], t["solution_commit"], "--", ".",
                  *[f":(exclude){p}" for p in t.get("test_paths", [])]], cwd=repo).stdout
        rows = []
        for name, diff in (("task", ""), ("solution", sol)):
            d = WORK / "_check" / t["id"] / name
            shutil.rmtree(d, ignore_errors=True)
            d.mkdir(parents=True)
            t0 = time.time()
            res = grade(t, diff, "", d)
            rows.append((name, res.get("pass"), res.get("fail_kind"), time.time() - t0, d))
        ok = rows[0][1] is False and rows[0][2] == "test" and rows[1][1] is True
        bad += not ok
        print(f"{'ok ' if ok else 'BAD'} {t['id']:44} " + "  ".join(
            f"{n}={'pass' if p else (k or 'fail')} {s:.0f}s" for n, p, k, s, _ in rows), flush=True)
        if not ok:
            for n, _, _, _, d in rows:
                out = d / "test-output.txt"
                if out.exists():
                    print(f"  --- {n} ---\n" + out.read_text()[-800:])
        else:
            shutil.rmtree(WORK / "_check" / t["id"], ignore_errors=True)
    if bad:
        raise SystemExit(f"{bad} task(s) failed the check")


def cmd_task_list(a):
    for t in all_tasks():
        print(f"{t['id']:32} {t['kind']:8} {t['lang']:5} {Path(t['repo']).name:18} {t['subject'][:60]}")


# ---------- token lookup (best effort, keyed by worktree path) ----------

def tokens_for(harness, workspace):
    try:
        h = harness.removeprefix("local.")
        if h == "opencode":
            return _tok_opencode(workspace)
        if h == "claude-code":
            return _tok_claude(workspace)
        if h == "codex":
            return _tok_codex(workspace)
        if h == "command-code":
            return _tok_commandcode(workspace)
    except Exception as e:  # noqa: BLE001 - token lookup must never fail a run
        return {"source": f"error: {e}"}
    return {"source": "unknown"}


def _tok_opencode(ws):
    db = Path.home() / ".local/share/opencode/opencode.db"
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = []
    for table in ("session_v2", "session"):
        try:
            rows += con.execute(
                f"select tokens_input, tokens_output, tokens_reasoning, tokens_cache_read from {table} where directory = ?",
                (ws,)).fetchall()
        except sqlite3.OperationalError:
            pass
    if not rows:
        return {"source": "opencode:none"}
    i, o, r, c = (sum(x[k] for x in rows) for k in range(4))
    return {"source": "opencode", "input": i, "output": o + r, "cache_read": c}


def _tok_claude(ws):
    enc = re.sub(r"[^A-Za-z0-9]", "-", ws)
    seen, i, o, c = set(), 0, 0, 0
    files = glob.glob(str(Path.home() / ".claude/projects" / enc / "*.jsonl"))
    for f in files:
        for line in open(f, encoding="utf-8", errors="ignore"):
            if '"usage"' not in line:
                continue
            try:
                m = json.loads(line).get("message") or {}
            except json.JSONDecodeError:
                continue
            u, mid = m.get("usage"), m.get("id")
            if not u or mid in seen:
                continue
            seen.add(mid)
            i += u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
            o += u.get("output_tokens", 0)
            c += u.get("cache_read_input_tokens", 0)
    if not files:
        return {"source": "claude:none"}
    return {"source": "claude", "input": i, "output": o, "cache_read": c}


def _tok_codex(ws):
    best = None
    for f in sorted(glob.glob(str(Path.home() / ".codex/sessions/*/*/*/rollout-*.jsonl")))[-400:]:
        txt = open(f, encoding="utf-8", errors="ignore").read()
        if f'"cwd":"{ws}"' not in txt:
            continue
        for line in txt.splitlines():
            if '"token_count"' in line:
                try:
                    info = json.loads(line)["payload"]["info"]
                    if info:
                        best = info["total_token_usage"]
                except (KeyError, json.JSONDecodeError, TypeError):
                    pass
    if not best:
        return {"source": "codex:none"}
    return {"source": "codex", "input": best["input_tokens"] - best.get("cached_input_tokens", 0),
            "output": best["output_tokens"], "cache_read": best.get("cached_input_tokens", 0)}


def _tok_commandcode(ws):
    slug = re.sub(r"[^a-z0-9]+", "-", ws.lower()).strip("-")
    i = o = c = 0
    found = False
    for d in glob.glob(str(Path.home() / ".commandcode/projects/*")):
        if not Path(d).name.endswith(slug[-40:]):
            continue
        for f in glob.glob(d + "/*.jsonl"):
            if f.endswith(".checkpoints.jsonl"):
                continue
            for line in open(f, encoding="utf-8", errors="ignore"):
                for k, v in re.findall(r'"(inputTokens|outputTokens|cacheReadTokens)":(\d+)', line):
                    found = True
                    v = int(v)
                    if k == "inputTokens":
                        i += v
                    elif k == "outputTokens":
                        o += v
                    else:
                        c += v
    if not found:
        return {"source": "command-code:none"}
    return {"source": "command-code", "input": i, "output": o, "cache_read": c}


def devin_model_since(t0, workspace=""):
    """Devin logs the resolved model in a launcher log and the workspace in a sibling agent log
    created in the same second or two: find the agent log for this workspace, then its launcher."""
    def stamp(f):
        m = re.search(r"devin_(\d{8}-\d{6})_", f)
        return datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").timestamp() if m else 0
    logs = [f for f in glob.glob(str(Path.home() / ".local/share/devin/cli/logs/devin_*.log")) if stamp(f) >= t0 - 5]
    text = {f: open(f, encoding="utf-8", errors="ignore").read() for f in logs}
    agents = [f for f in logs if workspace and f"workspace_root={workspace}" in text[f]]
    hits = set()
    for a in agents:
        hits |= {m for f in logs if 0 <= stamp(a) - stamp(f) <= 3
                 for m in re.findall(r"resolved_model_uid=(\S+)", text[f])}
    return ",".join(sorted(hits)) or None


# ---------- run ----------

# harnesses whose brgr adapter lacks model_select: the CLI reads its model from its own config,
# so set it there for the duration of the run and restore it afterwards
CONFIG_MODEL = {"local.devin": (Path.home() / ".config/devin/config.json", ("agent", "model"))}


def config_model_matches(harness, model):
    path, keys = CONFIG_MODEL[harness]
    node = json.loads(path.read_text())
    for k in keys:
        node = (node or {}).get(k)
    return node == model


@contextlib.contextmanager
def config_model(harness, model):
    if harness not in CONFIG_MODEL or not model:
        yield
        return
    path, keys = CONFIG_MODEL[harness]
    original = path.read_text()
    cfg = json.loads(original)
    node = cfg
    for k in keys[:-1]:
        node = node.setdefault(k, {})
    if node.get(keys[-1]) == model:  # already set: leave the file alone so parallel runs never race on it
        yield
        return
    node[keys[-1]] = model
    path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    try:
        yield
    finally:
        path.write_text(original)


def brgr(args, timeout=None):
    r = subprocess.run(["brgr", "--json", *args], text=True, timeout=timeout, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT)
    out = (r.stdout or "").strip()
    # brgr may print notices (e.g. unacknowledged failed runs) around the JSON receipt
    cands = [out] + [l for l in out.splitlines() if l.lstrip().startswith(("{", "["))]
    i = out.find("{")
    if i > 0:
        cands.append(out[i:])
    for cand in cands:
        try:
            return r.returncode, json.loads(cand)
        except json.JSONDecodeError:
            pass
    return r.returncode, {"raw": out[-2000:]}


def stable_grade_dir(task, tests):
    """The task's fixed grading checkout, reset to the task state the agent started from."""
    g = HOME / "grade-slots" / task["id"]
    if not (g / ".git").exists():
        clone_at(repo_path(task), task["base_commit"], g)
    else:
        git(["checkout", "-q", "-f", "--detach", task["base_commit"]], g)
        # tracked state only; ignored build output inside the tree (e.g. node_modules) is kept
        git(["clean", "-fdq"], g)
    if not tests_hidden(task, tests):
        overlay_paths(g, task["solution_commit"], task.get("test_paths", []))
    if task.get("setup_cmd"):
        setup_with_cache(task, g)
    return g


def grade(task, diff, answer, run_dir, tests=None):
    kind = task["kind"]
    if kind in ("bugfix", "feature"):
        if diff.strip():
            (run_dir / "candidate.diff").write_text(diff)
        with heavy_lock(task["lang"]):
            # stable_grade: grade in one fixed checkout per task, reset with git so unchanged files keep
            # their mtimes and incremental builds (cargo, xcodebuild) stay warm; the lock keeps it exclusive
            g = stable_grade_dir(task, tests) if task.get("stable_grade") else \
                prepare_state(task, run_dir / "grade", tests=tests)
            if diff.strip():
                r = sh(["git", "apply", "--whitespace=nowarn", str(run_dir / "candidate.diff")], cwd=g, check=False)
                if r.returncode != 0:
                    return {"pass": False, "score": 0.0, "fail_kind": "apply",
                            "note": "diff did not apply: " + r.stdout[-300:]}
            # restore graders' tests so an agent can't pass by editing them
            overlay_paths(g, task["solution_commit"], task.get("test_paths", []))
            ok, out, ms = run_tests(g, task["test_cmd"], task["timeout_s"], env=build_env(task))
        (run_dir / "test-output.txt").write_text(out)
        return {"pass": ok, "score": 1.0 if ok else 0.0, "test_ms": ms, **({} if ok else {"fail_kind": "test"})}
    if kind in ("review", "explore"):
        keys = task["answer"]["must_mention"]
        low = answer.lower()
        hit = [k for k in keys if k.lower() in low]
        score = len(hit) / len(keys) if keys else 0.0
        ok = score >= task["answer"].get("threshold", 1.0)
        return {"pass": ok, "score": round(score, 3), "missed": [k for k in keys if k not in hit],
                **({} if ok else {"fail_kind": "review_miss"})}
    return {"pass": None, "score": None, "note": "ui: rate manually with `bench rate`"}


def diff_lines(diff):
    return sum(1 for l in diff.splitlines() if (l.startswith("+") or l.startswith("-"))
               and not l.startswith(("+++", "---")))


def solution_diff_lines(task):
    """Size of the human solution, excluding test files, for diff-size ratios."""
    if task["kind"] not in ("bugfix", "feature"):
        return None
    excl = [f":(exclude){p}" for p in task.get("test_paths", [])]
    d = git(["diff", task["base_commit"], task["solution_commit"], "--", ".", *excl], repo_path(task), check=False)
    return diff_lines(d)


def select_tasks(pattern):
    """Tasks in a named set (task["set"]) are picked only by that set name or their exact id,
    so adding a set never changes what an existing glob/kind pattern selects."""
    pats = pattern.split(",")
    def hit(t):
        if t.get("set"):
            return any(p in (t["set"], t["id"]) for p in pats)
        return any(fnmatch.fnmatch(t["id"], p) or t["kind"] == p for p in pats)
    return [t for t in all_tasks() if hit(t)]


def cmd_run(a):
    tasks = select_tasks(a.task)
    variants = a.variant.split(",")
    for v in variants:
        base, *mods = v.split("+")
        if base not in VARIANTS or any(m not in MODS for m in mods):
            raise SystemExit(f"bad variant {v!r}: base one of {VARIANTS}, modifiers from {sorted(MODS)}")
    plan = [(t, v, n) for t in tasks for v in variants for n in range(a.repeat)
            if v.split("+")[0] in t["prompts"]]  # tasks without a mid prompt are skipped for mid variants
    if a.skip_done:  # resume: drop runs already recorded for this combo (infra failures don't count)
        done = {}
        for r in read_rows():
            if (r["harness"], r["model"], r.get("effort")) == (a.harness, a.model or "default", a.effort) \
                    and r.get("fail_kind") not in INFRA_KINDS and r["ts"] >= (a.since or "") \
                    and (not a.round or r.get("round") == a.round):
                k = (r["task"], r["variant"], r.get("tests", "visible"))
                done[k] = done.get(k, 0) + 1
        plan = [(t, v, n) for t, v, n in plan
                if n >= done.get((t["id"], v, _tests_label(a.tests, t["kind"], t)), 0)]
    if a.harness in CONFIG_MODEL and a.model and a.jobs > 1 and not config_model_matches(a.harness, a.model):
        raise SystemExit(f"{a.harness} reads its model from a shared config file: set it to {a.model} first "
                         f"or run with --jobs 1 (parallel runs would race on the file)")
    print(f"plan: {len(plan)} runs · harness={a.harness} model={a.model or '(harness default)'} "
          f"effort={a.effort or '-'} jobs={a.jobs} round={a.round or '-'} tests={a.tests or 'task default'}")
    for t, v, n in plan:
        print(f"  {t['id']} [{v}] #{n + 1}")
    if not plan:
        print("nothing to run")
        return
    if not a.yes:
        print("dry run only. re-run with --yes to execute (paid model calls).")
        return
    if a.jobs <= 1:
        for t, v, n in plan:
            run_one(a, t, v)
        return
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        for fut in concurrent.futures.as_completed([ex.submit(run_one, a, t, v) for t, v, n in plan]):
            if fut.exception():
                print(f"  !! run crashed: {fut.exception()!r}")


def _tests_label(override, kind, task):
    if kind == "feature":
        return "hidden"
    if kind != "bugfix":
        return "visible"
    if override:
        return override
    return "hidden" if task and task.get("hide_tests") else "visible"


NET_ERR = re.compile(r"ENOTFOUND|Unable to connect to the API|Can't reach the API server|Connection stalled")


def classify(row, res, diff, answer, deadline, stderr=""):
    """Name why a run failed from brgr's own error (never the agent's answer text)."""
    err = json.dumps((res.get("result") or {}).get("error") or "")
    hit_deadline = "deadline elapsed" in err or row.get("wall_ms", 0) > deadline * 1000
    if row.get("pass"):
        if hit_deadline:
            row["deadline_hit"] = True  # right answer, but the agent kept going until the deadline
        return
    # the harness lost the provider (Claude Code prints its API error as the answer): says nothing about the model
    if NET_ERR.search(err) or NET_ERR.search(stderr) or (answer.startswith("API Error") and NET_ERR.search(answer)):
        row["fail_kind"] = "infra"
    elif "output exceeded" in err:
        row["fail_kind"] = "output_limit"  # the agent flooded its own output (e.g. grep over the repo)
    elif hit_deadline:
        row["fail_kind"] = "timeout"  # too slow: a real failure, not infra
    elif not diff.strip() and not answer.strip():
        # nothing produced: the provider or harness failed ("[unavailable]", no result artifact)
        row["fail_kind"] = "infra" if re.search(r"unavailable|no result artifact|connection", err, re.I) else "empty"


def run_one(a, task, variant):
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    run_dir = WORK / run_id
    tests = _tests_label(a.tests, task["kind"], task)
    load0 = load_now()
    src = prepare_state(task, run_dir / "src", tests=tests)
    prompt = build_prompt(task, variant)
    if task["kind"] == "review":
        prompt += f"\n\nThe change to review is commit {task['solution_commit'][:12]} (`git show {task['solution_commit'][:12]}`)."
    if task["kind"] in ("review", "explore"):
        prompt += "\n\nDo not modify files. Answer in your final message."
    if task["kind"] == "bugfix" and tests == "hidden":
        # prompts may name the grading test; say it is not in the tree so the agent does not hunt for it
        prompt += "\n\n채점용 테스트는 이 작업 공간에 없고 채점할 때 따로 넣어. 확인이 필요하면 직접 테스트를 작성해서 돌려봐."
    args = ["run", "--headless", "--harness", a.harness, "--capture-diff", "--capture-logs",
            "--workspace", str(src), "--deadline-seconds", str(a.deadline)]
    if a.model and a.harness not in CONFIG_MODEL:
        args += ["--model", a.model]
    if a.effort:
        args += ["--effort", a.effort]
    t0 = time.time()
    with config_model(a.harness, a.model):
        # `--` so a prompt that starts with a dash (e.g. "--capture-diff로 ...") is not read as an option
        rc, rec = brgr([*args, "--", prompt])
        task_id = rec.get("task_id")
        if task_id:
            try:
                brgr(["wait", task_id, "--timeout-seconds", str(a.deadline + 60)], timeout=a.deadline + 120)
            except subprocess.TimeoutExpired:  # brgr overran its own deadline: stop it, grade what exists
                brgr(["cancel", task_id], timeout=120)
    task_id, workspace = rec.get("task_id"), rec.get("workspace", "")
    row = {"run_id": run_id, "ts": now_iso(), "round": a.round, "task": task["id"], "kind": task["kind"],
           "lang": task["lang"], "variant": variant, "tests": tests, "harness": a.harness,
           "model": a.model or "default", "effort": a.effort or None, "brgr_task": task_id,
           "host": os.uname().nodename}
    if not task_id:
        row.update({"status": "launch_failed", "pass": False, "fail_kind": "launch", "error": str(rec)[:500]})
        return record(row, run_dir)
    row["wall_ms"] = int((time.time() - t0) * 1000)
    row["load"] = {"start": load0, "end": load_now()}  # 1-min load average per CPU
    _, res = brgr(["result", task_id])
    outcome = (res.get("result") or {}).get("outcome", "unknown")
    diff = answer = stderr = ""
    for n, art in enumerate(res.get("artifacts", [])):
        mt = art.get("reference", {}).get("media_type", "")
        if mt == "text/x-diff":
            diff = art.get("text") or ""
        elif mt == "text/x-brgr-stdout":
            answer = art.get("text") or ""
        elif art.get("text"):  # keep logs for token parsing / debugging
            (run_dir / "artifacts").mkdir(parents=True, exist_ok=True)
            (run_dir / "artifacts" / f"{n}-{mt.replace('/', '_')}.txt").write_text(art["text"])
            if mt == "text/x-brgr-stderr":
                stderr = art["text"]
    (run_dir / "answer.md").write_text(answer)
    row["status"] = outcome
    row["diff_lines"] = diff_lines(diff)
    row["sol_diff_lines"] = solution_diff_lines(task)
    row.update(grade(task, diff, answer, run_dir, tests=tests))
    classify(row, res, diff, answer, a.deadline, stderr)
    row["tokens"] = tokens_for(a.harness, workspace)
    if a.harness == "local.devin":
        row["model_actual"] = devin_model_since(t0, workspace)
    row["ux"] = None
    brgr(["reject", "--reason", f"justn-bench {run_id}", "--include-ignored", task_id])
    if outcome == "failed" or row.get("fail_kind") in ("timeout", "empty", "infra", "output_limit"):
        brgr(["result", task_id, "--ack"])  # failed runs need an explicit ack, not a reject
    if not a.keep:
        for sub in ("src", "grade"):
            shutil.rmtree(run_dir / sub, ignore_errors=True)
        # Xcode test commands key DerivedData on a hash of the checkout path, so it is never reused
        for path in (run_dir / "grade", workspace):
            if path:
                key = subprocess.run(["shasum"], input=f"{path}\n", text=True, capture_output=True).stdout[:12]
                shutil.rmtree(Path(os.environ.get("TMPDIR", "/tmp")) / f"bench-dd-{key}", ignore_errors=True)
    return record(row, run_dir)


def record(row, run_dir):
    HOME.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "row.json").write_text(json.dumps(row, indent=2, ensure_ascii=False))
    line = json.dumps(row, ensure_ascii=False) + "\n"
    with _record_lock, open(RESULTS, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # other bench processes append to the same file
        f.write(line)
        fcntl.flock(f, fcntl.LOCK_UN)
    tok = row.get("tokens") or {}
    print(f"  -> {row['task']} [{row['variant']}] pass={row.get('pass')} score={row.get('score')} "
          f"out_tok={tok.get('output', '?')} wall={row.get('wall_ms', 0) // 1000}s  ({row['run_id']})")
    return row


# ---------- rate / compare ----------

def read_rows():
    if not RESULTS.exists():
        return []
    return [json.loads(l) for l in RESULTS.read_text().splitlines() if l.strip()]


def cmd_rate(a):
    rows = read_rows()
    hit = False
    for r in rows:
        if r["run_id"] == a.run_id:
            r["ux"] = a.score
            if a.note:
                r["ux_note"] = a.note
            hit = True
    if not hit:
        raise SystemExit(f"no run {a.run_id}")
    tmp = RESULTS.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    tmp.replace(RESULTS)
    print(f"rated {a.run_id}: {a.score}")


def cmd_compare(a):
    rows = read_rows()
    if a.task:
        pats = a.task.split(",")
        rows = [r for r in rows if any(fnmatch.fnmatch(r["task"], p) or r["kind"] == p for p in pats)]
    if a.since:
        rows = [r for r in rows if r["ts"] >= a.since]
    if a.round:
        rows = [r for r in rows if r.get("round") in a.round.split(",")]
    if a.tests:
        rows = [r for r in rows if r.get("tests", "visible") == a.tests]
    keys = a.by.split(",")
    groups = {}
    for r in rows:
        groups.setdefault(tuple(str(r.get(k)) for k in keys), []).append(r)
    # rate: share of graded runs that passed. any: share of (task, variant) cells with at least one
    # passing run, i.e. best-of-N when runs are repeated. wall: median over runs on a quiet machine.
    head = [*keys, "runs", "infra", "pass", "rate", "any", "score", "out_tok", "est$", "wall", "busy",
            "ddl", "x_sol", "ux"]
    table = []
    for g, rs in sorted(groups.items()):
        infra = [r for r in rs if r.get("fail_kind") in INFRA_KINDS]
        # pass rate counts only runs where the agent actually produced something
        graded = [r for r in rs if r.get("pass") is not None and r not in infra]
        passed = sum(1 for r in graded if r["pass"])
        cells = {}
        for r in graded:
            cells.setdefault((r["task"], r["variant"]), []).append(bool(r["pass"]))
        anyp = sum(1 for v in cells.values() if any(v))
        usd = [u for u in map(est_usd, rs) if u is not None]
        ratios = [r["diff_lines"] / r["sol_diff_lines"] for r in rs
                  if r.get("pass") and r.get("sol_diff_lines") and r.get("diff_lines") is not None]
        scores = [r["score"] for r in rs if isinstance(r.get("score"), (int, float))]
        outs = [r["tokens"]["output"] for r in rs if isinstance((r.get("tokens") or {}).get("output"), int)]
        timed = [r for r in graded if r.get("wall_ms") and not r.get("wall_suspect") and not r.get("deadline_hit")]
        busy = [r for r in timed if max(filter(None, (r.get("load") or {}).values()), default=0) > LOAD_LIMIT]
        walls = [r["wall_ms"] for r in timed if r not in busy]
        uxs = [r["ux"] for r in rs if isinstance(r.get("ux"), (int, float))]
        avg = lambda xs: sum(xs) / len(xs) if xs else None  # noqa: E731
        fmt_k = lambda x: "-" if x is None else (f"{x / 1000:.1f}k" if x >= 1000 else f"{x:.0f}")  # noqa: E731
        table.append([*g, str(len(rs)), str(len(infra)), f"{passed}/{len(graded)}" if graded else "-",
                      f"{passed / len(graded):.0%}" if graded else "-",
                      f"{anyp}/{len(cells)}" if cells else "-",
                      "-" if avg(scores) is None else f"{avg(scores):.2f}",
                      fmt_k(avg(outs)),
                      "-" if avg(usd) is None else f"{avg(usd):.3f}",
                      f"{statistics.median(walls) / 1000:.0f}s" if walls else "-",
                      str(len(busy)), str(sum(1 for r in rs if r.get("deadline_hit"))),
                      "-" if avg(ratios) is None else f"{statistics.median(ratios):.2f}",
                      "-" if avg(uxs) is None else f"{avg(uxs):.1f}"])
    if a.json:
        print(json.dumps([dict(zip(head, row)) for row in table], ensure_ascii=False, indent=2))
        return
    w = [max(len(str(x)) for x in col) for col in zip(head, *table)] if table else [len(h) for h in head]
    print("  ".join(h.ljust(n) for h, n in zip(head, w)))
    for row in table:
        print("  ".join(str(x).ljust(n) for x, n in zip(row, w)))
    if not table:
        print("(no results yet)")


def cmd_merge(a):
    """Append rows from other results files (e.g. copied back from a VM), skipping run_ids already here."""
    have = {r["run_id"] for r in read_rows()}
    added = 0
    for f in a.files:
        for l in Path(f).read_text().splitlines():
            if not l.strip():
                continue
            r = json.loads(l)
            if r["run_id"] in have:
                continue
            have.add(r["run_id"])
            with _record_lock, open(RESULTS, "a", encoding="utf-8") as out:
                fcntl.flock(out, fcntl.LOCK_EX)
                out.write(json.dumps(r, ensure_ascii=False) + "\n")
                fcntl.flock(out, fcntl.LOCK_UN)
            added += 1
    print(f"merged {added} new rows into {RESULTS}")


def cmd_batch(a):
    """Run a plan of lanes in parallel. Each lane runs its steps in order; every step runs twice
    (the second pass only retries infra failures, thanks to --skip-done).

    plan.json: {"round": "r2", "defaults": {"deadline": 1200},
                "lanes": [{"name": "cursor", "steps": [{"harness": "local.cursor-cli", "model": "...",
                           "task": "bugfix", "variant": "strict", "repeat": 2, "jobs": 2}]}]}
    """
    plan = json.loads(Path(a.plan).read_text())
    for h in CONFIG_MODEL:  # these read their model from one shared file: lanes must agree on it
        models = {s.get("model") for ln in plan["lanes"] for s in ln["steps"] if s.get("harness") == h}
        lanes = [ln["name"] for ln in plan["lanes"] if any(s.get("harness") == h for s in ln["steps"])]
        if len(lanes) > 1 and len(models) > 1:
            raise SystemExit(f"{h}: lanes {lanes} use different models {models}; put them in one lane")
    base = {"model": None, "effort": None, "task": "*", "variant": "loose,strict", "repeat": 1,
            "deadline": 1200, "keep": False, "skip_done": True, "since": None, "yes": a.yes,
            "jobs": 1, "tests": None, "round": plan.get("round"), **plan.get("defaults", {})}

    def lane(spec):
        for i, step in enumerate(spec["steps"]):
            args = argparse.Namespace(**{**base, **step})
            for pass_no in (1, 2) if a.yes else (1,):
                print(f"=== {now_iso()} [{spec['name']}] step {i + 1} pass {pass_no}: "
                      f"{args.harness} {args.model} {args.task} {args.variant}", flush=True)
                try:
                    cmd_run(args)
                except SystemExit as e:
                    print(f"  [{spec['name']}] step {i + 1} stopped: {e}", flush=True)
                    break
        print(f"=== {now_iso()} [{spec['name']}] lane done", flush=True)

    with concurrent.futures.ThreadPoolExecutor(len(plan["lanes"])) as ex:
        for fut in [ex.submit(lane, s) for s in plan["lanes"]]:
            fut.result()


# ---------- cli ----------

def main():
    p = argparse.ArgumentParser(prog="bench", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    t = sub.add_parser("task").add_subparsers(dest="tcmd", required=True)
    ta = t.add_parser("add", help="create a task from a commit (bugfix/feature are gated fail->pass)")
    ta.add_argument("--id", required=True)
    ta.add_argument("--repo", required=True)
    ta.add_argument("--commit", required=True, help="solution commit (fix/feature); for review: the bug-introducing commit")
    ta.add_argument("--kind", required=True, choices=KINDS)
    ta.add_argument("--lang", required=True, choices=LANGS)
    ta.add_argument("--loose", required=True, help="vague one-liner prompt")
    ta.add_argument("--strict", required=True, help="precise prompt with files, constraints, done criteria")
    ta.add_argument("--mid", help="names the scope/interface only, no cause or solution hints")
    ta.add_argument("--test-cmd")
    ta.add_argument("--setup-cmd", help="run in fresh checkouts before tests, e.g. 'ln -s ~/dev/x/node_modules .'")
    ta.add_argument("--test-path", action="append", help="override auto-detected test paths (repeatable)")
    ta.add_argument("--must-mention", action="append", help="answer key token for review/explore (repeatable)")
    ta.add_argument("--threshold", type=float, default=1.0)
    ta.add_argument("--timeout", type=int, default=600, help="test timeout seconds")
    ta.add_argument("--hide-tests", action="store_true", help="bugfix: agent does not see the fix's tests")
    ta.add_argument("--set", help="named task set: picked only by this name or the exact id")
    ta.add_argument("--force", action="store_true")
    ta.set_defaults(fn=cmd_task_add)
    tl = t.add_parser("list")
    tl.set_defaults(fn=cmd_task_list)
    tc = t.add_parser("check", help="re-run the fail->pass gate on this machine through grading")
    tc.add_argument("--task", required=True, help="id globs, kinds or set names, comma separated")
    tc.set_defaults(fn=cmd_task_check)

    r = sub.add_parser("run", help="run tasks on one harness/model (dry run unless --yes)")
    r.add_argument("--harness", required=True, help="brgr harness id, e.g. local.opencode")
    r.add_argument("--model")
    r.add_argument("--effort")
    r.add_argument("--task", default="*", help="id glob(s) or kind(s), comma separated")
    r.add_argument("--variant", default="loose,strict")
    r.add_argument("--repeat", type=int, default=1)
    r.add_argument("--deadline", type=int, default=1200, help="per-run seconds")
    r.add_argument("--keep", action="store_true", help="keep run checkouts")
    r.add_argument("--skip-done", action="store_true", help="skip runs already recorded for this combo")
    r.add_argument("--since", help="with --skip-done: only count runs recorded at or after this ISO time")
    r.add_argument("--round", help="tag rows with this round name; --skip-done then counts only this round")
    r.add_argument("--tests", choices=("visible", "hidden"),
                   help="bugfix: show or hide the fix's tests (default: the task's hide_tests)")
    r.add_argument("--jobs", type=int, default=1, help="runs in parallel within this invocation")
    r.add_argument("--yes", action="store_true")
    r.set_defaults(fn=cmd_run)

    b = sub.add_parser("batch", help="run a JSON plan of parallel lanes (dry run unless --yes)")
    b.add_argument("plan")
    b.add_argument("--yes", action="store_true")
    b.set_defaults(fn=cmd_batch)

    m = sub.add_parser("merge", help="append rows from other results.jsonl files (e.g. from a VM)")
    m.add_argument("files", nargs="+")
    m.set_defaults(fn=cmd_merge)

    ra = sub.add_parser("rate", help="record a manual UX score for a run")
    ra.add_argument("run_id")
    ra.add_argument("score", type=float)
    ra.add_argument("--note")
    ra.set_defaults(fn=cmd_rate)

    c = sub.add_parser("compare", help="pivot results.jsonl")
    c.add_argument("--by", default="harness,model,variant")
    c.add_argument("--task", help="filter: id glob(s) or kind(s)")
    c.add_argument("--since", help="ISO date prefix, e.g. 2026-10-01")
    c.add_argument("--round", help="filter: round name(s), comma separated")
    c.add_argument("--tests", choices=("visible", "hidden"), help="filter: bugfix test visibility")
    c.add_argument("--json", action="store_true")
    c.set_defaults(fn=cmd_compare)

    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
