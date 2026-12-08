"""Render the local dashboard, Agent Flight Control Center (dashboard/index.html).

Metaphor: an air traffic controller's desk. Each session is a paper flight progress strip in a
strip bay; the holder colour is its state. The header carries a departure-board counter and a
radar scope where sessions that need you sit closest to the field.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import time

# state -> (strip label, short board label)
STATE_LABEL = {
    "blocked": ("Holding · needs your clearance", "Holding"),
    "question": ("Calling you", "Calling you"),
    "ready": ("On final · ready for review", "On final"),
    "stalled": ("Lost comms", "Lost comms"),
    "your_turn": ("Awaiting instructions", "Awaiting instr"),
    "working": ("En route", "En route"),
    "dormant": ("Parked", "Parked"),
    "ended": ("Off frequency", "Off freq"),
    "not_found": ("No transponder", "No transponder"),
}
TYPE_CODE = {"claude": "CLDE", "codex": "CODX", "air": "AIRC", "junie": "JUNI", "factory": "DROI",
             "gemini": "GEMI", "cursor": "CURS"}
URGENCY_RANK = {"now": 0, "soon": 1, "later": 2}
NATO = ("Alfa Bravo Charlie Delta Echo Foxtrot Golf Hotel India Juliett Kilo Lima Mike November Oscar Papa "
        "Quebec Romeo Sierra Tango Uniform Victor Whiskey X-ray Yankee Zulu").split()

e = html.escape


def _label(state: str) -> str:
    return STATE_LABEL.get(state, (state, state))[0]


def _rel(ts: float | None) -> str:
    if not ts:
        return "—"
    return f'<time data-ts="{int(ts)}" title="{time.strftime("%a %d %b %H:%M", time.localtime(ts))}">' \
           f'{time.strftime("%d %b %H:%M", time.localtime(ts))}</time>'


def fmt_wait(seconds: float) -> str:
    """How long something has waited: "45 min", "2 h 10 min", "3 days 4 h"."""
    m = max(0, int(seconds // 60))
    if m < 1:
        return "under 1 min"
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} h" + (f" {m} min" if m else "")
    d, h = divmod(h, 24)
    return f"{d} days" + (f" {h} h" if h else "")


def _waited(ts: float, now: float) -> str:
    return f'<time data-since="{int(ts)}" title="since {time.strftime("%a %d %b %H:%M", time.localtime(ts))}">' \
           f'{fmt_wait(now - ts)}</time>'


def project_of(s: dict) -> str:
    return os.path.basename((s.get("cwd") or "").rstrip("/")) or "—"


def _inline(text: str) -> str:
    """Escape, then render `code` spans and bare links."""
    out = e(text)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(r"(https?://[^\s<)\]]+)", r'<a href="\1" target="_blank" rel="noopener">\1</a>', out)
    return out


def _squawk(s: dict) -> str:
    """Transponder code: four octal digits, stable per session. 7600 (radio failure) when stalled."""
    if s["state"] == "stalled":
        return "7600"
    h = int(hashlib.sha256(s["key"].encode()).hexdigest(), 16)
    while True:
        code = "".join(str((h >> (3 * i)) & 7) for i in range(4))
        if code not in ("7500", "7600", "7700", "1200", "0000"):
            return code
        h >>= 12


def _log(label: str, who: str, text: str | None) -> str:
    body = f'<pre class="excerpt">{e(text)}</pre>' if text else '<p class="none">No transmission.</p>'
    return f'<section><h4><span>{who}</span> {label}</h4>{body}</section>'


def outdated(s: dict, a: dict) -> bool:
    """Advice exists but was written for older facts (the session moved on since)."""
    return bool(a) and a.get("fingerprint") != s.get("fingerprint")


def urgency(s: dict, a: dict) -> str:
    """The advice's urgency while it matches the session; otherwise one from the state rules."""
    if s.get("dismissed") or s["state"] == "dormant":
        return "later"
    if a and not outdated(s, a) and a.get("urgency"):
        return a["urgency"]
    if s["state"] in ("blocked", "question"):
        return "now"
    return "soon" if needs_you(s, a) else "later"


def _strip(s: dict, a: dict, now: float, waiting: bool = False) -> str:
    """One strip. waiting: it's in the "needs you" bay, so it shows how long it has waited on you."""
    state = s["state"]
    steps = a.get("next_steps") or []
    project = project_of(s)
    since = s.get("waiting_since") if waiting else None
    wait = f'<div class="wait"><span class="lbl">Waiting on you</span><span class="val">{_waited(since, now)}</span></div>' \
        if since else ""
    title = str(s.get("title") or "")
    full = f' title="{e(title)}"' if title and title != s.get("name") else ""
    old = outdated(s, a)
    urgency_ = urgency(s, a).upper()
    prs = "".join(
        f'<a class="pr" href="{e(p["url"])}" target="_blank" rel="noopener">PR #{e(str(p.get("number") or "?"))}'
        f' <span>{e(str(p.get("repo") or ""))}</span></a>' for p in s.get("pr_links") or [])
    pending = "".join(f'<li><code>{e(str(p.get("tool")))}</code> {e(p.get("summary") or "")}</li>'
                      for p in s.get("pending") or [])
    resume = s.get("resume_cmd")
    contact = (f'<div class="contact"><span class="lbl">Contact</span><code>{e(resume)}</code>'
               f'<button type="button" class="copy" data-copy="{e(resume)}">Copy</button></div>') if resume else ""
    if old:  # the live state leads; the old steps stay, marked, until new advice arrives
        stale = '<span class="stale">advice is from before the latest activity</span>'
        headline, needed = s.get("reason") or "", ""
    else:
        stale = '<span class="stale">advice not refreshed this sweep</span>' if a.get("stale") else ""
        headline, needed = a.get("headline") or s.get("reason") or "", a.get("needed_from_you") or ""
    instr = ('<ol class="instr">' + "".join(f"<li><span>{_inline(x)}</span></li>" for x in steps) + "</ol>") if steps else ""
    return f"""
<article class="strip s-{state}" id="strip-{e(s['key'])}" data-app="{e(str(s.get('app') or s['kind']))}"
  data-project="{e(project)}" data-state="{e(state)}">
  <div class="c-call">
    <div class="callsign"{full}>{e(str(s.get('name')))}{'<span class="new">New</span>' if s.get('is_new') else ''}</div>
    <div class="route" title="{e(s.get('cwd') or '')}">{e(project)}</div>
    <div class="type"><span>{TYPE_CODE.get(s['kind'], s['kind'].upper()[:4])}</span><span>SQ {_squawk(s)}</span></div>
    <div class="app">{e(str(s.get('app') or ''))}{' · pinned' if s.get('pinned') else ''}</div>
  </div>
  <div class="c-main">
    <div class="phase">{_label(state)}{f'<span class="dismissed">{e(s["dismissed"].get("label") or "")}</span>' if s.get('dismissed') else ''}</div>
    <p class="headline">{_inline(headline)}{stale}</p>
    {f'<p class="needed"><span class="lbl">Needed from you</span> {_inline(needed)}</p>' if needed.strip() and needed.strip().lower() != 'nothing' else ''}
    {instr}
    {f'<div class="prs">{prs}</div>' if prs else ''}
  </div>
  <div class="c-time">
    {wait}
    <div><span class="lbl">Last contact</span><span class="val">{_rel(s.get('last_activity_ts'))}</span></div>
    <div><span class="lbl">Priority</span><span class="val prio p-{e(urgency_.lower())}">{e(urgency_)}</span></div>
  </div>
  <details class="log" data-key="{e(s['key'])}">
    <summary>Flight log</summary>
    <div class="log-grid">
      <section><h4>Status</h4><p>{e(s.get('reason') or '')}</p>
        {f'<h4>Pending</h4><ul class="pending">{pending}</ul>' if pending else ''}
        {contact}
      </section>
      {_log('last transmission', 'Controller (you)', s.get('last_user'))}
      {_log('last transmission', 'Pilot (agent)', s.get('last_assistant'))}
    </div>
  </details>
</article>"""


def _flaps(n: int, width: int = 2) -> str:
    return "".join(f'<span class="flap">{d}</span>' for d in str(n).rjust(width, "0")[-width:])


RULE_NEEDS_YOU = ("blocked", "question", "ready", "your_turn", "stalled")


def needs_you(s: dict, a: dict) -> bool:
    """AI verdict when the advice matches the session's current facts; otherwise the state rules.
    Never for sessions you dismissed (snoozed, done, muted; see dismiss.py) or that are dormant, ended or unreadable."""
    if s.get("dismissed") or s["state"] in ("dormant", "ended", "not_found"):
        return False
    if a and a.get("fingerprint") == s.get("fingerprint") and a.get("needs_you") is not None:
        return bool(a["needs_you"])
    return s["state"] in RULE_NEEDS_YOU


def next_check(now: float, hours: range, weekdays: set[int]) -> float:
    t = time.localtime(now)
    base = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, 0, 0, 0, 0, -1))
    for i in range(1, 24 * 8):
        cand = base + i * 3600
        lt = time.localtime(cand)
        if lt.tm_hour in hours and lt.tm_wday in weekdays:
            return cand
    return now


def _filters(sessions: list[dict]) -> str:
    """Filter chips (app, project, state), search and group-by-project. They only show or hide strips in the
    browser; the choice is kept in the tab's sessionStorage across reloads."""
    if not sessions:
        return ""
    dims = [("app", "App", sorted({str(s.get("app") or s["kind"]) for s in sessions}), {}),
            ("project", "Project", sorted({project_of(s) for s in sessions}, key=str.lower), {}),
            ("state", "State", [k for k in STATE_LABEL if any(s["state"] == k for s in sessions)],
             {k: v[1] for k, v in STATE_LABEL.items()})]
    rows = "".join(
        f'<div class="chips"><span class="lbl">{label}</span>' + "".join(
            f'<button type="button" class="chip" data-dim="{dim}" data-val="{e(v)}" aria-pressed="false">'
            f'{e(names.get(v, v))}</button>' for v in values) + '</div>'
        for dim, label, values, names in dims if len(values) > 1)
    return f"""<section class="filters" aria-label="Filter strips">
    {rows}
    <div class="chips"><input type="search" id="q" placeholder="Search strips  ( / )" aria-label="Search strips" autocomplete="off">
      <button type="button" class="chip" id="group" aria-pressed="false">Group by project</button>
      <button type="button" class="chip clear" id="clear" hidden>Clear filters</button></div>
  </section>"""


def render(sessions: list[dict], advice: dict, out_path: str, *, error: str | None = None, notices: list[str] | None = None,
           checked_at: float | None = None, next_at: float | None = None, live_at: float | None = None,
           refresh_s: int = 60) -> None:
    """Write the page. checked_at: the sweep the advice comes from (None: never); live_at: when the states
    were read (the menu bar's minute tick), defaulting to the sweep."""
    live_at = live_at or checked_at or time.time()
    needs, rest = [], []
    for s in sessions:
        a = advice.get(s["key"], {})
        (needs if needs_you(s, a) else rest).append((s, a))
    # Within each urgency level, the session that has waited on you longest first.
    needs.sort(key=lambda p: (URGENCY_RANK.get(urgency(*p), 3), p[0].get("waiting_since") or float("inf"),
                              -(p[0].get("last_activity_ts") or 0)))

    counts: dict[str, int] = {}
    for s in sessions:
        counts[s["state"]] = counts.get(s["state"], 0) + 1
    board_rows = "".join(
        f'<li class="row s-{k}"><span class="lamp"></span><span class="what">{STATE_LABEL[k][1]}</span>{_flaps(counts[k])}</li>'
        for k in STATE_LABEL if counts.get(k))
    now_count = sum(1 for s, a in needs if urgency(s, a) == "now")

    lt = time.localtime(live_at)
    swept = time.localtime(checked_at) if checked_at else None
    atis = NATO[(lt.tm_yday * 24 + lt.tm_hour) % len(NATO)]
    blips = [{"name": str(s.get("name")), "state": s["state"],
              "h": int(hashlib.sha256(s["key"].encode()).hexdigest()[:8], 16) / 0xFFFFFFFF}
             for s in sessions if s["state"] != "not_found"]

    msgs = ([f"Advice wasn't refreshed on this sweep: {error[:400]}"] if error else []) + list(notices or [])
    err_html = "".join(f'<div class="notam"><b>NOTAM</b> {_inline(m)}</div>' for m in msgs)
    new_n = sum(1 for s in sessions if s.get("is_new"))
    apps = sorted({str(s.get("app")) for s in sessions if s.get("app")})
    needs_html = "".join(_strip(s, a, live_at, waiting=True) for s, a in needs) or \
        '<p class="empty">Bay clear. Nothing is waiting on your clearance.</p>'
    rest_html = "".join(_strip(s, a, live_at) for s, a in rest) or '<p class="empty">No other traffic.</p>'

    page = TEMPLATE.format(
        title=(f"({len(needs)}) " if needs else "") + "Agent Flight Control Center",
        refresh=refresh_s,
        refresh_text="minute" if refresh_s == 60 else f"{refresh_s // 60} minutes" if refresh_s % 60 == 0 else f"{refresh_s} seconds",
        atis=atis,
        live=time.strftime("%H:%M", lt),
        checked=time.strftime("%H:%M", swept) if swept else "never",
        checked_day=time.strftime("%a %d %b", swept) if swept else "",
        next_check=time.strftime("%a %H:%M", time.localtime(next_at)) if next_at else "—",
        needs_flaps=_flaps(len(needs)),
        now_line=(f'<span class="urgent">{now_count} need clearance now</span>' if now_count else
                  '<span class="calm">No immediate calls</span>'),
        total=len(sessions),
        new_line=(f' · <span class="new-n">{new_n} new on frequency</span>' if new_n else ''),
        apps=e(", ".join(apps)) or "none",
        board_rows=board_rows,
        filters=_filters(sessions),
        notam=err_html,
        needs=needs_html,
        needs_n=len(needs),
        rest=rest_html,
        rest_n=len(rest),
        blips=json.dumps(blips).replace("</", "<\\/"),
    )
    tmp = f"{out_path}.{os.getpid()}.tmp"  # the sweep and the menu bar tick may write at the same time
    with open(tmp, "w") as fh:
        fh.write(page)
    os.replace(tmp, out_path)


TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="{refresh}">
<title>{title}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=B612:wght@400;700&family=B612+Mono:wght@400;700&display=swap">
<style>
/* Layout: a controller's console. Top: facility ident, clock, departure-board counter, radar scope.
   Below: two strip bays (awaiting your clearance / other traffic) of paper flight progress strips.
   Deliberately one look: dark console, buff paper strips, coloured strip holders. */
:root {{
  color-scheme: dark;
  --console: #1c232b; --panel: #252e38; --bezel: #36414e; --ink: #d8dde3; --muted: #8995a3;
  --paper: #ede5d0; --paper-2: #e3d9bf; --paper-ink: #24211b; --paper-muted: #6e6552; --paper-rule: #b8ab8b;
  --flap-bg: #101418; --flap-ink: #f2ebd7; --phosphor: #86c9ac; --phosphor-dim: #3c6a58; --link: #2a4f9e;
  --blocked: #d84a43; --question: #e8912d; --ready: #3d9c5e; --stalled: #cfa628; --your_turn: #4277cc;
  --working: #8a96a5; --dormant: #5c6773; --ended: #4d5661; --not_found: #3f4751;
  --font-ui: "B612", "Helvetica Neue", Arial, sans-serif;
  --font-mono: "B612 Mono", ui-monospace, "SF Mono", Menlo, monospace;
}}
* {{ box-sizing: border-box; }}
html {{ background: var(--console); }}
body {{ margin: 0; background: var(--console); color: var(--ink); font: 14px/1.45 var(--font-ui); }}
.wrap {{ max-width: 1180px; margin: 0 auto; padding-block: 22px 56px;
  padding-left: max(16px, env(safe-area-inset-left, 0px)); padding-right: max(16px, env(safe-area-inset-right, 0px));
  display: grid; gap: 22px; }}

/* facility header */
.ident {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: end; gap: 10px 24px;
  border-bottom: 1px solid var(--bezel); padding-bottom: 14px; }}
.fac {{ font: 700 11px var(--font-mono); letter-spacing: .22em; color: var(--muted); text-transform: uppercase; }}
h1 {{ margin: 4px 0 0; font: 700 clamp(22px, 3.4vw, 32px)/1.1 var(--font-ui); letter-spacing: .01em; text-wrap: balance; }}
.atis {{ margin-top: 6px; font: 12px var(--font-mono); color: var(--muted); letter-spacing: .06em; text-transform: uppercase; }}
.atis b {{ color: var(--ink); font-weight: 700; }}
.clock {{ font: 700 clamp(28px, 4vw, 40px)/1 var(--font-mono); color: var(--flap-ink); font-variant-numeric: tabular-nums;
  letter-spacing: .04em; text-align: right; }}
.clock small {{ display: block; font: 11px var(--font-mono); color: var(--muted); letter-spacing: .18em; margin-top: 6px; }}

/* console: board + radar */
.console {{ display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 300px); gap: 18px; }}
.board {{ background: var(--panel); border: 1px solid var(--bezel); border-radius: 6px; padding: 16px 18px;
  display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 14px 28px; align-items: start; }}
.board-main .lbl {{ display: block; margin-bottom: 8px; }}
.board-main .flaps {{ display: flex; gap: 4px; }}
.board-main .flap {{ font-size: 54px; width: 50px; height: 72px; }}
.board-main .sub {{ margin-top: 10px; font: 12px var(--font-mono); color: var(--muted); }}
.urgent {{ color: var(--blocked); font-weight: 700; letter-spacing: .04em; text-transform: uppercase; }}
.calm {{ color: var(--muted); }}
.rows {{ list-style: none; margin: 0; padding: 0; display: grid; grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); gap: 8px 18px; }}
.row {{ display: flex; align-items: center; gap: 8px; font: 12px var(--font-mono); text-transform: uppercase; letter-spacing: .08em; }}
.row .what {{ flex: 1; min-width: 0; color: var(--ink); }}
.row .flap {{ font-size: 16px; width: 18px; height: 24px; }}
.lamp {{ width: 9px; height: 9px; border-radius: 50%; background: var(--c); box-shadow: 0 0 6px var(--c); flex: none; }}
.flap {{ display: inline-grid; place-items: center; position: relative; background: var(--flap-bg); color: var(--flap-ink);
  font-family: var(--font-mono); font-weight: 700; border-radius: 3px; font-variant-numeric: tabular-nums; line-height: 1; }}
.flap::after {{ content: ""; position: absolute; left: 0; right: 0; top: 50%; height: 1px; background: rgba(0,0,0,.65);
  box-shadow: 0 1px 0 rgba(255,255,255,.06); }}
.lbl {{ font: 700 10px var(--font-mono); letter-spacing: .16em; text-transform: uppercase; color: var(--muted); }}
.scope {{ background: var(--panel); border: 1px solid var(--bezel); border-radius: 6px; padding: 10px;
  display: grid; gap: 6px; justify-items: center; }}
.scope canvas {{ width: 100%; max-width: 280px; aspect-ratio: 1; display: block; }}
.scope .lbl {{ justify-self: stretch; display: flex; justify-content: space-between; }}

.notam {{ background: var(--panel); border: 1px solid var(--stalled); border-radius: 6px; padding: 10px 14px; font-size: 13px; }}
.notam b {{ font-family: var(--font-mono); color: var(--stalled); margin-right: 8px; letter-spacing: .1em; }}

/* strip bays */
.bay {{ display: grid; gap: 10px; }}
.bay-head {{ display: flex; align-items: baseline; gap: 12px; border-bottom: 1px solid var(--bezel); padding-bottom: 6px; }}
.bay-head h2 {{ margin: 0; font: 700 13px var(--font-mono); letter-spacing: .16em; text-transform: uppercase; }}
.bay-head .lbl {{ margin-left: auto; }}
.rack {{ display: grid; gap: 8px; padding: 10px; background: #151a20; border-radius: 6px; border: 1px solid var(--bezel); }}
.empty {{ margin: 0; padding: 14px; color: var(--muted); font-family: var(--font-mono); font-size: 13px; }}

.strip {{ display: grid; grid-template-columns: 236px minmax(0, 1fr) 150px; grid-template-areas: "call main time" "log log log";
  background: linear-gradient(var(--paper), var(--paper-2)); color: var(--paper-ink); border-radius: 3px;
  border-left: 14px solid var(--c); box-shadow: 0 1px 0 rgba(0,0,0,.35), inset 0 0 0 1px rgba(0,0,0,.08); min-width: 0; }}
.strip > div {{ padding: 10px 14px; min-width: 0; }}
.c-call {{ grid-area: call; border-right: 1px solid var(--paper-rule); display: grid; gap: 4px; align-content: start; }}
.c-main {{ grid-area: main; display: grid; gap: 6px; align-content: start; }}
.c-time {{ grid-area: time; border-left: 1px solid var(--paper-rule); display: grid; gap: 8px; align-content: start; }}
.c-time > div {{ display: grid; gap: 1px; }}
.strip .lbl {{ color: var(--paper-muted); }}
.callsign {{ font: 700 14.5px/1.25 var(--font-mono); letter-spacing: 0; text-transform: uppercase; overflow-wrap: anywhere; }}
.type {{ display: flex; gap: 10px; font: 12px var(--font-mono); color: var(--paper-muted); letter-spacing: .06em; }}
.app {{ font: 11px var(--font-mono); color: var(--paper-muted); letter-spacing: .04em; }}
.new {{ margin-left: 8px; font: 700 10px var(--font-mono); letter-spacing: .12em; text-transform: uppercase; vertical-align: 2px;
  background: var(--paper-ink); color: var(--paper); padding: 1px 5px; border-radius: 2px; }}
.new-n {{ color: var(--flap-ink); font-weight: 700; }}
.board-main .apps {{ margin-top: 4px; }}
.route {{ font: 12px var(--font-mono); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.phase {{ font: 700 11px var(--font-mono); letter-spacing: .14em; text-transform: uppercase; color: var(--c-ink, var(--paper-ink));
  display: flex; align-items: center; gap: 8px; }}
.phase::before {{ content: ""; width: 8px; height: 8px; background: var(--c); border-radius: 1px; }}
.headline {{ margin: 0; font-size: 15px; font-weight: 700; max-width: 72ch; }}
.needed {{ margin: 0; font-size: 14px; display: flex; flex-wrap: wrap; gap: 4px 10px; align-items: baseline; }}
.needed .lbl {{ color: var(--c); filter: brightness(.8); }}
.stale {{ margin-left: 8px; font: 11px var(--font-mono); color: #8a5a00; }}
.phase .dismissed {{ font-weight: 400; letter-spacing: .06em; color: var(--paper-muted); border: 1px solid var(--paper-rule);
  border-radius: 2px; padding: 0 5px; }}
.instr {{ margin: 0; padding-left: 0; list-style: none; counter-reset: i; display: grid; gap: 3px; max-width: 80ch; }}
.instr li {{ counter-increment: i; display: grid; grid-template-columns: 26px minmax(0, 1fr); }}
.instr li::before {{ content: counter(i, decimal-leading-zero); font: 700 11px/1.9 var(--font-mono); color: var(--paper-muted); }}
.val {{ font: 700 13px var(--font-mono); font-variant-numeric: tabular-nums; }}
.prio.p-now {{ color: #b3261e; }} .prio.p-soon {{ color: #8a5a00; }} .prio.p-later {{ color: var(--paper-muted); }}
code {{ font: 12.5px var(--font-mono); background: rgba(0,0,0,.07); padding: 0 4px; border-radius: 2px; overflow-wrap: anywhere; }}
.strip a {{ color: var(--link); }}
.prs {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.pr {{ font: 700 11.5px var(--font-mono); text-decoration: none; border: 1px solid var(--paper-rule); border-radius: 2px; padding: 1px 7px; }}
.pr span {{ color: var(--paper-muted); font-weight: 400; }}
.log {{ grid-area: log; border-top: 1px dashed var(--paper-rule); padding: 6px 14px; }}
.log summary {{ cursor: pointer; font: 700 10.5px var(--font-mono); letter-spacing: .16em; text-transform: uppercase; color: var(--paper-muted); width: fit-content; }}
.log-grid {{ display: grid; grid-template-columns: minmax(0, .8fr) minmax(0, 1fr) minmax(0, 1.2fr); gap: 14px; padding: 8px 0 6px; }}
.log-grid section {{ min-width: 0; }}
h4 {{ margin: 0 0 5px; font: 700 10.5px var(--font-mono); letter-spacing: .12em; text-transform: uppercase; color: var(--paper-muted); }}
h4 span {{ color: var(--paper-ink); }}
.log-grid p {{ margin: 0 0 8px; }}
.excerpt {{ margin: 0; font: 12px/1.5 var(--font-mono); white-space: pre-wrap; overflow-wrap: anywhere; max-height: 240px; overflow: auto;
  background: rgba(0,0,0,.05); border-left: 2px solid var(--paper-rule); padding: 6px 9px; }}
.none {{ margin: 0; color: var(--paper-muted); font-family: var(--font-mono); font-size: 12px; }}
.pending {{ margin: 0 0 8px; padding-left: 16px; }}
.contact {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }}
button.copy {{ font: 700 11px var(--font-mono); letter-spacing: .08em; text-transform: uppercase; color: var(--paper-ink);
  background: transparent; border: 1px solid var(--paper-muted); border-radius: 2px; padding: 2px 8px; cursor: pointer; }}
button.copy:hover {{ background: rgba(0,0,0,.06); }}
:focus-visible {{ outline: 2px solid var(--your_turn); outline-offset: 2px; }}

.c-time .wait .val {{ color: #8a3b00; }}

/* filters */
.filters {{ display: grid; gap: 8px; background: var(--panel); border: 1px solid var(--bezel); border-radius: 6px; padding: 10px 14px; }}
.chips {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }}
.chips > .lbl {{ min-width: 64px; }}
.chip {{ font: 12px var(--font-mono); color: var(--ink); background: transparent; border: 1px solid var(--bezel);
  border-radius: 12px; padding: 2px 10px; cursor: pointer; }}
.chip:hover {{ border-color: var(--muted); }}
.chip[aria-pressed="true"] {{ background: var(--flap-ink); color: var(--flap-bg); border-color: var(--flap-ink); font-weight: 700; }}
.chip.clear {{ color: var(--muted); }}
#q {{ font: 13px var(--font-mono); color: var(--ink); background: var(--flap-bg); border: 1px solid var(--bezel);
  border-radius: 4px; padding: 4px 8px; width: min(320px, 100%); }}
.strip[hidden], .group-head[hidden] {{ display: none; }}
.group-head {{ margin: 6px 2px 0; font: 700 11px var(--font-mono); letter-spacing: .14em; text-transform: uppercase; color: var(--muted); }}
.group-head:first-child {{ margin-top: 0; }}

.bay.other .strip {{ filter: saturate(.75); }}
.bay.other .strip.s-dormant, .bay.other .strip.s-ended, .bay.other .strip.s-not_found {{ opacity: .82; }}
footer {{ color: var(--muted); font: 12px var(--font-mono); }}
footer code {{ background: var(--panel); }}

.s-blocked {{ --c: var(--blocked); }} .s-question {{ --c: var(--question); }} .s-ready {{ --c: var(--ready); }}
.s-stalled {{ --c: var(--stalled); }} .s-your_turn {{ --c: var(--your_turn); }} .s-working {{ --c: var(--working); }}
.s-dormant {{ --c: var(--dormant); }} .s-ended {{ --c: var(--ended); }} .s-not_found {{ --c: var(--not_found); }}

@media (max-width: 860px) {{
  .console {{ grid-template-columns: minmax(0, 1fr); }}
  .scope canvas {{ max-width: 240px; }}
}}
@media (max-width: 640px) {{
  .board {{ grid-template-columns: minmax(0, 1fr); }}
  .strip {{ grid-template-columns: minmax(0, 1fr) minmax(0, 120px); grid-template-areas: "call time" "main main" "log log"; }}
  .c-main {{ border-top: 1px solid var(--paper-rule); }}
  .log-grid {{ grid-template-columns: minmax(0, 1fr); }}
  .clock {{ text-align: left; }}
}}
</style>
</head>
<body>
<main class="wrap">
  <header class="ident">
    <div>
      <div class="fac">AFCC · Agent sessions sector</div>
      <h1>Agent Flight Control Center</h1>
      <div class="atis">Information <b>{atis}</b> · States <b>{live}</b> · Advice sweep <b>{checked}</b> {checked_day} · Next sweep <b>{next_check}</b></div>
    </div>
    <div class="clock"><span id="clock">--:--:--</span><small>Local time</small></div>
  </header>
  {notam}
  <section class="console">
    <div class="board">
      <div class="board-main">
        <span class="lbl">Awaiting your clearance</span>
        <div class="flaps">{needs_flaps}</div>
        <div class="sub">of {total} on frequency · {now_line}{new_line}</div>
        <div class="sub apps">Sources: {apps}</div>
      </div>
      <ul class="rows">{board_rows}</ul>
    </div>
    <div class="scope">
      <span class="lbl"><span>Scope</span><span>Inner ring: needs you</span></span>
      <canvas id="radar" width="560" height="560" aria-label="Radar scope: sessions plotted by state, those needing you nearest the centre"></canvas>
    </div>
  </section>
  {filters}
  <section class="bay">
    <div class="bay-head"><h2>Bay 1 · Awaiting your clearance</h2><span class="lbl"><span class="count">{needs_n}</span> strips · most urgent first, then longest waiting</span></div>
    <div class="rack">{needs}</div>
  </section>
  <section class="bay other">
    <div class="bay-head"><h2>Bay 2 · Other traffic</h2><span class="lbl"><span class="count">{rest_n}</span> strips</span></div>
    <div class="rack">{rest}</div>
  </section>
  <footer>Read-only. The center advises; your agents fly. States refresh every minute while the menu bar runs; advice
    comes from the hourly sweep 09:00–20:00, Monday–Friday, or a few minutes after a session starts needing you.
    This page reloads every {refresh_text}; filters and search (press <code>/</code>) stay. Snooze, mark done or mute a session from its menu bar submenu. Pin,
    exclude or change sources in <code>sessions.toml</code>.</footer>
</main>
<script>
(function () {{
  var BLIPS = {blips};
  var RANGE = {{ blocked: .16, question: .26, ready: .34, stalled: .44, your_turn: .5, working: .64, dormant: .82, ended: .92 }};
  var reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;

  function pad(n) {{ return String(n).padStart(2, "0"); }}
  function clock() {{ var d = new Date(); document.getElementById("clock").textContent = pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds()); }}
  clock(); setInterval(clock, 1000);

  function ago(ts) {{
    var m = Math.round((Date.now() / 1000 - ts) / 60);
    if (m < 1) return "just now"; if (m < 60) return m + " min ago";
    var h = Math.round(m / 60); if (h < 48) return h + " h ago";
    return Math.round(h / 24) + " days ago";
  }}
  function waited(ts) {{  // same wording as render.fmt_wait
    var m = Math.floor((Date.now() / 1000 - ts) / 60);
    if (m < 1) return "under 1 min"; if (m < 60) return m + " min";
    var h = Math.floor(m / 60); m = m % 60;
    if (h < 48) return h + " h" + (m ? " " + m + " min" : "");
    var d = Math.floor(h / 24); h = h % 24;
    return d + " days" + (h ? " " + h + " h" : "");
  }}
  function tick() {{
    document.querySelectorAll("time[data-ts]").forEach(function (t) {{ t.textContent = ago(+t.dataset.ts); }});
    document.querySelectorAll("time[data-since]").forEach(function (t) {{ t.textContent = waited(+t.dataset.since); }});
  }}
  tick(); setInterval(tick, 30000);

  // radar scope
  var cv = document.getElementById("radar"), cx = cv.getContext("2d");
  var css = getComputedStyle(document.documentElement);
  function col(n) {{ return css.getPropertyValue("--" + n).trim(); }}
  var W = cv.width, C = W / 2, R = C - 18, sweep = 0;
  var pts = BLIPS.map(function (b) {{
    var ang = b.h * Math.PI * 2, r = (RANGE[b.state] || .9) * R;
    return {{ x: C + Math.cos(ang) * r, y: C + Math.sin(ang) * r, ang: ang, b: b }};
  }});
  function draw() {{
    cx.clearRect(0, 0, W, W);
    cx.fillStyle = "#0f1513"; cx.beginPath(); cx.arc(C, C, R + 10, 0, Math.PI * 2); cx.fill();
    cx.strokeStyle = col("phosphor-dim"); cx.lineWidth = 1.2;
    [.25, .5, .75, 1].forEach(function (f) {{ cx.beginPath(); cx.arc(C, C, R * f, 0, Math.PI * 2); cx.stroke(); }});
    cx.beginPath(); cx.moveTo(C - R, C); cx.lineTo(C + R, C); cx.moveTo(C, C - R); cx.lineTo(C, C + R); cx.stroke();
    // sweep wedge
    var g = cx.createConicGradient ? cx.createConicGradient(sweep - 0.9, C, C) : null;
    if (g) {{
      g.addColorStop(0, "rgba(134,201,172,0)"); g.addColorStop(0.14, "rgba(134,201,172,.28)"); g.addColorStop(0.1433, "rgba(134,201,172,0)");
      cx.fillStyle = g; cx.beginPath(); cx.moveTo(C, C); cx.arc(C, C, R, sweep - 0.9, sweep); cx.closePath(); cx.fill();
    }}
    cx.strokeStyle = col("phosphor"); cx.lineWidth = 2;
    cx.beginPath(); cx.moveTo(C, C); cx.lineTo(C + Math.cos(sweep) * R, C + Math.sin(sweep) * R); cx.stroke();
    // field
    cx.fillStyle = col("phosphor"); cx.fillRect(C - 3, C - 3, 6, 6);
    // blips with data blocks
    cx.font = "bold 17px 'B612 Mono', monospace"; cx.textBaseline = "middle";
    var placed = [];
    pts.forEach(function (p) {{
      var c = col(p.b.state) || col("phosphor");
      cx.fillStyle = c; cx.shadowColor = c; cx.shadowBlur = 10;
      cx.beginPath(); cx.arc(p.x, p.y, 6, 0, Math.PI * 2); cx.fill(); cx.shadowBlur = 0;
      var right = p.x < C, tx = right ? p.x + 12 : p.x - 12;
      var label = p.b.name.toUpperCase(); if (label.length > 16) label = label.slice(0, 15) + "…";
      var w = cx.measureText(label).width + 6, ly = p.y - 14;
      // nudge the data block until it clears blocks already drawn
      for (var k = 0, offs = [0, 20, -20, 40, -40, 60, -60, 80, -80]; k < offs.length; k++) {{
        var y = p.y - 14 + offs[k], x0 = right ? tx : tx - w;
        var hit = placed.some(function (q) {{ return x0 < q.x + q.w && x0 + w > q.x && Math.abs(y - q.y) < 19; }});
        if (!hit) {{ ly = y; break; }}
      }}
      placed.push({{ x: right ? tx : tx - w, y: ly, w: w }});
      cx.strokeStyle = c; cx.lineWidth = 1; cx.beginPath(); cx.moveTo(p.x + (right ? 6 : -6), p.y); cx.lineTo(tx, ly + 2); cx.stroke();
      cx.textAlign = right ? "left" : "right"; cx.fillStyle = "#d9efe4";
      cx.fillText(label, tx + (right ? 3 : -3), ly);
    }});
  }}
  function loop() {{ sweep = (sweep + 0.012) % (Math.PI * 2); draw(); requestAnimationFrame(loop); }}
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(draw);
  draw(); if (!reduce) requestAnimationFrame(loop);

  // keep open flight logs open across the auto-reload
  var KEY = "afcc-open";
  try {{ JSON.parse(sessionStorage.getItem(KEY) || "[]").forEach(function (k) {{
    var d = document.querySelector('details[data-key="' + CSS.escape(k) + '"]'); if (d) d.open = true; }}); }} catch (e) {{}}
  document.addEventListener("toggle", function () {{
    var open = [].slice.call(document.querySelectorAll("details[open]")).map(function (d) {{ return d.dataset.key; }});
    try {{ sessionStorage.setItem(KEY, JSON.stringify(open)); }} catch (e) {{}}
  }}, true);

  // filters: chips (any of a row, all rows), search, group by project. Only show, hide or reorder strips.
  var q = document.getElementById("q");
  if (q) {{
    var FKEY = "afcc-filter", DIMS = ["app", "project", "state"];
    var F = {{ app: [], project: [], state: [], q: "", group: false }};
    try {{ F = Object.assign(F, JSON.parse(sessionStorage.getItem(FKEY) || "{{}}")); }} catch (e) {{}}
    if (typeof F.q !== "string") F.q = "";
    F.group = F.group === true;
    DIMS.forEach(function (d) {{  // drop choices whose chip is gone, so nothing stays hidden by an invisible filter
      F[d] = (F[d] || []).filter(function (v) {{
        return [].some.call(document.querySelectorAll('.chip[data-dim="' + d + '"]'), function (c) {{ return c.dataset.val === v; }}); }});
    }});
    var grp = document.getElementById("group"), clr = document.getElementById("clear");
    var racks = [].slice.call(document.querySelectorAll(".rack"));
    racks.forEach(function (r) {{ [].forEach.call(r.querySelectorAll(".strip"), function (s, i) {{ s.dataset.order = i; }}); }});
    function apply() {{
      var needle = F.q.trim().toLowerCase();
      var active = !!needle || DIMS.some(function (d) {{ return F[d].length; }});
      if (q.value !== F.q) q.value = F.q;
      grp.setAttribute("aria-pressed", String(F.group)); clr.hidden = !active;
      document.querySelectorAll(".chip[data-dim]").forEach(function (c) {{
        c.setAttribute("aria-pressed", String(F[c.dataset.dim].indexOf(c.dataset.val) >= 0)); }});
      racks.forEach(function (r) {{
        var strips = [].slice.call(r.querySelectorAll(".strip")), shown = 0, last = null;
        strips.sort(function (a, b) {{
          return (F.group ? a.dataset.project.localeCompare(b.dataset.project) : 0) || a.dataset.order - b.dataset.order; }});
        r.querySelectorAll(".group-head, .empty.filtered").forEach(function (h) {{ h.remove(); }});
        strips.forEach(function (s) {{
          var text = (s.querySelector(".c-call").textContent + " " + s.querySelector(".c-main").textContent).toLowerCase();
          var ok = DIMS.every(function (d) {{ return !F[d].length || F[d].indexOf(s.dataset[d]) >= 0; }})
            && (!needle || text.indexOf(needle) >= 0);
          s.hidden = !ok;
          if (ok) shown++;
          if (ok && F.group && s.dataset.project !== last) {{
            var h = document.createElement("h3"); h.className = "group-head"; h.textContent = s.dataset.project;
            r.appendChild(h); last = s.dataset.project;
          }}
          r.appendChild(s);
        }});
        if (strips.length && !shown) {{
          var p = document.createElement("p"); p.className = "empty filtered"; p.textContent = "No strips match the filter.";
          r.appendChild(p);
        }}
        var n = r.parentNode.querySelector(".count");
        if (n) n.textContent = active ? shown + " of " + strips.length : String(strips.length);
      }});
      try {{ sessionStorage.setItem(FKEY, JSON.stringify(F)); }} catch (e) {{}}
    }}
    document.addEventListener("click", function (ev) {{
      var c = ev.target.closest(".chip"); if (!c) return;
      if (c === grp) F.group = !F.group;
      else if (c === clr) {{ DIMS.forEach(function (d) {{ F[d] = []; }}); F.q = ""; }}
      else {{
        var list = F[c.dataset.dim], i = list.indexOf(c.dataset.val);
        if (i >= 0) list.splice(i, 1); else list.push(c.dataset.val);
      }}
      apply();
    }});
    q.addEventListener("input", function () {{ F.q = q.value; apply(); }});
    q.addEventListener("keydown", function (ev) {{ if (ev.key === "Escape") {{ F.q = ""; apply(); q.blur(); }} }});
    document.addEventListener("keydown", function (ev) {{
      var t = ev.target, typing = t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName));
      if (ev.key === "/" && !typing && !ev.metaKey && !ev.ctrlKey && !ev.altKey) {{ ev.preventDefault(); q.focus(); q.select(); }}
    }});
    apply();
  }}

  document.addEventListener("click", function (ev) {{
    var b = ev.target.closest("button.copy"); if (!b) return;
    function done() {{ b.textContent = "Copied"; setTimeout(function () {{ b.textContent = "Copy"; }}, 1500); }}
    function fallback() {{ var r = document.createRange(); r.selectNodeContents(b.previousElementSibling);
      var s = getSelection(); s.removeAllRanges(); s.addRange(r); }}
    if (navigator.clipboard) navigator.clipboard.writeText(b.dataset.copy).then(done, fallback); else fallback();
  }});
}})();
</script>
</body>
</html>
"""
