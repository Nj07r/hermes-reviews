"""Run one autopilot job in the background: `python agent_runner.py <run folder>`.

The folder holds job.json (written by autopilot.start_run). This process:
1. prepares a detached worktree of the local clone at the PR head,
2. runs `hermes -z` there with the guide for the job kind (guides/fix.md or guides/review.md),
3. reads the JSON report from the model's last ```json block and checks it against real data,
4. files an Inbox item only when the user must act (decisions, a review draft, a failure).

It is detached from the gateway, so a gateway reload or restart does not stop it.
"""
from __future__ import annotations

import contextlib
import fcntl
import glob
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import autopilot as ap

TIMEOUT = {"fix": 60 * 60, "review": 40 * 60}
# A parent's YOLO / auto-approve mode must never leak into the child agent.
DROP_ENV = ("HERMES_YOLO", "HERMES_YOLO_MODE", "HERMES_ACP_AUTO_APPROVE")
SHA = re.compile(r"^[0-9a-f]{40}$")


# ---------------------------------------------------------------- process helpers

def set_status(folder: Path, **fields) -> None:
    status = ap.read_json(folder / "status.json", {})
    status.update(fields)
    ap.write_json(folder / "status.json", status)


def git(*args: str, cwd: Path, timeout: int = 300) -> str:
    r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout,
                       stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])}: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout


def tool_path() -> str:
    """PATH for the agent: the gateway's PATH may lack bun, Homebrew and nvm's node (the repo's
    pre-commit hook needs node)."""
    extra = [str(Path.home() / ".bun" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin")]
    nodes = sorted(glob.glob(str(Path.home() / ".nvm" / "versions" / "node" / "*" / "bin")))
    alias = Path.home() / ".nvm" / "alias" / "default"
    if alias.exists():
        want = alias.read_text().strip().lstrip("v")
        nodes = [n for n in nodes if f"/v{want}" in n] or nodes
    if nodes:
        extra.append(nodes[-1])
    parts = extra + os.environ.get("PATH", "/usr/bin:/bin").split(os.pathsep)
    return os.pathsep.join(dict.fromkeys(p for p in parts if p))


def hermes_bin() -> str:
    found = shutil.which("hermes", path=tool_path())
    if found:
        return found
    for path in (Path.home() / ".hermes/hermes-agent/.hermes/bin/hermes", Path.home() / ".local/bin/hermes"):
        if path.exists():
            return str(path)
    raise RuntimeError("hermes CLI not found")


# ---------------------------------------------------------------- worktree

def prepare_worktree(job: dict) -> str:
    """Detached worktree at the PR head (own PR: its branch; review: refs/pull/N/head). Returns HEAD sha."""
    clone, wt = Path(job["clone"]), Path(job["worktree"])
    branches = {job["base"], "main"} | {s["branch"] for s in job.get("stack") or []} | {s["base"] for s in job.get("stack") or []}
    refspecs = [f"+refs/heads/{b}:refs/remotes/origin/{b}" for b in sorted(branches) if b]
    if job["kind"] == "fix":
        refspecs.append(f"+refs/heads/{job['head']}:refs/remotes/origin/{job['head']}")
        target = f"origin/{job['head']}"
    else:
        refspecs.append(f"+refs/pull/{job['number']}/head:refs/remotes/origin/pr/{job['number']}")
        target = f"origin/pr/{job['number']}"
    with clone_lock(clone):  # parallel runs share the clone: two fetches race on origin/main
        git("fetch", "--no-tags", "origin", *refspecs, cwd=clone, timeout=600)
        if (wt / ".git").exists():
            git("checkout", "--detach", "--force", target, cwd=wt)
            git("clean", "-fd", cwd=wt)  # not -x: keep node_modules between runs
        else:
            wt.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "-C", str(clone), "worktree", "prune"], capture_output=True, timeout=60)
            git("worktree", "add", "--detach", str(wt), target, cwd=clone, timeout=600)
    return git("rev-parse", "HEAD", cwd=wt).strip()


@contextlib.contextmanager
def clone_lock(clone: Path):
    """Hold an exclusive lock on the clone's git dir while one run fetches and checks out."""
    common = Path(git("rev-parse", "--git-common-dir", cwd=clone).strip())
    path = (common if common.is_absolute() else clone / common) / "hermes-reviews.lock"
    with open(path, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# ---------------------------------------------------------------- the model run

def prompt(job: dict, head: str) -> str:
    guide = (ap.ROOT / "guides" / f"{job['kind']}.md").read_text(encoding="utf-8")
    facts = {k: job.get(k) for k in ("repo", "number", "url", "title", "me", "author", "head", "base", "stack", "items")
             if job.get(k) not in (None, "", [], {})}
    facts["headSha"] = head
    facts["worktree"] = job["worktree"]
    return (guide + "\n\n## This run\n\n```json\n" + json.dumps(facts, indent=1) + "\n```\n\n"
            "Work in the current directory (the worktree above). End your reply with exactly one ```json block "
            "holding the report described in the guide, and nothing after it.\n")


def run_model(folder: Path, job: dict, text: str) -> str:
    (folder / "prompt.md").write_text(text, encoding="utf-8")
    args = [hermes_bin(), "-z", text, "-t", "terminal,file", "--usage-file", str(folder / "usage.json")]
    opts = {"model": "", "provider": "", "skills": [], **(job.get("agent") or {})}
    if opts["skills"]:
        args += ["-s", ",".join(opts["skills"])]
    if opts["model"]:
        args += ["-m", opts["model"]]
    if opts["provider"]:
        args += ["--provider", opts["provider"]]
    env = {k: v for k, v in os.environ.items() if not k.startswith(DROP_ENV)}
    env.update(PATH=tool_path(), GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(args, cwd=job["worktree"], env=env, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=TIMEOUT[job["kind"]], stdin=subprocess.DEVNULL)
    (folder / "raw.txt").write_text(result.stdout or "", encoding="utf-8")
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or f"hermes exit {result.returncode}").strip()[-400:])
    return result.stdout or ""


def extract_report(text: str) -> dict:
    """The last ```json block, else the outermost {...}."""
    blocks = re.findall(r"```json\s*\n(.*?)\n```", text, flags=re.S)
    raw = blocks[-1] if blocks else text[text.find("{"): text.rfind("}") + 1]
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("the report is not a JSON object")
    return data


# ---------------------------------------------------------------- fix jobs

def remote_sha(clone: Path, branch: str) -> str:
    out = git("ls-remote", "origin", f"refs/heads/{branch}", cwd=clone, timeout=60).split()
    return out[0] if out else ""


def check_pushes(job: dict, report: dict) -> list[str]:
    """Problems with the pushes the report claims; [] when every claimed sha is on origin."""
    problems = []
    for entry in (report.get("pushed") or []) + (report.get("carried") or []):
        branch, sha = str(entry.get("branch") or ""), str(entry.get("sha") or "")
        if not branch or not SHA.match(sha):
            problems.append(f"bad push entry {entry}")
            continue
        now = remote_sha(Path(job["clone"]), branch)
        if now != sha:
            problems.append(f"{branch}: report says {sha[:7]}, origin has {now[:7] or 'nothing'}")
    return problems


def clean_decisions(raw) -> list[dict]:
    out = []
    for d in raw if isinstance(raw, list) else []:
        if not isinstance(d, dict) or not str(d.get("question") or "").strip():
            continue
        options = [str(o).strip() for o in d.get("options") or [] if str(o).strip()][:4]
        rec = d.get("recommended")
        out.append({"pr": d.get("pr"), "url": str(d.get("url") or ""), "file": str(d.get("file") or ""),
                    "line": d.get("line"), "reviewer": str(d.get("reviewer") or ""), "question": str(d["question"]).strip(),
                    "options": options, "recommended": rec if isinstance(rec, int) and 0 <= rec < len(options) else None,
                    "why": str(d.get("why") or "").strip()})
    return out


def fix_body(job: dict, report: dict, decisions: list[dict], problems: list[str]) -> str:
    pushed = ", ".join(f"`{p['sha'][:7]}` on {p['branch']}" for p in report.get("pushed") or []) or "nothing"
    carried = ", ".join(f"#{c.get('pr')}" for c in report.get("carried") or [])
    lines = [f"**[{job['repo']}#{job['number']}]({job['url']})** {job['title']}", "",
             f"Auto-fix: fixed {report.get('fixed', 0)}, answered {report.get('skipped', 0)}, pushed {pushed}"
             + (f", carried up to {carried}" if carried else "") + "."]
    if report.get("notes"):
        lines += ["", str(report["notes"]).strip()]
    if problems:
        lines += ["", "**Push check failed:** " + "; ".join(problems)]
    if decisions:
        lines += ["", "**Needs you:**", ""]
        for i, d in enumerate(decisions, 1):
            where = f"`{d['file']}:{d['line']}`" if d["file"] and d["line"] else (f"`{d['file']}`" if d["file"] else "")
            link = f" ([thread]({d['url']}))" if d["url"] else ""
            pr = f"#{d['pr']} " if d.get("pr") and d["pr"] != job["number"] else ""
            lines.append(f"{i}. {pr}**@{d['reviewer'] or '?'}** {where}{link}")
            lines.append(f"   {d['question']}")
            for j, opt in enumerate(d["options"]):
                star = " (recommended)" if d["recommended"] == j else ""
                lines.append(f"   - {chr(97 + j)}) {opt}{star}")
            if d["why"]:
                lines.append(f"   Why: {d['why']}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


FIX_NOTES = """Auto-fix decisions for {url}, from Reviews > My PRs.
The run already pushed the clear fixes and replied on those threads. Each numbered item still waits for the user.
Worktree (detached, at the pushed head): {wt}
Guide with the rules for fixes, pushes, stacks and replies: {guide}
Run folder (prompt, raw output, report.json): {folder}
The user answers per item, e.g. "1a 2b, 3 skip". Carry out each pick with the guide's rules: fix on the introducing branch, checks, commit as the clone's git user with no Co-Authored-By line, push without force (carry up the stack with --force-with-lease when the PR is stacked), reply on the thread with the sha and commit subject, re-request review when a reviewer's items are all handled. The Auto-fix toggle is the user's consent for those pushes and replies; anything else (merge, plain force push, rebase onto main, resolving human threads) needs the user's explicit go.
Mark done when every item is handled or the user says done."""

REVIEW_NOTES = """An auto-review draft for {url} ({author}'s PR). It was prepared locally and is NOT posted.
Draft (GitHub review payload, every inline line checked against the diff): {draft}
Worktree at the reviewed head: {wt}
Run folder: {folder}
When the user picks findings (by number) or edits wording, edit the draft to match: drop the others, keep each comment's path and line. Keep the comments casual, as a teammate writes them, with no severity labels.
Post only after the user's explicit go. First check `gh pr view {number} -R {repo} --json headRefOid` equals the draft's commit_id; if the head moved, say so and offer a fresh review. Then `gh api repos/{repo}/pulls/{number}/reviews --method POST --input <draft>`. On 422 "one pending review", delete the user's pending review first. The event is REQUEST_CHANGES when comments remain; use APPROVE or COMMENT only when the user says so. Give the review URL after posting.
Mark done when it is posted or the user drops it."""


def finish_fix(folder: Path, job: dict, report: dict) -> None:
    decisions = clean_decisions(report.get("decisions"))
    problems = check_pushes(job, report)
    if report.get("error"):
        problems.insert(0, str(report["error"]))
    summary = {"fixed": int(report.get("fixed") or 0), "skipped": int(report.get("skipped") or 0),
               "decisions": len(decisions), "pushed": report.get("pushed") or [], "carried": report.get("carried") or [],
               "notes": report.get("notes") or "", "problems": problems, "inbox": False}
    short = f"{job['repo'].split('/')[-1]}#{job['number']}"
    if decisions or problems:
        notes = FIX_NOTES.format(url=job["url"], wt=job["worktree"], guide=ap.ROOT / "guides" / "fix.md", folder=folder)
        title = f"Auto-fix {short} needs you" if decisions else f"Auto-fix {short} check failed"
        ap.file_inbox("decide" if decisions else "do", title, fix_body(job, report, decisions, problems),
                      "reviews-autofix", notes=notes)
        summary["inbox"] = True
    ap.write_json(folder / "report.json", {**report, **summary, "decisions": decisions})


# ---------------------------------------------------------------- review jobs

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def diff_lines(diff: str) -> dict[str, set[int]]:
    """path -> new-side line numbers GitHub accepts for inline comments (added and context lines)."""
    out: dict[str, set[int]] = {}
    path, line = None, 0
    for row in diff.split("\n"):
        if row.startswith("+++ "):
            path = row[6:] if row.startswith("+++ b/") else None
            if path is not None:
                out.setdefault(path, set())
            continue
        if row.startswith("--- ") or row.startswith("diff --git"):
            continue
        m = HUNK.match(row)
        if m:
            line = int(m.group(1))
            continue
        if path is None or not row:
            continue
        if row[0] in " +":
            out[path].add(line)
            line += 1
    return out


SEVERITIES = ("blocker", "major", "minor", "nit")


def clean_findings(raw, valid: dict[str, set[int]]) -> list[dict]:
    out = []
    for f in raw if isinstance(raw, list) else []:
        if not isinstance(f, dict) or not str(f.get("body") or "").strip():
            continue
        path = str(f.get("path") or "").lstrip("/")
        line = f.get("line") if isinstance(f.get("line"), int) else None
        sev = str(f.get("severity") or "minor").lower()
        out.append({"path": path, "line": line, "severity": sev if sev in SEVERITIES else "minor",
                    "title": str(f.get("title") or "").strip()[:120], "body": str(f["body"]).strip(),
                    "inline": bool(path and line and line in valid.get(path, set())),
                    "bot": str(f.get("bot") or "").strip()})
    out.sort(key=lambda f: SEVERITIES.index(f["severity"]))
    return out


def build_draft(head: str, findings: list[dict], previous: str) -> dict:
    comments, loose = {}, []
    for f in findings:
        if f["inline"]:
            comments.setdefault((f["path"], f["line"]), []).append(f["body"])
        else:
            loose.append(f"- `{f['path']}{':' + str(f['line']) if f['line'] else ''}`: {f['body']}")
    body = "\n\n".join(x for x in (previous.strip(), "\n".join(loose)) if x)
    return {"commit_id": head, "event": "REQUEST_CHANGES" if findings else "APPROVE", "body": body,
            "comments": [{"path": p, "line": ln, "side": "RIGHT", "body": "\n\n".join(b)} for (p, ln), b in comments.items()]}


def finish_review(folder: Path, job: dict, report: dict, head: str) -> None:
    base = git("merge-base", f"origin/{job['base']}", "HEAD", cwd=Path(job["worktree"])).strip()
    valid = diff_lines(git("diff", "--no-color", "-U3", base, "HEAD", cwd=Path(job["worktree"]), timeout=120))
    findings = clean_findings(report.get("findings"), valid)
    previous = str(report.get("previous") or "").strip()
    draft = build_draft(head, findings, previous)
    draft_path = folder / "review-draft.json"
    ap.write_json(draft_path, draft)
    short = f"{job['repo'].split('/')[-1]}#{job['number']}"
    blockers = [i for i, f in enumerate(findings, 1) if f["severity"] == "blocker"]
    lines = [f"**[{job['repo']}#{job['number']}]({job['url']})** {job['title']}", "",
             f"By @{job.get('author') or '?'}, head `{head[:7]}`. "
             f"{len(findings)} finding{'s' if len(findings) != 1 else ''}"
             + (f", blockers: {', '.join(map(str, blockers))}" if blockers else ", no blockers") + ".", ""]
    if previous:
        lines += [previous, ""]
    if report.get("summary"):
        lines += [str(report["summary"]).strip(), ""]
    for i, f in enumerate(findings, 1):
        where = f"`{f['path']}:{f['line']}`" if f["line"] else f"`{f['path']}`"
        tail = "" if f["inline"] else " (not on a diff line: goes in the review body)"
        bot = f" Already raised by {f['bot']}, reply there." if f["bot"] else ""
        lines.append(f"{i}. {where} ({f['severity']}){tail}: {f['body']}{bot}")
    if not findings:
        lines.append("Nothing worth a comment. The draft approves with no body.")
    if report.get("left_out"):
        lines += ["", f"Left out: {str(report['left_out']).strip()}"]
    lines += ["", f"Draft ready to post as **{draft['event'].replace('_', ' ').lower()}**. Nothing is posted yet."]
    notes = REVIEW_NOTES.format(url=job["url"], author=job.get("author") or "the author", draft=draft_path,
                                wt=job["worktree"], folder=folder, number=job["number"], repo=job["repo"])
    ap.file_inbox("decide", f"Review {short} from {job.get('author') or 'someone'}", "\n".join(lines) + "\n",
                  "reviews-autoreview", notes=notes)
    ap.write_json(folder / "report.json", {**report, "findings": len(findings), "inbox": True, "draft": str(draft_path)})


# ---------------------------------------------------------------- main

def main(folder: Path) -> int:
    set_status(folder, pid=os.getpid())
    job = ap.read_json(folder / "job.json", {})
    try:
        head = prepare_worktree(job)
        report = extract_report(run_model(folder, job, prompt(job, head)))
        if job["kind"] == "fix":
            finish_fix(folder, job, report)
        else:
            finish_review(folder, job, report, head)
        set_status(folder, state="done", finished=ap.now_iso())
        return 0
    except subprocess.TimeoutExpired:
        error = f"the run took longer than {TIMEOUT.get(str(job.get('kind')), 0) // 60} minutes"
    except Exception as exc:  # every failure reaches the page and the Inbox
        error = str(exc)[:600]
    set_status(folder, state="error", error=error, finished=ap.now_iso())
    try:
        short = f"{job['repo'].split('/')[-1]}#{job['number']}"
        what = "Auto-fix" if job.get("kind") == "fix" else "Auto-review"
        ap.file_inbox("do", f"{what} failed {short}",
                      f"**[{job['repo']}#{job['number']}]({job['url']})** {job.get('title', '')}\n\n{what} stopped: {error}\n",
                      f"reviews-auto{job.get('kind', '')}",
                      notes=f"Look at {folder}/run.log and raw.txt with the user. If the fix run pushed part of its work, check "
                            f"the PR threads before running it again (Reviews > My PRs > Fix now).")
    except Exception as exc:  # the status above still shows the error on the page
        print(f"could not file the failure item: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
