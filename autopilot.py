"""Autopilot: auto-fix review comments on my own PRs, and auto-review PRs from chosen people.

Two entry points:

* ``watch_run()``: one poll, run every few minutes by a ``no_agent`` cron job. For each of my
  open PRs it either files one Inbox item for new comments (auto-fix off, the old pr-watch
  behaviour) or starts an auto-fix run when there is something new to handle (auto-fix on).
  It also starts an auto-review run for every PR that requests my review from a login in
  ``auto_review_authors``, once per head commit.
* The Reviews page (``reviews_core.api_mine`` / ``api_autofix`` / ``api_fix_now`` /
  ``api_auto_review``) reads the same state and starts the same runs.

A run is a detached ``agent_runner.py <folder>`` process (like a walkthrough): it prepares a
worktree of the local clone at the PR head, runs ``hermes -z`` with a guide from ``guides/``,
checks the JSON report, and files an Inbox item only when the user must act.

State (all under ``$HERMES_HOME/reviews/``):
  autofix.json     {"owner/repo#n": true}             set from the page
  watch.json       {"seen", "handled", "reviewed", "fix_runs"}   written by the watcher
  runs/<repo>/<n>/<stamp>-<kind>/   job.json, status.json, prompt.md, raw.txt, report.json
  worktrees/<repo>-<n>/             detached worktrees of the clone
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import reviews_core as core

ROOT = Path(__file__).absolute().parent
LOGIN = re.compile(r"^[A-Za-z0-9-]+(\[bot\])?$")
FIX_RUNS_PER_DAY = 4  # Bugbot re-reviews every push; this stops a fix -> new finding -> fix loop
MAX_REVIEWS = 2  # auto-reviews running at the same time
SNIPPET = 300

MINE_QUERY = """query($q: String!) {
  viewer { login }
  search(query: $q, type: ISSUE, first: 60) { nodes { ... on PullRequest {
    number title url isDraft updatedAt createdAt headRefName headRefOid baseRefName reviewDecision
    additions deletions changedFiles
    repository { nameWithOwner }
    commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
    reviewThreads(first: 100) { nodes { id isResolved isOutdated path line
      comments(last: 1) { nodes { databaseId url author { login __typename } } } } }
  } } } }"""

REQUESTED_QUERY = """query($q: String!) {
  search(query: $q, type: ISSUE, first: 60) { nodes { ... on PullRequest {
    number title url isDraft headRefName headRefOid baseRefName
    author { login } repository { nameWithOwner }
  } } } }"""


# ---------------------------------------------------------------- settings and paths

def home() -> Path:
    return core.state_path().parent


def review_authors() -> list[str]:
    raw = core.settings().get("auto_review_authors") or ""
    items = raw if isinstance(raw, list) else str(raw).replace(";", ",").split(",")
    return [s.strip() for s in items if s and LOGIN.match(s.strip())]


def clone_path() -> Path:
    value = str(core.settings().get("clone") or "").strip()
    if not value:
        raise ValueError("set plugins.entries.reviews.settings.clone to a local clone of the repo")
    path = Path(os.path.expanduser(value))
    if not (path / ".git").exists():
        raise ValueError(f"clone {path} is not a git checkout")
    return path


def clone_repo(clone: Path) -> str:
    """owner/repo of the clone's origin remote."""
    url = subprocess.run(["git", "-C", str(clone), "remote", "get-url", "origin"], capture_output=True,
                         text=True, timeout=10).stdout.strip()
    m = re.search(r"github\.com[:/]([A-Za-z0-9-]+/[A-Za-z0-9._-]+?)(?:\.git)?$", url)
    return m.group(1) if m else ""


def agent_settings() -> dict:
    s = core.settings()
    raw = s.get("agent_skills") or ""
    skills = raw if isinstance(raw, list) else str(raw).split(",")
    return {"model": str(s.get("agent_model") or ""), "provider": str(s.get("agent_provider") or ""),
            "skills": [x.strip() for x in skills if re.match(r"^[A-Za-z0-9_.:-]+$", str(x).strip())]}


def slug(repo: str) -> str:
    return repo.replace("/", "__")


def worktree_path(repo: str, number: int) -> Path:
    return home() / "worktrees" / f"{slug(repo)}-{number}"


def runs_dir(repo: str, number: int) -> Path:
    return home() / "runs" / slug(repo) / str(number)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- locked json state

@contextmanager
def locked(name: str):
    """Exclusive lock for read-modify-write of one state file (the page and the watcher share them)."""
    path = home() / f".{name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def read_json(path: Path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def autofix_map() -> dict:
    return read_json(home() / "autofix.json", {})


def set_autofix(key: str, on: bool) -> dict:
    with locked("autofix"):
        data = autofix_map()
        if on:
            data[key] = True
        else:
            data.pop(key, None)
        write_json(home() / "autofix.json", data)
        return data


def load_watch() -> dict:
    data = read_json(home() / "watch.json", {})
    for k in ("seen", "handled", "reviewed", "fix_runs"):
        data.setdefault(k, {})
    return data


def update_watch(fn):
    with locked("watch"):
        data = load_watch()
        fn(data)
        write_json(home() / "watch.json", data)
        return data


# ---------------------------------------------------------------- GitHub reads

def fetch_mine() -> tuple[str, list[dict]]:
    """(my login, my open PRs in the org) with threads, CI state and stack links."""
    out = core.gh("api", "graphql", "-f", f"query={MINE_QUERY}", "-f",
                  f"q=is:pr is:open author:@me org:{core.owner()}")
    data = json.loads(out or "{}", strict=False).get("data") or {}
    me = str((data.get("viewer") or {}).get("login") or "")
    prs = []
    for n in (data.get("search") or {}).get("nodes") or []:
        if not n or not n.get("url"):
            continue
        repo = (n.get("repository") or {}).get("nameWithOwner", "")
        threads = []
        for t in (n.get("reviewThreads") or {}).get("nodes") or []:
            last = ((t.get("comments") or {}).get("nodes") or [{}])[-1] or {}
            author = last.get("author") or {}
            threads.append({"id": t.get("id", ""), "resolved": bool(t.get("isResolved")), "outdated": bool(t.get("isOutdated")),
                            "path": t.get("path", ""), "line": t.get("line"), "last": last.get("databaseId"),
                            "lastUrl": last.get("url", ""), "lastAuthor": author.get("login", ""),
                            "lastBot": author.get("__typename") == "Bot"})
        rollup = ((((n.get("commits") or {}).get("nodes") or [{}])[-1] or {}).get("commit") or {}).get("statusCheckRollup") or {}
        prs.append({
            "key": f"{repo}#{n['number']}", "repo": repo, "number": int(n["number"]), "title": n.get("title", ""),
            "url": n["url"], "draft": bool(n.get("isDraft")), "updated": n.get("updatedAt", ""),
            "head": n.get("headRefName", ""), "headSha": n.get("headRefOid", ""), "base": n.get("baseRefName", ""),
            "reviewDecision": n.get("reviewDecision") or "", "ci": rollup.get("state") or "",
            "additions": n.get("additions", 0), "deletions": n.get("deletions", 0), "changedFiles": n.get("changedFiles", 0),
            "threads": threads,
        })
    link_stacks(prs)
    return me, prs


def link_stacks(prs: list[dict]) -> None:
    """Set stackedOn (PR number below) and stack (the whole chain, bottom first) on each PR."""
    by_head = {(p["repo"], p["head"]): p for p in prs}
    for p in prs:
        below = by_head.get((p["repo"], p["base"]))
        p["stackedOn"] = below["number"] if below else None
    for p in prs:
        bottom, seen = p, set()
        while True:  # walk down to the bottom of the chain
            below = by_head.get((bottom["repo"], bottom["base"]))
            if not below or below["key"] in seen:
                break
            seen.add(below["key"])
            bottom = below
        chain, todo = [], [bottom]
        while todo:  # walk up from the bottom, breadth first
            cur = todo.pop(0)
            if cur["key"] in {c["key"] for c in chain}:
                continue
            chain.append(cur)
            todo += sorted((q for q in prs if q["repo"] == cur["repo"] and q["base"] == cur["head"]), key=lambda q: q["number"])
        p["stack"] = [{"number": c["number"], "branch": c["head"], "base": c["base"], "sha": c["headSha"], "url": c["url"]}
                      for c in chain] if len(chain) > 1 else []


def is_bot_rest(user: dict) -> bool:
    login = (user or {}).get("login", "")
    return (user or {}).get("type") == "Bot" or login.endswith("[bot]")


def comments_for(repo: str, num: int, me: str) -> list[dict]:
    """Comments, inline comments and review submissions by other humans (the old pr-watch sources)."""
    def pages(path):
        data = json.loads(core.gh("api", "--paginate", "--slurp", path) or "[]", strict=False)
        return [x for page in data or [] for x in (page or [])]

    out = []
    for x in pages(f"repos/{repo}/issues/{num}/comments"):
        out.append({"id": f"i{x['id']}", "user": x["user"], "kind": "comment", "body": x.get("body") or "",
                    "url": x["html_url"], "at": x["created_at"]})
    for x in pages(f"repos/{repo}/pulls/{num}/comments"):
        out.append({"id": f"c{x['id']}", "user": x["user"], "kind": f"inline on `{x['path']}`", "body": x.get("body") or "",
                    "url": x["html_url"], "at": x["created_at"]})
    for x in pages(f"repos/{repo}/pulls/{num}/reviews"):
        state, body = x["state"], (x.get("body") or "")
        # An empty COMMENTED review only wraps inline comments, which are listed already.
        if state == "PENDING" or (state == "COMMENTED" and not body.strip()):
            continue
        label = {"APPROVED": "✅ approved", "CHANGES_REQUESTED": "🔴 changes requested",
                 "DISMISSED": "review dismissed"}.get(state, "review")
        out.append({"id": f"r{x['id']}", "user": x["user"], "kind": label, "body": body,
                    "url": x["html_url"], "at": x.get("submitted_at") or ""})
    return [c for c in out if c["user"]["login"].lower() != me.lower() and not is_bot_rest(c["user"])]


def actionable(pr: dict, comments: list[dict], me: str) -> dict[str, str]:
    """id -> link of everything an auto-fix run should look at: unresolved threads whose last word is
    not mine (bots included), plus human PR comments and review bodies that carry text."""
    items = {}
    for t in pr["threads"]:
        if not t["resolved"] and t["last"] and t["lastAuthor"].lower() != me.lower():
            items[f"t{t['last']}"] = t["lastUrl"]
    for c in comments:
        if c["id"][0] in "ir" and c["body"].strip():
            items[c["id"]] = c["url"]
    return items


def open_points(pr: dict, me: str) -> int:
    return sum(1 for t in pr["threads"] if not t["resolved"] and t["lastAuthor"].lower() != me.lower())


def fetch_requested() -> list[dict]:
    out = core.gh("api", "graphql", "-f", f"query={REQUESTED_QUERY}", "-f",
                  f"q=is:pr is:open review-requested:@me org:{core.owner()}")
    nodes = (json.loads(out or "{}", strict=False).get("data") or {}).get("search", {}).get("nodes") or []
    return [{"key": f"{n['repository']['nameWithOwner']}#{n['number']}", "repo": n["repository"]["nameWithOwner"],
             "number": int(n["number"]), "title": n.get("title", ""), "url": n.get("url", ""), "draft": bool(n.get("isDraft")),
             "author": (n.get("author") or {}).get("login", ""), "head": n.get("headRefName", ""),
             "headSha": n.get("headRefOid", ""), "base": n.get("baseRefName", "")}
            for n in nodes if n and n.get("url")]


# ---------------------------------------------------------------- runs

def pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def run_status(folder: Path) -> dict:
    status = read_json(folder / "status.json", {})
    if status.get("state") == "running" and not pid_alive(status.get("pid")):
        status.update(state="error", error="the run stopped without a result")
    status["folder"] = str(folder)
    return status


def runs_of(repo: str, number: int) -> list[dict]:
    base = runs_dir(repo, number)
    folders = sorted((p for p in base.glob("*") if p.is_dir()), key=lambda p: p.name, reverse=True) if base.exists() else []
    out = []
    for f in folders:
        status = run_status(f)
        job = read_json(f / "job.json", {})
        report = read_json(f / "report.json", {})
        out.append({"kind": job.get("kind", ""), "state": status.get("state", ""), "started": status.get("started", ""),
                    "finished": status.get("finished", ""), "error": status.get("error", ""), "folder": str(f),
                    "summary": {k: report.get(k) for k in ("fixed", "skipped", "decisions", "findings", "inbox") if k in report}})
    return out


def running(kind: str) -> list[dict]:
    out = []
    base = home() / "runs"
    for status_file in base.glob("*/*/*/status.json") if base.exists() else []:
        folder = status_file.parent
        if run_status(folder).get("state") == "running" and read_json(folder / "job.json", {}).get("kind") == kind:
            out.append(read_json(folder / "job.json", {}))
    return out


def start_run(kind: str, job: dict) -> Path:
    """Write the job and spawn agent_runner.py detached. Returns the run folder."""
    folder = runs_dir(job["repo"], job["number"]) / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{kind}"
    folder.mkdir(parents=True, exist_ok=True)
    # The runner may start on an interpreter that cannot load Hermes settings, so they ride in the job.
    write_json(folder / "job.json", {**job, "kind": kind, "created": now_iso(), "agent": agent_settings()})
    log = open(folder / "run.log", "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(ROOT / "agent_runner.py"), str(folder)], cwd=str(folder),
                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                            env={**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")])})
    write_json(folder / "status.json", {"state": "running", "pid": proc.pid, "started": now_iso()})
    return folder


def recent_fix_runs(watch: dict, key: str) -> list[str]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [t for t in watch["fix_runs"].get(key, []) if t >= cutoff]


def launch_fix(pr: dict, me: str, items: dict[str, str], *, manual: bool = False) -> str:
    """Start an auto-fix run for my PR. Returns a status line. Only one fix run at a time: stacked
    PRs share branches, and two runs pushing the same chain would fight."""
    clone = clone_path()
    if clone_repo(clone).lower() != pr["repo"].lower():
        raise ValueError(f"the clone {clone} is not {pr['repo']}")
    busy = running("fix")
    if busy:
        return f"waiting: auto-fix on #{busy[0].get('number')} is still running"
    watch = load_watch()
    if not manual and len(recent_fix_runs(watch, pr["key"])) >= FIX_RUNS_PER_DAY:
        return "paused: daily auto-fix limit reached"
    job = {"repo": pr["repo"], "number": pr["number"], "url": pr["url"], "title": pr["title"], "me": me,
           "head": pr["head"], "headSha": pr["headSha"], "base": pr["base"], "stack": pr.get("stack") or [],
           "items": items, "clone": str(clone), "worktree": str(worktree_path(pr["repo"], pr["number"]))}
    start_run("fix", job)

    def mark(w):
        w["handled"][pr["key"]] = sorted(set(w["handled"].get(pr["key"], [])) | set(items))
        w["fix_runs"][pr["key"]] = recent_fix_runs(w, pr["key"]) + [now_iso()]
    update_watch(mark)
    return f"started: auto-fix on #{pr['number']} ({len(items)} open points)"


def launch_review(pr: dict, me: str) -> str:
    clone = clone_path()
    if clone_repo(clone).lower() != pr["repo"].lower():
        raise ValueError(f"the clone {clone} is not {pr['repo']}")
    if any(j.get("repo") == pr["repo"] and j.get("number") == pr["number"] for j in running("review")):
        return "already running"
    job = {"repo": pr["repo"], "number": pr["number"], "url": pr["url"], "title": pr["title"], "me": me,
           "author": pr.get("author", ""), "head": pr["head"], "headSha": pr["headSha"], "base": pr["base"],
           "clone": str(clone), "worktree": str(worktree_path(pr["repo"], pr["number"]))}
    start_run("review", job)
    update_watch(lambda w: w["reviewed"].__setitem__(pr["key"], pr["headSha"]))
    return f"started: review of #{pr['number']}"


# ---------------------------------------------------------------- inbox

def file_inbox(kind: str, title: str, body: str, source: str, notes: str = "", notes_file: Path | None = None) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
        f.write(body)
    exe = shutil.which("inbox-item") or shutil.which("inbox-item", path=f"{Path.home()}/.local/bin:/opt/homebrew/bin:/usr/local/bin")
    if not exe:
        raise RuntimeError("inbox-item CLI not found (the Inbox plugin installs it)")
    cmd = [exe, "new", "--type", kind, "--title", title, "--source", source, "--body-file", f.name]
    if notes:
        cmd += ["--reply-notes", notes]
    if notes_file and notes_file.exists():
        cmd += ["--reply-notes-file", str(notes_file)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    finally:
        Path(f.name).unlink(missing_ok=True)
    if r.returncode != 0:
        raise RuntimeError(f"inbox-item failed: {r.stderr.strip()[:300]}")


def clip(text: str) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= SNIPPET else text[:SNIPPET] + "…"


def file_comments_item(pr: dict, new: list[dict]) -> None:
    """The old pr-watch item: one per PR with every new human comment."""
    changes = any("changes requested" in c["kind"] for c in new)
    people = sorted({c["user"]["login"] for c in new})
    lines = [f"**[{pr['repo']}#{pr['number']}]({pr['url']})** {pr['title']}", "",
             f"{len(new)} new from {', '.join('@' + p for p in people)}:", ""]
    for c in sorted(new, key=lambda c: c["at"]):
        body = f": {clip(c['body'])}" if c["body"].strip() else ""
        lines.append(f"- **@{c['user']['login']}** ({c['kind']}, [link]({c['url']})){body}")
    lines += ["", "_Filed by pr-watch. Turn on Auto-fix in Reviews > My PRs to have these triaged and fixed._"]
    notes = Path.home() / ".hermes" / "inbox" / "reply-notes" / "pr-watch.md"
    file_inbox("do" if changes else "answer", f"PR {pr['repo'].split('/')[-1]}#{pr['number']}", "\n".join(lines),
               "pr-watch", notes_file=notes)


# ---------------------------------------------------------------- the watcher

def tick(log=print) -> None:
    me, mine = fetch_mine()
    auto = autofix_map()
    watch = load_watch()
    for pr in mine:
        key = pr["key"]
        comments = comments_for(pr["repo"], pr["number"], me)
        seen = set(watch["seen"].get(key, []))
        first_time = key not in watch["seen"]
        new = [c for c in comments if c["id"] not in seen]
        if auto.get(key):
            items = actionable(pr, comments, me)
            fresh = {k: v for k, v in items.items() if k not in set(watch["handled"].get(key, []))}
            if fresh:
                try:
                    status = launch_fix(pr, me, items)
                except ValueError as exc:  # no clone set, or the clone is another repo: say so, keep watching
                    status = f"not started: {exc}"
                log(f"{key}: {status}")
                if status.startswith("paused") and key not in watch.get("paused_noted", {}):
                    file_inbox("do", f"Auto-fix paused {pr['repo'].split('/')[-1]}#{pr['number']}",
                               f"**[{key}]({pr['url']})** {pr['title']}\n\nAuto-fix ran {FIX_RUNS_PER_DAY} times in the last "
                               f"24 hours and new comments keep coming (often Bugbot re-reviewing each push). It stops here "
                               f"until tomorrow. Open points now: {len(items)}.", "reviews-autofix",
                               notes="Look at the open threads with the user. Use Reviews > My PRs > Fix now to run it again by hand.")
                    update_watch(lambda w: w.setdefault("paused_noted", {}).__setitem__(key, now_iso()))
        elif new and not first_time:
            file_comments_item(pr, new)  # raises on failure, so state is not saved and the next run retries
            log(f"{key}: filed {len(new)} new comments")
        update_watch(lambda w: w["seen"].__setitem__(key, sorted(seen | {c["id"] for c in comments})))
    open_keys = {p["key"] for p in mine}

    def prune(w):
        for name in ("seen", "handled", "fix_runs"):
            w[name] = {k: v for k, v in w[name].items() if k in open_keys}
        w["paused_noted"] = {k: v for k, v in (w.get("paused_noted") or {}).items()
                             if k in open_keys and v >= (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    update_watch(prune)

    authors = {a.lower() for a in review_authors()}
    if authors:
        requested = [p for p in fetch_requested() if p["author"].lower() in authors and not p["draft"]]
        watch = load_watch()
        for pr in requested:
            if watch["reviewed"].get(pr["key"]) == pr["headSha"]:
                continue
            if len(running("review")) >= MAX_REVIEWS:
                log("reviews: busy, the rest start on the next check")
                break
            try:
                log(f"{pr['key']}: {launch_review(pr, me)}")
            except ValueError as exc:
                log(f"{pr['key']}: review not started: {exc}")
    clean_worktrees(open_keys)


def clean_worktrees(open_mine: set[str]) -> None:
    """Remove worktrees of PRs that are merged or closed. Never touch a worktree with a running run."""
    base = home() / "worktrees"
    if not base.exists():
        return
    try:
        clone = clone_path()
    except ValueError:
        return
    busy = {(j.get("repo"), j.get("number")) for kind in ("fix", "review") for j in running(kind)}
    for wt in base.iterdir():
        m = re.match(r"^(.+)__(.+)-(\d+)$", wt.name)
        if not m:
            continue
        repo, number = f"{m.group(1)}/{m.group(2)}", int(m.group(3))
        if f"{repo}#{number}" in open_mine or (repo, number) in busy:
            continue
        try:
            state = json.loads(core.gh("pr", "view", str(number), "-R", repo, "--json", "state")).get("state")
        except (RuntimeError, ValueError):
            continue
        if state in ("MERGED", "CLOSED"):
            subprocess.run(["git", "-C", str(clone), "worktree", "remove", "--force", str(wt)], capture_output=True, timeout=60)


FAILS_NAME = "watch-failures.json"
FLAG_AFTER = 3  # failed runs in a row before the cron job shows as failed


def watch_run() -> None:
    """Cron entry: one tick with the 3-in-a-row failure debounce (one failed poll is not worth a flag)."""
    fails = home() / FAILS_NAME
    try:
        tick(log=lambda m: print(m, file=sys.stderr))
    except (SystemExit, subprocess.TimeoutExpired, OSError, ValueError, RuntimeError) as e:
        if isinstance(e, SystemExit) and e.code in (0, None):
            raise
        msg = str(e.code if isinstance(e, SystemExit) else e)
        count = read_json(fails, {}).get("count", 0) + 1
        write_json(fails, {"count": count, "last": msg, "at": now_iso()})
        if count >= FLAG_AFTER:
            sys.exit(f"pr-watch: {msg}\n(failed {count} runs in a row)")
        print(f"pr-watch: failure {count}/{FLAG_AFTER}, not flagged: {msg}", file=sys.stderr)
        return  # exit 0 with empty stdout: nothing delivered
    fails.unlink(missing_ok=True)


if __name__ == "__main__":
    watch_run()
