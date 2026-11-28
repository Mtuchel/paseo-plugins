#!/usr/bin/env python3
"""Hourly ops digest (TUC-372): one Linear document answering "why is nothing landing?".

Run hourly at minute 5 (server087: systemd paseo-ops-digest.timer; formerly launchd sh.paseo.ops-digest
on the Mac). Each run:
  1. reads the repository part with tuchel-platform's `node tools/ci/ops-digest.mjs --json`
     (merge queue, drops, PRs open > 5 h, Railway deploys) in its own detached worktree at
     origin/main (never the shared local `main`, never `gt`);
  2. reads the Paseo agents of this host and of every host in ~/.paseo/ops-digest/remotes
     (over SSH, `--agents-json`; each snapshot names the resolved script file and its checkout's
     HEAD as `source`, TUC-1253, and carries that host's linear-tickets pull request watch and
     crash recovery records reduced to owner/auto flags as `pluginEvidence`, TUC-1252): in error
     (a rate-limited agent names the restart the plugin
     scheduled for it, TUC-1206), waiting on the owner (permission or open plan
     review), ticket agents silent for more than 2 h, and tickets still labelled
     `<dispatch label>-running` without a live agent; and how many proposals in open
     "Decision candidates" tickets still wait for the owner's answer (TUC-748; a count only,
     never an attention item or notification); and the linear-tickets plugin's own Linear API
     usage per UTC hour (TUC-1291, `~/.paseo/linear-tickets/linear-usage.json`) for the
     "Linear budget" section, where an hour that hit a limit in the last 24 h is a
     non-attention item (never notified) and the section lists the last 7 days; and, per host,
     ticket-planning omp sessions of the last 24 h that started without Plannotator's planning
     instructions and a failed planning smoke check (`linear-tickets/planning-smoke.json`); and,
     per host, the tickets its responsibility check found without one responsible next step
     (TUC-1290, `~/.paseo/linear-tickets/responsibility.json`; one attention item per ticket and
     kind, notified once ever, plus the repairs of the last 24 h); and, per Berlin ISO week, how
     many tickets carry a planning-miss label (TUC-749, "Planning misses": counted in the week
     the label was last added, a section only, never an item or a notification);
  3. merges both into the state in ~/.paseo/ops-digest/state.json and saves it BEFORE
     publishing, so a failed publish never loses an observed problem. The same save holds this
     run's history lines in the state's outbox (`historyOutbox`): one `run` line with every unit
     read and its outcome, and one line per item (`opened`, `open`, `cleared`) with its kind,
     unit, ticket, host and whether the owner had to step in (`owner`) or automation acted
     (`auto`), never free text. Right after, they are appended to ~/.paseo/ops-digest/history.jsonl
     (lines of an earlier month to history-YYYY-MM.jsonl; at a month change history.jsonl is
     moved into its month's file) and leave the outbox only once written, so a failed append is
     retried next run (at most 72 runs wait; older ones become one `gap` line). The weekly
     review (linear-tickets `ops-review`) reads these files. Changing `item_kind()` starts new
     kinds in the history: earlier lines keep the old wording;
  4. rewrites the Linear document "Ops digest" (project Agent tooling) with the owner's key,
     including the week's trend from ~/.paseo/ops-digest/trend.json (written by the weekly
     review);
  5. inside the notification window (Mon-Fri 08:00-19:00 Europe/Berlin) posts one comment on
     the document as the Paseo app, mentioning the owner, listing the problems not delivered
     yet (also those that came and went overnight). Pending items are acknowledged only after
     that comment succeeded (at-least-once); an item marked `once` (the responsibility check's)
     is remembered in the state's `notifiedOnce` even when it cleared, so it is never announced
     a second time. When the app cannot post, a desktop notification says so once and the items
     stay pending.
  6. (first, scheduled runs only) starts two of tuchel-platform's workflows on main, "Flaky
     quarantine" and "Main security scan" (TUC-614, TUC-3317: GitHub starts that repository's
     schedules only about every 5 hours, whatever their cron says). A failed start is logged and
     never stops the digest, and one failed start does not skip the other workflow.

A source that cannot be read keeps its previous items ("not refreshed since"). Raw error and
log text never reaches Linear: errors are reduced to categories, each line names the local
command that shows the details.

Flags: --print (render to stdout; publishes nothing, writes no state or history), --dry-run (log
what would be published and notified, write no state or history), --at <ISO time> (pretend
"now"; testing), --backfill-history (one-off migration: writes history-backfill.jsonl from the
items, pending and cleared entries in state.json, after copying state.json to
state.json.bak-<date>-backfill; refuses when history-backfill.jsonl exists).
"""
import fcntl
import glob
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PASEO = os.path.expanduser("~/.local/bin/paseo")
HOME = os.path.expanduser("~/.paseo")
DIR = f"{HOME}/ops-digest"
STATE = f"{DIR}/state.json"
LOCK = f"{DIR}/lock"
WORKTREE = f"{DIR}/tuchel-platform"
# The clone the worktree hangs off: the Mac keeps it at ~/tuchel-platform, server087 at
# ~/paseo/tuchel-platform. OPS_DIGEST_REPO overrides.
REPO = os.environ.get("OPS_DIGEST_REPO") or next(
    (p for p in map(os.path.expanduser, ("~/tuchel-platform", "~/paseo/tuchel-platform")) if os.path.isdir(p)),
    os.path.expanduser("~/tuchel-platform"))
HOST_NAME = socket.gethostname().split(".")[0]
LOG = f"{HOME}/ops-digest.log"
LOG_MAX_BYTES = 2 * 2**20
CREDENTIALS = f"{HOME}/linear-tickets/credentials.json"
APP_TOKEN = f"{HOME}/linear-tickets/agent-app/token.json"
PLUGIN_SETTINGS = f"{HOME}/linear-tickets/settings.json"
REVIEWS = f"{HOME}/linear-tickets/plannotator/reviews.json"
# Other Paseo hosts whose agents this digest also covers: one SSH target per line (e.g.
# `mirko@45.154.33.85`). Each runs this script with --agents-json; its agents keep their host
# in `_host` so the digest names the right `paseo --host` command.
REMOTES = f"{DIR}/remotes"
TREND = f"{DIR}/trend.json"
PR_WATCH = f"{HOME}/linear-tickets/pr-watch.json"
CRASHES = f"{HOME}/linear-tickets/crash-recovery.json"
LIMIT_RESUMES = f"{HOME}/linear-tickets/limit-resumes.json"
PROJECTS = f"{HOME}/linear-tickets/projects.json"
LINEAR_USAGE = f"{HOME}/linear-tickets/linear-usage.json"  # the plugin's own Linear API usage per UTC hour
RESPONSIBILITY = f"{HOME}/linear-tickets/responsibility.json"  # tickets without one responsible next step (TUC-1290)
PROJECTS = f"{HOME}/linear-tickets/projects.json"
PULL_URL = "https://github.com/tuchel-sohn/tuchel-platform/pull/{}"
HISTORY = "history.jsonl"
HISTORY_BACKFILL = "history-backfill.jsonl"
HISTORY_OUTBOX_RUNS = 72  # runs kept for a later append; older ones become one gap line
LINEAR = "https://api.linear.app/graphql"
PROJECT_ID = "0f1ef7f6-a8d6-4fd5-bb7a-549344761229"  # Agent tooling
TITLE = "Ops digest"
TZ = ZoneInfo("Europe/Berlin")
WINDOW_DAYS = range(0, 5)  # Monday-Friday
WINDOW_HOURS = (8, 19)  # 08:00 <= now < 19:00
SILENT_S = 2 * 3600
SUBPROCESS_S = 60
# Bounds only the `git rev-parse` behind a snapshot's `source`: at most 5 s more for an answer
# the reading host waits SUBPROCESS_S for over SSH.
SOURCE_S = 5
# 2026-10-07: ops-digest.mjs took 336 s on the Mac with every unit fine; the old 300 s limit
# failed the whole repository part on most runs since ~2026-10-05.
REPO_SCRIPT_S = 600
HTTP_S = 30
PROBE_S = 2
RUN_BUDGET_S = 15 * 60
APP_TOKEN_MARGIN_S = 300
TICKET = re.compile(r"\b([A-Z][A-Z0-9]+)-(\d+)\b")
WORKTREE_TICKET = re.compile(r"/worktrees/[^/]+/[^/]*?\b([a-z][a-z0-9]+)-(\d+)-")
REPO_SECTIONS = ("main", "queue", "drops", "pulls", "deploys")
GITHUB_REPO = "tuchel-sohn/tuchel-platform"
QUARANTINE_WORKFLOW = "flaky-quarantine.yml"
SCAN_WORKFLOW = "main-security-scan.yml"
# GitHub starts this repository's schedules only about every 5 hours, whatever the cron says, so
# each scheduled digest run starts these itself (TUC-614, TUC-3317).
DISPATCH_WORKFLOWS = (QUARANTINE_WORKFLOW, SCAN_WORKFLOW)
HOST_UNITS = ("agents", "silent", "locks", "planners", "planner_recovery")
CANDIDATES_MARKER = re.compile(r"^Marker: `decision-candidates (?:ERP|Agent tooling) \d{4}-W\d{2}(?: run \d+)?`", re.M)
PROPOSAL = re.compile(r"^## Q-(\d+) — ", re.M)
ANSWERED = re.compile(r"\*\*Q-(\d+) answered\*\*")


def log(msg):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    if os.path.exists(LOG) and os.path.getsize(LOG) > LOG_MAX_BYTES:
        os.replace(LOG, LOG + ".1")
    with open(LOG, "a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text):
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def local(ts, fmt="%H:%M"):
    return datetime.fromtimestamp(ts, TZ).strftime(fmt)


def in_window(ts):
    t = datetime.fromtimestamp(ts, TZ)
    return t.weekday() in WINDOW_DAYS and WINDOW_HOURS[0] <= t.hour < WINDOW_HOURS[1]


def age_text(seconds):
    return f"{int(seconds // 60)} min" if seconds < 2 * 3600 else f"{int(seconds // 3600)} h"


# ---------------------------------------------------------------------------- categories

def error_category(exc):
    """A failed read as a category; never the raw message (it can hold secrets)."""
    if isinstance(exc, subprocess.TimeoutExpired) or isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, urllib.error.HTTPError):
        return "rate limit" if exc.code == 429 else f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return "network"
    if isinstance(exc, RateLimited):
        return "rate limit"
    if isinstance(exc, subprocess.CalledProcessError):
        return f"exit {exc.returncode}"
    if isinstance(exc, (UsageUnreadable, json.JSONDecodeError, KeyError, TypeError)):
        return "unreadable response"
    if isinstance(exc, FileNotFoundError):
        return "missing file"
    return "error"


def agent_error_category(line):
    """The kind of an agent's last error line; the line itself is never published."""
    text = line or ""
    if not text.strip():
        return "no message"
    if re.search(r"\b429\b|rate.?limit|usage limit", text, re.I):
        return "rate limit"
    # The same regex picks the agents the plugin restarts (providerStopped in server/sessions.ts):
    # keep both in step.
    if re.search(r"overloaded|\b5\d\d\b|api error|provider|ECONN|network|timed? ?out|socket", text, re.I):
        return "provider or network error"
    if re.search(r"\btool\b", text, re.I):
        return "tool error"
    return "other error"


# ---------------------------------------------------------------------------- limit resumes (pure)

def parse_limit_resumes(data):
    """The linear-tickets limit-resume store (TUC-1206) as {"pending", "started"}, or None when
    it is not a version 1 record. `pending` maps a failed agent's id to the epoch second its
    restart is scheduled for; `started` names the agents whose scheduled restart has started.
    Malformed entries are skipped: one bad record never hides the others."""
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    pending = {}
    for entry in (data.get("pending") if isinstance(data.get("pending"), dict) else {}).values():
        if not isinstance(entry, dict):
            continue
        agent_id = entry.get("agentId")
        resume_at = parse_iso(entry.get("resumeAt")) if isinstance(entry.get("resumeAt"), str) else None
        if isinstance(agent_id, str) and agent_id and resume_at is not None:
            pending[agent_id] = resume_at
    started = set()
    incidents = data.get("incidents") if isinstance(data.get("incidents"), dict) else {}
    for found in incidents.values():
        for incident in found if isinstance(found, list) else ():
            agent_id = incident.get("failedAgentId") if isinstance(incident, dict) else None
            if isinstance(agent_id, str) and agent_id and incident.get("resolution") == "started":
                started.add(agent_id)
    return {"pending": pending, "started": started}


def merge_limit_resumes(local, snapshots):
    """The local store plus every other host's store from its snapshot: entries name their own
    host's agents, so they merge by failed agent id. None when the local store is unreadable
    (the digest then names no restart at all rather than guessing); a snapshot without the key
    adds nothing (an older host: its agents show the bare error)."""
    if local is None:
        return None
    pending, started = dict(local["pending"]), set(local["started"])
    for snapshot in snapshots:
        data = snapshot.get("limitResumes") if isinstance(snapshot, dict) else None
        if not isinstance(data, dict):
            continue
        remote = data.get("pending") if isinstance(data.get("pending"), dict) else {}
        pending.update({k: v for k, v in remote.items() if isinstance(k, str) and isinstance(v, (int, float))})
        started |= {i for i in (data.get("started") if isinstance(data.get("started"), list) else [])
                    if isinstance(i, str)}
    return {"pending": pending, "started": started}


def resume_time(ts, now):
    """A scheduled restart as HH:MM, with its day (DD.MM.) in front when it is not today (Berlin)."""
    at, today = datetime.fromtimestamp(ts, TZ), datetime.fromtimestamp(now, TZ)
    return at.strftime("%d.%m. %H:%M" if at.date() != today.date() else "%H:%M")


# ---------------------------------------------------------------------------- plugin evidence (pure)

# The versioned owner/auto flags a host's `--agents-json` snapshot carries as `pluginEvidence`
# (TUC-1252): {"version": 1, "prWatch": {"<pr number>": row}|None, "crashes": {"<agent id>":
# row}|None}, each row exactly {"owner": bool, "auto": bool}. None: that host's record file is
# missing, unreadable or malformed. Raw records (URLs, texts, heads, commands) never leave a host.
PLUGIN_EVIDENCE_VERSION = 1
RECORD_ID = re.compile(r"[A-Za-z0-9_.@-]{1,256}")
PULL_NUMBER = re.compile(r"[1-9]\d{0,9}")
PULL_RECORD = re.compile(re.escape(PULL_URL.format("")) + r"([1-9]\d{0,9})")


def normalize_pr_watch(data):
    """The pull request watch (`pr-watch.json`, {url: record}) reduced to {"<number>": row} for
    tuchel-platform's pull requests; other repositories' records are ignored. owner: the watch
    escalated a range to the owner. auto: it nudged, handled a drop, ran a queue action or made
    the backstop's Greptile review request. None when the file is not an object or a relevant
    record is malformed: one bad record makes the source unknown, never "nothing done"."""
    if not isinstance(data, dict):
        return None
    rows = {}
    for url, record in data.items():
        matched = PULL_RECORD.fullmatch(url) if isinstance(url, str) else None
        if not matched:
            continue
        if not isinstance(record, dict):
            return None
        escalated, nudges = record.get("escalated", False), record.get("nudges", {})
        acted = [record.get(field, []) for field in ("drops", "actions", "greptile")]
        if type(escalated) is not bool or not isinstance(nudges, dict):
            return None
        acted += list(nudges.values())
        if not all(isinstance(value, list) for value in acted):
            return None
        rows[matched.group(1)] = {"owner": escalated, "auto": any(acted)}
    return rows


def normalize_crashes(data):
    """Crash recovery (`crash-recovery.json`, {agent id: record}) reduced to {"<agent id>": row}.
    owner: the record is escalated to the owner. auto: the plugin restarted the agent at least
    once. None when the file is not an object or any record is malformed."""
    if not isinstance(data, dict):
        return None
    rows = {}
    for agent_id, record in data.items():
        if not isinstance(agent_id, str) or not RECORD_ID.fullmatch(agent_id) or not isinstance(record, dict):
            return None
        escalated, restarts = record.get("escalated", False), record.get("restarts", 0)
        if type(escalated) is not bool or not _num(restarts) or restarts < 0:
            return None
        rows[agent_id] = {"owner": escalated, "auto": restarts > 0}
    return rows


def parse_plugin_rows(rows, key):
    """One `pluginEvidence` component with every key matching `key` and every row exactly two
    booleans (other fields are dropped), or None when it is absent or malformed."""
    if not isinstance(rows, dict):
        return None
    safe = {}
    for name, row in rows.items():
        if (not isinstance(name, str) or not key.fullmatch(name) or not isinstance(row, dict)
                or type(row.get("owner")) is not bool or type(row.get("auto")) is not bool):
            return None
        safe[name] = {"owner": row["owner"], "auto": row["auto"]}
    return safe


def parse_plugin_evidence(data):
    """A snapshot's `pluginEvidence` as {"prWatch", "crashes"}: both None (unknown) when it is
    missing (an older host) or not version 1; a malformed component is None on its own."""
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != PLUGIN_EVIDENCE_VERSION:
        return {"prWatch": None, "crashes": None}
    return {"prWatch": parse_plugin_rows(data.get("prWatch"), PULL_NUMBER),
            "crashes": parse_plugin_rows(data.get("crashes"), RECORD_ID)}


def parse_resume_snapshot(data):
    """A host's limit-resume store as its snapshot carries it ({"pending": {agent id: epoch s},
    "started": [agent id]}) with `started` as a set, or None when absent (an older host, or its
    store unreadable there) or malformed."""
    if not isinstance(data, dict) or not isinstance(data.get("pending"), dict) or not isinstance(data.get("started"), list):
        return None
    if not all(isinstance(agent_id, str) and _num(at)
               for agent_id, at in data["pending"].items()):
        return None
    if not all(isinstance(agent_id, str) for agent_id in data["started"]):
        return None
    return {"pending": dict(data["pending"]), "started": set(data["started"])}


def combine_flags(values):
    """One flag from several sources: True when any is, else None when any is unknown or there
    is no source, else False."""
    values = list(values)
    if any(value is True for value in values):
        return True
    return None if not values or any(value is None for value in values) else False

# ---------------------------------------------------------------------------- planner recovery (pure)

PLANNER_HISTORY_S = 8 * 24 * 3600


def planner_id(value):
    """Opaque record identities, never text, labels or commands."""
    if not isinstance(value, str) or not RECORD_ID.fullmatch(value):
        raise ValueError("invalid planner identity")
    return value


def planner_time(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", value):
        raise ValueError("invalid planner time")
    ts = parse_iso(value)
    if ts is None or not math.isfinite(ts):
        raise ValueError("invalid planner time")
    return value


def parse_planner_snapshot(data, now):
    """Validate and strip all but the versioned, structured recovery fields."""
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        return None
    try:
        pending, completed = [], []
        for name in ("pending", "completed"):
            if not isinstance(data.get(name), list):
                raise ValueError("invalid planner rows")
            for row in data[name]:
                if not isinstance(row, dict):
                    raise ValueError("invalid planner row")
                safe = {field: planner_id(row.get(field)) for field in ("projectId", "runId")}
                if "failedAgentId" in row:
                    safe["failedAgentId"] = planner_id(row["failedAgentId"])
                if name == "pending":
                    if row.get("state") not in ("scheduled", "claimed", "held"):
                        raise ValueError("invalid planner state")
                    safe.update(resumeAt=planner_time(row.get("resumeAt")), state=row["state"])
                    pending.append(safe)
                else:
                    safe.update({field: planner_id(row.get(field)) for field in ("requestId", "agentId")})
                    safe["confirmedAt"] = planner_time(row.get("confirmedAt"))
                    if 0 <= now - parse_iso(safe["confirmedAt"]) <= PLANNER_HISTORY_S:
                        completed.append(safe)
        return {"version": 1, "pending": pending, "completed": completed}
    except (ValueError, TypeError, OverflowError):
        return None


def parse_planner_recovery(data, now):
    """Read producer evidence only; attempt counters and cleared pending cannot prove success."""
    if not isinstance(data, dict):
        return None
    pending, completed = [], []
    try:
        for project, record in data.items():
            if project.startswith("~"):
                continue
            planner_id(project)
            if not isinstance(record, dict):
                raise ValueError("invalid project")
            run = record.get("planner")
            if run is not None and not isinstance(run, dict):
                raise ValueError("invalid run")
            recovery = run.get("recovery") if run else None
            if recovery is not None:
                if not isinstance(recovery, dict):
                    raise ValueError("invalid recovery")
                wait = recovery.get("pending")
                if wait is not None:
                    if not isinstance(wait, dict):
                        raise ValueError("invalid pending")
                    owner = run.get("ownerAsked", False)
                    claim = recovery.get("claim")
                    if not isinstance(owner, bool) or (claim is not None and not isinstance(claim, dict)):
                        raise ValueError("invalid recovery state")
                    if claim is not None:
                        planner_id(claim.get("requestId"))
                        planner_time(claim.get("at"))
                    row = {"projectId": project, "runId": run.get("id"), "resumeAt": wait.get("resumeAt"),
                           "state": "held" if owner else "claimed" if claim is not None else "scheduled"}
                    # Only a stopped-root identity, not an older stored predecessor of failed creation.
                    failed = recovery.get("handledAgentId") or run.get("agentId")
                    if failed is not None and wait.get("identity") == failed:
                        row["failedAgentId"] = failed
                    pending.append(row)
            entries = record.get("plannerLimitRestarts", [])
            if not isinstance(entries, list):
                raise ValueError("invalid completions")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("invalid completion")
                completed.append({**entry, "projectId": project})
        return parse_planner_snapshot({"version": 1, "pending": pending, "completed": completed}, now)
    except (ValueError, TypeError, OverflowError):
        return None


def planner_items(sources, now):
    items = []
    for host, data in sorted((sources or {}).items()):
        if data is None:
            continue
        for name in ("pending", "completed"):
            for row in data[name]:
                base = {"unit": "planner_recovery" + (f"@{host}" if host else ""), "section": "agents",
                        "group": "planners", "attention": False, "ticket": None,
                        "title": f"project {row['projectId']} run {row['runId'][:8]}" + (f" on {host}" if host else "")}
                identity = f"{host}:{row['projectId']}:{row['runId']}"
                if name == "completed":
                    detail = f"usage-limit restart confirmed (at {resume_time(parse_iso(row['confirmedAt']), now)})"
                    key = f"planner-confirmed:{identity}:{row['requestId']}"
                else:
                    key = f"planner-pending:{identity}"
                    detail = ("usage-limit recovery held for owner" if row["state"] == "held" else
                              "usage-limit restart in progress" if row["state"] == "claimed" else
                              f"usage-limit restart scheduled (at {resume_time(parse_iso(row['resumeAt']), now)}; subject to automatic dispatch and the project trigger)")
                items.append({**base, "key": key, "detail": detail})
    return items



# ---------------------------------------------------------------------------- agents (pure)

def tickets_of(agent, meta, teams):
    cwd = os.path.expanduser(meta.get("cwd") or agent.get("cwd") or "")
    found = {f"{t}-{n}" for t, n in TICKET.findall(agent.get("name") or "")}
    found |= {f"{t.upper()}-{n}" for t, n in WORKTREE_TICKET.findall(cwd + "/")}
    label = (meta.get("labels") or {}).get("linear.identifier")
    if label:
        found.add(label)
    return {t for t in found if t.rsplit("-", 1)[0] in teams}


def is_subagent(meta):
    labels = meta.get("labels") or {}
    return bool(meta.get("internal")) or "paseo.parent-agent-id" in labels


def agent_title(agent):
    return f"agent {agent['id'][:7]} \"{(agent.get('name') or '')[:60]}\""


def agent_items(agents, metas, *, now, error_lines, permissions, open_reviews, teams, ticket_states, limit_resumes, planner_recovery=None):
    """Items for the agents section. `ticket_states` is None when Linear could not be read:
    then silent agents cannot be judged (their unit fails, previous items are kept).
    Closed agents are parked, not gone (paseo-archive-done.py closes long-idle ones; the next
    message loads them again), so they are judged for silence like idle ones.
    `limit_resumes` is the plugin's limit-resume store with every host's entries merged in (None
    when unreadable): an error agent with a pending restart names the time it comes back."""
    items = []
    for agent in agents:
        meta = metas.get(agent["id"], {})
        if is_subagent(meta):
            continue
        tickets = sorted(tickets_of(agent, meta, teams))
        ticket = tickets[0] if tickets else None
        short = agent["id"][:7]
        paseo = f"paseo --host ssh://{agent['_host']}" if agent.get("_host") else "paseo"
        # Another host's agents carry its name in their unit, so an unreachable host keeps
        # only its own items (stale) while this host's items stay fresh.
        at_host = f"@{agent['_host']}" if agent.get("_host") else ""
        base = {"title": agent_title(agent), "ticket": ticket, "command": f"{paseo} logs {short} --tail 5"}
        if agent.get("status") == "error":
            detail = f"in error: {agent_error_category(error_lines.get(agent['id']))}"
            resume = (limit_resumes or {}).get("pending", {}).get(agent["id"])
            for row in ((planner_recovery or {}).get(agent.get("_host", "")) or {}).get("pending", []):
                if row.get("failedAgentId") == agent["id"] and row["state"] == "scheduled":
                    resume = parse_iso(row["resumeAt"])
            if resume is not None:
                detail += f" (resumes at {resume_time(resume, now)})"
            items.append({**base, "key": f"agent-error:{agent['id']}", "unit": f"agents{at_host}", "section": "agents",
                          "group": "error", "attention": True, "detail": detail})
        for perm in permissions.get(agent["id"], []):
            items.append({**base, "key": f"agent-waiting:{agent['id']}:{perm['id']}", "unit": f"agents{at_host}",
                          "section": "agents", "group": "waiting", "attention": True,
                          "detail": f"waits for your permission: {perm.get('name') or 'request'}",
                          "command": f"{paseo} permit ls"})
        review = open_reviews.get(agent["id"])
        if review:
            items.append({**base, "key": f"agent-waiting:{agent['id']}:{review.get('openedAt')}", "unit": f"agents{at_host}",
                          "section": "agents", "group": "waiting", "attention": True,
                          "detail": "waits for your plan review in Plannotator",
                          "command": "Plannotator (linear-tickets sidebar)"})
        if ticket_states is None or not tickets or agent.get("status") == "error":
            continue
        open_tickets = [t for t in tickets if ticket_states.get(t) not in ("completed", "canceled")]
        if not open_tickets:
            continue
        last = max(filter(None, [parse_iso(meta.get("lastActivityAt")), meta.get("_sessionMtime")]), default=None)
        if last is None or now - last <= SILENT_S:
            continue
        items.append({**base, "ticket": open_tickets[0], "key": f"agent-silent:{agent['id']}", "unit": f"silent{at_host}",
                      "section": "agents", "group": "silent", "attention": True,
                      "detail": f"{agent.get('status')}, no activity for {age_text(now - last)}"})
    return items


def lock_items(running_identifiers, agents, metas, teams):
    """Tickets labelled `<label>-running` with no unarchived agent on them (closed agents still hold theirs)."""
    held = set()
    for agent in agents:
        held |= tickets_of(agent, metas.get(agent["id"], {}), teams)
    return [{"key": f"lock-orphan:{ident}", "unit": "locks", "section": "agents", "group": "locks",
             "attention": True, "title": ident, "ticket": None,
             "detail": "labelled as having a running agent, but no agent works on it",
             "command": None}
            for ident in sorted(running_identifiers) if ident not in held]


# ---------------------------------------------------------------------------- project planners (pure)

def project_planner_failures(data):
    """Current owner-blocked runs only. Reject a malformed source instead of treating it as
    empty and clearing an earlier alert. Use the saved name when available, else the UUID.
    Return only identities and sanitized categories, never the error or recovery record."""
    if not isinstance(data, dict):
        raise TypeError("invalid projects")
    failures = []
    for project_id, record in data.items():
        if project_id == "~repairs":
            continue
        if not isinstance(record, dict):
            raise TypeError("invalid project")
        planner = record.get("planner")
        if planner is None:
            continue
        if not isinstance(planner, dict) or not isinstance(planner.get("id"), str) or not planner["id"]:
            raise TypeError("invalid planner")
        if "ownerAsked" in planner and not isinstance(planner["ownerAsked"], bool):
            raise TypeError("invalid owner flag")
        if planner.get("error") is not None and not isinstance(planner["error"], str):
            raise TypeError("invalid planner error")
        if planner.get("approved") is not None and not isinstance(planner["approved"], dict):
            raise TypeError("invalid planner approval")
        if record.get("closedPlanner") is not None and not isinstance(record["closedPlanner"], str):
            raise TypeError("invalid closed planner")
        if (planner.get("ownerAsked") is not True or planner.get("approved")
                or record.get("closedPlanner") == planner["id"]):
            continue
        failures.append({"projectId": project_id, "runId": planner["id"],
                         "name": record.get("name") if isinstance(record.get("name"), str) else None,
                         "category": agent_error_category(planner.get("error"))})
    return failures


def project_planner_items(source, host):
    """Sanitized local/remote snapshot into the existing waiting/attention rendering.
    Invalid or absent snapshots raise so only this host's previous planner items stay stale."""
    if not isinstance(source, dict) or source.get("ok") is not True or not isinstance(source.get("failures"), list):
        raise TypeError("unknown project planners")
    categories = {"no message", "rate limit", "provider or network error", "tool error", "other error"}
    unit = "planners" if host == HOST_NAME else f"planners@{host}"
    items = []
    for failure in source["failures"]:
        if (not isinstance(failure, dict) or not isinstance(failure.get("projectId"), str)
                or not failure["projectId"] or not isinstance(failure.get("runId"), str)
                or not failure["runId"] or failure.get("category") not in categories):
            raise TypeError("invalid project planner failure")
        project_id, run_id = failure["projectId"], failure["runId"]
        items.append({"key": f"project-planner:{host}:{project_id}:{run_id}", "unit": unit,
                      "section": "agents", "group": "waiting", "attention": True,
                      "title": failure.get("name") if isinstance(failure.get("name"), str) and failure["name"] else f"project {project_id}", "ticket": None,
                      "detail": f"project planner failed: {failure['category']}",
                      "command": f"linear-tickets Projects: Plan / Skip on {host}"})
    return items


# ---------------------------------------------------------------------------- planning sessions (pure)

# 2026-10-07: omp re-ran its before_agent_start handlers and dropped the first round's messages,
# so Plannotator's planning instructions (its "framing") never reached planning agents launched
# with LINEAR_TICKETS_PLAN=required, and their plans came out in the wrong layout. The digest reads
# each host's omp session files to find such sessions, and the planning smoke check's result.
OMP_SESSIONS = os.path.expanduser("~/.omp/agent/sessions")
PLANNING_SMOKE = f"{HOME}/linear-tickets/planning-smoke.json"  # written by `npm run smoke:planning`
PLANNING_WINDOW_S = 24 * 3600  # sessions started this long ago or less are judged
SESSION_FILE = re.compile(r"(\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-\d{3}Z)_([A-Za-z0-9-]{1,128})\.jsonl")
SESSION_ID = re.compile(r"[A-Za-z0-9-]{1,128}")
LAUNCH_TICKET = re.compile(r"\b(?:Work on|continuing work on) (?:the )?Linear ticket ([A-Z][A-Z0-9]+-\d+)\b")
SMOKE_CHECK = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
SMOKE_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
SMOKE_COMMAND = "cd ~/dev/paseo-plugins/linear-tickets && npm run smoke:planning"
PLANNING_UNITS = ("planning_sessions", "planning_smoke")
SOURCE_CATEGORIES = ("error", "unreadable response", "missing file", "timeout", "network", "rate limit")


def source_category(source, exc):
    """Why a host source was not read. Source outcomes and snapshot omissions are UNKNOWN, never
    a successful empty read: the category the host reported when it is one this digest names,
    else the category of the failed parse."""
    if isinstance(source, dict) and source.get("ok") is False:
        reported = source.get("category")
        if reported in SOURCE_CATEGORIES or isinstance(reported, str) and re.fullmatch(r"(?:HTTP|exit) \d+", reported):
            return reported
    return "unreadable response" if isinstance(exc, ValueError) else error_category(exc)


def session_start(name):
    """(start epoch, session id) from an omp session file name, None for any other file."""
    found = SESSION_FILE.fullmatch(name)
    if not found:
        return None
    try:
        start = datetime.strptime(found.group(1), "%Y-%m-%dT%H-%M-%S-%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return start.timestamp(), found.group(2)


def message_text(message):
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def unframed_planning(path):
    """One omp session file, read up to its first assistant message. {"cwd", "text"} (the first
    user message) when it is a planning launch (a `linear-tickets.plan-first` launch marker) whose
    first reply came without Plannotator's planning instructions (no `plannotator-framing` message
    before it); None otherwise, also while no reply exists yet. Raises OSError."""
    launch, cwd, text = False, None, None
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            try:
                entry = json.loads(raw)
            except ValueError:
                return None  # a line still being written: judged by a later run
            if not isinstance(entry, dict):
                continue
            kind = entry.get("type")
            if kind == "session" and isinstance(entry.get("cwd"), str):
                cwd = entry["cwd"]
            elif kind == "custom" and entry.get("customType") == "linear-tickets.plan-first":
                launch = launch or (isinstance(entry.get("data"), dict) and entry["data"].get("reason") == "launch")
            elif kind == "custom_message" and entry.get("customType") == "plannotator-framing":
                return None
            elif kind == "message" and isinstance(entry.get("message"), dict):
                role = entry["message"].get("role")
                if role == "user" and text is None:
                    text = message_text(entry["message"])
                elif role == "assistant":
                    return {"cwd": cwd, "text": text or ""} if launch else None
    return None


def planning_ticket(cwd, text):
    """The ticket a planning session works on: from its launch prompt, else its worktree; None
    for a project planner."""
    found = LAUNCH_TICKET.search(text or "")
    if found:
        return found.group(1)
    slug = WORKTREE_TICKET.search((cwd or "") + "/")
    return f"{slug.group(1).upper()}-{slug.group(2)}" if slug else None


def planning_sessions(root, now, window=PLANNING_WINDOW_S):
    """Planning sessions of this host started within `window` before `now` without Plannotator's
    planning instructions: [{"sessionId", "startedAt", "ticket"}]. Only `<root>/<cwd>/*.jsonl`
    (subagent transcripts live deeper); files named outside the window or not modified within it
    are not opened. A missing root is a host without omp sessions; an unreadable one raises."""
    try:
        folders = sorted(os.listdir(root))
    except FileNotFoundError:
        return []
    found = []
    for folder in folders:
        directory = os.path.join(root, folder)
        try:
            names = sorted(os.listdir(directory)) if os.path.isdir(directory) else []
        except FileNotFoundError:
            continue
        for name in names:
            started = session_start(name)
            if started is None or not now - window <= started[0] <= now:
                continue
            path = os.path.join(directory, name)
            try:
                if not os.path.isfile(path) or os.path.getmtime(path) < now - window:
                    continue
                missing = unframed_planning(path)
            except FileNotFoundError:
                continue  # removed since the listing
            if missing:
                found.append({"sessionId": started[1], "startedAt": iso(started[0]),
                              "ticket": planning_ticket(missing["cwd"], missing["text"])})
    return found


def planning_session_items(source, host):
    """One attention item per planning session without the planning instructions, keyed by host
    and session id (reported once; it clears once the session leaves the window). Raises on an
    unknown or malformed source, so only this host's previous items stay (stale)."""
    if not isinstance(source, dict) or source.get("ok") is not True or not isinstance(source.get("sessions"), list):
        raise TypeError("unknown planning sessions")
    unit = "planning_sessions" if host == HOST_NAME else f"planning_sessions@{host}"
    items = []
    for session in source["sessions"]:
        if not isinstance(session, dict) or not isinstance(session.get("sessionId"), str) \
                or not SESSION_ID.fullmatch(session["sessionId"]):
            raise TypeError("invalid planning session")
        started = parse_iso(planner_time(session.get("startedAt")))
        ticket = session.get("ticket")
        if ticket is not None and not (isinstance(ticket, str) and TICKET.fullmatch(ticket)):
            raise TypeError("invalid planning session ticket")
        session_id = session["sessionId"]
        items.append({"key": f"planning-missing:{host}:{session_id}", "unit": unit, "section": "planning",
                      "attention": True, "ticket": ticket,
                      "title": f"{'planning' if ticket else 'project planner'} session {session_id[:8]} on {host}",
                      "detail": f"instructions missing (started {local(started, '%d.%m. %H:%M')} Berlin; the agent"
                                " planned without Plannotator's planning instructions: check that plan's layout"
                                " and send the plan back if it lacks their layout)",
                      "command": None})
    return items


def smoke_text(value):
    """A smoke failure's detail as short plain text; anything but plain words is dropped."""
    text = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 _.,:/'-]+", " ", value)).strip()
    return text[:120] or "no detail"


def parse_planning_smoke(data):
    """planning-smoke.json (version 1, written by linear-tickets `npm run smoke:planning`) reduced
    to its version, time, fingerprint, outcome and the failed checks with sanitized details.
    Raises ValueError for anything else."""
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("smoke version")
    checked = planner_time(data.get("checkedAt"))
    fingerprint, ok, failures = data.get("fingerprint"), data.get("ok"), data.get("failures")
    if not isinstance(fingerprint, str) or not SMOKE_FINGERPRINT.fullmatch(fingerprint):
        raise ValueError("smoke fingerprint")
    if not isinstance(ok, bool) or not isinstance(failures, list) or (ok and failures):
        raise ValueError("smoke outcome")
    safe = []
    for failure in failures:
        if not isinstance(failure, dict) or not isinstance(failure.get("check"), str) \
                or not SMOKE_CHECK.fullmatch(failure["check"]) or not isinstance(failure.get("detail"), str):
            raise ValueError("smoke failure")
        safe.append({"check": failure["check"], "detail": smoke_text(failure["detail"])})
    return {"version": 1, "checkedAt": checked, "fingerprint": fingerprint, "ok": ok, "failures": safe}


def read_planning_smoke(path):
    """This host's planning smoke result; None when the smoke check has not run here yet."""
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    return parse_planning_smoke(data)


def planning_smoke_items(source, host):
    """One attention item per host whose last planning smoke check failed, keyed by host and the
    checked setup's fingerprint. No result yet: nothing. Raises on an unknown or malformed source."""
    if not isinstance(source, dict) or source.get("ok") is not True or "smoke" not in source:
        raise TypeError("unknown planning smoke")
    if source["smoke"] is None:
        return []
    smoke = parse_planning_smoke(source["smoke"])
    if smoke["ok"]:
        return []
    named = "; ".join(f"{f['check']}: {f['detail']}" for f in smoke["failures"]) or "no check named"
    return [{"key": f"planning-smoke:{host}:{smoke['fingerprint']}",
             "unit": "planning_smoke" if host == HOST_NAME else f"planning_smoke@{host}",
             "section": "planning", "attention": True, "ticket": None, "title": f"planning smoke check on {host}",
             "detail": f"smoke check failed ({named}; checked {local(parse_iso(smoke['checkedAt']), '%d.%m. %H:%M')}"
                       " Berlin; fix it, then run the smoke check again by hand)",
             "command": SMOKE_COMMAND}]


# ---------------------------------------------------------------------------- decision candidates (pure)

def decision_candidates(issues):
    """Proposals still waiting for the owner's answer in open "Decision candidates" tickets
    (TUC-748): `## Q-<n> — ` headings in the description minus `**Q-<n> answered**` comments."""
    tickets = []
    for issue in issues:
        description = issue.get("description") or ""
        if not CANDIDATES_MARKER.search(description):
            continue
        asked = {int(n) for n in PROPOSAL.findall(description)}
        answered = set()
        for comment in (issue.get("comments") or {}).get("nodes") or []:
            answered |= {int(n) for n in ANSWERED.findall(comment.get("body") or "")}
        waiting = len(asked - answered)
        if waiting:
            tickets.append({"identifier": issue["identifier"], "url": issue.get("url"), "waiting": waiting})
    tickets.sort(key=lambda t: int(t["identifier"].rsplit("-", 1)[1]))
    return {"waiting": sum(t["waiting"] for t in tickets), "tickets": tickets}


# ---------------------------------------------------------------------------- planning misses (pure)

# Planning misses (TUC-749): tickets carrying the labels people set on a plan sent back or a bug
# filed for a missed place, conflict or rule (the new-ticket check sets `missed-reach` on a "same
# bug as TUC-X at another place" ticket). The digest counts, per Berlin ISO week, the tickets that carry each label now, in the
# week the label was last added; a removed label stops counting. The labels are workspace labels
# (every team), and the section writes no item: no attention, no notification, no weekly kind.
MISS_LABELS = ("missed-reach", "missed-conflict", "broke-rule")
MISS_WEEKS = 8  # the current week and the 7 before it
MISS_ISSUE_PAGES = 20  # issue pages per read (50 each); more leaves the counts incomplete
MISS_HISTORY_PAGES = 10  # history pages per ticket, the first one included


def week_name(day):
    """`YYYY-Www` (two-digit week) of a date's ISO week."""
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


def iso_week(ts):
    """The Berlin ISO week of `ts`, e.g. 2026-W05."""
    return week_name(datetime.fromtimestamp(ts, TZ).date())


def miss_weeks(now):
    """The current Berlin ISO week and the MISS_WEEKS - 1 before it, oldest first."""
    day = datetime.fromtimestamp(now, TZ).date()
    return [week_name(day - timedelta(days=7 * back)) for back in range(MISS_WEEKS - 1, -1, -1)]


def misses_since(now):
    """The Monday 00:00 Berlin of the oldest of the MISS_WEEKS weeks, as UTC ISO: what the read
    filters `updatedAt` on, since adding a label updates the ticket."""
    day = datetime.fromtimestamp(now, TZ).date()
    monday = day - timedelta(days=day.weekday() + 7 * (MISS_WEEKS - 1))
    return iso(datetime(monday.year, monday.month, monday.day, tzinfo=TZ).timestamp())


def planning_misses(read, now):
    """Counts of the planning-miss labels per Berlin ISO week from one read (the shape
    HostIO.planning_misses returns: each issue's current `labels` and its `history`, with each
    entry's `addedLabels` as label names, plus `historyComplete`). A label the ticket still
    carries counts in the week its latest adding history entry names. With the full history read
    and no adding entry the label came with the ticket, so it counts in the creation week; with
    the history page cap hit it counts under `unknown` instead. Weeks outside the current and the
    7 before are dropped."""
    allowed = set(miss_weeks(now))
    weeks, unknown = {}, {}
    for issue in (read or {}).get("issues") or []:
        carried = set(issue.get("labels") or [])
        created = parse_iso(issue.get("createdAt"))
        for label in MISS_LABELS:
            if label not in carried:
                continue  # a removed label stops counting
            added = [parse_iso(node.get("createdAt")) for node in issue.get("history") or []
                     if label in (node.get("addedLabels") or [])]
            added = [ts for ts in added if ts is not None]
            if not added and issue.get("historyComplete") and created is not None:
                added = [created]
            if not added:
                unknown[label] = unknown.get(label, 0) + 1
                continue
            week = iso_week(max(added))
            if week not in allowed:
                continue
            counts = weeks.setdefault(week, {})
            counts[label] = counts.get(label, 0) + 1
    return {"weeks": {week: {label: weeks[week][label] for label in MISS_LABELS if label in weeks[week]}
                      for week in sorted(weeks, reverse=True)},
            "unknown": {label: unknown[label] for label in MISS_LABELS if label in unknown},
            "complete": bool((read or {}).get("complete", True))}


# ---------------------------------------------------------------------------- linear budget (pure)

# linear-usage.json (TUC-1291): what the linear-tickets plugin itself answered per UTC hour and
# pool, the limits it saw, its callers, and an estimate of what the agents' tools and scripts of
# this host spent outside it (`outside`), plus its RATELIMITED answers and the time a pool was
# blocked. The digest only reads it, tolerantly: anything it cannot use counts as not read.
HOUR_S = 3600
BUDGET_DAYS_S = 7 * 24 * HOUR_S  # the section's "Limit reached (last 7 days)"
BUDGET_ITEM_S = 24 * HOUR_S  # how long an hour that hit a limit stays an item
# Before TUC-1323 agents' tools sent outside the plugin too; old hours keep that estimate as it was.
OUTSIDE_SPENDER = "outside shared admission (scripts, other hosts; agents' tools before the broker)"
MCP_CALLER = "mcp:"  # the broker's caller prefix for agents' `linear_ticket` tools
POOL_NAMES = {"app": "Paseo app", "key": "API key"}
BUCKET_KINDS = ("points", "requests")  # what every hour measures; limits and outside hold both
BUCKET_FIELDS = ("limits", "requests", "points", "estimatedPoints", "limited", "blockedMs", "refused",
                 "minRemaining", "outside", "callers")
BUCKET_COUNTS = ("requests", "points", "estimatedPoints", "limited", "blockedMs")
SPEND_FIELDS = ("spent", "observedMs")
CALLER_FIELDS = ("requests", "points", "refused")


class UsageUnreadable(Exception):
    """linear-usage.json in a shape this digest cannot read (another version, wrong values)."""


def pool_name(pool):
    """The pool as the owner knows it; a pool the digest does not know keeps its name."""
    return POOL_NAMES.get(pool, pool)


def budget_hour(ts):
    """The UTC hour (its start) holding `ts`; Linear's limits count per UTC hour."""
    return int(ts) // HOUR_S * HOUR_S


def hour_text(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M")


def clamp0(value):
    """An outside estimate as a spend: it can be negative, shown never below zero."""
    return max(0, value or 0)


def outside_spend(bucket, kind):
    """What `outside` says others spent on this kind of the hour (points or requests)."""
    part = (bucket.get("outside") or {}).get(kind)
    return clamp0(part.get("spent") if isinstance(part, dict) else 0)


def _num(value, *, nullable=False):
    """A JSON number; None only where the contract allows it. Bools are not numbers."""
    if value is None:
        return bool(nullable)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _keys(value, *names):
    """An object holding every named field; the caller checks the types of the values."""
    return isinstance(value, dict) and all(name in value for name in names)


def bucket_ok(bucket):
    """Whether one usage bucket has the shape the digest renders. Anything else (fields of
    another version, strings where numbers belong) makes the whole file unreadable: the run
    then keeps its previous items instead of failing on a file it cannot trust."""
    if not (_keys(bucket, *BUCKET_FIELDS) and all(_num(bucket[f]) for f in BUCKET_COUNTS)):
        return False
    for field in ("limits", "minRemaining"):
        if not (_keys(bucket[field], *BUCKET_KINDS)
                and all(_num(bucket[field][k], nullable=True) for k in BUCKET_KINDS)):
            return False
    refused = bucket["refused"]
    if not (_keys(refused, "background", "interactive")
            and all(_num(refused[f]) for f in ("background", "interactive"))):
        return False
    outside = bucket["outside"]
    if not (_keys(outside, *BUCKET_KINDS)
            and all(_keys(outside[k], *SPEND_FIELDS) and all(_num(outside[k][f]) for f in SPEND_FIELDS)
                    for k in BUCKET_KINDS)):
        return False
    callers = bucket["callers"]
    return isinstance(callers, dict) and all(
        _keys(caller, *CALLER_FIELDS) and all(_num(caller[f]) for f in CALLER_FIELDS)
        for caller in callers.values())


def load_linear_usage(path):
    """linear-usage.json as the plugin wrote it (TUC-1291). Raises FileNotFoundError when it is
    missing and UsageUnreadable when it cannot be used (bad JSON, another version, wrong types);
    `collect` then reports the unit `linear_budget` as not read and the run goes on."""
    try:
        with open(path) as f:
            usage = json.load(f)
    except ValueError as exc:  # json.JSONDecodeError
        raise UsageUnreadable("not JSON") from exc
    if not isinstance(usage, dict) or usage.get("version") != 1:
        raise UsageUnreadable("version")
    hours = usage.get("hours")
    if not isinstance(hours, dict):
        raise UsageUnreadable("hours")
    for hour, pools in hours.items():
        if parse_iso(hour) is None or not isinstance(pools, dict):
            raise UsageUnreadable("hour")
        for pool, bucket in pools.items():
            if not bucket_ok(bucket):
                raise UsageUnreadable(f"bucket {pool} of {hour}")
    return usage


def budget_buckets(usage):
    """{(hour, pool): bucket} of a usage file. load_linear_usage has already rejected unreadable
    ones; an hour key that will not parse is dropped all the same."""
    found = {}
    for hour, pools in ((usage or {}).get("hours") or {}).items():
        start = parse_iso(hour)
        if start is None or not isinstance(pools, dict):
            continue
        for pool, bucket in pools.items():
            if isinstance(bucket, dict):
                found[(budget_hour(start), pool)] = bucket
    return found


def budget_limited(buckets, now, window=BUDGET_DAYS_S):
    """(hour, pool, bucket) of every hour that hit a limit within the last `window`, newest
    first (same hour: pools in name order)."""
    rows = [(hour, pool, bucket) for (hour, pool), bucket in buckets.items()
            if 0 <= now - hour <= window
            and ((bucket.get("limited") or 0) > 0 or (bucket.get("blockedMs") or 0) > 0)]
    rows.sort(key=lambda row: (-row[0], row[1]))
    return rows


def budget_spender(bucket):
    """Who spent an hour: the caller with the most points, or the outside estimate when it is
    larger; with no points at all the same over requests. None when neither spent anything."""
    for kind in BUCKET_KINDS:
        outside = outside_spend(bucket, kind)
        best, top = None, 0
        for name, caller in (bucket.get("callers") or {}).items():
            spent = caller.get(kind) or 0
            if spent > top:
                best, top = name, spent
        if top or outside:
            return OUTSIDE_SPENDER if outside > top else best
    return None


def budget_items(usage, now):
    """One item per (pool, hour) that hit a limit in the last 24 h (TUC-1291). Keyed by pool and
    hour, so the same hour of two runs is one item and reaches the history once. Never an
    attention item and thus never notified: the budget is a cost, not a problem."""
    items = []
    for hour, pool, bucket in budget_limited(budget_buckets(usage), now, BUDGET_ITEM_S):
        blocked = round((bucket.get("blockedMs") or 0) / 60000)
        items.append({"key": f"linear-limit:{pool}:{iso(hour)}", "unit": "linear_budget", "section": "linear",
                      "attention": False, "title": f"{pool_name(pool)} {hour_text(hour)} UTC",
                      "detail": f"limit reached ({blocked} min blocked,"
                                f" spender: {budget_spender(bucket) or 'unknown'})"})
    return items


# ---------------------------------------------------------------------------- ticket responsibility (pure)

# responsibility.json (TUC-1290), written by the linear-tickets plugin's per-host check: tickets
# whose Linear state implies a next actor but that have none. The digest only reads it; the fixed
# kind text is what it renders (the file's `detail` is the same text, but a changed file wording
# must not garble the document).
# A check older than this (or never completed) is not read. The check runs once per steward pass
# (at most every 10 minutes), and a pass over server087's tickets takes about an hour (2026-10-20:
# passes started 10:46, 11:53 and 13:08 UTC), so two slow passes in a row stay fresh.
RESPONSIBILITY_STALE_S = 3 * 3600
RESPONSIBILITY_REPAIR_S = 24 * 3600  # repairs of the last day are reported
RESPONSIBILITY_KINDS = {
    "planning-no-agent": "Planning without an agent",
    "review-missing": "Plan review without a review",
    "approved-no-handoff": "Plan approved without a hand-off",
    "in-progress-no-agent": "In Progress without an agent or queue entry",
    "needs-input-no-question": "Needs input without an open question",
    "two-steps": "More than one responsible step",
}
RESPONSIBILITY_REPAIR_STATES = ("claimed", "released", "done", "report-only", "failed")
RESPONSIBILITY_STATUS_MAX = 40  # a Linear state name, never a paragraph
RESPONSIBILITY_WHY_MAX = 120
RESPONSIBILITY_HOST = re.compile(r"[A-Za-z0-9_.@-]{1,64}")


class ResponsibilityUnreadable(Exception):
    """The responsibility check finished too long ago (or never): no current evidence, so the
    unit counts as not read and its previous items stay stale."""


def responsibility_text(value, limit):
    """A check's status or why as one short plain line: markup, links and commands are dropped,
    never quoted into the document."""
    text = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 _.,:/'-]+", " ", value)).strip()
    return text[:limit]


def responsibility_time(value):
    """An ISO time this digest can compare; anything but a usable string raises."""
    parsed = parse_iso(value) if isinstance(value, str) else None
    if parsed is None or not math.isfinite(parsed):
        raise ValueError("responsibility time")
    return value


def responsibility_url(value):
    if not isinstance(value, str) or not value.startswith("https://") or len(value) > 512:
        raise ValueError("responsibility url")
    return value


def responsibility_ticket(value):
    if not isinstance(value, str) or not TICKET.fullmatch(value):
        raise ValueError("responsibility identifier")
    return value


def responsibility_kind(value):
    if value not in RESPONSIBILITY_KINDS:
        raise ValueError("responsibility kind")
    return value


def parse_responsibility(data):
    """responsibility.json (version 1) reduced to the check time, its violations, the rows it could
    not judge and its repairs. Only the fields the digest renders and re-ships in a host snapshot
    survive; a record it cannot trust raises ValueError (the unit is then not read)."""
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("responsibility version")
    host = data.get("host")
    if not isinstance(host, str) or not RESPONSIBILITY_HOST.fullmatch(host):
        raise ValueError("responsibility host")
    checked = data.get("checkedAt")
    if checked is not None:
        checked = responsibility_time(checked)
    raw = data.get("violations")
    if not isinstance(raw, list):
        raise ValueError("responsibility violations")
    violations = []
    for row in raw:
        if not isinstance(row, dict) or not isinstance(row.get("detail"), str) or not isinstance(row.get("status"), str):
            raise ValueError("responsibility violation")
        seen = row.get("seen")
        if type(seen) is not int or seen < 0:
            raise ValueError("responsibility seen")
        why = row.get("why")
        if why is not None and not isinstance(why, str):
            raise ValueError("responsibility why")
        kind = responsibility_kind(row.get("kind"))
        violations.append({"identifier": responsibility_ticket(row.get("identifier")),
                           "url": responsibility_url(row.get("url")), "kind": kind,
                           "detail": RESPONSIBILITY_KINDS[kind],
                           "status": responsibility_text(row["status"], RESPONSIBILITY_STATUS_MAX) or "status unknown",
                           "since": responsibility_time(row.get("since")), "seen": seen,
                           **({"why": responsibility_text(why, RESPONSIBILITY_WHY_MAX)} if why else {})})
    raw = data.get("unknown", [])
    if not isinstance(raw, list):
        raise ValueError("responsibility unknown")
    unknown = []
    for row in raw:
        if not isinstance(row, dict) or not isinstance(row.get("why"), str):
            raise ValueError("responsibility unknown row")
        unknown.append({"identifier": responsibility_ticket(row.get("identifier")),
                        "why": responsibility_text(row["why"], RESPONSIBILITY_WHY_MAX)})
    raw = data.get("repairs", {})
    if not isinstance(raw, dict):
        raise ValueError("responsibility repairs")
    repairs = {}
    for name, row in raw.items():
        if not isinstance(row, dict) or not isinstance(row.get("previousStatus"), str):
            raise ValueError("responsibility repair")
        state, tries = row.get("state"), row.get("tries")
        if state not in RESPONSIBILITY_REPAIR_STATES or type(tries) is not int or tries < 0:
            raise ValueError("responsibility repair state")
        why = row.get("why")
        if why is not None and not isinstance(why, str):
            raise ValueError("responsibility why")
        kind = responsibility_kind(row.get("kind"))
        identifier = responsibility_ticket(row.get("identifier"))
        repaired = {"identifier": identifier, "url": responsibility_url(row.get("url")), "kind": kind,
                    "detail": RESPONSIBILITY_KINDS[kind], "state": state, "tries": tries,
                    "previousStatus": responsibility_text(row["previousStatus"], RESPONSIBILITY_STATUS_MAX)
                                      or "status unknown",
                    "parkedAt": responsibility_time(row.get("parkedAt")), "at": responsibility_time(row.get("at")),
                    **({"why": responsibility_text(why, RESPONSIBILITY_WHY_MAX)} if why else {})}
        repairs[name or f"{identifier}:{kind}"] = repaired
    return {"version": 1, "host": host, "checkedAt": checked, "violations": violations,
            "unknown": unknown, "repairs": repairs}


def responsibility_remote(value):
    """A remote's `ticketResponsibility` snapshot field as a source outcome. None: an older host
    that never sent it (not read, like a missing planning source); a raw sanitized check is
    wrapped so both shapes are accepted."""
    if value is None:
        return None
    if isinstance(value, dict) and isinstance(value.get("ok"), bool):
        return value
    return {"ok": True, "check": value}


def responsibility_check(source, host, now, *, stale_s=RESPONSIBILITY_STALE_S):
    """(items, unknown count) of one host's check. Raises TypeError for an unknown source (an older
    host's snapshot), ResponsibilityUnreadable when no check completed within `stale_s`, and
    ValueError for a malformed file, so only that host's previous items stay (stale)."""
    if not isinstance(source, dict) or source.get("ok") is not True or "check" not in source:
        raise TypeError("unknown responsibility check")
    check = source["check"]
    if check is None:
        return [], 0  # the check has not run on this host yet: nothing found, unit read
    check = parse_responsibility(check)
    finished = parse_iso(check["checkedAt"])
    if finished is None or now - finished > stale_s:
        raise ResponsibilityUnreadable("no fresh check")
    unit = "responsibility" if host == HOST_NAME else f"responsibility@{host}"
    items = []
    for row in check["violations"]:
        items.append({"key": f"responsibility:{row['identifier']}:{row['kind']}", "unit": unit,
                      "section": "responsibility", "attention": True, "once": True, "ticket": row["identifier"],
                      "title": f"[{row['identifier']}]({row['url']}) — {row['status']}"
                               + (f" · {row['why']}" if row.get("why") else ""),
                      "detail": row["detail"]})
    seen = {item["key"] for item in items}
    for row in check["repairs"].values():
        if row["state"] != "done":
            continue
        at = parse_iso(row["at"])
        if at is None or not 0 <= now - at <= RESPONSIBILITY_REPAIR_S:
            continue
        key = f"responsibility:{row['identifier']}:{row['kind']}"
        if key in seen:
            continue  # one item per ticket and kind: a persisting violation wins, without the repair note
        items.append({"key": key, "unit": unit, "section": "responsibility", "attention": True, "once": True,
                      "ticket": row["identifier"],
                      "title": f"[{row['identifier']}]({row['url']}) — {row['previousStatus']}"
                               f" · parked again {local(parse_iso(row['parkedAt']))}"
                               + (f" · {row['why']}" if row.get("why") else ""),
                      "detail": row["detail"]})
    return items, len(check["unknown"])


# ---------------------------------------------------------------------------- state (pure)

def empty_state():
    return {"items": {}, "pending": {}, "cleared": [], "desktopNotified": None, "document": None,
            "publishedAt": None, "notifyFailedAt": None, "ownerUrl": None, "decisionCandidates": None,
            "planningMisses": None, "historyOutbox": [], "notifiedOnce": {}}


def merge_decisions(state, decisions, now):
    """The latest decision-candidates count; a failed read (None) keeps the last one, marked stale.
    Never an item: it raises no attention and no notification."""
    if decisions is not None:
        state["decisionCandidates"] = {**decisions, "at": now, "stale": False}
    elif state.get("decisionCandidates"):
        state["decisionCandidates"] = {**state["decisionCandidates"], "stale": True}
    return state


def merge_misses(state, misses, now):
    """The latest planning-miss counts; a failed read (None) keeps the last ones, marked stale.
    Never an item: it raises no attention and no notification."""
    if misses is not None:
        state["planningMisses"] = {**misses, "at": now, "stale": False}
    elif state.get("planningMisses"):
        state["planningMisses"] = {**state["planningMisses"], "stale": True}
    return state


def unit_failed(unit, failed_units):
    """Whether the read behind an item failed: its own unit, a parent unit (`pulls` covers
    `pulls/917`), or the whole repository script — which covers every item of the repository
    part, but none of this host's own units, the plugin's `linear_budget` included."""
    unit = unit or ""
    if unit.split("@", 1)[0] in ("planners", "responsibility") + PLANNING_UNITS:
        return unit in failed_units  # each host's store or files are independent, including the local ones
    if "repo" in failed_units and unit.split("@")[0] not in HOST_UNITS + ("linear_budget",):
        return True
    if unit.split("@")[0] == "planner_recovery":
        return unit in failed_units
    return any(unit == f or unit.startswith(f + "/") or unit.startswith(f + "@") for f in failed_units)


def merge_run(state, collected, failed_units, now):
    """Fold one run's items into the state. Items of failed units are kept with their last
    payload (marked stale); cleared items are reported once; new attention items join
    `pending` and stay there, with their payload, until a notification succeeds. An item marked
    `once` that a notification already carried never joins `pending` again: it stays an item
    (document and history) without a second announcement."""
    state = json.loads(json.dumps(state))
    previous = state["items"]
    notified = state.setdefault("notifiedOnce", {})
    items = {}
    for item in collected:
        prior = previous.get(item["key"])
        items[item["key"]] = {"payload": item, "firstSeen": prior["firstSeen"] if prior else now,
                              "lastSeen": now, "stale": False}
    # Cleared items stay listed until a document that shows them was published,
    # unless they came back.
    published = state.get("publishedAt")
    cleared = [c for c in state.get("cleared", [])
               if (published is None or c["clearedAt"] > published) and c["payload"]["key"] not in items]
    for key, entry in previous.items():
        if key in items:
            continue
        if unit_failed(entry["payload"].get("unit"), failed_units):
            items[key] = {**entry, "stale": True}
        else:
            cleared.append({**entry, "clearedAt": now})
            if key in state["pending"]:
                state["pending"][key]["clearedAt"] = now
    new_keys = [k for k, e in items.items() if k not in previous and e["payload"].get("attention")]
    for key in new_keys:
        if items[key]["payload"].get("once") and key in notified:
            continue
        state["pending"][key] = {"payload": items[key]["payload"], "firstSeen": now, "clearedAt": None}
    state["items"] = items
    state["cleared"] = cleared
    return state, new_keys


# ---------------------------------------------------------------------------- rendering (pure)

def line(payload, *, new=False, stale_since=None, agent_note=None):
    parts = [f"- {'**new** ' if new else ''}{payload.get('title')}"]
    if payload.get("ticket"):
        parts.append(f" {payload['ticket']}")
    if payload.get("age"):
        parts.append(f" (open {payload['age']})")
    parts.append(f": {payload.get('detail')}")
    if payload.get("reason"):
        parts.append(f" — queue said: {payload['reason']}")
    if agent_note:
        parts.append(f" — {agent_note}")
    if stale_since:
        parts.append(f" _(not refreshed since {stale_since})_")
    if payload.get("command"):
        parts.append(f" — `{payload['command']}`")
    elif payload.get("url"):
        parts.append(f" — {payload['url']}")
    return "".join(parts)


AGENT_GROUPS = [("error", "In error"), ("waiting", "Waiting on you"), ("silent", "Ticket agents silent > 2 h"),
                ("locks", "Tickets marked running without an agent"), ("planners", "Project planners (usage-limit recovery)")]
SECTION_TITLES = [("queue", "Merge queue"), ("pulls", "Pull requests open > 5 h"),
                  ("deploys", "Deploys (staging, production)"), ("agents", "Agents"),
                  ("planning", "Planning without Plannotator's instructions")]


NOT_ENOUGH_DATA = " _(not enough data)_"
TREND_KINDS = 5


def trend_lines(trend):
    """The "## Trend" block from trend.json (written weekly by the review); None: not computed yet.
    Raises on a malformed trend, so load_trend() can reject it before rendering."""
    if trend is None:
        return ["## Trend", "", "- Trend: not computed yet", ""]

    def num(value, fmt="{}"):
        return "unknown" if value is None else fmt.format(value)

    def mark(entry):
        return "" if entry.get("complete") else NOT_ENOUGH_DATA

    def owner(h):
        return (f"{num(h.get('ownerPerMergedPr'), '{:.2f}')} ({num(h.get('ownerTrue'))} flagged problems / "
                f"{num(h.get('mergedPrs'))} merged PRs){mark(h)}")

    def share(h):
        value = h.get("shareClearedWithoutOwner")
        return (f"{num(None if value is None else round(value * 100), '{} %')} ({num(h.get('clearedWithoutOwner'))} of "
                f"{num(h.get('clearedKnownOwner'))} with known flag, {num(h.get('clearedUnknownOwner'))} unknown){mark(h)}")

    def median(h):
        return f"{num(h.get('medianHoursToClear'), '{:.1f} h')}{mark(h)}"

    this, last = trend["headline"]["this"], trend["headline"]["last"]
    out = [f"## Trend (week to {local(parse_iso(trend['window']['this']['to']), '%d.%m.%Y')})", "",
           f"- New problems with owner/wait flag per merged PR: {owner(this)} — last week {owner(last)}",
           f"- Share of cleared problems without recorded owner/wait flag: {share(this)} — last week {share(last)}",
           f"- Sampled median time to clear (all cleared, including backlog): {median(this)} — last week {median(last)}",
           "- Owner/wait flags are not verified owner answers; sampled clearance is not exact answer latency.",
           "- Top kinds (newly observed) this week vs last week:"]
    out += [f"  - {k['kind']}: {num(k.get('thisWeek'))} vs {num(k.get('lastWeek'))}{mark(k)}"
            for k in (trend.get("kinds") or [])[:TREND_KINDS]] or ["  - none"]
    out.append("")
    return out


CALLERS_SHOWN = 3  # callers listed per pool in the Linear budget section


def budget_use(label, count, limit):
    """`124 requests (62 % of 200)`; a limit the plugin never saw (null) leaves the raw number."""
    return f"{count} {label}" + (f" ({round(count / limit * 100)} % of {limit})" if limit else "")


def budget_callers(bucket):
    """The top callers by points with their share of the hour's own points; `none` when the hour
    spent no points at all."""
    total = bucket.get("points") or 0
    if not total:
        return "none"
    ranked = sorted(((caller.get("points") or 0, name) for name, caller in (bucket.get("callers") or {}).items()),
                    key=lambda row: (-row[0], row[1]))
    return ", ".join(f"{name} {points} ({round(points / total * 100)} %)"
                     for points, name in ranked[:CALLERS_SHOWN]) or "none"


def budget_sources(bucket):
    """The hour's own spend split into the plugin and agents' MCP tools (callers `mcp:<tool>`),
    summed over every caller. An hour without MCP callers says `none recorded`, never a measured
    zero: hours before the broker could not attribute agent tools."""
    totals = {"plugin": {kind: 0 for kind in BUCKET_KINDS}, "mcp": {kind: 0 for kind in BUCKET_KINDS}}
    seen = False
    for name, caller in (bucket.get("callers") or {}).items():
        source = "mcp" if name.startswith(MCP_CALLER) else "plugin"
        seen = seen or source == "mcp"
        for kind in BUCKET_KINDS:
            totals[source][kind] += caller.get(kind) or 0
    plugin, mcp = (f"{totals[source]['points']} points / {totals[source]['requests']} requests" for source in ("plugin", "mcp"))
    return f"plugin {plugin}, agent MCP " + (mcp if seen else "none recorded")


def budget_outside(bucket):
    """The outside estimate with an `≈`: what others spent per kind, its share of the hour, and
    how much of the hour was observed (the estimate covers only that part)."""
    parts = []
    for kind in BUCKET_KINDS:
        spent = outside_spend(bucket, kind)
        total = (bucket.get(kind) or 0) + spent
        parts.append(f"≈ {spent} {kind}" + (f" ({round(spent / total * 100)} % of the hour)" if spent and total else ""))
    outside = bucket.get("outside") or {}
    seen = {kind: round(((outside.get(kind) or {}).get("observedMs") or 0) / (HOUR_S * 1000) * 100)
            for kind in BUCKET_KINDS}
    observed = (f"{seen['points']} % of the hour" if seen["points"] == seen["requests"]
                else f"{seen['points']} % of the points, {seen['requests']} % of the requests")
    return ", ".join(parts) + f" — observed {observed}"


def budget_limit_line(hour, pool, bucket):
    """One hour that hit a limit: its pool, the blocked minutes and who spent it."""
    limited = bucket.get("limited") or 0
    return (f"- {hour_text(hour)} UTC, {pool_name(pool)}: blocked {round((bucket.get('blockedMs') or 0) / 60000)} min"
            + (f" ({limited} rate-limited)" if limited else "")
            + f" — spender: {budget_spender(bucket) or 'unknown'}")


def budget_lines(usage, now):
    """The "## Linear budget" block (TUC-1291): per pool the last full UTC hour with what it spent
    of that hour's limits, its top callers and the outside estimate, then every hour of the last
    7 days that hit a limit. `usage` is None when linear-usage.json was not read this run."""
    if usage is None:
        return ["## Linear budget", "", "- linear-usage.json not read this run (previous items kept)", ""]
    buckets = budget_buckets(usage)
    pools = sorted({pool for _hour, pool in buckets})
    out = ["## Linear budget", ""]
    last = budget_hour(now) - HOUR_S
    if not pools:
        out.append("- nothing recorded yet")
    for pool in pools:
        bucket = buckets.get((last, pool))
        if bucket is None:
            out.append(f"- {pool_name(pool)}: nothing recorded in the last full hour ({hour_text(last)} UTC)")
            continue
        limits = bucket.get("limits") or {}
        out.append(f"- {pool_name(pool)}: {budget_use('requests', bucket.get('requests') or 0, limits.get('requests'))},"
                   f" {budget_use('points', bucket.get('points') or 0, limits.get('points'))}"
                   f" — last full hour {hour_text(last)} UTC")
        out.append(f"  - Top callers by points: {budget_callers(bucket)}")
        out.append(f"  - Sources: {budget_sources(bucket)}")
        out.append(f"  - Outside shared admission: {budget_outside(bucket)}")
    out += ["", "### Limit reached (last 7 days)", ""]
    out += [budget_limit_line(hour, pool, bucket) for hour, pool, bucket in budget_limited(buckets, now)] or ["- none"]
    out.append("")
    return out


def miss_lines(misses, now):
    """The "## Planning misses" block (TUC-749): one line per week with misses, newest first, one
    line naming the empty weeks of the last MISS_WEEKS, the labels whose week is not known, and
    the incompleteness marker. `misses` is None when the read has not happened yet."""
    if not misses:
        return ["## Planning misses", "", "- not read yet", ""]
    weeks = misses.get("weeks") or {}
    unknown = misses.get("unknown") or {}
    out = ["## Planning misses", ""]
    for week in sorted(weeks, reverse=True):
        counts = weeks[week] or {}
        parts = [f"{label} {counts[label]}" for label in MISS_LABELS if counts.get(label)]
        if parts:
            out.append(f"- {week}: " + ", ".join(parts))
    empty = [week for week in miss_weeks(now)
             if not any((weeks.get(week) or {}).get(label) for label in MISS_LABELS)]
    if empty:
        out.append("- No misses in " + ", ".join(empty))
    unknown_parts = [f"{label} {unknown[label]}" for label in MISS_LABELS if unknown.get(label)]
    if unknown_parts:
        out.append("- Week not known: " + ", ".join(unknown_parts))
    if not misses.get("complete", True):
        out.append("- (incomplete: more tickets carry miss labels than were read)")
    if misses.get("stale"):
        out.append(f"- _(not refreshed since {local(misses['at'])})_")
    out.append("")
    return out


def render(state, units, now, *, new_keys=(), agent_notes=None, notify_failed=False, trend=None, budget=None,
           responsibility=None):
    agent_notes = agent_notes or {}
    entries = state["items"]

    def fmt(key):
        e = entries[key]
        p = e["payload"]
        return line(p, new=key in new_keys, stale_since=local(e["lastSeen"]) if e.get("stale") else None,
                    agent_note=agent_notes.get(p.get("ticket")) if p.get("section") != "agents" else None)

    def keys(pred):
        return sorted((k for k, e in entries.items() if pred(e["payload"])),
                      key=lambda k: (entries[k]["payload"].get("since") or "", k))

    out = [f"Collected {local(now, '%a %d.%m. %H:%M')} Berlin ({iso(now)}) by the hourly job on {HOST_NAME}. "
           "Run it yourself: `node tools/ci/ops-digest.mjs` in tuchel-platform, "
           f"`python3 ~/.paseo/bin/paseo-ops-digest.py --print` on {HOST_NAME}.", ""]
    if notify_failed:
        out += ["> Notification pending: the Paseo app could not post; retried every hour.", ""]
    attention = keys(lambda p: p.get("attention"))
    out += [f"## Needs attention ({len(attention)})", ""]
    out += [fmt(k) for k in attention] or ["- nothing"]
    out.append("")
    for section, title in SECTION_TITLES:
        out += [f"## {title}", ""]
        if section == "queue":
            body = [fmt(k) for k in keys(lambda p: p.get("section") in ("main", "queue"))]
            drops = keys(lambda p: p.get("section") == "drops")
            body += [fmt(k) for k in drops if not entries[k]["payload"].get("resolved")]
            resolved = [entries[k]["payload"] for k in drops if entries[k]["payload"].get("resolved")]
            if resolved:
                body.append("- earlier drops, since re-queued or closed: " + ", ".join(
                    f"#{p.get('draft')}" + (f" ({p['jobs']})" if p.get("jobs") else "") for p in resolved))
        elif section == "pulls":
            body = []
            groups = {}
            for k in keys(lambda p: p.get("section") == "pulls"):
                groups.setdefault(entries[k]["payload"].get("group"), []).append(k)
            for bottom, members in groups.items():
                gt = entries[members[0]]["payload"].get("groupTicket")
                body.append(f"- stack from #{bottom}{' ' + gt if gt else ''}")
                body += ["  " + fmt(k) for k in members]
        elif section == "agents":
            body = []
            for group, label in AGENT_GROUPS:
                members = keys(lambda p, g=group: p.get("section") == "agents" and p.get("group") == g)
                if members:
                    body += [f"**{label}**", ""] + [fmt(k) for k in members] + [""]
        else:
            body = [fmt(k) for k in keys(lambda p, s=section: p.get("section") == s)]
        out += body or ["- none"]
        out.append("")
    # Its own section with the kind counts the weekly review ranks; these items also stay under
    # "Needs attention" (they are problems, not a separate list).
    responsibility_keys = keys(lambda p: p.get("section") == "responsibility")
    unknown = sum((responsibility or {}).values())
    out += [f"## Tickets without one responsible next step ({len(responsibility_keys)})", ""]
    counts = {}
    for key in responsibility_keys:
        detail = str(entries[key]["payload"].get("detail") or "")
        counts[detail] = counts.get(detail, 0) + 1
    out += [f"- {detail}: {n}" for detail, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    out += [fmt(k) for k in responsibility_keys]
    read = [u for u in units if u["unit"].split("@", 1)[0] == "responsibility"]
    if not responsibility_keys and read and all(u.get("ok") for u in read):
        out.append("- nothing")
    if unknown:
        out.append(f"- Not judged (evidence missing): {unknown}")
    out.append("")
    out += ["## Decision candidates", ""]
    decisions = state.get("decisionCandidates")
    if decisions:
        links = ", ".join(f"[{t['identifier']}]({t['url']}) ({t['waiting']})" for t in decisions["tickets"])
        out.append(f"- Decision candidates waiting: {decisions['waiting']}" + (f" — {links}" if links else "")
                   + (f" _(not refreshed since {local(decisions['at'])})_" if decisions.get("stale") else ""))
    else:
        out.append("- Decision candidates waiting: not read yet")
    out.append("")
    out += miss_lines(state.get("planningMisses"), now)
    out += budget_lines(budget, now)
    out += trend_lines(trend)
    if state.get("cleared"):
        out += ["## Cleared since last update", ""]
        out += [line(e["payload"]) for e in state["cleared"]]
        out.append("")
    failed = [u for u in units if not u.get("ok")]
    if failed:
        out += ["## Not read this time", ""]
        out += [f"- {u['unit']}: {u.get('category', 'error')} (previous items kept)" for u in failed]
        out.append("")
    return "\n".join(out)


NOTIFY_ITEMS = 25  # item lines in one notification; the rest is summed up by kind
NOTIFY_KINDS = 15  # kinds listed with their counts; smaller ones are summed into one line
NOTIFY_MAX_CHARS = 20000  # hard cap: a too-large comment fails, and then pending grows forever


def item_kind(payload):
    """A coarse kind for summing items up and for the history: the section plus the detail with
    parenthesised specifics (nested ones too) removed, the reviewed commit in a Greptile fix-diff
    blocker replaced (it is per pull request, the kind still groups them, TUC-2427), PR
    references as `#N` and every other number as `N`. Changing it starts new kinds in the
    history (earlier lines keep theirs)."""
    detail = str(payload.get("detail") or "")
    while re.search(r"\([^()]*\)", detail):
        detail = re.sub(r"\([^()]*\)", "", detail)
    detail = detail.replace("(", "").replace(")", "")
    detail = re.sub(r"after Greptile's [0-9a-f]{7,40}", "after Greptile's reviewed commit", detail)
    detail = re.sub(r"#\d+", "#N", detail)
    detail = re.sub(r"\d+", "N", detail)
    detail = re.sub(r"\s+", " ", detail).strip(" ,;")
    return f"{payload.get('section')}: {detail[:90]}"


def notification_body(state, owner_url, doc_url, now):
    pending = state["pending"]
    lines = [f"{owner_url} Ops digest: {len(pending)} new" if owner_url
             else f"Ops digest: {len(pending)} new", ""]

    def entry_line(key):
        entry = pending[key]
        payload = entry["payload"]
        prefix = ""
        if entry.get("clearedAt"):
            prefix = f"(seen {local(entry['firstSeen'])}, cleared {local(entry['clearedAt'])}) "
        return line({**payload, "title": prefix + str(payload.get("title"))})

    ordered = sorted(pending, key=lambda k: pending[k]["firstSeen"])
    if len(ordered) <= NOTIFY_ITEMS:
        lines += [entry_line(k) for k in ordered]
    else:
        # Still-open items first (newest first), then items that came and went.
        still_open = [k for k in reversed(ordered) if not pending[k].get("clearedAt")]
        shown = still_open[:NOTIFY_ITEMS]
        kinds = {}
        for key in ordered:
            kind = item_kind(pending[key]["payload"])
            counts = kinds.setdefault(kind, [0, 0])
            counts[1 if pending[key].get("clearedAt") else 0] += 1
        ranked = sorted(kinds.items(), key=lambda kv: (-sum(kv[1]), kv[0]))
        lines += ["**By kind** (still open / came and went):", ""]
        lines += [f"- {o} / {c} — {kind}" for kind, (o, c) in ranked[:NOTIFY_KINDS]]
        if len(ranked) > NOTIFY_KINDS:
            rest = ranked[NOTIFY_KINDS:]
            lines.append(f"- {sum(o for _, (o, _c) in rest)} / {sum(c for _, (_o, c) in rest)} — "
                         f"{len(rest)} smaller kinds")
        lines += ["", f"**Newest still open** ({len(shown)} of {len(still_open)}):", ""]
        lines += [entry_line(k) for k in shown]
        hidden = len(ordered) - len(shown)
        lines += ["", f"{hidden} more not listed here; the document lists everything still open."]
    if doc_url:
        lines += ["", f"[Open the digest]({doc_url})"]
    body = "\n".join(lines)
    if len(body) > NOTIFY_MAX_CHARS:
        tail = f"\n\n… cut at {NOTIFY_MAX_CHARS} characters." + (f" [Open the digest]({doc_url})" if doc_url else "")
        body = body[:NOTIFY_MAX_CHARS - len(tail)].rsplit("\n", 1)[0] + tail
    return body


def pending_signature(state):
    return ",".join(sorted(state["pending"]))


# ---------------------------------------------------------------------------- history (pure)

PULL_KEY = re.compile(r"pr:(\d+):")
AGENT_KEY = re.compile(r"agent-(?:error|silent|waiting):([^:]+)")


def item_host(payload, host):
    """The host an item belongs to: the part of its unit after the first `@` (another host's
    agents, planning sessions or responsibility check), `host` (this one) for its own, None for
    repository items."""
    unit = str(payload.get("unit") or "")
    if "@" in unit:
        return unit.split("@", 1)[1]
    return host if payload.get("section") in ("agents", "planning", "responsibility") else None


def item_evidence(key, payload, at, host, evidence):
    """(owner, auto) as observed at this run. owner: the item waits on the owner, or its pull
    request watch / crash record escalated to the owner. auto: the watch nudged, handled a drop,
    ran a queue action or made the backstop's one Greptile review request, or the agent was
    restarted (crash recovery, or the limit-resume store where the incident resolved `started`; a
    pending, cancelled or claimed one earns nothing). An agent item reads only its own host's
    records; a pull request item every host's watch, per flag (any True wins, else any unknown
    host makes it unknown; a host whose watch has no record for it counts as False). None:
    unknown (an unreachable or older host, an unreadable record file, a kind without a record).
    Only these two flags leave the records."""
    waiting = True if payload.get("group") == "waiting" else None
    source = "" if at == host else at
    planner = (evidence.get("plannerRecovery") or {}).get(source)
    if payload.get("group") == "planners":
        return (True if payload.get("detail") == "usage-limit recovery held for owner" else False,
                key.startswith("planner-confirmed:"))
    pull, agent = PULL_KEY.match(key), AGENT_KEY.match(key)
    if pull:
        none = {"owner": False, "auto": False}
        rows = [None if found is None else found.get(pull.group(1), none)
                for found in (evidence.get("prWatch") or {}).values()]
        owner = combine_flags(None if row is None else row["owner"] for row in rows)
        return (True if waiting else owner), combine_flags(None if row is None else row["auto"] for row in rows)
    if not agent or at is None:
        return waiting, None
    crashes = (evidence.get("crashes") or {}).get(source)
    resumes = (evidence.get("limitResumes") or {}).get(source)
    error, agent_id = key.startswith("agent-error:"), agent.group(1)
    credited = error and ((resumes is not None and agent_id in resumes["started"])
                          or (planner is not None
                              and any(row.get("failedAgentId") == agent_id for row in planner["completed"])))
    if crashes is None:
        return waiting, (True if credited else None)
    row = crashes.get(agent_id, {"owner": False, "auto": False})
    owner = bool(waiting or row["owner"])
    if row["auto"] or credited:
        return owner, True
    return owner, None if error and resumes is None else False


def item_line(event, key, payload, first_seen, t, at, *, stale, owner, auto):
    """One item's history line: fixed fields only, never title, detail, command or other text."""
    return {"t": iso(t), "event": event, "key": key, "kind": item_kind(payload), "unit": payload.get("unit"),
            "first": iso(first_seen), "attention": bool(payload.get("attention")), "section": payload.get("section"),
            "group": payload.get("group"), "ticket": payload.get("ticket"), "host": at, "stale": bool(stale),
            "owner": owner, "auto": auto}


def hosts_read(units, host):
    """`host` and every other host whose agents were read this run; [] when the agents were not."""
    if not any(u["unit"] == "agents" and u.get("ok") for u in units):
        return []
    return [host] + [u["unit"].split("@", 1)[1] for u in units if u["unit"].startswith("agents@") and u.get("ok")]


def history_events(previous_items, merged, units, now, *, host, read_hosts, evidence):
    """This run's history lines: first the `run` line (every unit read and whether it was, plus
    `pulls/<n>` for each pull request with a fresh item), then per item sorted by key `opened`
    (new), `open` (still there; `stale` when its unit failed) or `cleared` (gone).
    `evidence` = {"prWatch", "crashes", "limitResumes", "plannerRecovery"}, each {host: source}
    ("" this host, else its SSH target; a source None when unknown) as read at this run."""
    outcome = {}
    for u in units:
        outcome[u["unit"]] = outcome.get(u["unit"], True) and bool(u.get("ok"))
    items = merged["items"]
    for entry in items.values():
        unit = str(entry["payload"].get("unit") or "")
        if unit.startswith("pulls/") and not entry.get("stale"):
            outcome.setdefault(unit, True)
    lines = [{"t": iso(now), "event": "run", "host": host, "units": outcome, "hosts": sorted(read_hosts),
              "items": len(items)}]
    for key in sorted(set(items) | set(previous_items)):
        if key in items:
            entry, event, stale = items[key], "open" if key in previous_items else "opened", items[key].get("stale")
        else:
            entry, event, stale = previous_items[key], "cleared", False
        payload = entry["payload"]
        at = item_host(payload, host)
        owner, auto = item_evidence(key, payload, at, host, evidence)
        lines.append(item_line(event, key, payload, entry["firstSeen"], now, at, stale=stale, owner=owner, auto=auto))
    return lines


def run_time(run):
    return next((line_["t"] for line_ in run if line_.get("event") == "run"), run[0]["t"])


def cap_outbox(outbox, limit=HISTORY_OUTBOX_RUNS):
    """At most `limit` runs wait for an append. Older ones are dropped and named by one `gap`
    run first; a gap already there keeps its start and moves its end."""
    gap = outbox[0] if outbox and outbox[0][0].get("event") == "gap" else None
    runs = outbox[1:] if gap else outbox
    if len(runs) <= limit:
        return outbox
    dropped, runs = runs[:-limit], runs[-limit:]
    if gap:
        gap = [{**gap[0], "to": run_time(dropped[-1])}]
    else:
        gap = [{"t": dropped[0][0]["t"], "event": "gap", "from": run_time(dropped[0]), "to": run_time(dropped[-1])}]
    return [gap] + runs


def backfill_events(state, host):
    """History lines rebuilt from a state (one-off migration): one `opened` line per distinct
    (key, firstSeen) of its items, cleared entries and pending items, and its `cleared` line
    when the clearing time is known. Owner and automation are unknown then."""
    found = {}
    sources = [(k, e.get("payload"), e.get("firstSeen"), None) for k, e in (state.get("items") or {}).items()]
    sources += [((e.get("payload") or {}).get("key"), e.get("payload"), e.get("firstSeen"), e.get("clearedAt"))
                for e in state.get("cleared") or []]
    sources += [(k, e.get("payload"), e.get("firstSeen"), e.get("clearedAt"))
                for k, e in (state.get("pending") or {}).items()]
    for key, payload, first, cleared in sources:
        if not key or not payload or first is None:
            continue
        entry = found.setdefault((key, first), [payload, None])
        if entry[1] is None:
            entry[1] = cleared
    lines = []
    for (key, first), (payload, cleared) in found.items():
        at = item_host(payload, host)
        for event, t in [("opened", first)] + ([("cleared", cleared)] if cleared is not None else []):
            lines.append({**item_line(event, key, payload, first, t, at, stale=False, owner=None, auto=None),
                          "src": "backfill"})
    lines.sort(key=lambda line_: (line_["t"], line_["key"]))
    return lines


# ---------------------------------------------------------------------------- side effects

class RateLimited(Exception):
    pass


def linear_call(auth, query, variables=None):
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(LINEAR, data=body, headers={"Content-Type": "application/json", "Authorization": auth})
    with urllib.request.urlopen(req, timeout=HTTP_S) as resp:
        payload = json.load(resp)
    errors = payload.get("errors") or []
    if errors:
        codes = {(e.get("extensions") or {}).get("code") for e in errors}
        if "RATELIMITED" in codes:
            raise RateLimited()
        raise LinearError(errors[0].get("message", "error"))
    return payload["data"]


class LinearError(Exception):
    pass


def owner_key():
    key = os.environ.get("LINEAR_API_KEY", "").strip()
    if key:
        return key
    with open(CREDENTIALS) as f:
        return json.load(f)["apiKey"]


def app_auth(now):
    """The Paseo app's access token while it is valid for a while; never refreshed here (the
    plugin owns its rotating refresh token)."""
    try:
        with open(APP_TOKEN) as f:
            token = json.load(f)
    except (OSError, ValueError):
        return None
    expires = (token.get("expires_at") or 0) / 1000
    if not token.get("access_token") or expires - now < APP_TOKEN_MARGIN_S:
        return None
    return f"Bearer {token['access_token']}"


def run_cmd(args, timeout=SUBPROCESS_S, cwd=None):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=cwd, check=True).stdout


def snapshot_source(path=__file__):
    """Which file produced this snapshot and the HEAD of the checkout holding it (TUC-1253), so
    the reading host can tell a host's copy from its paseo-plugins checkout. `rev` is the
    checkout's HEAD, not proof that the file has no local edits; None when git is missing, the
    file is outside a checkout or git does not answer within SOURCE_S. Never raises."""
    script = os.path.realpath(path)
    try:
        rev = run_cmd(["git", "-C", os.path.dirname(script), "rev-parse", "HEAD"], timeout=SOURCE_S).strip() or None
    except Exception:
        rev = None
    return {"script": script, "rev": rev}


class HostIO:
    """Real collectors and publishers; tests inject a fake with the same methods."""

    def __init__(self, sync_repo=True, remotes=True):
        self.sync_repo = sync_repo
        self._key = None
        self._remotes = None if remotes else []
        self._targets = None if remotes else []
        self._unreachable = {}
        self._local_planner_loaded = False
        self._local_planner = None
        self._planner_sources = None
        self._plugin_evidence = None
        self._local_resumes_loaded = False
        self._local_resumes = None
        self._projects_loaded = False
        self._projects_data = None
        self._projects_problem = None

    def remote_targets(self):
        """The SSH targets of the other hosts in REMOTES (read once per run)."""
        if self._targets is None:
            try:
                with open(REMOTES) as f:
                    self._targets = [line.strip() for line in f if line.strip() and not line.startswith("#")]
            except OSError:
                self._targets = []
        return list(self._targets)

    def remotes(self):
        """Agent snapshots of the other hosts (read once per run). A host that cannot be read
        (the Mac asleep or offline) is skipped and named by unreachable_hosts(): only its own
        items are kept stale, the other hosts' items still refresh."""
        if self._remotes is None:
            self._remotes = []
            for target in self.remote_targets():
                try:
                    out = run_cmd(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", target,
                                   "bash -lc 'python3 .paseo/bin/paseo-ops-digest.py --agents-json'"])
                    snapshot = json.loads(out.strip().splitlines()[-1])
                    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("agents"), list):
                        raise ValueError("invalid agent snapshot")
                    for agent in snapshot["agents"]:
                        if not isinstance(agent, dict):
                            raise ValueError("invalid snapshot agent")
                        agent["_host"] = target
                except Exception as exc:
                    self._unreachable[target] = error_category(exc)
                    continue
                snapshot["_host"] = target
                # Planner data shares the successfully delivered host snapshot, not agent identity.
                self._remotes.append(snapshot)
        return self._remotes

    def unreachable_hosts(self):
        """{ssh target: error category} of remotes that could not be read this run."""
        self.remotes()
        failed = dict(self._unreachable)
        for snapshot in self._remotes:
            outcome = snapshot.get("agentSource")
            if isinstance(outcome, dict) and outcome.get("ok") is False:
                reported = outcome.get("category")
                failed[snapshot["_host"]] = reported if reported in ("timeout", "network", "rate limit", "error", "unreadable response", "missing file") else "error"
        return failed

    def local_limit_resumes(self):
        """This host's limit-resume store (TUC-1206), read once per run: None when the file is
        unreadable or invalid; a missing file is "nothing scheduled"."""
        if not self._local_resumes_loaded:
            self._local_resumes_loaded = True
            try:
                with open(LIMIT_RESUMES) as f:
                    self._local_resumes = parse_limit_resumes(json.load(f))
            except FileNotFoundError:
                self._local_resumes = {"pending": {}, "started": set()}
            except (OSError, ValueError):
                self._local_resumes = None
        return self._local_resumes

    def limit_resumes(self):
        """The local limit-resume store with every other host's store from its snapshot merged
        in (their entries name their own agents); None when the local one is unknown."""
        return merge_limit_resumes(self.local_limit_resumes(), self.remotes())

    def plugin_evidence(self):
        """This host's pull request watch and crash recovery records reduced to owner/auto flags
        (TUC-1252), read once per run: {"prWatch", "crashes"}, each None when its file is missing,
        unreadable or malformed."""
        if self._plugin_evidence is None:
            found = {}
            for name, path, normalize in (("prWatch", PR_WATCH, normalize_pr_watch),
                                          ("crashes", CRASHES, normalize_crashes)):
                try:
                    with open(path) as f:
                        found[name] = normalize(json.load(f))
                except (OSError, ValueError):
                    found[name] = None
            self._plugin_evidence = found
        return dict(self._plugin_evidence)

    def project_records(self):
        """One file observation shared by owner alerts and usage-limit reporting."""
        if not self._projects_loaded:
            self._projects_loaded = True
            try:
                with open(PROJECTS) as f:
                    self._projects_data = json.load(f)
            except FileNotFoundError:
                self._projects_data = {}
            except (OSError, ValueError) as exc:
                self._projects_problem = error_category(exc)
        return self._projects_data

    def project_planners(self):
        """This host's durable planner failures, independent of agents and Linear notices.
        Missing local state means no projects; unreadable state means UNKNOWN."""
        # Standalone owner-status reads remain fresh. Once recovery is normalized, both
        # consumers use that run's frozen observation (HostIO is created per digest run).
        if not self._local_planner_loaded:
            self._projects_loaded = False
            self._projects_data = None
            self._projects_problem = None
        try:
            records = self.project_records()
            if self._projects_problem:
                return {"ok": False, "category": self._projects_problem}
            return {"ok": True, "failures": project_planner_failures(records)}
        except (OSError, ValueError, TypeError) as exc:
            return {"ok": False, "category": error_category(exc)}

    def planner_sources(self):
        """Each host has its own source outcome. An old peer without projectPlanners is
        UNKNOWN, never an empty read; a failed SSH read keeps that host's alerts stale."""
        sources = {HOST_NAME: self.project_planners()}
        for snapshot in self.remotes():
            sources[snapshot["_host"]] = snapshot.get("projectPlanners")
        for target in self.remote_targets():
            sources.setdefault(target, {"ok": False, "category": self._unreachable.get(target, "unreadable response")})
        return sources

    def planning_sessions(self, now):
        """This host's planning sessions without Plannotator's planning instructions, as a source
        outcome: an unreadable sessions folder is UNKNOWN, never an empty read."""
        try:
            return {"ok": True, "sessions": planning_sessions(OMP_SESSIONS, now)}
        except Exception as exc:
            return {"ok": False, "category": error_category(exc)}

    def planning_smoke(self):
        """This host's planning smoke result (`smoke` None: not run here yet). An unreadable or
        malformed file is UNKNOWN, never a passed check."""
        try:
            return {"ok": True, "smoke": read_planning_smoke(PLANNING_SMOKE)}
        except (ValueError, TypeError):
            return {"ok": False, "category": "unreadable response"}
        except OSError as exc:
            return {"ok": False, "category": error_category(exc)}

    def planning_sources(self, now):
        """{host: {unit: source}} for the planning units of this host and every remote. An older
        remote without the snapshot fields gives None (not read); an unreachable one its category."""
        sources = {HOST_NAME: {"planning_sessions": self.planning_sessions(now), "planning_smoke": self.planning_smoke()}}
        for snapshot in self.remotes():
            sources[snapshot["_host"]] = {"planning_sessions": snapshot.get("planningSessions"),
                                          "planning_smoke": snapshot.get("planningSmoke")}
        for target in self.remote_targets():
            down = {"ok": False, "category": self._unreachable.get(target, "unreadable response")}
            sources.setdefault(target, {unit: down for unit in PLANNING_UNITS})
        return sources

    def responsibility(self, now):
        """This host's responsibility check (TUC-1290) as a source outcome: a missing file is
        "not checked here yet" (no items, unit read), a malformed one is UNKNOWN. The check is
        reduced to the fields the digest renders before it can leave the host in a snapshot."""
        try:
            with open(RESPONSIBILITY) as f:
                data = json.load(f)
        except FileNotFoundError:
            return {"ok": True, "check": None}
        except (OSError, ValueError):
            return {"ok": False, "category": "unreadable response"}
        try:
            return {"ok": True, "check": parse_responsibility(data)}
        except (ValueError, TypeError):
            return {"ok": False, "category": "unreadable response"}

    def responsibility_sources(self, now):
        """{host: source} for the responsibility check of this host and every remote. An older
        remote without the snapshot field gives None (not read); an unreachable one its category.
        Freshness is judged where the check is read, against that run's clock."""
        sources = {HOST_NAME: self.responsibility(now)}
        for snapshot in self.remotes():
            sources[snapshot["_host"]] = responsibility_remote(snapshot.get("ticketResponsibility"))
        for target in self.remote_targets():
            sources.setdefault(target, {"ok": False, "category": self._unreachable.get(target, "unreadable response")})
        return sources

    def evidence(self):
        """Per host ("" this one, else its SSH target) the owner/auto flags of the linear-tickets
        plugin's pull request watch and crash recovery, its limit-resume store and its planner
        recovery, as they are now. Another host's come from its snapshot (`pluginEvidence`,
        `limitResumes`, `plannerRecovery`); a host that could not be read, or an older one
        without the fields, gives None (unknown). History lines keep only owner/auto flags."""
        local = parse_plugin_evidence({"version": PLUGIN_EVIDENCE_VERSION, **self.plugin_evidence()})
        found = {"prWatch": {"": local["prWatch"]}, "crashes": {"": local["crashes"]},
                 "limitResumes": {"": self.local_limit_resumes()}}
        snapshots = {snapshot["_host"]: snapshot for snapshot in self.remotes()}
        for target in self.remote_targets():
            snapshot = snapshots.get(target, {})
            plugin = parse_plugin_evidence(snapshot.get("pluginEvidence"))
            found["prWatch"][target], found["crashes"][target] = plugin["prWatch"], plugin["crashes"]
            found["limitResumes"][target] = parse_resume_snapshot(snapshot.get("limitResumes"))
        found["plannerRecovery"] = self.planner_recovery(time.time())
        return found

    def linear_usage(self):
        """The plugin's own Linear API usage per UTC hour (TUC-1291). Raises (FileNotFoundError,
        UsageUnreadable) when the file is missing or malformed: `collect` reports the unit
        `linear_budget` as not read and the run goes on with that unit's previous items."""
        return load_linear_usage(LINEAR_USAGE)

    def local_planner_recovery(self, now):
        if not self._local_planner_loaded:
            self._local_planner_loaded = True
            self._local_planner = parse_planner_recovery(self.project_records(), now)
        return self._local_planner

    def planner_recovery(self, now):
        if self._planner_sources is None:
            snapshots = {snapshot["_host"]: snapshot for snapshot in self.remotes()}
            self._planner_sources = {"": self.local_planner_recovery(now)}
            for target in self.remote_targets():
                self._planner_sources[target] = parse_planner_snapshot(snapshots.get(target, {}).get("plannerRecovery"), now)
        return self._planner_sources


    def snapshot(self):
        """Independent planner and responsibility evidence survives failed agent/permission RPCs
        on this host."""
        snapshot = {"projectPlanners": self.project_planners(),
                    "planningSessions": self.planning_sessions(time.time()), "planningSmoke": self.planning_smoke(),
                    "ticketResponsibility": self.responsibility(time.time()),
                    "agents": [], "metas": {}, "permissions": {}, "reviews": {},
                    "errorLines": {}, "limitResumes": None}
        try:
            agents, metas = self.agents()
            live_ids = {a["id"] for a in agents if a.get("status") != "closed"}
            snapshot.update({"agents": agents, "metas": metas, "permissions": self.permissions(),
                             "reviews": self.open_reviews(live_ids),
                             "errorLines": {a["id"]: self.error_line(a["id"]) for a in agents if a.get("status") == "error"}})
            snapshot["agentSource"] = {"ok": True}
        except Exception as exc:
            snapshot.update({"agents": [], "metas": {}, "permissions": {}, "reviews": {},
                             "errorLines": {}, "agentSource": {"ok": False, "category": error_category(exc)}})
        resumes = self.limit_resumes()
        if resumes is not None:
            snapshot["limitResumes"] = {"pending": resumes["pending"], "started": sorted(resumes["started"])}
        snapshot["pluginEvidence"] = {"version": PLUGIN_EVIDENCE_VERSION, **self.plugin_evidence()}
        snapshot["plannerRecovery"] = self.local_planner_recovery(time.time()) if snapshot["agentSource"]["ok"] else None
        snapshot["source"] = snapshot_source()
        return snapshot

    def key(self):
        if self._key is None:
            self._key = owner_key()
        return self._key

    def repo_digest(self):
        if not os.path.isdir(WORKTREE):
            run_cmd(["git", "-C", REPO, "fetch", "--quiet", "origin", "main"])
            run_cmd(["git", "-C", REPO, "worktree", "add", "--detach", WORKTREE, "origin/main"])
        elif self.sync_repo:
            # The data comes from live APIs; a failed fetch only means the script itself may be
            # an hour behind, so the run goes on with the worktree it has (2026-10-01 15:05: a
            # fetch hung past its timeout and the whole repository part went unread).
            try:
                run_cmd(["git", "-C", REPO, "fetch", "--quiet", "origin", "main"])
                run_cmd(["git", "-C", WORKTREE, "checkout", "--quiet", "--detach", "origin/main"])
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                log(f"WARN worktree not updated ({error_category(exc)}); running the script it has")
        # stdout goes to a file, not a pipe: ops-digest.mjs calls process.exit() right after
        # writing its JSON, and node drops what a pipe has not taken yet (on Linux after 64 KB;
        # the JSON is ~165 KB since 2026-10-06, so every run on server087 read a cut line).
        with tempfile.TemporaryFile(mode="w+") as stdout:
            subprocess.run(["node", "tools/ci/ops-digest.mjs", "--json"], stdout=stdout, stderr=subprocess.PIPE,
                           text=True, timeout=REPO_SCRIPT_S, cwd=WORKTREE, check=True)
            stdout.seek(0)
            out = stdout.read()
        return json.loads(out.strip().splitlines()[-1])

    def agents(self):
        agents = json.loads(run_cmd([PASEO, "ls", "-g", "--json"]) or "[]")
        metas = {}
        live = {a["id"] for a in agents}
        for path in glob.glob(f"{HOME}/agents/*/*.json"):
            agent_id = os.path.basename(path)[:-5]
            if agent_id not in live:
                continue
            try:
                with open(path) as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                continue
            handle = (meta.get("persistence") or {}).get("nativeHandle")
            if handle and os.path.exists(handle):
                meta["_sessionMtime"] = os.path.getmtime(handle)
            metas[agent_id] = meta
        for snapshot in self.remotes():
            agents += snapshot["agents"]
            metas.update(snapshot["metas"])
        return agents, metas

    def dispatch_workflow(self, workflow):
        run_cmd(["gh", "workflow", "run", workflow, "--ref", "main", "-R", GITHUB_REPO])

    def error_line(self, agent_id):
        for snapshot in self.remotes():
            if agent_id in snapshot["errorLines"]:
                return snapshot["errorLines"][agent_id]
        try:
            out = run_cmd([PASEO, "logs", agent_id, "--tail", "1", "--filter", "text"])
        except Exception:
            return None
        return out.strip().splitlines()[-1] if out.strip() else ""

    def permissions(self):
        perms = {}
        for p in json.loads(run_cmd([PASEO, "permit", "ls", "--json"]) or "[]"):
            perms.setdefault(p["agentId"], []).append(p)
        for snapshot in self.remotes():
            for agent_id, found in snapshot["permissions"].items():
                perms.setdefault(agent_id, []).extend(found)
        return perms

    def open_reviews(self, live_ids):
        found = {agent_id: review for snapshot in self.remotes()
                 for agent_id, review in snapshot["reviews"].items() if agent_id in live_ids}
        try:
            with open(REVIEWS) as f:
                reviews = json.load(f)
        except (OSError, ValueError):
            return found
        for url, review in reviews.items():
            agent_id = review.get("agentId")
            if agent_id not in live_ids:
                continue
            try:
                with urllib.request.urlopen(f"{url}/api/plan", timeout=PROBE_S) as resp:
                    if resp.status == 200:
                        found[agent_id] = review
            except Exception:
                continue
        return found

    def teams(self):
        data = linear_call(self.key(), "{ teams(first: 250) { nodes { key } } }")
        return {t["key"] for t in data["teams"]["nodes"]}

    def ticket_states(self, identifiers):
        states = {}
        by_team = {}
        for ident in identifiers:
            team, number = ident.rsplit("-", 1)
            by_team.setdefault(team, []).append(float(number))
        query = """query($team: String!, $numbers: [Float!]) {
          issues(first: 250, filter: { team: { key: { eq: $team } }, number: { in: $numbers } }) {
            nodes { identifier state { type } } } }"""
        for team, numbers in by_team.items():
            for start in range(0, len(numbers), 200):
                data = linear_call(self.key(), query, {"team": team, "numbers": numbers[start:start + 200]})
                for node in data["issues"]["nodes"]:
                    states[node["identifier"]] = node["state"]["type"]
        return states

    def running_locks(self):
        label = "paseo"
        try:
            with open(PLUGIN_SETTINGS) as f:
                label = (json.load(f).get("dispatch") or {}).get("label") or label
        except (OSError, ValueError):
            pass
        query = """query($label: String!) { issues(first: 250, filter: {
          labels: { name: { eq: $label } }, state: { type: { nin: ["completed", "canceled"] } } }) {
          nodes { identifier } } }"""
        data = linear_call(self.key(), query, {"label": f"{label}-running"})
        return {n["identifier"] for n in data["issues"]["nodes"]}

    def decision_candidates(self):
        """Open TUC "Decision candidates" tickets with their comments (TUC-748)."""
        query = """{ issues(first: 250, filter: { team: { key: { eq: "TUC" } },
          description: { contains: "decision-candidates " },
          state: { type: { nin: ["completed", "canceled", "duplicate"] } } }) {
          nodes { identifier url title description comments(first: 250) { nodes { body } } } } }"""
        return linear_call(self.key(), query)["issues"]["nodes"]

    def planning_misses(self, since_iso):
        """Issues carrying a planning-miss label and updated since `since_iso`, with the label
        history each label's week comes from (TUC-749). Workspace-wide: the labels are workspace
        labels, so no team filter; archived issues count too. Paged 50 issues at a time, up to
        MISS_ISSUE_PAGES; an issue whose history has more pages is read further through
        `issue(id)` up to MISS_HISTORY_PAGES pages. `complete` says whether the issue cap was
        hit; `historyComplete` on an issue says whether its history was read whole."""
        query = """query($labels: [String!]!, $since: DateTimeOrDuration!, $after: String) {
          issues(first: 50, after: $after, includeArchived: true,
                 filter: { labels: { name: { in: $labels } }, updatedAt: { gte: $since } }) {
            nodes { id identifier createdAt labels { nodes { name } }
              history(first: 50) { nodes { createdAt addedLabels { name } }
                pageInfo { hasNextPage endCursor } } }
            pageInfo { hasNextPage endCursor } } }"""
        history_query = """query($id: String!, $after: String) {
          issue(id: $id) { history(first: 50, after: $after) {
            nodes { createdAt addedLabels { name } } pageInfo { hasNextPage endCursor } } } }"""
        found, after, more = [], None, False
        for _ in range(MISS_ISSUE_PAGES):
            page = linear_call(self.key(), query, {"labels": list(MISS_LABELS), "since": since_iso,
                                                   "after": after})["issues"]
            for node in page["nodes"]:
                history = node["history"]
                nodes = [{"createdAt": entry["createdAt"],
                          "addedLabels": [label["name"] for label in entry.get("addedLabels") or []]}
                         for entry in history["nodes"]]
                info = history.get("pageInfo") or {}
                more_history, cursor, pages = bool(info.get("hasNextPage")), info.get("endCursor"), 1
                while more_history and pages < MISS_HISTORY_PAGES:
                    further = linear_call(self.key(), history_query,
                                          {"id": node["id"], "after": cursor})["issue"]["history"]
                    nodes += [{"createdAt": entry["createdAt"],
                               "addedLabels": [label["name"] for label in entry.get("addedLabels") or []]}
                              for entry in further["nodes"]]
                    info = further.get("pageInfo") or {}
                    more_history, cursor = bool(info.get("hasNextPage")), info.get("endCursor")
                    pages += 1
                found.append({"id": node["id"], "identifier": node["identifier"],
                              "createdAt": node["createdAt"],
                              "labels": [label["name"] for label in node["labels"]["nodes"]],
                              "history": nodes, "historyComplete": not more_history})
            info = page.get("pageInfo") or {}
            more = bool(info.get("hasNextPage"))
            if not more:
                break
            after = info.get("endCursor")
        return {"issues": found, "complete": not more}

    def owner_url(self):
        return linear_call(self.key(), "{ viewer { url } }")["viewer"]["url"]

    def publish(self, document, content):
        """Create or rewrite the document; returns {id, url, documentContentId}."""
        fields = "id url documentContentId"
        if document:
            try:
                data = linear_call(self.key(), f"""mutation($id: String!, $input: DocumentUpdateInput!) {{
                  documentUpdate(id: $id, input: $input) {{ success document {{ {fields} }} }} }}""",
                                   {"id": document["id"], "input": {"content": content}})
                if data["documentUpdate"]["success"]:
                    return data["documentUpdate"]["document"]
            except LinearError as exc:
                if not re.search(r"not found|entity", str(exc), re.I):
                    raise
        data = linear_call(self.key(), f"""mutation($input: DocumentCreateInput!) {{
          documentCreate(input: $input) {{ success document {{ {fields} }} }} }}""",
                           {"input": {"title": TITLE, "projectId": PROJECT_ID, "content": content}})
        if not data["documentCreate"]["success"]:
            raise LinearError("document not created")
        return data["documentCreate"]["document"]

    def comment(self, auth, document, body):
        data = linear_call(auth, """mutation($input: CommentCreateInput!) {
          commentCreate(input: $input) { success comment { id } } }""",
                           {"input": {"documentContentId": document["documentContentId"], "body": body}})
        if not data["commentCreate"]["success"]:
            raise LinearError("comment not created")

    def desktop(self, text):
        if not shutil.which("osascript"):
            log(f"WARN no desktop on {HOST_NAME}: {text}")
            return
        subprocess.run(["osascript", "-e", f'display notification "{text}" with title "Ops digest" sound name "Basso"'],
                       capture_output=True, timeout=SUBPROCESS_S)

    def app_auth(self, now):
        return app_auth(now)


# ---------------------------------------------------------------------------- state file

def load_state(path):
    try:
        with open(path) as f:
            return {**empty_state(), **json.load(f)}
    except FileNotFoundError:
        return empty_state()


def save_state(state, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".state-")
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def load_trend(path):
    """trend.json as the weekly review wrote it; None when missing, unreadable or malformed."""
    try:
        with open(path) as f:
            trend = json.load(f)
        trend_lines(trend)  # a trend that cannot be rendered counts as unreadable
        return trend
    except FileNotFoundError:
        return None
    except Exception as exc:
        log(f"WARN trend.json unreadable ({error_category(exc)})")
        return None


# ---------------------------------------------------------------------------- history files

def utc_month(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m")


def encode_line(line_):
    return (json.dumps(line_, separators=(",", ":"), sort_keys=True) + "\n").encode()


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_back(f, size, n):
    """The last n bytes (all when the file is smaller) of the binary file f of `size` bytes."""
    start = max(0, size - n)
    f.seek(start)
    return f.read(size - start)


def written_already(f, size, encoded):
    """How many of the lines `encoded` (in order, from the first) the file already ends with:
    an append that went through while its outbox was not emptied afterwards."""
    if not size or not encoded:
        return 0
    tail = read_back(f, size, sum(map(len, encoded)) + 1)
    whole = len(tail) == size
    last_start = tail.rfind(b"\n", 0, len(tail) - 1) + 1
    if last_start == 0 and not whole:
        return 0  # the file's last line is longer than everything to write
    last = tail[last_start:]
    for k in range(len(encoded), 0, -1):
        if encoded[k - 1] != last:
            continue
        joined = b"".join(encoded[:k])
        before = len(tail) - len(joined)
        if tail.endswith(joined) and (tail[before - 1:before] == b"\n" if before > 0 else whole):
            return k
    return 0


def append_history(path, encoded):
    """Appends the encoded lines exactly once, fsynced. A torn last line (an interrupted append;
    its record is still in the outbox) is cut off first; lines the file already ends with are
    not written again."""
    with open(path, "a+b") as f:
        size = f.seek(0, os.SEEK_END)
        if size and read_back(f, size, 1) != b"\n":
            end = size
            while end > 0:
                start = max(0, end - 65536)
                f.seek(start)
                found = f.read(end - start).rfind(b"\n")
                if found >= 0:
                    end = start + found + 1
                    break
                end = start
            f.truncate(end)
            size = end
        f.write(b"".join(encoded[written_already(f, size, encoded):]))
        f.flush()
        os.fsync(f.fileno())


def rotate_history(history_dir, month):
    """When history.jsonl starts before `month`, each of its lines is appended to the file of its
    own month (history-YYYY-MM.jsonl, never overwritten); history.jsonl is removed only after
    that. A torn last line is left out: its record is still in the outbox."""
    path = os.path.join(history_dir, HISTORY)
    try:
        with open(path, "rb") as f:
            raw = f.read().split(b"\n")[:-1]
    except FileNotFoundError:
        return
    months = []
    for r in raw:
        try:
            months.append(str(json.loads(r)["t"])[:7])
        except (ValueError, KeyError, TypeError):
            months.append(months[-1] if months else None)  # stays with the line before it
    known = next((m for m in months if m), None)
    if known is None or known >= month:
        return
    targets = {}
    for r, m in zip(raw, months):
        targets.setdefault(m or known, []).append(r + b"\n")
    for m, encoded in targets.items():
        append_history(os.path.join(history_dir, f"history-{m}.jsonl"), encoded)
    os.remove(path)
    fsync_dir(history_dir)


def flush_history(state, history_dir, now):
    """Appends every outbox line to its month's history file (history.jsonl for the month of
    `now`, history-YYYY-MM.jsonl for earlier ones), then empties the outbox. Raises when a
    file cannot be written; the outbox is then kept for the next run."""
    outbox = state.get("historyOutbox") or []
    if not outbox:
        return
    month = utc_month(now)
    os.makedirs(history_dir, exist_ok=True)
    rotate_history(history_dir, month)
    targets = {}
    for run_ in outbox:
        for line_ in run_:
            m = str(line_["t"])[:7]
            name = HISTORY if m == month else f"history-{m}.jsonl"
            targets.setdefault(os.path.join(history_dir, name), []).append(encode_line(line_))
    for path, encoded in targets.items():
        append_history(path, encoded)
    fsync_dir(history_dir)
    state["historyOutbox"] = []


def backfill_history(state_path, history_dir, lock_path, now):
    """One-off migration (--backfill-history): history-backfill.jsonl from the state's items,
    pending and cleared entries, after copying state.json to state.json.bak-<date>-backfill.
    state.json is never written. Returns an exit code (75: the lock is held, 1: refused)."""
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    lock = open(lock_path, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("ops digest: another run holds the lock; try again in a minute", file=sys.stderr)
        lock.close()
        return 75
    try:
        target = os.path.join(history_dir, HISTORY_BACKFILL)
        if os.path.exists(target):
            print(f"ops digest: {target} exists; the backfill ran already", file=sys.stderr)
            return 1
        try:
            with open(state_path) as f:
                state = json.load(f)
        except (OSError, ValueError) as exc:
            print(f"ops digest: {state_path} not readable ({error_category(exc)})", file=sys.stderr)
            return 1
        shutil.copy2(state_path, f"{state_path}.bak-{datetime.fromtimestamp(now, timezone.utc):%Y%m%d}-backfill")
        lines = backfill_events(state, HOST_NAME)
        os.makedirs(history_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=history_dir, prefix=".history-backfill-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(b"".join(encode_line(line_) for line_ in lines))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        except BaseException:
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass
            raise
        fsync_dir(history_dir)
        print(f"ops digest: wrote {len(lines)} lines to {target}")
        return 0
    finally:
        lock.close()


# ---------------------------------------------------------------------------- one run

def collect(io, now, started):
    """All items and unit outcomes of one run. Every unit attempted is listed, read or not (the
    history's run line counts on it). Also the decisions, the planning misses, the linear usage
    and the responsibility checks of this run (the latter only for the sections that render from
    them)."""
    items, units = [], []
    try:
        digest = io.repo_digest()
        items += digest["items"]
        units += digest["units"]
        units.append({"unit": "repo", "ok": True})
    except Exception as exc:
        units.append({"unit": "repo", "ok": False, "category": error_category(exc)})
    for host, source in io.planner_sources().items():
        unit = "planners" if host == HOST_NAME else f"planners@{host}"
        try:
            items += project_planner_items(source, host)
            units.append({"unit": unit, "ok": True})
        except Exception as exc:
            units.append({"unit": unit, "ok": False, "category": source_category(source, exc)})
    readers = {"planning_sessions": planning_session_items, "planning_smoke": planning_smoke_items}
    for host, sources in io.planning_sources(now).items():
        for name, source in sources.items():
            unit = name if host == HOST_NAME else f"{name}@{host}"
            try:
                items += readers[name](source, host)
                units.append({"unit": unit, "ok": True})
            except Exception as exc:
                units.append({"unit": unit, "ok": False, "category": "not in host snapshot" if source is None
                              else source_category(source, exc)})
    try:
        planners = io.planner_recovery(now)
    except Exception:
        planners = {"": None, **{target: None for target in io.remote_targets()}}
    for host, data in planners.items():
        units.append({"unit": "planner_recovery" + (f"@{host}" if host else ""), "ok": data is not None,
                      **({"category": "planner data not read"} if data is None else {})})
    items += planner_items(planners, now)
    agents, metas = [], {}
    try:
        agents, metas = io.agents()
        permissions = io.permissions()
        live_ids = {a["id"] for a in agents if a.get("status") != "closed"}
        reviews = io.open_reviews(live_ids)
        error_lines = {a["id"]: io.error_line(a["id"]) for a in agents if a.get("status") == "error"}
        agents_ok = True
    except Exception as exc:
        units.append({"unit": "agents", "ok": False, "category": error_category(exc)})
        units.append({"unit": "silent", "ok": False, "category": "agents not read"})
        units.append({"unit": "locks", "ok": False, "category": "agents not read"})
        for target in io.remote_targets():
            units.append({"unit": f"agents@{target}", "ok": False, "category": "agents not read"})
            units.append({"unit": f"silent@{target}", "ok": False, "category": "agents not read"})
        agents_ok = False
    teams = None
    if agents_ok:
        units.append({"unit": "agents", "ok": True})
        states = None
        try:
            teams = io.teams()
            idents = set()
            for agent in agents:
                idents |= tickets_of(agent, metas.get(agent["id"], {}), teams)
            states = io.ticket_states(idents)
            units.append({"unit": "silent", "ok": True})
        except Exception as exc:
            units.append({"unit": "silent", "ok": False, "category": error_category(exc)})
        items += agent_items(agents, metas, now=now, error_lines=error_lines, permissions=permissions,
                             open_reviews=reviews, teams=teams or {"TUC"}, ticket_states=states,
                             limit_resumes=io.limit_resumes(), planner_recovery=planners)
        silent = units[-1]
        down = io.unreachable_hosts()
        for host, category in sorted(down.items()):
            units.append({"unit": f"agents@{host}", "ok": False, "category": category})
            units.append({"unit": f"silent@{host}", "ok": False, "category": category})
        for target in io.remote_targets():
            if target not in down:
                units.append({"unit": f"agents@{target}", "ok": True})
                units.append({**silent, "unit": f"silent@{target}"})
        try:
            if teams is None:
                raise LinearError("teams not read")
            if down:
                # Without every host's agents a held ticket would look orphaned.
                units.append({"unit": "locks", "ok": False, "category": "a host was not read"})
            else:
                items += lock_items(io.running_locks(), agents, metas, teams)
                units.append({"unit": "locks", "ok": True})
        except Exception as exc:
            units.append({"unit": "locks", "ok": False, "category": error_category(exc)})
    decisions = None
    try:
        decisions = decision_candidates(io.decision_candidates())
        units.append({"unit": "decision_candidates", "ok": True})
    except Exception as exc:
        units.append({"unit": "decision_candidates", "ok": False, "category": error_category(exc)})
    misses = None
    try:
        misses = planning_misses(io.planning_misses(misses_since(now)), now)
        units.append({"unit": "planning_misses", "ok": True})
    except Exception as exc:
        units.append({"unit": "planning_misses", "ok": False, "category": error_category(exc)})
    usage = None
    try:
        usage = io.linear_usage()
        units.append({"unit": "linear_budget", "ok": True})
    except Exception as exc:
        units.append({"unit": "linear_budget", "ok": False, "category": error_category(exc)})
    items += budget_items(usage, now)
    responsibility = {}
    for host, source in io.responsibility_sources(now).items():
        unit = "responsibility" if host == HOST_NAME else f"responsibility@{host}"
        try:
            found, unknown = responsibility_check(source, host, now)
            items += found
            responsibility[host] = unknown
            units.append({"unit": unit, "ok": True})
        except Exception as exc:
            units.append({"unit": unit, "ok": False,
                          "category": "not in host snapshot" if source is None
                          else "stale check" if isinstance(exc, ResponsibilityUnreadable)
                          else source_category(source, exc)})
    if time.monotonic() - started > RUN_BUDGET_S:
        raise TimeoutError("run budget exceeded")
    # Repository items name their ticket; the note says which agent works on it.
    agent_notes = {}
    for agent in agents:
        meta = metas.get(agent["id"], {})
        if is_subagent(meta):
            continue
        last = max(filter(None, [parse_iso(meta.get("lastActivityAt")), meta.get("_sessionMtime")]), default=None)
        for ticket in sorted(tickets_of(agent, meta, teams or {"TUC"})):
            note = f"agent {agent['id'][:7]} {agent.get('status')}" + (f", active {age_text(now - last)} ago" if last else "")
            agent_notes.setdefault(ticket, note)
    return items, units, agent_notes, decisions, misses, usage, responsibility


def dispatch_workflows(io):
    """Starts the workflows GitHub schedules too rarely; a failed start is only logged."""
    for workflow in DISPATCH_WORKFLOWS:
        try:
            io.dispatch_workflow(workflow)
            log(f"dispatched {workflow}")
        except Exception as exc:
            log(f"WARN {workflow} not dispatched ({error_category(exc)})")


def run(io, *, now, mode="publish", state_path=STATE, lock_path=LOCK, started=None, history_dir=DIR,
        trend_path=TREND):
    """One digest run. mode: publish | print | dry-run. Returns an exit code. Only publish
    writes history (into `history_dir`); `trend_path` is the weekly review's trend.json."""
    started = started if started is not None else time.monotonic()
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    lock = open(lock_path, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("skip: another run holds the lock")
        if mode != "publish":
            print("ops digest: another run holds the lock; try again in a minute", file=sys.stderr)
        lock.close()
        return 75
    try:
        state = load_state(state_path)
        if mode == "publish":
            dispatch_workflows(io)
        items, units, agent_notes, decisions, misses, usage, responsibility = collect(io, now, started)
        failed = {u["unit"] for u in units if not u.get("ok")}
        merged, new_keys = merge_run(state, items, failed, now)
        merged = merge_decisions(merged, decisions, now)
        merged = merge_misses(merged, misses, now)
        content = render(merged, units, now, new_keys=new_keys, agent_notes=agent_notes,
                         notify_failed=bool(merged.get("notifyFailedAt")), trend=load_trend(trend_path),
                         budget=usage, responsibility=responsibility)
        if mode == "print":
            print(content)
            return 0
        if mode == "dry-run":
            log(f"DRY RUN: {len(merged['items'])} items, {len(new_keys)} new, {len(merged['pending'])} pending, "
                f"window={'open' if in_window(now) else 'closed'}, failed units={sorted(failed)}")
            return 0
        # This run's history lines wait in the outbox, saved with the observations, until written.
        events = history_events(state["items"], merged, units, now, host=HOST_NAME,
                                read_hosts=hosts_read(units, HOST_NAME), evidence=io.evidence())
        merged["historyOutbox"] = cap_outbox(list(merged.get("historyOutbox") or []) + [events])
        save_state(merged, state_path)  # observations are durable before anything is published
        try:
            flush_history(merged, history_dir, now)
            save_state(merged, state_path)
        except Exception as exc:
            log(f"WARN history not written ({error_category(exc)})")  # the outbox keeps it for the next run
        try:
            merged["document"] = io.publish(merged.get("document"), content)
            merged["publishedAt"] = now
            save_state(merged, state_path)
        except Exception as exc:
            log(f"ERROR publish failed ({error_category(exc)}); state kept, next run retries")
            return 1
        if merged["pending"] and in_window(now):
            deliver(io, merged, now, state_path)
        log(f"ok: {len(merged['items'])} items, {len(new_keys)} new, {len(merged['pending'])} pending, "
            f"failed units={sorted(failed)}")
        return 0
    finally:
        lock.close()


def deliver(io, state, now, state_path):
    auth = io.app_auth(now)
    try:
        if auth is None:
            raise LinearError("app token unusable")
        if not state.get("ownerUrl"):
            state["ownerUrl"] = io.owner_url()
        io.comment(auth, state["document"], notification_body(state, state["ownerUrl"], state["document"].get("url"), now))
        # A sent item marked `once` is remembered even after it clears, so a recurrence is never
        # announced again (only a comment that went out counts; a failed one leaves it pending).
        notified = state.setdefault("notifiedOnce", {})
        for key, entry in state["pending"].items():
            if entry["payload"].get("once") and key not in notified:
                notified[key] = now
        state["pending"] = {}
        state["desktopNotified"] = None
        state["notifyFailedAt"] = None
    except Exception as exc:
        log(f"WARN notification failed ({error_category(exc)}); {len(state['pending'])} items stay pending")
        state["notifyFailedAt"] = now
        signature = pending_signature(state)
        if state.get("desktopNotified") != signature:
            io.desktop(f"{len(state['pending'])} new ops items; Linear notification failed")
            state["desktopNotified"] = signature
    save_state(state, state_path)


def main(argv):
    if "--agents-json" in argv:
        # Read by another host's digest (REMOTES): this host's agents only, nothing published.
        print(json.dumps(HostIO(sync_repo=False, remotes=False).snapshot()))
        return 0
    now = time.time()
    if "--at" in argv:
        now = parse_iso(argv[argv.index("--at") + 1])
    if "--backfill-history" in argv:
        return backfill_history(STATE, DIR, LOCK, now)
    mode = "print" if "--print" in argv else "dry-run" if "--dry-run" in argv else "publish"
    # Only the scheduled run moves the digest worktree to the latest origin/main.
    return run(HostIO(sync_repo=mode == "publish"), now=now, mode=mode)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as e:  # launchd job: always leave a trace in our own log
        log(f"ERROR {type(e).__name__}: {error_category(e)}")
        sys.exit(1)
