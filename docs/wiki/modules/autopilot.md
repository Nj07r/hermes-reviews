# `autopilot.py` and `agent_runner.py`

Auto-fix on my own pull requests, auto-review for chosen authors, and the watcher that starts both. Source: [`autopilot.py`](../../../autopilot.py), [`agent_runner.py`](../../../agent_runner.py), [`guides/fix.md`](../../../guides/fix.md), [`guides/review.md`](../../../guides/review.md).

## `autopilot.py`

| Function | Purpose |
|---|---|
| `fetch_mine()` | One GraphQL search for my open PRs, with review threads, CI rollup and review decision. Returns `(my login, rows)`. |
| `link_stacks(prs)` | Sets `stackedOn` and `stack` on each row. A PR is stacked when its base branch is the head branch of another of my open PRs in the same repo. |
| `comments_for(repo, n, me)` | PR comments, inline comments and reviews by other humans (REST). Ids: `i<id>`, `c<id>`, `r<id>`. |
| `actionable(pr, comments, me)` | The open points a fix run handles: `t<last comment id>` for each unresolved thread where someone else wrote last (bots included), plus `i` and `r` items that carry text. |
| `fetch_requested()` | Open PRs that request my review. |
| `launch_fix(pr, me, items, manual=False)` | Starts a fix run. Returns `waiting: ...` while another fix run is alive, `paused: ...` past the daily limit (not with `manual`), else `started: ...`. Raises `ValueError` when the clone is missing or is another repo. |
| `launch_review(pr, me)` | Starts a review run and records the head SHA in `watch.json` `reviewed`. |
| `tick()` | One poll. See [The poll](#the-poll). |
| `watch_run()` | `tick()` with the failure count: a failed poll is only reported after `FLAG_AFTER` failures in a row. |
| `file_inbox(...)` | Runs `inbox-item new`. |

### The poll

For each of my open PRs:

| Auto-fix | New comments | Result |
|---|---|---|
| off | first time the PR is seen | Records the comment ids. Files nothing. |
| off | new human comments | One Inbox item for the PR (type `do` with a change request, else `answer`). |
| on | open points not in `handled` | `launch_fix()`. The items go to `handled` when the run starts. |
| on | no new open points | Nothing. |

Then, for each review request from an author in `auto_review_authors` that is not a draft: `launch_review()` when `reviewed` has another head SHA for the PR, with at most `MAX_REVIEWS` running. Last, the poll removes the worktrees of merged or closed PRs.

### Constants

| Name | Value | Meaning |
|---|---|---|
| `FIX_RUNS_PER_DAY` | 4 | Fix runs for one PR in 24 hours before the watcher pauses it and files one Inbox item. |
| `MAX_REVIEWS` | 2 | Review runs at the same time. |
| `FLAG_AFTER` | 3 | Failed polls in a row before the cron job shows as failed. |

Only one fix run can be alive at a time, because PRs in a stack share branches.

## `agent_runner.py`

`python agent_runner.py <run folder>`. The folder has `job.json` from `start_run()`.

1. `prepare_worktree()` fetches the head, the base, `main` and every stack branch, then checks out the head in `worktrees/<owner>__<repo>-<n>` (detached). A review uses `refs/pull/<n>/head`.
2. `run_model()` runs `hermes -z <guide + job facts> -t terminal,file` in the worktree, with `-m`, `--provider` and `-s` from `job.json` `agent`. The settings ride in the job because the runner can start on an interpreter that cannot load Hermes settings.
3. `extract_report()` reads the last ```` ```json ```` block of the output.
4. Fix runs: `check_pushes()` compares each claimed push with `git ls-remote`. The run files an Inbox item (`decide`) when decisions remain, or (`do`) when a push check failed. Clean runs file nothing.
5. Review runs: `diff_lines()` reads the new-side lines of `git diff <merge base> HEAD`. A finding on such a line becomes an inline comment. Other findings go into the review body. The draft is `review-draft.json` with event `REQUEST_CHANGES` (or `APPROVE` when there are no findings). The run files a `decide` Inbox item with reply notes that say how to post it.
6. Any failure sets `state: "error"` and files a `do` Inbox item.

| Kind | Timeout |
|---|---|
| `fix` | 60 minutes |
| `review` | 40 minutes |

### Report shapes

Fix (`guides/fix.md`, Step 8): `fixed`, `skipped`, `replied`, `resolved`, `pushed` and `carried` (`{pr, branch, sha}`), `rereview`, `decisions` (`{pr, url, file, line, reviewer, question, options, recommended, why}`), `notes`, `error`.

Review (`guides/review.md`, Step 6): `summary`, `previous`, `findings` (`{severity, path, line, title, body, bot}`, severity `blocker` / `major` / `minor` / `nit`), `left_out`, `error`.

## Authorization

The Auto-fix switch is the consent for one PR. A fix run may commit as the clone's git user, push, carry the fix up the stack with `--force-with-lease`, reply on threads, resolve bot threads and re-request review. It must not force-push without a lease, merge, rebase onto `main`, resolve human threads or open PRs. A review run posts nothing.
