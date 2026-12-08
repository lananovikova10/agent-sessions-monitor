# Agent Sessions Monitor

Finds and watches your coding-agent sessions across apps (Claude Code, Codex, Air cloud tasks, Junie, Factory Droid, Gemini CLI, Cursor CLI) and keeps a local dashboard, **Agent Flight Control Center**, showing:
- which sessions need your input (blocked on a question or permission, asking you something, ready for review, waiting for your next instruction, stalled);
- 1–3 concrete next steps per session.

Read-only: it never types into or changes a session.

## Use

- **Dashboard:** open `dashboard/index.html` in a browser and keep the tab open. It reloads every minute, and the tab title shows how many sessions need you.
  - While the menu bar plugin (below) runs, the page is re-rendered every minute with the same live states as the menu, so the two agree within a minute, evenings and weekends included. Without it, the page changes only on sweeps.
- **Which sessions:** automatic. Every sweep, and every menu bar refresh, discovers running sessions plus anything active in the last 3 days, from every source.
  - New sessions join within a minute (or on the next sweep without the menu bar) and are tagged **New** for about an hour.
  - In `sessions.toml` you can change the window or the sources, pin a session with `[[session]]`, or drop one with `[[exclude]]`. To stop a session counting as needing you for a while, snooze it or mark it done from the menu bar (below).
  - Skipped by default: Yab browser helper agents, finished `claude -p` runs, Codex subagent threads, older runs of recurring automations, and Junie's commit-message helper calls.
- **Run a check now:** `./run.sh`. Use `--no-ai` for states only, or `--force` to regenerate all advice.
- **Schedule:** launchd runs a check hourly 09:00–20:00, Monday–Friday. If the Mac was asleep, one catch-up check runs on wake.
  - `./install.sh` installs or reinstalls the job; `./install.sh --uninstall` removes it.
- **Logs:** `logs/monitor.log` (sweeps and the menu bar's advice jobs) and `logs/monitor.err.log`.

## How a check works

1. `monitor/sources.py` discovers sessions and `monitor/collect.py` reads them. No AI.
   - Claude Code: `~/.claude/sessions/*.json` (status, pid) and `~/.claude/projects/<dir>/<id>.jsonl`. Desktop-app titles and archived flags come from `~/Library/Application Support/Claude/claude-code-sessions`.
   - Codex: `~/.codex/session_index.jsonl` and `~/.codex/sessions/**/rollout-*.jsonl[.zst]`.
   - Air cloud: `aircli --json cloud list --all --status`. Needs a valid `aircli login`.
   - Junie `~/.junie/sessions/*/transcript.md`, Factory `~/.factory/sessions/*/*.jsonl`, Gemini `~/.gemini/tmp/*/chats/*.json`, Cursor `~/.cursor/chats/*/*/meta.json` (prompts only).
2. Rules assign each session a state: blocked, question, ready, stalled, your turn, working, dormant, ended, or unreadable.
   - Parsed facts are cached per file in `state/facts.json` by size and modification time. A transcript that only grew is read from where the last read stopped, so a refresh reads only new lines. The cache resets when the monitor's code changes.
3. `monitor/advise.py` sends sessions whose facts changed to `claude -p` (no tools, Sonnet) for advice. Unchanged sessions reuse cached advice from `state/advice.json`.
4. `monitor/render.py` writes `dashboard/index.html`. The latest raw snapshot is in `state/latest.json`.
   - Advice written for older facts is marked "advice is from before the latest activity": the strip then leads with the live state and its priority comes from the state rules.

Optional settings in `sessions.toml`:

```toml
[monitor]
model = "sonnet"          # model for advice
advice_timeout_s = 300
live_advice = true        # false: advice only from sweeps, never from the menu bar
terminal = "iTerm"        # or "Terminal": where the menu's Open runs a resume command
```

## Limits

- Sessions from older Claude Code versions, and Yab helper agents, keep no transcript, so they show as "Unreadable".
- Without the Claude Code hooks (below), a permission prompt can't be seen directly. A non-long-running tool that has been pending for over 3 minutes while the session is busy is reported as "likely a permission prompt". A pending Bash command counts as running, so a Bash prompt shows as working.
- With the hooks, a command you approved keeps showing "Holding" until it finishes, because Claude Code reports nothing between the approval and the result.
- A question the agent answers itself ("Why did it fail? Because…") doesn't count as asking you, unless it speaks to you ("Want me to…?") or is followed only by a list of options.
- Cursor CLI stores only your prompts locally, so its strips can't show the agent's reply.
- The Air cloud reader handles the CLI's JSON generically and hasn't been tested on real output yet, because the sign-in had expired. Check the first sweep after `aircli login`.
- Hermes is left out: its sessions are Telegram chats and cron jobs, not coding sessions.
- Codex has no per-thread process status. A session counts as "working" while a turn is open in its rollout file.

## Claude Code hooks (optional)

Claude Code doesn't record a pending permission prompt anywhere the monitor can read. Hooks fix that:

- **Install:** `python3 -I monitor/hooks.py install` adds a `Notification` and a `Stop` hook to `~/.claude/settings.json` (your file from before the first change is kept as `settings.json.afcc-backup`; if `settings.json` is a symlink, its target is edited and the link stays). `python3 -I monitor/hooks.py uninstall` removes them. Sessions that were already running may need a restart to pick them up.
- **What they do:** on a permission prompt, an MCP question, an idle prompt or a finished turn, the hook writes the time to `state/hooks/<session id>.json`. It never prints, never blocks a session and changes no session file.
- **How they're used:** an event counts while the session's transcript has nothing newer. A permission prompt shows as "Holding" (blocked) on the next menu refresh; a finished turn shows as your turn even if the registry still says busy. Without events, the rules above apply.

## Menu bar (SwiftBar)

An airplane icon in the menu bar shows how many sessions are waiting on you. It turns red when one is blocked or asking you something.

- **The menu:** sessions grouped by status. Clicking a session opens the dashboard at its strip. Each has a submenu with what's needed from you, the next steps, its last activity, its app and project, an **Open** item, PR links, and "Copy resume command".
- **Open:** one click puts you back in the session (`monitor/launch.py`):
  - an Air cloud task opens its web page, when the Air CLI reports one;
  - a Claude Code session that is still running is shown where it runs: the Terminal or iTerm tab that owns it, or the Claude desktop or VS Code app. A second copy is never started; if its window can't be found, a notification says where it runs;
  - any other session opens a new iTerm window (Terminal when iTerm isn't installed) that changes to its folder and runs its resume command. Set `terminal = "Terminal"` or `"iTerm"` under `[monitor]` in `sessions.toml` to choose.
  - Resume commands: Claude Code `claude --resume`, Codex `codex resume`, Factory `droid --resume`, Gemini `gemini --resume`, Cursor `cursor-agent --resume`. Junie's CLI has no resume option, so Junie sessions have none. Each command starts with `cd` into the session's folder.
  - The first Open asks macOS to let SwiftBar control Terminal or iTerm. Open only opens windows and selects tabs; it never types into a running session.
  - The dashboard links Air tasks to their web page and shows every resume command with a Copy button; a browser page can't open a terminal itself.
- **Snooze, done, mute:** a session that needs you can be snoozed (for 1 hour, until 09:00 tomorrow, or until it changes) or marked **Done** (hidden until there is new activity) from its submenu. **Mute automation** stops flagging every session with that name, so every run of a recurring automation, until you undo it. Dismissed sessions don't count as needing you, on the menu or the page; they wait in a "Dismissed" group at the bottom of the menu, with "Bring back". "Until it changes" and "Done" end when the session's facts change: a new message, a new state or a new pending tool. They're stored only in `state/dismissed.json`; no session is touched. The dashboard shows them in Bay 2 with their dismissal, but can't dismiss them itself yet.
- **Dormant sessions** (untouched for 2 days) never count as needing you, whatever the advice says.
- **Bottom of the menu:** open the dashboard, run a full sweep with advice now, or refresh.
- **Freshness:** states refresh every minute and when you open the menu. They're read live and use no AI. Each refresh also re-renders the dashboard with the same states. If a session changed after its advice was written, the menu and the page say the advice is older than its latest activity.
- **Advice between sweeps:** when a session needs you (blocked, asking, ready, stalled, your turn), its advice is older than its facts, and it has been quiet for 2 minutes, the menu bar starts a background `claude -p` job for that session (at most 5 at once, one job at a time, once per change). The result is merged into `state/advice.json` and the page is re-rendered. Only the plugin's refresh starts these jobs (`afcc.1m.sh` sets `AFCC_MENUBAR=1`; a plugin installed before this needs `./install-menubar.sh` again). Running `menubar.py` directly never does. Turn them off with `live_advice = false`. Advice merged into `state/advice.json` never replaces an entry generated later, so a sweep can't undo a fresher job.
- **Install:** `./install-menubar.sh` installs SwiftBar with Homebrew if needed and puts `afcc.1m.sh` in SwiftBar's plugin folder. `./install-menubar.sh --uninstall` removes the plugin.
- **Start at login:** turn on SwiftBar → Preferences → Launch at login.

## Improvement loop

An automated loop builds the backlog in Linear (project "Agent Flight Control Center", team LAN) without waiting
for you. `loop/orchestrator.py` runs every 8 hours from launchd (`./install-loop.sh`; `--uninstall` removes it).

1. **Coordinator** (agent) reads the project's tickets and the service logs, files tickets for new errors, and
   excludes tickets that are blocked, need a decision (`needs-decision`) or a person (`needs-human`). The loop
   takes the rest in order: **To do first**, then priority, then oldest, up to 3 at a time.
2. **Developer** (agent, one per ticket) works in its own worktree (`.worktrees/<id>`) on branch `afcc/<id>`.
   It edits, tests and commits only; the loop pushes and opens the PR.
3. **CI** (GitHub Actions: compile + unit tests) must pass. On failure the developer gets the failed logs and
   fixes them, up to 4 times.
4. **Bug hunter** (agent) runs the branch build of the dashboard in a headless browser next to the live build,
   tests the main scenarios plus what the ticket changes, takes screenshots, sends regressions back to the
   developer and files bugs that already existed in Linear (label `bug-hunter`, screenshots attached). It runs on
   every PR that touches the dashboard or menu bar code, and again on the live build after each release.
5. **Reviewer** (agent) reviews the diff and the bug hunter's results; the developer fixes the comments. At most
   3 review rounds; still not approved -> `needs-human`.
6. Green and approved -> the loop keeps the branch up to date with main and posts the approval as a commit
   status (`afcc/review`). **GitHub's Auto-merge workflow** (`.github/workflows/auto-merge.yml`) merges the PR as
   soon as that approval and green CI are on the same up-to-date commit; the loop itself never merges. Then the
   coordinator runs the **release**: the live checkout fast-forwards to main, changed launch scripts are
   reinstalled, a smoke test runs, and a GitHub release is tagged. The coordinator checks the smoke
   test, the logs and the bug hunter's findings, then files tickets or **rolls the release back** (a revert on
   main) and files fix tickets.

Board: tickets move Backlog/Todo -> In Progress -> In Review -> Done. To retry a ticket marked `needs-human`,
remove the label and move it to Todo.

- Run now: `./run-loop.sh` (`--dry-run` shows the plan and changes nothing; `--only LAN-5` for one ticket).
- Settings (limits, models, budgets, timeouts, status names): `loop/loop.toml`.
- Log: `logs/loop.log`. State: `state/loop-state.json`. Bug-hunter runs and screenshots: `state/bughunt/`.
- Irreversible actions are forbidden three ways: GitHub rulesets (no bypass) keep `main` PR-only with green CI,
  block force pushes and deletion of `main`, and protect `release-*` tags; `.claude/settings.json` denies
  repository and release deletion, history rewrites and pushes to `main` in every Claude session here; the
  orchestrator refuses the same commands in code. Rollbacks go through a revert PR.
- Guard rails: agents never push or merge; developers can't change `loop/`, `.github/`, `.claude/` or the loop scripts;
  every change is checked for real session names and local paths before it goes to this public repo; the bug
  hunter's browser can only reach the local test server; each agent call has a spending cap.
- Merges wait while this checkout has local edits or isn't on `main`, because releases deploy from it.
