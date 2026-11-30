# Reviews for Hermes

The pull requests that wait for your review, inside Hermes Desktop.

- **Your queue.** Open PRs in one GitHub org where your review is requested. Paste a PR link to
  add yourself as a reviewer. Hide a PR from your list (local only, nobody else sees it).
- **A GitHub-like PR page.** Title, branches, description, checks, and the conversation. Files
  shows side-by-side diffs ([`@pierre/diffs`](https://diffs.com)) with a file tree
  ([`@pierre/trees`](https://trees.software)), inline review threads, and "expand unchanged lines".
- **Review** (on the PR page, and on each row of the queue) starts a new chat with
  `Please review <link>`, opened straight inside the Hermes Desktop project of that PR's app. The
  app comes from the branch (`<TICKET>/<app>/...`) or the changed files; the project is the one
  whose name or folder matches it. When none matches, Review asks you to pick one and remembers it
  per repo and app (the button next to Review on the PR page changes it). Desktops without
  `host.request`/`host.openSession` fall back to a plain new chat that asks the agent to move
  there (`desktop_project switch`).
- **Walk me through** (on demand) runs `hermes -z` in the background and writes a short review
  path through the change: chapters, stops, and the real hunks for each stop. The idea comes from
  [Codiff](https://github.com/nkzw-tech/codiff) (MIT); the authoring guide is
  `walkthrough_guide.md`.

- **My PRs** lists your own open PRs, grouped by stack, with CI, review state and open threads.
  Switch **Auto-fix** on for a PR, and new review comments (bots too) are triaged in the background:
  clear ones are fixed, pushed (carried up the stack with `--force-with-lease`) and answered, and
  only the decisions go to your Hermes Inbox, each with options and a recommendation.
- **Auto-review**: when someone in `auto_review_authors` requests your review, a review draft is
  prepared in the background and filed in your Inbox. Nothing is posted until you say so. The PR
  page has **Draft review** for any other PR.

All GitHub access goes through the signed-in `gh` CLI. Walkthroughs, the hidden list and your project choices live in
`$HERMES_HOME/reviews/`.

## Settings

`plugins.entries.reviews.settings` in `config.yaml`:

| Key | Meaning |
|---|---|
| `owner` | The GitHub org whose PRs the page lists (required). |
| `walkthrough_model` / `walkthrough_provider` | Model for walkthroughs. Empty = your default. |
| `clone` | Local clone of the repo. Auto-fix and auto-review work in detached worktrees of it. |
| `auto_review_authors` | Comma-separated GitHub logins whose review requests get an automatic draft. |
| `agent_model` / `agent_provider` | Model for auto-fix and auto-review runs. Empty = your default. |
| `agent_skills` | Comma-separated skills those runs preload (your coding and review conventions). |

The watcher is `autopilot.py`. Run it from a `no_agent` cron job every few minutes, with a small
script that puts the plugin folder on `sys.path` and calls `autopilot.watch_run()`. The Inbox items
need the [Inbox plugin](https://github.com/Nj07r/hermes-desktop-inbox) (`inbox-item` CLI).

## Develop

```bash
npm install
npm run build            # desktop/src -> desktop/plugin.js (one ESM file, ~2.9 MB)
~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s tests
hermes plugins validate .
```

Desktop plugins may import only `@hermes/plugin-sdk` and `react`, so the build bundles
`@pierre/diffs`, `@pierre/trees` and a cut-down Shiki (our languages, Flexoki theme only).
Backend calls are `POST /api/plugins/reviews/call/<name>`; `reviews_core.py` is reloaded per
request, so backend edits are live without a gateway restart (except `dashboard/plugin_api.py`).

## Docs

Code wiki: [docs/wiki/README.md](docs/wiki/README.md)
