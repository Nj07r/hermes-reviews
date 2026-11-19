import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).absolute().parent.parent))
import agent_runner as runner  # noqa: E402
import autopilot as ap  # noqa: E402
import reviews_core as core  # noqa: E402


def pr(number, head, base, threads=(), repo="acme/app", sha=None):
    return {"key": f"{repo}#{number}", "repo": repo, "number": number, "title": f"PR {number}",
            "url": f"https://github.com/{repo}/pull/{number}", "draft": False, "updated": "2026-11-19T10:00:00Z",
            "head": head, "headSha": sha or f"{number:040d}", "base": base, "reviewDecision": "", "ci": "",
            "additions": 1, "deletions": 0, "changedFiles": 1, "threads": list(threads)}


def thread(last, author, resolved=False, bot=False):
    return {"id": f"T{last}", "resolved": resolved, "outdated": False, "path": "a.ts", "line": 3, "last": last,
            "lastUrl": f"https://x/{last}", "lastAuthor": author, "lastBot": bot}


class Stacks(unittest.TestCase):
    def test_chain_bottom_first(self):
        prs = [pr(3, "c", "b"), pr(1, "a", "main"), pr(2, "b", "a"), pr(9, "z", "main")]
        ap.link_stacks(prs)
        by = {p["number"]: p for p in prs}
        self.assertEqual([s["number"] for s in by[3]["stack"]], [1, 2, 3])
        self.assertEqual([s["number"] for s in by[1]["stack"]], [1, 2, 3])
        self.assertEqual(by[2]["stackedOn"], 1)
        self.assertIsNone(by[1]["stackedOn"])
        self.assertEqual(by[9]["stack"], [])  # a single PR has no stack

    def test_other_repo_is_not_linked(self):
        prs = [pr(1, "a", "main"), pr(2, "b", "a", repo="acme/other")]
        ap.link_stacks(prs)
        self.assertIsNone(prs[1]["stackedOn"])


class Actionable(unittest.TestCase):
    def test_threads_and_comments(self):
        p = pr(1, "a", "main", threads=[thread(10, "dana"), thread(11, "me"), thread(12, "cursor", bot=True),
                                        thread(13, "dana", resolved=True)])
        comments = [{"id": "i5", "body": "can you rename it?", "url": "u5"},
                    {"id": "r6", "body": "", "url": "u6"},  # an approval with no text: nothing to do
                    {"id": "c10", "body": "inline", "url": "u10"}]  # inline comments count through their thread
        self.assertEqual(sorted(ap.actionable(p, comments, "me")), ["i5", "t10", "t12"])
        self.assertEqual(ap.open_points(p, "ME"), 2)


class Settings(unittest.TestCase):
    def test_authors_and_skills(self):
        with mock.patch.object(core, "settings", lambda: {"auto_review_authors": "AlonMantin, guymoore25;bad login, x[bot]",
                                                           "agent_skills": "dev-workflow, ;rm"}):
            self.assertEqual(ap.review_authors(), ["AlonMantin", "guymoore25", "x[bot]"])
            self.assertEqual(ap.agent_settings()["skills"], ["dev-workflow"])


DIFF = """diff --git a/src/a.ts b/src/a.ts
index 1..2 100644
--- a/src/a.ts
+++ b/src/a.ts
@@ -10,4 +10,5 @@ function x() {
 const a = 1
-const b = 2
+const b = 3
+const c = 4
 return a
diff --git a/old.ts b/old.ts
deleted file mode 100644
--- a/old.ts
+++ /dev/null
@@ -1,2 +0,0 @@
-gone
-gone
"""


class ReviewDraft(unittest.TestCase):
    def test_diff_lines(self):
        self.assertEqual(runner.diff_lines(DIFF), {"src/a.ts": {10, 11, 12, 13}})

    def test_findings_and_draft(self):
        valid = runner.diff_lines(DIFF)
        findings = runner.clean_findings([
            {"severity": "nit", "path": "src/a.ts", "line": 11, "body": "maybe name it total?"},
            {"severity": "blocker", "path": "/src/a.ts", "line": 12, "body": "this drops nulls"},
            {"severity": "major", "path": "src/a.ts", "line": 40, "body": "not on a diff line"},
            {"severity": "weird", "path": "src/a.ts", "line": 11, "body": "second note, same line"},
            {"path": "src/a.ts", "line": 11, "body": "   "},
        ], valid)
        self.assertEqual([f["severity"] for f in findings], ["blocker", "major", "minor", "nit"])
        draft = runner.build_draft("f" * 40, findings, "Earlier threads: 2 fixed.")
        self.assertEqual(draft["event"], "REQUEST_CHANGES")
        self.assertEqual(draft["commit_id"], "f" * 40)
        lines = {(c["path"], c["line"]) for c in draft["comments"]}
        self.assertEqual(lines, {("src/a.ts", 12), ("src/a.ts", 11)})  # same-line notes merged
        merged = next(c for c in draft["comments"] if c["line"] == 11)
        self.assertIn("second note", merged["body"])
        self.assertIn("maybe name it total?", merged["body"])
        self.assertIn("`src/a.ts:40`: not on a diff line", draft["body"])
        self.assertTrue(draft["body"].startswith("Earlier threads"))

    def test_no_findings_approves(self):
        self.assertEqual(runner.build_draft("a" * 40, [], "")["event"], "APPROVE")


class Report(unittest.TestCase):
    def test_last_json_block_wins(self):
        text = "summary\n```json\n{\"a\": 1}\n```\nmore\n```json\n{\"fixed\": 2, \"decisions\": []}\n```\n"
        self.assertEqual(runner.extract_report(text), {"fixed": 2, "decisions": []})

    def test_bare_object(self):
        self.assertEqual(runner.extract_report('done {"error": "x"}'), {"error": "x"})

    def test_decisions_cleaned(self):
        out = runner.clean_decisions([{"question": "Hide or disable?", "options": ["Hide", "Disable", ""], "recommended": 5},
                                      {"question": ""}, "junk"])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["options"], ["Hide", "Disable"])
        self.assertIsNone(out[0]["recommended"])

    def test_fix_body_lists_options(self):
        job = {"repo": "acme/app", "number": 7, "url": "https://github.com/acme/app/pull/7", "title": "T"}
        body = runner.fix_body(job, {"fixed": 2, "skipped": 1, "pushed": [{"branch": "b", "sha": "a" * 40}]},
                               runner.clean_decisions([{"question": "Q?", "options": ["x", "y"], "recommended": 1,
                                                        "reviewer": "dana", "file": "a.ts", "line": 3, "why": "w"}]), [])
        self.assertIn("fixed 2, answered 1, pushed `aaaaaaa` on b", body)
        self.assertIn("- b) y (recommended)", body)
        self.assertIn("**@dana** `a.ts:3`", body)


class Tick(unittest.TestCase):
    """One watcher poll with GitHub, the Inbox and run starts stubbed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        state = Path(self.tmp.name) / "reviews" / "state.json"
        self.patches = [mock.patch.object(core, "state_path", lambda: state),
                        mock.patch.object(core, "settings", lambda: {"owner": "acme"})]
        for p in self.patches:
            p.start()
        self.filed, self.launched = [], []
        self.mine = [pr(1, "a", "main", threads=[thread(10, "dana")]), pr(2, "b", "main")]
        self.comments = {1: [], 2: []}

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_tick(self):
        with mock.patch.object(ap, "fetch_mine", lambda: ("me", [dict(p) for p in self.mine])), \
             mock.patch.object(ap, "comments_for", lambda repo, n, me: self.comments[n]), \
             mock.patch.object(ap, "file_comments_item", lambda p, new: self.filed.append((p["number"], [c["id"] for c in new]))), \
             mock.patch.object(ap, "launch_fix", lambda p, me, items, manual=False: self.launched.append((p["number"], sorted(items))) or "started"), \
             mock.patch.object(ap, "clean_worktrees", lambda keys: None):
            ap.tick(log=lambda m: None)

    def test_off_files_inbox_after_baseline(self):
        self.comments[2] = [{"id": "i1", "user": {"login": "dana"}, "kind": "comment", "body": "hi", "url": "u", "at": "1"}]
        self.run_tick()  # first sight: baseline only
        self.assertEqual(self.filed, [])
        self.comments[2].append({"id": "i2", "user": {"login": "dana"}, "kind": "comment", "body": "again", "url": "u", "at": "2"})
        self.run_tick()
        self.assertEqual(self.filed, [(2, ["i2"])])
        self.assertEqual(self.launched, [])

    def test_on_launches_once_per_new_point(self):
        ap.set_autofix("acme/app#1", True)
        self.run_tick()
        self.assertEqual(self.launched, [(1, ["t10"])])
        # launch_fix is stubbed, so mark the items handled the way the real one does
        ap.update_watch(lambda w: w["handled"].__setitem__("acme/app#1", ["t10"]))
        self.run_tick()
        self.assertEqual(len(self.launched), 1)  # nothing new: no second run
        self.mine[0]["threads"].append(thread(20, "cursor", bot=True))
        self.run_tick()
        self.assertEqual(self.launched[-1], (1, ["t10", "t20"]))
        self.assertEqual(self.filed, [])  # Auto-fix on: no per-comment Inbox items

    def test_allowlisted_review_once_per_head(self):
        requested = [{"key": "acme/app#5", "repo": "acme/app", "number": 5, "title": "x", "url": "u", "draft": False,
                      "author": "AlonMantin", "head": "h", "headSha": "1" * 40, "base": "main"},
                     {"key": "acme/app#6", "repo": "acme/app", "number": 6, "title": "y", "url": "u", "draft": False,
                      "author": "stranger", "head": "h", "headSha": "2" * 40, "base": "main"}]
        started = []

        def fake_review(p, me):
            started.append(p["number"])
            ap.update_watch(lambda w: w["reviewed"].__setitem__(p["key"], p["headSha"]))
            return "started"
        with mock.patch.object(ap, "review_authors", lambda: ["alonmantin"]), \
             mock.patch.object(ap, "fetch_requested", lambda: requested), \
             mock.patch.object(ap, "running", lambda kind: []), \
             mock.patch.object(ap, "launch_review", fake_review):
            self.run_tick()
            self.run_tick()
            requested[0]["headSha"] = "3" * 40  # a new push and a re-request: review again
            self.run_tick()
        self.assertEqual(started, [5, 5])


class FixRunLimit(unittest.TestCase):
    def test_daily_limit_and_busy(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(core, "state_path", lambda: Path(tmp) / "reviews" / "state.json"), \
             mock.patch.object(ap, "clone_path", lambda: Path(tmp)), \
             mock.patch.object(ap, "clone_repo", lambda c: "acme/app"), \
             mock.patch.object(ap, "start_run", lambda kind, job: Path(tmp)):
            p = pr(1, "a", "main")
            with mock.patch.object(ap, "running", lambda kind: [{"number": 9}]):
                self.assertTrue(ap.launch_fix(p, "me", {"t1": "u"}).startswith("waiting"))
            with mock.patch.object(ap, "running", lambda kind: []):
                for _ in range(ap.FIX_RUNS_PER_DAY):
                    self.assertTrue(ap.launch_fix(p, "me", {"t1": "u"}).startswith("started"))
                self.assertTrue(ap.launch_fix(p, "me", {"t1": "u"}).startswith("paused"))
                self.assertTrue(ap.launch_fix(p, "me", {"t1": "u"}, manual=True).startswith("started"))
            with mock.patch.object(ap, "clone_repo", lambda c: "acme/other"), mock.patch.object(ap, "running", lambda kind: []):
                with self.assertRaises(ValueError):
                    ap.launch_fix(p, "me", {})


if __name__ == "__main__":
    unittest.main()
