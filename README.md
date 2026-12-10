# Agent Sessions Monitor

Finds and watches your coding-agent sessions across apps (Claude Code, Codex, Air cloud tasks, Junie, Factory Droid, Gemini CLI, Cursor CLI) and keeps a local dashboard, **Agent Flight Control Center**, showing:
- which sessions need your input (blocked on a question or permission, asking you something, ready for review, waiting for your next instruction, stalled);
- 1–3 concrete next steps per session.

Read-only: it never types into or changes a session.

## Use

- **Setup check:** `./afcc doctor` checks the Python the scripts use, `sessions.toml` and its schedule, the launchd job and the menu bar plugin, whether the `claude` CLI is there and signed in (`claude auth status`, no model call), the `aircli login`, and how many sessions each source finds. Each problem comes with the command that fixes it; it exits 1 while something needs fixing. It changes nothing.
- **Python:** 3.11 or newer; 3.14 or newer to read Codex's compressed (`.zst`) logs. The scripts don't use a fixed path: they take the newest Python they find on the PATH, in Homebrew (`/opt/homebrew`, `/usr/local`), pyenv, uv or python.org installs (`./afcc python` shows which). To choose one, set `AFCC_PYTHON` for `./afcc` and `./run.sh`. On an older Python, compressed Codex sessions show as "Can't read" with the reason, and the page says how many.
- **Dashboard:** open `dashboard/index.html` in a browser and keep the tab open. It reloads every minute, and the tab title shows how many sessions need you.
  - While the menu bar plugin (below) runs, the page is re-rendered every minute with the same live states as the menu, so the two agree within a minute, evenings and weekends included. Without it, the page changes only on sweeps.
- **Which sessions:** automatic. Every sweep, and every menu bar refresh, discovers running sessions plus anything active in the last 3 days, from every source.
  - New sessions join within a minute (or on the next sweep without the menu bar) and are tagged **New** for about an hour.
  - In `sessions.toml` you can change the window or the sources, pin a session with `[[session]]`, or drop one with `[[exclude]]`. To stop a session counting as needing you for a while, snooze it or mark it done from the menu bar (below).
  - Skipped by default: Yab browser helper agents, finished `claude -p` runs, Codex subagent threads, older runs of recurring automations, and Junie's commit-message helper calls.
- **First sweep:** the page opens with what each source found (sessions, sources not on this Mac, turned off, or failing, such as an expired Air sign-in) until the next sweep.
- **Run a check now:** `./run.sh` (or `./afcc run`). Use `--no-ai` for states only, or `--force` to regenerate all advice.
- **Schedule:** launchd runs a check on `[schedule]` in `sessions.toml`, by default hourly 09:00–20:00, Monday–Friday. If the Mac was asleep, one catch-up check runs on wake.
  - `./install.sh` installs or reinstalls the job from `[schedule]`; run it again after changing the schedule (`./afcc doctor` notices when the job and the file disagree). `./install.sh --uninstall` removes it.
  - The page's "next sweep" and footer read the same section. A schedule that doesn't parse stops `./install.sh` with the reason; a sweep then uses the default and says why on the page.

```toml
[schedule]
days = ["mon", "tue", "wed", "thu", "fri"]   # mon tue wed thu fri sat sun
first_hour = 9                               # first sweep at 09:00
last_hour = 20                               # last at 20:00, hourly in between
```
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
   - **What is sent:** per session, its name and title, folder path, state, up to 1,200 characters of your last prompt and of the agent's last message, pending tool calls, PR links and recent errors. Tokens, API keys, passwords, private keys and URL credentials are replaced by `[redacted]` first.
   - **Keeping projects out:** sessions whose folder matches a pattern in `ai_exclude_cwd` (below) send nothing to the model. The match ignores case, like macOS folders. Their strips show the rule-based state with "AI advice is off for this folder".
   - **Chunks:** sessions go out in parallel calls of up to 5 (4 at once). A failed call is retried once, except after a timeout (`advice_timeout_s` applies to each call), so a chunk waits at most one timeout; if it still fails, only its own sessions keep their older advice, marked "advice not refreshed this sweep" (hover for the error), and the page's notice lists them.
   - **Cost:** each sweep's cost, as reported by `claude -p`, is logged in `logs/monitor.log` and shown in the page's footer. After a `--no-ai` sweep the footer says the AI step was skipped. The menu bar's advice jobs log theirs too.
4. `monitor/render.py` writes `dashboard/index.html`. The latest raw snapshot is in `state/latest.json`.
   - Advice written for older facts is marked "advice is from before the latest activity": the strip then leads with the live state and its priority comes from the state rules.

Optional settings in `sessions.toml`:

```toml
[monitor]
model = "sonnet"          # model for advice
advice_timeout_s = 300   # per model call
ai_exclude_cwd = ["~/clients", "*/secret-*"]   # folders kept out of the AI step (globs; a folder covers its subfolders)
live_advice = true        # false: advice only from sweeps, never from the menu bar
theme = "plain"           # "aviation": air traffic control wording ("Holding", "Lost comms") on the page and menu
```

States read in plain words on the page and the menu bar: Blocked: needs approval, Asked you a question, Ready for review, Stalled: no progress, Your turn, Working, Idle 2+ days, Ended, Can't read. The status board's legend says what each one means.

## Limits

- Sessions from older Claude Code versions, and Yab helper agents, keep no transcript, so they show as "Can't read".
- Without the Claude Code hooks (below), a permission prompt can't be seen directly. A non-long-running tool that has been pending for over 3 minutes while the session is busy is reported as "likely a permission prompt". A pending Bash command counts as running, so a Bash prompt shows as working.
- With the hooks, a command you approved keeps showing "Blocked: needs approval" until it finishes, because Claude Code reports nothing between the approval and the result.
- A question the agent answers itself ("Why did it fail? Because…") doesn't count as asking you, unless it speaks to you ("Want me to…?") or is followed only by a list of options.
- Cursor CLI stores only your prompts locally, so its strips can't show the agent's reply.
- The Air cloud reader handles the CLI's JSON generically and hasn't been tested on real output yet, because the sign-in had expired. A reply it can't place (no task list, or tasks without an id) shows as a notice naming the fields it saw, instead of no tasks. Check `./afcc doctor` or the first sweep after `aircli login`.
- Hermes is left out: its sessions are Telegram chats and cron jobs, not coding sessions.
- Codex has no per-thread process status. A session counts as "working" while a turn is open in its rollout file.

## Claude Code hooks (optional)

Claude Code doesn't record a pending permission prompt anywhere the monitor can read. Hooks fix that:

- **Install:** `python3 -I monitor/hooks.py install` adds a `Notification` and a `Stop` hook to `~/.claude/settings.json` (your file from before the first change is kept as `settings.json.afcc-backup`; if `settings.json` is a symlink, its target is edited and the link stays). `python3 -I monitor/hooks.py uninstall` removes them. Sessions that were already running may need a restart to pick them up.
- **What they do:** on a permission prompt, an MCP question, an idle prompt or a finished turn, the hook writes the time to `state/hooks/<session id>.json`. It never prints, never blocks a session and changes no session file.
- **How they're used:** an event counts while the session's transcript has nothing newer. A permission prompt shows as "Blocked: needs approval" on the next menu refresh; a finished turn shows as your turn even if the registry still says busy. Without events, the rules above apply.

## Menu bar (SwiftBar)

An airplane icon in the menu bar shows how many sessions are waiting on you. It turns red when one is blocked or asking you something.

- **The menu:** sessions grouped by status. Each has a submenu with what's needed from you, the next steps, its last activity, its app and project, PR links, and "Copy resume command".
- **Snooze, done, mute:** a session that needs you can be snoozed (for 1 hour, until 09:00 tomorrow, or until it changes) or marked **Done** (hidden until there is new activity) from its submenu. **Mute automation** stops flagging every session with that name, so every run of a recurring automation, until you undo it. Dismissed sessions don't count as needing you, on the menu or the page; they wait in a "Dismissed" group at the bottom of the menu, with "Bring back". "Until it changes" and "Done" end when the session's facts change: a new message, a new state or a new pending tool. They're stored only in `state/dismissed.json`; no session is touched. The dashboard shows them in Bay 2 with their dismissal, but can't dismiss them itself yet.
- **Dormant sessions** (untouched for 2 days) never count as needing you, whatever the advice says.
- **Bottom of the menu:** open the dashboard, run a full sweep with advice now, or refresh.
- **Freshness:** states refresh every minute and when you open the menu. They're read live and use no AI. Each refresh also re-renders the dashboard with the same states. If a session changed after its advice was written, the menu and the page say the advice is older than its latest activity.
- **Advice between sweeps:** when a session needs you (blocked, asking, ready, stalled, your turn), its advice is older than its facts, and it has been quiet for 2 minutes, the menu bar starts a background `claude -p` job for that session (at most 5 at once, one job at a time, once per change). The result is merged into `state/advice.json` and the page is re-rendered. Only the plugin's refresh starts these jobs (`afcc.1m.sh` sets `AFCC_MENUBAR=1`; a plugin installed before this needs `./install-menubar.sh` again). Running `menubar.py` directly never does. Turn them off with `live_advice = false`. Advice merged into `state/advice.json` never replaces an entry generated later, so a sweep can't undo a fresher job.
- **Install:** `./install-menubar.sh` installs SwiftBar with Homebrew if needed and puts `afcc.1m.sh` in SwiftBar's plugin folder. `./install-menubar.sh --uninstall` removes the plugin. The plugin finds Python the same way as the scripts; one installed before that has a fixed Python path and needs `./install-menubar.sh` again (`./afcc doctor` says so). Without a Python 3.11+, the menu shows "!" and points to `./afcc doctor`.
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
