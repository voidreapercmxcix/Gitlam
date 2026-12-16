# Gitlam

A standalone, un-gated, GitKraken-style git GUI. It's a thin visual shell over the
git CLI: poll git, render the output, and give you buttons that run git commands.
Git does the work — this is just the cockpit around it.

<img width="2996" height="2034" alt="image" src="https://github.com/user-attachments/assets/785c0c8f-12fe-4c29-8814-39c80283b1e5" />


## Why this exists

GitKraken paywalls basic, everyday power behind a subscription. Gitlam is a small,
local, no-account, no-paywall alternative that does the graph, the staging, the
diffs, and the commands — for free, on your own machine. GitHub Desktop, gitg,
and Gittyup are also free and worth a look; Gitlam is the one shaped around my
workflow (KDE-native, clear-locks button, optional local-LLM assistant).

That's the honest motivation. Everything here runs locally against your repos with
no login, no trial, and no gated features.

## What it does

**Commit graph (top).** A real DAG parsed from `git log --all --parents`, with
lane assignment, coloured nodes and merge/branch edges, and branch/tag/HEAD chips.
Each commit row is expandable — click the triangle to reveal its changed files
indented underneath.

**Working-tree (WIP) node.** When the working tree is dirty, a hollow amber node
appears at the top of the graph. Expand it to see your changed files, each with a
checkbox: ticked = staged. The checkboxes are the single source of truth for what
gets committed.

**Commit detail + diffs (right).** Selecting a commit shows its message, author,
date, parents, and file list. Clicking a file shows just that file's diff, with
syntax highlighting — additions green, deletions red, hunks cyan, headers bold.

**Commit composer (right).** Write a summary and description, then commit. Commit
commits **only what's staged** (no blanket `git add -A`). `Stage all` / `Unstage
all` buttons just tick/untick everything.

**Git-scoped terminal (bottom-left).** A prompt that runs `git …` commands only and
streams their output live. Not a full shell — anything that isn't `git` is refused.

**Toolbar.** Fetch, pull, push, commit, stash, pop, branch, checkout, merge, undo,
redo, plus Refresh, Open Repo and Init Repo. Push/Pull grey out with no upstream,
Pop with an empty stash, Commit until something is staged and a summary is typed. Every action re-renders the panes when it finishes
(poll-on-action; no timers, no file watchers).

**Right-click menus.** Context menus on every tree item, built to grow:

- Working-tree node → Commit, Stage all, Unstage all, Discard changes.
- Working-tree file → Stage/Unstage, Discard file, Open, Copy path.
- Past commit → Edit message… (HEAD only), Copy SHA, Copy message, View diff.

**Reword the last commit.** Right-click (or double-click) the HEAD commit → Edit
message… loads its message into the composer, which switches to amend mode
(`AMEND <sha> · MESSAGE ONLY`, Amend + Cancel buttons, Escape cancels). Amend runs
`git commit --amend --only`, so whatever is staged stays staged and is not folded
in. Older commits are greyed out — rewording them means rebasing everything after
them. If HEAD is already on the upstream, the confirm dialog says the next push
will need `--force`.

Destructive actions (Discard) always confirm first. "Discard changes" reverts
tracked files only and leaves untracked files alone, so it can't wipe new files
you haven't committed yet.

**Init Repo.** Point it at a plain folder and Gitlam runs `git init` there, then
drops your repo template (every file in the folder set as `repo_template_dir`,
see Configuration) into the root with `<PROJECT NAME>`,
`<REPO FOLDER NAME>` and `<YYYY-MM-DD>` filled in. Existing files are never
overwritten, the template folder is never written to, and no first commit is
made for you — the new files appear under the working-tree node, ready to stage.
With no template folder set, Init Repo still runs `git init` and just skips the template.
Picking a non-repo folder in **Open Repo…** or at startup offers the same.

## Clear locks — the point of the app

A dedicated **Clear locks** button removes stale `*.lock` files from `.git` (the
thing that leaves a repo wedged after a crash). It's guarded: it refuses if Gitlam
is mid-command or if another `git` process is touching the repo, and it asks for
confirmation before deleting.

By design, clearing locks is **button-only**. It is not a git verb, so it is
absent from the git terminal, and it is excluded from the AI — clearing a lock
needs the human judgement that nothing legitimate is running.

## The AI assistant (optional)

The bottom-right pane is a natural-language git assistant. You type plain English;
a local model turns it into git commands. Every command runs through the
[Lamsystems-commander](https://github.com/voidreapercmxcix/Lamsystems-commander)
gate, so there is no path to a raw shell around it.

The assistant is constrained to **safe** git verbs (status, log, diff, branch,
checkout, merge, stash, add, commit, fetch, pull, push). It **cannot** discard
changes, reset, rebase, revert, cherry-pick, amend, force-push, or clear locks —
those stay human-only, behind buttons and confirm dialogs.

The four non-AI panes need nothing external. The assistant is off until you set it
up (see Configuration). It then needs a local OpenAI-compatible server on
`http://localhost:1234/v1` (LM Studio's default: Developer tab → server) with a
tool-capable model loaded; otherwise it just says so. The pane title calls that
server "lamsystems-gui", which is the author's own; LM Studio works the same.

## Requirements

- Linux with `git` on `PATH`.
- Python 3.10+.
- PyQt6 (`pip install --user PyQt6`).
- *(AI pane only)* a local OpenAI-compatible server on port `1234` (LM Studio or
  similar), plus the Lamsystems-commander MCP server.

## Install & run

```bash
pip install --user PyQt6
python3 gitlam.py [/path/to/repo]
```

With no argument, Gitlam opens the repo in the current directory (or the folder it
lives in), and otherwise prompts you to pick one. Use **Open Repo…** to switch
repos at any time.

## Configuration

Everything works with no setup except two optional features, which stay off until
you point them at your own folders. Add the lines you want under `[General]` in
`~/.config/LamSystems/Gitlam.conf` (create the file if it isn't there) and restart
Gitlam:

```ini
[General]
; AI pane: the python inside your Lamsystems-commander venv
commander_python=/path/to/Lamsystems-commander/.venv/bin/python
; AI pane, optional: the module to launch (this is the default)
commander_module=lamsystems_commander
; Init Repo: a folder of template files to copy into new repos
repo_template_dir=/path/to/your/repo-template
```

## How it works

Gitlam is one file. It never reimplements git — it shells out and renders:

- **Reads** (log, show, status, diff) run synchronously via `subprocess` and feed
  the graph, detail pane, and file tree.
- **Actions** (pull, push, commit, …) and the terminal run through `QProcess` so
  output streams live into the terminal pane.
- **The graph** is a single custom-painted widget. Commit rows carry lane
  snapshots; file rows are inserted beneath expanded commits; edges are drawn
  between consecutive commit rows and span straight through any file rows in
  between.
- **The AI pane** spawns its own Lamsystems-commander instance over MCP stdio and
  runs a tool-calling loop against the local model server, exposing a single gated
  `git` tool.

## Verifying

`_smoke_test.py` runs the whole thing headless (offscreen Qt, no display): lane
layout, a real render, repo load, the expandable tree, staging, the diff view, the
commit rules, the AI allowlist, and context-menu plumbing.

```bash
python3 _smoke_test.py
```

## Roadmap

The right-click menus are a framework, not a fixed set. Natural next additions:
per-verb history operations (reset/rebase/revert/amend/cherry-pick) as human-only,
confirm-gated menu items; interactive rebase; per-hunk staging; and diff-side
language syntax highlighting.

## 

Made with Claude AI (Opus 5.5 and Fable 5.2)

## License

Gitlam is source-available under the [PolyForm Shield License 1.0.0](LICENSE.md).
You can use it, change it and share it for any purpose except building something
that competes with it. It is not open source in the OSI sense.

Required Notice: Copyright (c) 2026 James (https://github.com/voidreapercmxcix)
