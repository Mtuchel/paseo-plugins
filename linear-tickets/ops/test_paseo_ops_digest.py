#!/usr/bin/env python3
"""Tests for paseo-ops-digest.py (TUC-372): python3 -m unittest ~/.paseo/bin/test_paseo_ops_digest.py

Stdlib only: a fake clock, injected collectors and a fake Linear client in a temp state dir.
"""
import contextlib
import fcntl
import importlib.util
import json
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("ops_digest", os.path.join(HERE, "paseo-ops-digest.py"))
digest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(digest)
iso = digest.iso


def at(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


# Berlin is UTC+2 on these dates. 2026-09-30 is a Wednesday.
TUE_23_00 = at("2026-09-29T21:00:00Z")
WED_03_00 = at("2026-09-30T01:00:00Z")
WED_08_05 = at("2026-09-30T06:05:00Z")
WED_09_05 = at("2026-09-30T07:05:00Z")
WED_10_05 = at("2026-09-30T08:05:00Z")
WED_11_05 = at("2026-09-30T09:05:00Z")


def deploy_item(service, env="production", deployment="d1"):
    return {"key": f"deploy:{env}/{service}:{deployment}:failed", "unit": f"deploy:{env}/{service}",
            "section": "deploys", "attention": True, "title": f"{env} {service}", "detail": "FAILED (5f4ee94fe)",
            "command": f"railway logs {deployment}"}


def pr_item(number, kind="check-failed"):
    return {"key": f"pr:{number}:{kind}", "unit": f"pulls/{number}", "section": "pulls", "attention": True,
            "title": f"#{number}", "detail": "failed: ci / Lint", "group": number}


def candidates_ticket(number, questions, comments=(), project="ERP", week="2026-W41"):
    body = "\n\n".join(f"## Q-{q} — proposal {q}\n\nWhy it is general." for q in questions)
    return {"identifier": f"TUC-{number}", "url": f"https://linear.app/tuchel/issue/TUC-{number}",
            "title": f"Decision candidates, week {week[-2:]}",
            "description": f"Marker: `decision-candidates {project} {week}`\n\n{body}",
            "comments": {"nodes": [{"body": c} for c in comments]}}


MISS_CREATED = "2026-02-10T10:00:00Z"  # months before the week a test tags


def miss_issue(number, labels, history=(), created=MISS_CREATED, history_complete=True):
    """One issue as HostIO.planning_misses returns it: the labels it carries now, and its
    `[when, added names]` history entries."""
    return {"id": f"issue-{number}", "identifier": f"TUC-{number}", "createdAt": created,
            "labels": list(labels),
            "history": [{"createdAt": when, "addedLabels": list(added)} for when, added in history],
            "historyComplete": history_complete}


def miss_read(issues, complete=True):
    return {"issues": list(issues), "complete": complete}


def graphql_page(nodes, next_cursor=None):
    return {"nodes": list(nodes), "pageInfo": {"hasNextPage": bool(next_cursor), "endCursor": next_cursor}}


def graphql_history(*entries):
    """GraphQL history nodes: `(when, added label names)` as `addedLabels { name }`."""
    return [{"createdAt": when, "addedLabels": [{"name": name} for name in names]} for when, names in entries]


def graphql_issue(number, history, labels=("missed-reach",), created=MISS_CREATED):
    return {"id": f"issue-{number}", "identifier": f"TUC-{number}", "createdAt": created,
            "labels": {"nodes": [{"name": name} for name in labels]}, "history": history}


class FakeGraphQL:
    """Paged Linear answers by `after` cursor: the issue pages, and one history page map per id."""

    def __init__(self, issue_pages, history_pages=None):
        self.issue_pages = issue_pages
        self.history_pages = history_pages or {}
        self.calls = []

    def __call__(self, auth, query, variables=None):
        variables = variables or {}
        self.calls.append((query, variables))
        if "issue(id:" in query:
            return {"issue": {"history": self.history_pages[variables["id"]][variables["after"]]}}
        return {"issues": self.issue_pages[variables["after"]]}


class FakeIO:
    def __init__(self):
        self.repo_items = []
        self.repo_units = [{"unit": "main", "ok": True}]
        self.repo_error = None
        self.agent_list = []
        self.metas = {}
        self.error_lines = {}
        self.perms = {}
        self.locks = set()
        self.states = {}
        self.publish_error = None
        self.comment_error = None
        self.auth = "Bearer app"
        self.published = []
        self.comments = []
        self.desktops = []
        self.dispatches = []
        self.dispatch_error = None
        self.candidates = []
        self.candidates_error = None
        self.misses = {"issues": [], "complete": True}
        self.misses_error = None
        self.misses_since = []
        self.unreachable = {}
        self.targets = []
        self.limit_resumes_data = {"pending": {}, "started": set()}
        self.evidence_data = {"prWatch": {"": None}, "crashes": {"": None},
                              "limitResumes": {"": {"pending": {}, "started": set()}}}
        self.usage_data = {"version": 1, "hours": {}}
        self.usage_error = None
        self.planner_sources_data = {digest.HOST_NAME: {"ok": True, "failures": []}}
        self.planner_recovery_sources = {"": {"version": 1, "pending": [], "completed": []}}
        self.planning_sources_data = {digest.HOST_NAME: {"planning_sessions": {"ok": True, "sessions": []},
                                                         "planning_smoke": {"ok": True, "smoke": None}}}
        self.responsibility_sources_data = {digest.HOST_NAME: {"ok": True, "check": None}}

    def dispatch_workflow(self, workflow):
        if workflow in (self.dispatch_error or ()):
            raise subprocess.CalledProcessError(1, ["gh"])
        self.dispatches.append(workflow)

    def repo_digest(self):
        if self.repo_error:
            raise self.repo_error
        return {"items": list(self.repo_items), "units": list(self.repo_units)}

    def agents(self):
        return self.agent_list, self.metas

    def unreachable_hosts(self):
        return dict(self.unreachable)

    def limit_resumes(self):
        return self.limit_resumes_data

    def planner_recovery(self, now):
        return {host: data for host, data in self.planner_recovery_sources.items()}

    def remote_targets(self):
        return list(self.targets)

    def evidence(self):
        found = dict(self.evidence_data)
        found["plannerRecovery"] = {host: data for host, data in self.planner_recovery_sources.items()}
        return found

    def planner_sources(self):
        return self.planner_sources_data

    def planning_sources(self, now):
        return {host: dict(sources) for host, sources in self.planning_sources_data.items()}

    def responsibility_sources(self, now):
        return dict(self.responsibility_sources_data)

    def permissions(self):
        return self.perms

    def open_reviews(self, live_ids):
        return {}

    def error_line(self, agent_id):
        return self.error_lines.get(agent_id)

    def teams(self):
        return {"TUC"}

    def ticket_states(self, identifiers):
        return {i: self.states.get(i, "started") for i in identifiers}

    def running_locks(self):
        return set(self.locks)

    def decision_candidates(self):
        if self.candidates_error:
            raise self.candidates_error
        return list(self.candidates)

    def planning_misses(self, since_iso):
        if self.misses_error:
            raise self.misses_error
        self.misses_since.append(since_iso)
        return self.misses

    def linear_usage(self):
        if self.usage_error:
            raise self.usage_error
        return self.usage_data

    def owner_url(self):
        return "https://linear.app/tuchel/profiles/mirko"

    def publish(self, document, content):
        if self.publish_error:
            raise self.publish_error
        self.published.append(content)
        return document or {"id": "doc1", "url": "https://linear.app/doc1", "documentContentId": "dc1"}

    def comment(self, auth, document, body):
        if self.comment_error:
            raise self.comment_error
        self.comments.append((auth, document["documentContentId"], body))

    def desktop(self, text):
        self.desktops.append(text)

    def app_auth(self, now):
        return self.auth


class RunCase(unittest.TestCase):
    """A temp dir holding the state, lock, log, history files and trend.json of each run."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "state.json")
        self.lock = os.path.join(self.tmp.name, "lock")
        self.history = os.path.join(self.tmp.name, "history")
        self.trend = os.path.join(self.tmp.name, "trend.json")
        self._log = digest.LOG
        digest.LOG = os.path.join(self.tmp.name, "ops-digest.log")
        self.io = FakeIO()

    def tearDown(self):
        digest.LOG = self._log
        self.tmp.cleanup()

    def run_at(self, now, mode="publish"):
        return digest.run(self.io, now=now, mode=mode, state_path=self.state, lock_path=self.lock,
                          history_dir=self.history, trend_path=self.trend)

    def saved(self):
        with open(self.state) as f:
            return json.load(f)


class DigestRunTest(RunCase):
    def test_scheduled_run_starts_both_workflows(self):
        self.assertEqual(self.run_at(WED_10_05), 0)
        self.assertEqual(self.io.dispatches, ["flaky-quarantine.yml", "main-security-scan.yml"])

    def test_a_failed_start_is_logged_and_does_not_skip_the_other_workflow(self):
        self.io.repo_items = [deploy_item("batch-service")]
        self.io.dispatch_error = ("flaky-quarantine.yml",)
        self.assertEqual(self.run_at(WED_10_05), 0)
        self.assertEqual(self.io.dispatches, ["main-security-scan.yml"])
        self.assertEqual(len(self.io.comments), 1)
        with open(digest.LOG) as f:
            log = f.read()
        self.assertIn("flaky-quarantine.yml not dispatched", log)
        self.assertIn("dispatched main-security-scan.yml", log)

    def test_print_and_dry_run_do_not_start_the_workflows(self):
        self.run_at(WED_10_05, mode="print")
        self.run_at(WED_10_05, mode="dry-run")
        self.assertEqual(self.io.dispatches, [])

    def test_unchanged_run_posts_no_second_comment(self):
        self.io.repo_items = [deploy_item("batch-service")]
        self.assertEqual(self.run_at(WED_10_05), 0)
        self.assertEqual(self.run_at(WED_11_05), 0)
        self.assertEqual(len(self.io.comments), 1)
        self.assertEqual(len(self.io.published), 2)
        auth, content_id, body = self.io.comments[0]
        self.assertEqual((auth, content_id), ("Bearer app", "dc1"))
        self.assertIn("https://linear.app/tuchel/profiles/mirko", body)
        self.assertIn("production batch-service", body)
        self.assertEqual(self.saved()["pending"], {})

    def test_failed_comment_keeps_items_pending_and_retries_next_run(self):
        self.io.repo_items = [deploy_item("batch-service")]
        self.io.comment_error = digest.LinearError("boom")
        self.run_at(WED_10_05)
        self.assertEqual(self.io.comments, [])
        self.assertEqual(list(self.saved()["pending"]), ["deploy:production/batch-service:d1:failed"])
        self.assertEqual(len(self.io.desktops), 1)
        self.run_at(WED_11_05)  # same pending set: no second desktop notification
        self.assertEqual(len(self.io.desktops), 1)
        self.assertIn("Notification pending", self.io.published[-1])
        self.io.comment_error = None
        self.run_at(at("2026-09-30T10:05:00Z"))
        self.assertEqual(len(self.io.comments), 1)
        self.assertIn("production batch-service", self.io.comments[0][2])
        self.assertEqual(self.saved()["pending"], {})

    def test_large_backlog_notification_stays_small_and_is_delivered(self):
        # 2026-10-05: 793 items piled up over a weekend; one comment with every item was too
        # large to post, so pending only grew (1241 items, a 216 KB body) and nothing arrived.
        self.io.repo_items = [pr_item(n, "draft") for n in range(1000, 1600)]
        self.run_at(TUE_23_00)
        self.io.repo_items = [pr_item(n, "draft") for n in range(1000, 1300)]
        self.run_at(WED_10_05)
        self.assertEqual(len(self.io.comments), 1)
        body = self.io.comments[0][2]
        self.assertLessEqual(len(body), digest.NOTIFY_MAX_CHARS)
        self.assertIn("Ops digest: 600 new", body)
        self.assertIn("300 / 300 — pulls: failed: ci / Lint", body)
        self.assertIn("#1299:", body)  # newest still open is listed
        self.assertNotIn("#1000:", body)
        self.assertEqual(self.saved()["pending"], {})

    def test_unreachable_remote_keeps_only_its_items_and_holds_lock_judgement(self):
        local_agent = {"id": "aaaaaaa111", "name": "TUC-301 work", "status": "error", "cwd": "/tmp"}
        mac_agent = {"id": "bbbbbbb222", "name": "TUC-302 work", "status": "error", "cwd": "/tmp", "_host": "mac"}
        self.io.agent_list = [local_agent, mac_agent]
        self.run_at(WED_10_05)
        self.assertEqual(set(self.saved()["items"]), {"agent-error:aaaaaaa111", "agent-error:bbbbbbb222"})
        # The Mac sleeps; the local agent recovered; a lock has no visible agent.
        self.io.agent_list = []
        self.io.unreachable = {"mac": "timeout"}
        self.io.locks = {"TUC-302"}
        self.run_at(WED_11_05)
        items = self.saved()["items"]
        self.assertEqual(set(items), {"agent-error:bbbbbbb222"})
        self.assertTrue(items["agent-error:bbbbbbb222"]["stale"])
        self.assertIn("agents@mac: timeout", self.io.published[-1])

    def test_unusable_app_token_falls_back_to_desktop_once(self):
        self.io.repo_items = [deploy_item("batch-service")]
        self.io.auth = None
        self.run_at(WED_10_05)
        self.run_at(WED_11_05)
        self.assertEqual(self.io.comments, [])
        self.assertEqual(len(self.io.desktops), 1)
        self.io.repo_items.append(deploy_item("core-web", "staging", "d2"))
        self.run_at(at("2026-09-30T10:05:00Z"))  # pending set changed: one more desktop hint
        self.assertEqual(len(self.io.desktops), 2)
        self.assertEqual(len(self.saved()["pending"]), 2)

    def test_item_seen_while_publishing_failed_is_still_delivered_after_it_cleared(self):
        self.io.repo_items = [deploy_item("batch-service")]
        self.io.publish_error = digest.LinearError("down")
        self.assertEqual(self.run_at(WED_09_05), 1)
        self.assertEqual(self.io.comments, [])
        self.assertIn("deploy:production/batch-service:d1:failed", self.saved()["pending"])
        self.io.publish_error = None
        self.io.repo_items = []
        self.assertEqual(self.run_at(WED_10_05), 0)
        self.assertEqual(len(self.io.comments), 1)
        body = self.io.comments[0][2]
        self.assertIn("(seen 09:05, cleared 10:05) production batch-service", body)
        self.assertIn("## Cleared since last update", self.io.published[-1])

    def test_overnight_item_is_reported_once_at_the_first_window_run(self):
        self.io.repo_items = [deploy_item("batch-service")]
        self.run_at(TUE_23_00)
        self.io.repo_items = []
        self.run_at(WED_03_00)
        self.assertEqual(self.io.comments, [])
        self.run_at(WED_08_05)
        self.assertEqual(len(self.io.comments), 1)
        self.assertIn("(seen 23:00, cleared 03:00)", self.io.comments[0][2])
        self.run_at(WED_09_05)
        self.assertEqual(len(self.io.comments), 1)

    def test_one_unreadable_service_keeps_its_item_and_others_refresh(self):
        self.io.repo_items = [deploy_item("batch-service"), deploy_item("core-web", "staging", "d2")]
        self.run_at(WED_10_05)
        self.io.repo_items = []
        self.io.repo_units = [{"unit": "deploy:production/batch-service", "ok": False, "category": "timeout"},
                              {"unit": "deploy:staging/core-web", "ok": True}]
        self.run_at(WED_11_05)
        state = self.saved()
        self.assertEqual(list(state["items"]), ["deploy:production/batch-service:d1:failed"])
        self.assertTrue(state["items"]["deploy:production/batch-service:d1:failed"]["stale"])
        doc = self.io.published[-1]
        self.assertIn("not refreshed since 10:05", doc)
        self.assertIn("deploy:production/batch-service: timeout (previous items kept)", doc)
        self.assertIn("## Cleared since last update", doc)
        self.assertIn("staging core-web", doc.split("## Cleared since last update")[1])

    def test_unread_pull_request_keeps_its_item_and_others_clear(self):
        self.io.repo_items = [pr_item(917), pr_item(918)]
        self.run_at(WED_10_05)
        self.io.repo_items = []
        self.io.repo_units = [{"unit": "pulls", "ok": True},
                              {"unit": "pulls/917", "ok": False, "category": "HTTP 502"}]
        self.run_at(WED_11_05)
        state = self.saved()
        self.assertEqual(list(state["items"]), ["pr:917:check-failed"])
        self.assertEqual([c["payload"]["key"] for c in state["cleared"]], ["pr:918:check-failed"])
        self.io.repo_units = [{"unit": "pulls", "ok": False, "category": "timeout"}]
        self.run_at(at("2026-09-30T10:05:00Z"))  # the whole PR list failed: #917 still kept
        self.assertTrue(self.saved()["items"]["pr:917:check-failed"]["stale"])

    def test_unreadable_repository_keeps_every_repository_item(self):
        self.io.repo_items = [deploy_item("batch-service")]
        self.run_at(WED_10_05)
        self.io.repo_error = TimeoutError()
        self.run_at(WED_11_05)
        state = self.saved()
        self.assertTrue(state["items"]["deploy:production/batch-service:d1:failed"]["stale"])
        self.assertIn("- repo: timeout (previous items kept)", self.io.published[-1])
        self.assertEqual(len(self.io.comments), 1)

    def test_agent_error_text_never_reaches_linear(self):
        agent = {"id": "abcdef1234567890", "name": "TUC-372: ops digest", "status": "error", "cwd": "/tmp"}
        self.io.agent_list = [agent]
        self.io.error_lines = {agent["id"]: "Error: 401 Unauthorized token=lin_api_SECRET123"}
        self.run_at(WED_10_05)
        published = self.io.published[-1] + self.io.comments[0][2]
        self.assertNotIn("SECRET123", published)
        self.assertIn("agent abcdef1 \"TUC-372: ops digest\" TUC-372: in error: other error", published)
        self.assertIn("`paseo logs abcdef1 --tail 5`", published)

    def test_silent_ticket_agent_and_orphaned_lock(self):
        agent = {"id": "1234567abc", "name": "TUC-300 work", "status": "idle", "cwd": "/tmp"}
        self.io.agent_list = [agent]
        self.io.metas = {agent["id"]: {"lastActivityAt": "2026-09-30T05:00:00Z"}}
        self.io.locks = {"TUC-300", "TUC-301"}
        self.run_at(WED_10_05)
        keys = set(self.saved()["items"])
        self.assertEqual(keys, {"agent-silent:1234567abc", "lock-orphan:TUC-301"})
        self.io.states = {"TUC-300": "completed"}
        self.io.locks = set()
        self.run_at(WED_11_05)
        self.assertEqual(self.saved()["items"], {})

    def test_print_and_dry_run_write_no_state(self):
        self.io.repo_items = [deploy_item("batch-service")]
        self.assertEqual(self.run_at(WED_10_05, mode="dry-run"), 0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.run_at(WED_10_05, mode="print"), 0)
        self.assertIn("**new** production batch-service: FAILED", out.getvalue())
        self.assertFalse(os.path.exists(self.state))
        self.assertEqual((self.io.published, self.io.comments), ([], []))

    def test_second_run_exits_while_the_lock_is_held(self):
        with open(self.lock, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.run_at(WED_10_05), 75)
        self.assertEqual(self.io.published, [])

    def test_decision_candidates_count_waiting_proposals_without_attention(self):
        self.io.candidates = [candidates_ticket(760, [1, 2, 3], ["**Q-2 answered** — approved: yes"])]
        self.run_at(WED_10_05)
        decisions = self.saved()["decisionCandidates"]
        self.assertEqual(decisions["waiting"], 2)
        self.assertFalse(decisions["stale"])
        self.assertIn("- Decision candidates waiting: 2 — [TUC-760](https://linear.app/tuchel/issue/TUC-760) (2)",
                      self.io.published[-1])
        self.assertEqual((self.saved()["pending"], self.io.comments, self.io.desktops), ({}, [], []))

    def test_decision_candidates_failed_read_keeps_previous_value(self):
        self.io.candidates = [candidates_ticket(760, [1, 2, 3], ["**Q-2 answered** — approved: yes"])]
        self.run_at(WED_10_05)
        self.io.candidates_error = digest.LinearError("down")
        self.run_at(WED_11_05)
        decisions = self.saved()["decisionCandidates"]
        self.assertEqual((decisions["waiting"], decisions["stale"]), (2, True))
        doc = self.io.published[-1]
        self.assertIn("Decision candidates waiting: 2 — [TUC-760]", doc)
        self.assertIn("_(not refreshed since 10:05)_", doc)
        self.assertIn("- decision_candidates: error (previous items kept)", doc)
        self.assertEqual(self.io.comments, [])

    def test_decision_candidates_line_rendered_when_nothing_waits(self):
        self.io.candidates = [candidates_ticket(761, [4], ["**Q-4 answered** — approved: yes"])]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_at(WED_10_05, mode="print")
        self.assertIn("- Decision candidates waiting: 0\n", out.getvalue())
        self.assertNotIn("TUC-761", out.getvalue())


class WindowTest(unittest.TestCase):
    def test_window_is_weekdays_08_to_19_berlin(self):
        self.assertFalse(digest.in_window(at("2026-09-30T05:59:00Z")))  # 07:59
        self.assertTrue(digest.in_window(WED_08_05))
        self.assertTrue(digest.in_window(at("2026-09-30T16:59:00Z")))  # 18:59
        self.assertFalse(digest.in_window(at("2026-09-30T17:00:00Z")))  # 19:00
        self.assertFalse(digest.in_window(at("2026-10-03T08:05:00Z")))  # Saturday


class DecisionCandidatesTest(unittest.TestCase):
    def test_answered_proposal_is_not_waiting(self):
        result = digest.decision_candidates([candidates_ticket(760, [1, 2, 3], ["**Q-2 answered** — approved: yes"])])
        self.assertEqual(result, {"waiting": 2, "tickets": [
            {"identifier": "TUC-760", "url": "https://linear.app/tuchel/issue/TUC-760", "waiting": 2}]})

    def test_open_ticket_with_every_proposal_answered_waits_for_nothing(self):
        ticket = candidates_ticket(761, [1, 2], ["**Q-1 answered** — approved: yes",
                                                 "**Q-2 answered** — changed: only for ERP"])
        self.assertEqual(digest.decision_candidates([ticket]), {"waiting": 0, "tickets": []})

    def test_rejection_counts_as_answered(self):
        ticket = candidates_ticket(762, [5, 6], ["**Q-5 answered** — rejected: one-off"])
        self.assertEqual(digest.decision_candidates([ticket])["waiting"], 1)

    def test_tickets_without_marker_are_ignored_and_counts_sum(self):
        stray = {**candidates_ticket(763, [1]), "description": "mentions decision-candidates in passing\n## Q-1 — x"}
        result = digest.decision_candidates([candidates_ticket(765, [1]), stray, candidates_ticket(764, [7, 8])])
        self.assertEqual(result["waiting"], 3)
        self.assertEqual([t["identifier"] for t in result["tickets"]], ["TUC-764", "TUC-765"])

    def test_agent_tooling_and_later_run_tickets_are_counted(self):
        tooling = candidates_ticket(766, [2], project="Agent tooling")
        rerun = candidates_ticket(767, [3], week="2026-W41 run 2")
        self.assertEqual(digest.decision_candidates([tooling, rerun])["waiting"], 2)

    def test_render_shows_the_line(self):
        state = digest.empty_state()
        state["decisionCandidates"] = {"waiting": 1, "at": WED_10_05, "stale": False, "tickets": [
            {"identifier": "TUC-760", "url": "https://linear.app/tuchel/issue/TUC-760", "waiting": 1}]}
        out = digest.render(state, [], WED_10_05)
        self.assertIn("## Decision candidates\n\n- Decision candidates waiting: 1 — "
                      "[TUC-760](https://linear.app/tuchel/issue/TUC-760) (1)\n", out)
        self.assertEqual(digest.pending_signature(state), "")


class PlanningMissesTest(unittest.TestCase):
    def test_counts_per_week_and_label(self):
        read = miss_read([
            miss_issue(900, ["missed-reach"], [("2026-09-29T10:00:00Z", ["missed-reach"])]),
            miss_issue(901, ["missed-reach"], [("2026-09-30T07:00:00Z", ["missed-reach"])]),
            miss_issue(902, ["broke-rule"], [("2026-09-22T10:00:00Z", ["broke-rule"])]),
            miss_issue(903, ["missed-conflict"],
                       [("2026-09-29T10:00:00Z", ["missed-conflict", "missed-reach"])]),
        ])
        result = digest.planning_misses(read, WED_10_05)
        self.assertEqual(result["weeks"], {"2026-W40": {"missed-reach": 2, "missed-conflict": 1},
                                           "2026-W39": {"broke-rule": 1}})
        self.assertEqual((result["unknown"], result["complete"]), ({}, True))

    def test_old_ticket_tagged_this_week_counts_this_week(self):
        issue = miss_issue(904, ["missed-reach"], [("2026-09-28T00:30:00Z", ["missed-reach"])],
                           created="2026-02-10T10:00:00Z")
        self.assertEqual(digest.planning_misses(miss_read([issue]), WED_10_05)["weeks"],
                         {"2026-W40": {"missed-reach": 1}})

    def test_removed_label_is_not_counted_and_a_second_add_counts_in_the_latest_week(self):
        removed = miss_issue(905, [], [("2026-09-29T10:00:00Z", ["missed-reach"])])
        twice = miss_issue(906, ["missed-reach"], [("2026-09-22T10:00:00Z", ["missed-reach"]),
                                                   ("2026-09-29T10:00:00Z", ["missed-reach"])])
        self.assertEqual(digest.planning_misses(miss_read([removed, twice]), WED_10_05)["weeks"],
                         {"2026-W40": {"missed-reach": 1}})

    def test_label_present_since_creation_counts_in_the_creation_week(self):
        issue = miss_issue(907, ["missed-conflict"], [], created="2026-09-23T10:00:00Z")
        self.assertEqual(digest.planning_misses(miss_read([issue]), WED_10_05)["weeks"],
                         {"2026-W39": {"missed-conflict": 1}})

    def test_history_cap_without_an_adding_entry_gives_week_not_known(self):
        issue = miss_issue(908, ["broke-rule"], [], history_complete=False)
        result = digest.planning_misses(miss_read([issue], complete=False), WED_10_05)
        self.assertEqual((result["weeks"], result["unknown"], result["complete"]),
                         ({}, {"broke-rule": 1}, False))
        lines = digest.miss_lines({**result, "at": WED_10_05, "stale": False}, WED_10_05)
        self.assertIn("- Week not known: broke-rule 1", lines)
        self.assertIn("- (incomplete: more tickets carry miss labels than were read)", lines)

    def test_iso_year_boundary_is_berlin_time(self):
        self.assertEqual(digest.iso_week(at("2026-12-31T12:00:00Z")), "2026-W53")
        self.assertEqual(digest.iso_week(at("2027-01-03T23:30:00Z")), "2027-W01")  # 00:30 Berlin on the 4th
        now = at("2027-01-06T08:05:00Z")
        issue = miss_issue(909, ["missed-reach"], [], created="2026-12-31T12:00:00Z")
        self.assertEqual(digest.planning_misses(miss_read([issue]), now)["weeks"],
                         {"2026-W53": {"missed-reach": 1}})

    def test_weeks_and_lines_newest_first_with_empty_weeks_named(self):
        read = miss_read([
            miss_issue(910, ["missed-reach", "broke-rule"],
                       [("2026-09-29T10:00:00Z", ["missed-reach", "broke-rule"])]),
        ])
        misses = {**digest.planning_misses(read, WED_10_05), "at": WED_10_05, "stale": False}
        self.assertEqual(digest.miss_lines(misses, WED_10_05), [
            "## Planning misses", "",
            "- 2026-W40: missed-reach 1, broke-rule 1",
            "- No misses in 2026-W33, 2026-W34, 2026-W35, 2026-W36, 2026-W37, 2026-W38, 2026-W39",
            ""])

    def test_render_not_read_yet_and_stale(self):
        self.assertIn("## Planning misses\n\n- not read yet\n", digest.render(digest.empty_state(), [], WED_10_05))
        state = digest.empty_state()
        state["planningMisses"] = {"weeks": {"2026-W40": {"missed-reach": 2}}, "unknown": {},
                                   "complete": True, "at": WED_10_05, "stale": True}
        out = digest.render(state, [], WED_11_05)
        self.assertIn("## Planning misses\n\n- 2026-W40: missed-reach 2\n", out)
        self.assertIn("_(not refreshed since 10:05)_", out)


class PlanningMissesReadTest(unittest.TestCase):
    def read(self, fake, since="2026-08-09T22:00:00Z"):
        with mock.patch.object(digest, "linear_call", fake), \
             mock.patch.object(digest.HostIO, "key", return_value="key"):
            return digest.HostIO(sync_repo=False, remotes=False).planning_misses(since)

    def test_issue_pages_are_followed(self):
        first = graphql_issue(900, graphql_page(graphql_history(("2026-09-29T10:00:00Z", ["missed-reach"]))))
        second = graphql_issue(901, graphql_page([]), labels=("broke-rule",))
        fake = FakeGraphQL({None: graphql_page([first], "issue-c2"), "issue-c2": graphql_page([second])})
        read = self.read(fake)
        self.assertTrue(read["complete"])
        self.assertEqual([i["identifier"] for i in read["issues"]], ["TUC-900", "TUC-901"])
        pages = [(q, v) for q, v in fake.calls if "issue(id:" not in q]
        self.assertEqual([v["after"] for _q, v in pages], [None, "issue-c2"])
        self.assertIn("includeArchived: true", pages[0][0])
        self.assertEqual((pages[0][1]["labels"], pages[0][1]["since"]),
                         (list(digest.MISS_LABELS), "2026-08-09T22:00:00Z"))

    def test_tag_found_on_the_second_history_page(self):
        page1 = graphql_page(graphql_history(("2026-08-01T10:00:00Z", [])), "history-c2")
        page2 = graphql_page(graphql_history(("2026-09-29T10:00:00Z", ["missed-reach"])))
        issue = graphql_issue(902, page1)
        fake = FakeGraphQL({None: graphql_page([issue])},
                           {"issue-902": {None: page1, "history-c2": page2}})
        read = self.read(fake)
        self.assertTrue(read["issues"][0]["historyComplete"])
        self.assertEqual([entry["addedLabels"] for entry in read["issues"][0]["history"]],
                         [[], ["missed-reach"]])
        further = [v for q, v in fake.calls if "issue(id:" in q]
        self.assertEqual(further, [{"id": "issue-902", "after": "history-c2"}])
        self.assertEqual(digest.planning_misses(read, WED_10_05)["weeks"],
                         {"2026-W40": {"missed-reach": 1}})

    def test_history_page_cap_leaves_the_ticket_unread(self):
        pages = {None: graphql_page([], "h1")}
        for n in range(1, 10):
            pages[f"h{n}"] = graphql_page([], f"h{n + 1}")
        issue = graphql_issue(903, pages[None])
        fake = FakeGraphQL({None: graphql_page([issue])}, {"issue-903": pages})
        read = self.read(fake)
        self.assertFalse(read["issues"][0]["historyComplete"])
        self.assertEqual(len([1 for q, _v in fake.calls if "issue(id:" in q]), 9)
        self.assertEqual(digest.planning_misses(read, WED_10_05)["unknown"], {"missed-reach": 1})

    def test_issue_page_cap_leaves_the_counts_incomplete(self):
        pages = {None: graphql_page([graphql_issue(904, graphql_page([]))], "c1"),
                 "c1": graphql_page([graphql_issue(905, graphql_page([]))], "c2"),
                 "c2": graphql_page([graphql_issue(906, graphql_page([]))])}
        with mock.patch.object(digest, "MISS_ISSUE_PAGES", 2):
            read = self.read(FakeGraphQL(pages))
        self.assertFalse(read["complete"])
        self.assertEqual([i["identifier"] for i in read["issues"]], ["TUC-904", "TUC-905"])


class PlanningMissesRunTest(RunCase):
    def test_digest_shows_the_section_without_items_or_notification(self):
        self.io.misses = miss_read([
            miss_issue(900, ["missed-reach"], [("2026-09-29T10:00:00Z", ["missed-reach"])]),
            miss_issue(901, ["broke-rule"], [("2026-09-22T10:00:00Z", ["broke-rule"])]),
        ])
        self.assertEqual(self.run_at(WED_10_05), 0)
        doc = self.io.published[-1]
        self.assertIn("## Planning misses\n\n- 2026-W40: missed-reach 1\n- 2026-W39: broke-rule 1\n", doc)
        state = self.saved()
        self.assertEqual(state["planningMisses"]["weeks"]["2026-W40"], {"missed-reach": 1})
        self.assertFalse(state["planningMisses"]["stale"])
        self.assertEqual((state["items"], state["pending"], self.io.comments, self.io.desktops), ({}, {}, [], []))
        self.assertEqual(self.io.misses_since, [digest.misses_since(WED_10_05)])

    def test_failed_read_keeps_previous_counts_marked_not_refreshed(self):
        self.io.misses = miss_read([miss_issue(900, ["missed-reach"],
                                               [("2026-09-29T10:00:00Z", ["missed-reach"])])])
        self.run_at(WED_10_05)
        self.io.misses_error = digest.LinearError("down")
        self.assertEqual(self.run_at(WED_11_05), 0)
        misses = self.saved()["planningMisses"]
        self.assertEqual((misses["weeks"]["2026-W40"], misses["stale"]), ({"missed-reach": 1}, True))
        doc = self.io.published[-1]
        self.assertIn("- 2026-W40: missed-reach 1", doc)
        self.assertIn("_(not refreshed since 10:05)_", doc)
        self.assertIn("- planning_misses: error (previous items kept)", doc)
        self.assertEqual((self.saved()["items"], self.saved()["pending"], self.io.comments), ({}, {}, []))


ITEM_FIELDS = {"t", "event", "key", "kind", "unit", "first", "attention", "section", "group", "ticket", "host",
               "stale", "owner", "auto"}
OCT_01_08_05 = at("2026-10-01T06:05:00Z")


def read_lines(path):
    with open(path) as f:
        return [json.loads(text) for text in f]


def lock_item(ident="TUC-301"):
    return {"key": f"lock-orphan:{ident}", "unit": "locks", "section": "agents", "group": "locks", "attention": True,
            "title": ident, "ticket": None, "detail": "labelled as having a running agent, but no agent works on it",
            "command": None}


class HistoryRunTest(RunCase):
    def lines(self, name="history.jsonl"):
        return read_lines(os.path.join(self.history, name))

    def test_runs_and_items_are_recorded_without_free_text(self):  # AC-1
        agent = {"id": "abcdef1234567890", "name": "TUC-372: ops digest", "status": "error", "cwd": "/tmp"}
        agent_key = "agent-error:abcdef1234567890"
        self.io.agent_list = [agent]
        self.io.error_lines = {agent["id"]: "Error: 401 Unauthorized token=lin_api_SECRET123"}
        a, b, d = deploy_item("batch-service"), pr_item(918), deploy_item("core-web", "staging", "d2")
        self.io.repo_items = [a, b, d]
        self.assertEqual(self.run_at(WED_10_05), 0)
        c = pr_item(919)
        self.io.repo_items = [a, c]
        self.io.repo_units = [{"unit": "main", "ok": True},
                              {"unit": "deploy:staging/core-web", "ok": False, "category": "timeout"}]
        self.assertEqual(self.run_at(WED_11_05), 0)
        with open(os.path.join(self.history, "history.jsonl")) as f:
            text = f.read()
        self.assertNotIn("SECRET123", text)
        lines = [json.loads(t) for t in text.splitlines()]
        runs = [i for i, line in enumerate(lines) if line["event"] == "run"]
        self.assertEqual(runs, [0, 5])
        first, second = lines[0:5], lines[5:]
        self.assertEqual(first[0]["units"]["repo"], True)
        self.assertEqual(second[0]["units"]["deploy:staging/core-web"], False)
        self.assertEqual(second[0]["units"]["pulls/919"], True)
        self.assertNotIn("pulls/918", second[0]["units"])
        self.assertEqual((second[0]["t"], second[0]["host"], second[0]["hosts"], second[0]["items"]),
                         ("2026-09-30T09:05:00Z", digest.HOST_NAME, [digest.HOST_NAME], 4))
        self.assertEqual({(line["event"], line["key"]) for line in first[1:]},
                         {("opened", a["key"]), ("opened", b["key"]), ("opened", d["key"]), ("opened", agent_key)})
        self.assertEqual({(line["event"], line["key"], line["stale"]) for line in second[1:]},
                         {("open", a["key"], False), ("cleared", b["key"], False), ("opened", c["key"], False),
                          ("open", d["key"], True), ("open", agent_key, False)})
        for line in first[1:] + second[1:]:
            self.assertEqual(set(line), ITEM_FIELDS)
        by_key = {line["key"]: line for line in second[1:]}
        self.assertEqual((by_key[c["key"]]["kind"], by_key[c["key"]]["group"], by_key[c["key"]]["host"]),
                         ("pulls: failed: ci / Lint", 919, None))
        self.assertEqual((by_key[a["key"]]["kind"], by_key[a["key"]]["first"]), ("deploys: FAILED", "2026-09-30T08:05:00Z"))
        self.assertEqual((by_key[agent_key]["ticket"], by_key[agent_key]["host"], by_key[agent_key]["kind"]),
                         ("TUC-372", digest.HOST_NAME, "agents: in error: other error"))
        self.assertEqual(self.saved()["historyOutbox"], [])

    def test_run_line_names_every_host_read(self):
        self.io.targets = ["mac", "mini"]
        self.io.unreachable = {"mini": "timeout"}
        self.run_at(WED_10_05)
        run = self.lines()[0]
        self.assertEqual(run["hosts"], sorted([digest.HOST_NAME, "mac"]))
        self.assertEqual({u: run["units"][u] for u in ("agents@mac", "silent@mac", "agents@mini", "silent@mini", "repo")},
                         {"agents@mac": True, "silent@mac": True, "agents@mini": False, "silent@mini": False, "repo": True})
        self.assertNotIn("agents@mac", self.io.published[-1])  # only failed units are listed

        def broken():
            raise subprocess.CalledProcessError(1, ["paseo"])
        self.io.agents = broken
        self.run_at(WED_11_05)
        run = [line for line in self.lines() if line["event"] == "run"][-1]
        self.assertEqual(run["hosts"], [])
        self.assertEqual((run["units"]["agents@mac"], run["units"]["silent@mac"], run["units"]["agents"]), (False, False, False))

    def test_print_and_dry_run_write_no_history(self):
        self.io.repo_items = [deploy_item("batch-service")]
        with contextlib.redirect_stdout(io.StringIO()):
            self.run_at(WED_10_05, mode="print")
        self.run_at(WED_10_05, mode="dry-run")
        self.assertFalse(os.path.exists(self.history))
        self.assertFalse(os.path.exists(self.state))

    def test_month_change_moves_history_into_its_month_file(self):  # AC-2
        os.makedirs(self.history)
        with open(os.path.join(self.history, "history.jsonl"), "wb") as f:
            f.write(digest.encode_line({"t": "2026-09-30T20:05:00Z", "event": "run"})
                    + digest.encode_line({"t": "2026-09-30T21:05:00Z", "event": "run"}))
        with open(os.path.join(self.history, "history-2026-09.jsonl"), "wb") as f:
            f.write(digest.encode_line({"t": "2026-09-01T00:05:00Z", "event": "run"}))
        self.io.repo_items = [deploy_item("batch-service")]
        self.assertEqual(self.run_at(OCT_01_08_05), 0)
        self.assertEqual([line["t"] for line in self.lines("history-2026-09.jsonl")],
                         ["2026-09-01T00:05:00Z", "2026-09-30T20:05:00Z", "2026-09-30T21:05:00Z"])
        october = self.lines()
        self.assertEqual([line["event"] for line in october], ["run", "opened"])
        self.assertTrue(all(line["t"].startswith("2026-10") for line in october))

    def test_outbox_spanning_month_end_writes_each_line_to_its_month(self):  # AC-2
        state = {"historyOutbox": [[{"t": "2026-09-30T21:05:00Z", "event": "run"}],
                                   [{"t": "2026-10-01T06:05:00Z", "event": "run"}]]}
        digest.flush_history(state, self.history, OCT_01_08_05)
        self.assertEqual(state["historyOutbox"], [])
        self.assertEqual([line["t"] for line in self.lines("history-2026-09.jsonl")], ["2026-09-30T21:05:00Z"])
        self.assertEqual([line["t"] for line in self.lines()], ["2026-10-01T06:05:00Z"])

    def test_failed_append_keeps_the_outbox_and_the_next_run_writes_both_once(self):  # AC-6
        with open(self.history, "w") as f:
            f.write("a file where the history directory should be")
        item = deploy_item("batch-service")
        self.io.repo_items = [item]
        self.assertEqual(self.run_at(WED_10_05), 0)
        self.assertEqual(len(self.saved()["historyOutbox"]), 1)
        self.assertEqual(len(self.io.published), 1)
        with open(digest.LOG) as f:
            self.assertIn("WARN history not written (", f.read())
        os.remove(self.history)
        self.assertEqual(self.run_at(WED_11_05), 0)
        lines = self.lines()
        self.assertEqual([(line["event"], line["t"]) for line in lines if line["event"] == "run"],
                         [("run", "2026-09-30T08:05:00Z"), ("run", "2026-09-30T09:05:00Z")])
        self.assertEqual([(line["event"], line["key"]) for line in lines if line["event"] != "run"],
                         [("opened", item["key"]), ("open", item["key"])])
        self.assertEqual(self.saved()["historyOutbox"], [])

    def test_torn_line_is_cut_and_its_record_written_once(self):  # AC-6
        self.io.repo_items = [deploy_item("batch-service"), deploy_item("core-web", "staging", "d2")]
        self.run_at(WED_09_05)
        path = os.path.join(self.history, "history.jsonl")
        real = digest.append_history

        def torn(target, encoded):
            with open(target, "ab") as f:
                f.write(encoded[0] + encoded[1][:20])
            raise OSError("disk full")
        digest.append_history = torn
        try:
            self.assertEqual(self.run_at(WED_10_05), 0)
        finally:
            digest.append_history = real
        with open(path, "rb") as f:
            self.assertFalse(f.read().endswith(b"\n"))
        self.assertEqual(len(self.saved()["historyOutbox"]), 1)
        self.assertEqual(self.run_at(WED_11_05), 0)
        with open(path) as f:
            raw = f.read()
        lines = [json.loads(t) for t in raw.splitlines()]  # every line is complete
        ids = [(line["t"], line["event"], line.get("key")) for line in lines]
        self.assertEqual(len(ids), 9)  # 3 runs: a run line and 2 items each
        self.assertEqual(len(set(ids)), 9)
        self.assertEqual([line["t"] for line in lines if line["event"] == "run"],
                         ["2026-09-30T07:05:00Z", "2026-09-30T08:05:00Z", "2026-09-30T09:05:00Z"])

    def test_more_than_72_waiting_runs_become_one_gap_line(self):  # AC-6
        base = at("2026-10-05T08:05:00Z")
        iso = digest.iso
        outbox = [[{"t": iso(base + i * 3600), "event": "run"}, {"t": iso(base + i * 3600), "event": "open", "key": "k"}]
                  for i in range(75)]
        capped = digest.cap_outbox(outbox)
        self.assertEqual(len(capped), 73)
        self.assertEqual(capped[0], [{"t": iso(base), "event": "gap", "from": iso(base), "to": iso(base + 2 * 3600)}])
        self.assertEqual(capped[1:], outbox[3:])
        again = digest.cap_outbox(capped + [[{"t": iso(base + 75 * 3600), "event": "run"}]])
        self.assertEqual(len(again), 73)
        self.assertEqual(again[0], [{"t": iso(base), "event": "gap", "from": iso(base), "to": iso(base + 3 * 3600)}])
        state = {"historyOutbox": again}
        digest.flush_history(state, self.history, base + 80 * 3600)
        lines = self.lines()
        self.assertEqual([line["event"] for line in lines].count("gap"), 1)
        self.assertEqual(lines[0], {"t": iso(base), "event": "gap", "from": iso(base), "to": iso(base + 3 * 3600)})
        self.assertEqual(lines[1]["t"], iso(base + 4 * 3600))
        self.assertEqual(len(lines), 1 + 71 * 2 + 1)


class ItemKindTest(unittest.TestCase):
    def kind(self, detail, section="pulls"):
        return digest.item_kind({"section": section, "detail": detail})

    def test_numbers_and_parenthesised_specifics_give_one_kind(self):  # AC-4
        pairs = [("base branch graphite-base/1411 has no open PR: re-open onto main",
                  "base branch graphite-base/2090 has no open PR: re-open onto main"),
                 ("2 unresolved review threads", "13 unresolved review threads"),
                 ("green; waits for #12 (x (y))", "green; waits for #7 (z)")]
        for left, right in pairs:
            self.assertEqual(self.kind(left), self.kind(right))
        self.assertEqual(self.kind(pairs[0][0]), "pulls: base branch graphite-base/N has no open PR: re-open onto main")
        self.assertEqual(self.kind(pairs[2][0]), "pulls: green; waits for #N")
        self.assertEqual(self.kind("running, no activity for 3 h", "agents"), "agents: running, no activity for N h")
        self.assertEqual(self.kind("running, no activity for 45 min", "agents"), "agents: running, no activity for N min")
        self.assertEqual(self.kind("draft, not published (since 2026-10-01)"), "pulls: draft, not published")
        self.assertEqual(self.kind("waits for your permission: OMP select", "agents"),
                         "agents: waits for your permission: OMP select")
        self.assertEqual(self.kind("in error: rate limit (resumes at 14:05)", "agents"),
                         "agents: in error: rate limit")
        self.assertEqual(self.kind("in error: rate limit (resumes at 01.10. 14:05)", "agents"),
                         "agents: in error: rate limit")
        self.assertEqual(self.kind("unbalanced ) and ( parens"), "pulls: unbalanced and parens")

    def test_greptile_fix_check_kind_survives_the_reviewed_commit(self):  # TUC-2427
        left = self.kind("complex-review: the fix diff after Greptile's abc123456 needs Astra's re-check")
        right = self.kind("complex-review: the fix diff after Greptile's def987654 needs Astra's re-check")
        self.assertEqual(left, right, "the reviewed commit is per pull request; the kind still groups them")
        self.assertEqual(left, "pulls: complex-review: the fix diff after Greptile's reviewed commit needs Astra's re-check")
        self.assertEqual(self.kind("complex-review: no Greptile review yet"), "pulls: complex-review: no Greptile review yet")


class LimitResumesTest(unittest.TestCase):
    """TUC-1206: an agent stopped by a rate limit names the restart the plugin scheduled for it;
    only a started restart counts as automation."""

    ID = "abcdef1234567890"

    def item(self, limit_resumes, now=WED_10_05):
        agent = {"id": self.ID, "name": "TUC-1206 work", "status": "error", "cwd": "/tmp"}
        return digest.agent_items([agent], {}, now=now, error_lines={self.ID: "429 rate limit"},
                                  permissions={}, open_reviews={}, teams={"TUC"}, ticket_states=None,
                                  limit_resumes=limit_resumes)[0]

    def test_pending_restart_names_the_time_and_the_day_only_when_it_is_not_today(self):
        today = self.item({"pending": {self.ID: at("2026-09-30T12:05:00Z")}, "started": set()})
        self.assertEqual(today["detail"], "in error: rate limit (resumes at 14:05)")
        self.assertTrue(today["attention"])
        self.assertEqual(digest.item_kind(today), "agents: in error: rate limit")
        later = self.item({"pending": {self.ID: at("2026-10-01T12:05:00Z")}, "started": set()})
        self.assertEqual(later["detail"], "in error: rate limit (resumes at 01.10. 14:05)")
        self.assertEqual(digest.item_kind(later), "agents: in error: rate limit")

    def test_without_an_entry_or_a_readable_store_the_detail_stays_bare(self):
        for resumes in ({"pending": {}, "started": set()},
                        {"pending": {"otheragent": at("2026-09-30T12:05:00Z")}, "started": set()},
                        None):
            item = self.item(resumes)
            self.assertEqual(item["detail"], "in error: rate limit")
            self.assertTrue(item["attention"])

    def store(self, data):
        with open(self.path, "w") as f:
            json.dump(data, f)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "limit-resumes.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_file_is_no_data_and_a_broken_one_is_unknown(self):
        with mock.patch.object(digest, "LIMIT_RESUMES", self.path):
            self.assertEqual(digest.HostIO(sync_repo=False, remotes=False).limit_resumes(),
                             {"pending": {}, "started": set()})
            broken = ("{not json", json.dumps({"version": 2, "pending": {}, "incidents": {}}),
                      json.dumps({"pending": {}, "incidents": {}}), json.dumps([]))
            for text in broken:
                with open(self.path, "w") as f:
                    f.write(text)
                self.assertIsNone(digest.HostIO(sync_repo=False, remotes=False).limit_resumes())

    def test_one_run_reads_the_store_once(self):
        host = digest.HostIO(sync_repo=False, remotes=False)
        self.store({"version": 1, "pending": {}, "incidents": {"TUC-1": [{"failedAgentId": "a1", "resolution": "started"}]}})
        with mock.patch.object(digest, "LIMIT_RESUMES", self.path):
            first = host.limit_resumes()
            os.remove(self.path)
            self.assertEqual(host.limit_resumes(), first)
            self.assertEqual(host.local_limit_resumes(), {"pending": {}, "started": {"a1"}})

    def test_parse_keeps_the_pending_times_and_only_started_incidents(self):
        data = {"version": 1,
                "pending": {"TUC-1": {"agentId": "a1", "resumeAt": "2026-09-30T12:05:00Z"},
                            "TUC-2": {"agentId": 42, "resumeAt": "2026-09-30T12:05:00Z"},
                            "TUC-3": {"agentId": "a3", "resumeAt": "not a time"},
                            "TUC-4": "junk"},
                "incidents": {"TUC-1": [{"failedAgentId": "a1", "resolution": "started"},
                                        {"failedAgentId": "a0", "resolution": "superseded"}],
                              "TUC-2": [{"failedAgentId": "a2", "resolution": "pending"}],
                              "TUC-3": [{"failedAgentId": "a3", "resolution": "claimed"}],
                              "TUC-4": [{"failedAgentId": "a4", "resolution": "cancelled"}],
                              "TUC-5": [{"failedAgentId": "a5", "resolution": "started"}],
                              "TUC-6": "junk"}}
        self.assertEqual(digest.parse_limit_resumes(data),
                         {"pending": {"a1": at("2026-09-30T12:05:00Z")}, "started": {"a1", "a5"}})

    def test_malformed_resume_timestamp_types_do_not_hide_valid_entries(self):
        for bad in (1791367200000, True, [], {}, None):
            self.store({"version": 1, "pending": {
                "bad": {"agentId": "bad", "resumeAt": bad},
                "good": {"agentId": "good", "resumeAt": "2026-09-30T12:05:00Z"}},
                "incidents": {}})
            with mock.patch.object(digest, "LIMIT_RESUMES", self.path):
                self.assertEqual(digest.HostIO(sync_repo=False, remotes=False).limit_resumes(),
                                 {"pending": {"good": at("2026-09-30T12:05:00Z")}, "started": set()})

    def test_snapshot_carries_the_store_and_remote_stores_merge_with_it(self):
        self.store({"version": 1, "pending": {"TUC-1": {"agentId": "local1", "resumeAt": "2026-09-30T12:05:00Z"}},
                    "incidents": {"TUC-1": [{"failedAgentId": "local1", "resolution": "started"}]}})
        with mock.patch.object(digest, "LIMIT_RESUMES", self.path), \
             mock.patch.object(digest.HostIO, "agents", return_value=([], {})), \
             mock.patch.object(digest.HostIO, "permissions", return_value={}), \
             mock.patch.object(digest.HostIO, "open_reviews", return_value={}):
            snapshot = digest.HostIO(sync_repo=False, remotes=False).snapshot()
        self.assertEqual(snapshot["limitResumes"], {"pending": {"local1": at("2026-09-30T12:05:00Z")},
                                                    "started": ["local1"]})
        remote = {"limitResumes": {"pending": {"remote1": at("2026-10-01T12:05:00Z")}, "started": ["remote1"]}}
        with mock.patch.object(digest, "LIMIT_RESUMES", self.path), \
             mock.patch.object(digest.HostIO, "remotes", return_value=[remote]):
            self.assertEqual(digest.HostIO(sync_repo=False).limit_resumes(),
                             {"pending": {"local1": at("2026-09-30T12:05:00Z"),
                                          "remote1": at("2026-10-01T12:05:00Z")},
                              "started": {"local1", "remote1"}})
        with mock.patch.object(digest, "LIMIT_RESUMES", self.path), \
             mock.patch.object(digest.HostIO, "remotes", return_value=[{"agents": [], "metas": {}}]):
            self.assertEqual(digest.HostIO(sync_repo=False).limit_resumes(),
                             {"pending": {"local1": at("2026-09-30T12:05:00Z")}, "started": {"local1"}})


class SnapshotSourceTest(unittest.TestCase):
    """TUC-1253: a snapshot names the script file and the checkout HEAD of the host it ran on."""

    GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def git(self, cwd, *args):
        return subprocess.run([*self.GIT, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    def checkout_head(self, path):
        done = subprocess.run([*self.GIT, "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True)
        return done.stdout.strip() if done.returncode == 0 else None

    def snapshot_patches(self, limit_resumes):
        """Every collector a snapshot would run against this machine, kept on temp files."""
        return [
            mock.patch.object(digest, "PROJECTS", os.path.join(self.tmp.name, "projects.json")),
            mock.patch.object(digest, "OMP_SESSIONS", os.path.join(self.tmp.name, "sessions")),
            mock.patch.object(digest, "PLANNING_SMOKE", os.path.join(self.tmp.name, "planning-smoke.json")),
            mock.patch.object(digest, "LIMIT_RESUMES", limit_resumes),
            mock.patch.object(digest.HostIO, "permissions", return_value={}),
            mock.patch.object(digest.HostIO, "open_reviews", return_value={}),
        ]

    def test_a_symlinked_script_names_its_target_and_the_checkouts_head(self):
        repo = tempfile.TemporaryDirectory()
        self.addCleanup(repo.cleanup)
        target = os.path.join(repo.name, "paseo-ops-digest.py")
        with open(target, "w") as f:
            f.write("# the script\n")
        self.git(repo.name, "init", "-q")
        self.git(repo.name, "add", "paseo-ops-digest.py")
        self.git(repo.name, "commit", "-q", "-m", "x")
        sha = self.checkout_head(repo.name)
        self.assertRegex(sha, r"\A[0-9a-f]{40}\Z")
        link = os.path.join(self.tmp.name, "bin", "paseo-ops-digest.py")
        os.makedirs(os.path.dirname(link))
        os.symlink(target, link)
        self.assertEqual(digest.snapshot_source(link), {"script": os.path.realpath(target), "rev": sha})

    def test_a_file_outside_a_checkout_has_the_realpath_but_no_rev(self):
        path = os.path.join(self.tmp.name, "copy", "paseo-ops-digest.py")
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write("# no checkout around this one\n")
        self.assertEqual(digest.snapshot_source(path), {"script": os.path.realpath(path), "rev": None})

    def test_git_missing_or_hanging_leaves_rev_none_within_the_source_timeout(self):
        path = os.path.join(self.tmp.name, "paseo-ops-digest.py")
        with open(path, "w") as f:
            f.write("# x\n")
        for failure in (FileNotFoundError("git"), subprocess.TimeoutExpired(["git"], digest.SOURCE_S)):
            with self.subTest(git=failure.__class__.__name__):
                with mock.patch.object(digest, "run_cmd", side_effect=failure) as run_cmd:
                    self.assertEqual(digest.snapshot_source(path),
                                     {"script": os.path.realpath(path), "rev": None})
                self.assertEqual(run_cmd.call_args.kwargs["timeout"], digest.SOURCE_S)
                self.assertEqual(run_cmd.call_args.args[0],
                                 ["git", "-C", os.path.dirname(os.path.realpath(path)), "rev-parse", "HEAD"])

    def test_a_snapshot_names_its_running_script_on_success_and_on_a_failed_agent_read(self):
        script = os.path.realpath(digest.__file__)
        expected = {"script": script, "rev": self.checkout_head(os.path.dirname(script))}
        with contextlib.ExitStack() as stack:
            for patch in self.snapshot_patches(os.path.join(self.tmp.name, "limit-resumes.json")):
                stack.enter_context(patch)
            stack.enter_context(mock.patch.object(digest.HostIO, "agents", return_value=([], {})))
            read = digest.HostIO(sync_repo=False, remotes=False).snapshot()
        with contextlib.ExitStack() as stack:
            for patch in self.snapshot_patches(os.path.join(self.tmp.name, "limit-resumes.json")):
                stack.enter_context(patch)
            stack.enter_context(mock.patch.object(digest.HostIO, "agents", side_effect=TimeoutError()))
            failed = digest.HostIO(sync_repo=False, remotes=False).snapshot()
        self.assertEqual(read["agentSource"], {"ok": True})
        self.assertEqual(failed["agentSource"], {"ok": False, "category": "timeout"})
        self.assertEqual(read["source"], expected)
        self.assertEqual(failed["source"], expected)

    def test_the_store_round_trips_through_the_snapshot_for_the_reading_host(self):
        resumes = os.path.join(self.tmp.name, "limit-resumes.json")
        with open(resumes, "w") as f:
            json.dump({"version": 1,
                       "pending": {"TUC-1": {"agentId": "resuming1", "resumeAt": "2026-09-30T12:05:00Z"}},
                       "incidents": {"TUC-2": [{"failedAgentId": "started1", "resolution": "started"}]}}, f)
        with contextlib.ExitStack() as stack:
            for patch in self.snapshot_patches(resumes):
                stack.enter_context(patch)
            stack.enter_context(mock.patch.object(digest.HostIO, "agents", return_value=([], {})))
            snapshot = digest.HostIO(sync_repo=False, remotes=False).snapshot()
        self.assertEqual(snapshot["limitResumes"],
                         {"pending": {"resuming1": at("2026-09-30T12:05:00Z")}, "started": ["started1"]})
        merged = digest.merge_limit_resumes({"pending": {}, "started": set()},
                                            [json.loads(json.dumps(snapshot))])
        self.assertEqual(merged, {"pending": {"resuming1": at("2026-09-30T12:05:00Z")},
                                  "started": {"started1"}})


class LimitResumeRunTest(RunCase):
    def test_error_agents_name_their_restart_and_a_started_one_counts_as_automation(self):
        local = {"id": "local1234567", "name": "TUC-1206 work", "status": "error", "cwd": "/tmp"}
        remote = {"id": "remote1234567", "name": "TUC-1206 remote", "status": "error", "cwd": "/tmp",
                  "_host": "mac"}
        self.io.agent_list = [local, remote]
        self.io.targets = ["mac"]
        self.io.error_lines = {a["id"]: "429 rate limit" for a in (local, remote)}
        self.io.limit_resumes_data = {"pending": {local["id"]: at("2026-09-30T12:05:00Z"),
                                                  remote["id"]: at("2026-10-01T12:05:00Z")},
                                      "started": {local["id"]}}
        # Each host's own store: the remote one is unknown here, the merged rendering store is not.
        self.io.evidence_data = {"prWatch": {"": None, "mac": None}, "crashes": {"": {}, "mac": {}},
                                 "limitResumes": {"": {"pending": {}, "started": {local["id"]}}, "mac": None}}
        self.assertEqual(self.run_at(WED_10_05), 0)
        items = self.saved()["items"]
        self.assertEqual(items[f"agent-error:{local['id']}"]["payload"]["detail"],
                         "in error: rate limit (resumes at 14:05)")
        self.assertEqual(items[f"agent-error:{remote['id']}"]["payload"]["detail"],
                         "in error: rate limit (resumes at 01.10. 14:05)")
        self.assertEqual(items[f"agent-error:{remote['id']}"]["payload"]["unit"], "agents@mac")
        lines = read_lines(os.path.join(self.history, "history.jsonl"))
        self.assertEqual({line["key"]: line["auto"] for line in lines
                          if line.get("key", "").startswith("agent-error")},
                         {f"agent-error:{local['id']}": True, f"agent-error:{remote['id']}": None})

    def test_a_started_resume_credits_only_the_agent_on_the_host_that_restarted_it(self):  # TUC-1252 AC-2
        local = {"id": "local1234567", "name": "TUC-1 work", "status": "error", "cwd": "/tmp"}
        remote = {"id": "remote1234567", "name": "TUC-2 remote", "status": "error", "cwd": "/tmp", "_host": "mac"}
        self.io.agent_list = [local, remote]
        self.io.targets = ["mac"]
        self.io.error_lines = {a["id"]: "429 rate limit" for a in (local, remote)}
        # Each host names the other's agent as started: neither credits across hosts.
        self.io.evidence_data = {"prWatch": {"": {}, "mac": {}}, "crashes": {"": {}, "mac": {}},
                                 "limitResumes": {"": {"pending": {}, "started": {remote["id"]}},
                                                  "mac": {"pending": {}, "started": {local["id"]}}}}
        self.assertEqual(self.run_at(WED_10_05), 0)
        lines = read_lines(os.path.join(self.history, "history.jsonl"))
        flags = {line["key"]: line["auto"] for line in lines if line.get("key", "").startswith("agent-error")}
        self.assertEqual(flags, {f"agent-error:{local['id']}": False, f"agent-error:{remote['id']}": False})
        self.io.evidence_data["limitResumes"]["mac"] = {"pending": {}, "started": {remote["id"]}}
        self.assertEqual(self.run_at(WED_11_05), 0)
        lines = read_lines(os.path.join(self.history, "history.jsonl"))
        self.assertEqual([line["auto"] for line in lines if line.get("key") == f"agent-error:{remote['id']}"],
                         [False, True])


class ProjectPlannerRunTest(RunCase):
    PROJECT = "0f1ef7f6-a8d6-4fd5-bb7a-549344761229"
    RUN = "669bd1e6-f9aa-40a3-b7f7-bd7ea8a0c599"

    def setUp(self):
        super().setUp()
        self.projects = os.path.join(self.tmp.name, "projects.json")
        self.host = digest.HostIO(sync_repo=False, remotes=False)
        self._projects = mock.patch.object(digest, "PROJECTS", self.projects)
        self._projects.start()
        self.addCleanup(self._projects.stop)
        self.io.planner_sources = self.host.planner_sources

    def store(self, planner, **extra):
        with open(self.projects, "w") as f:
            json.dump({self.PROJECT: {"planner": planner, **extra}, "~repairs": {"unrelated": "record"}}, f)

    def failed(self, **extra):
        return {"id": self.RUN, "ownerAsked": True, "error": "tool failed: SECRET456",
                "listedAt": "2026-09-30T06:00:00Z", **extra}

    def key(self, host=None, run=None):
        return f"project-planner:{host or digest.HOST_NAME}:{self.PROJECT}:{run or self.RUN}"

    def test_persisted_failure_without_agent_or_linear_notice_is_durable_and_sanitized(self):
        # The plugin saved ownerAsked, then its Linear project-update notice failed.
        self.store(self.failed())
        self.io.publish_error = digest.LinearError("Linear unavailable")
        self.assertEqual(self.run_at(WED_10_05), 1)
        saved = self.saved()
        item = saved["items"][self.key()]["payload"]
        self.assertEqual(item["title"], f"project {self.PROJECT}")
        self.assertEqual((item["group"], item["attention"]), ("waiting", True))
        self.assertIn(self.key(), saved["pending"])
        self.assertNotIn("SECRET456", json.dumps(saved))
        self.io.publish_error = None
        self.assertEqual(self.run_at(WED_11_05), 0)
        self.assertIn("## Needs attention (1)", self.io.published[-1])
        self.assertIn("**Waiting on you**", self.io.published[-1])
        self.assertIn(f"Plan / Skip on {digest.HOST_NAME}", self.io.comments[0][2])
        self.assertEqual(self.saved()["items"][self.key()]["firstSeen"], WED_10_05)
        self.assertEqual(self.saved()["pending"], {})
        events = read_lines(os.path.join(self.history, "history.jsonl"))
        opened = next(e for e in events if e.get("event") == "opened" and e.get("key") == self.key())
        self.assertEqual((opened["host"], opened["owner"]), (digest.HOST_NAME, True))
        self.assertNotIn("SECRET456", json.dumps(events))

    def test_saved_name_identifies_failure_without_rejecting_idle_project_records(self):
        self.store(self.failed(), name="ERP")
        with open(self.projects) as f:
            projects = json.load(f)
        projects["other-project"] = {"planned": []}
        with open(self.projects, "w") as f:
            json.dump(projects, f)
        self.run_at(WED_10_05)
        item = self.saved()["items"][self.key()]["payload"]
        self.assertEqual(item["title"], "ERP")
        self.assertFalse(self.saved()["items"][self.key()]["stale"])

    def test_remote_rpc_failure_still_delivers_new_planner_alert_and_keeps_agent_items_stale(self):
        target = "mirko@remote"
        old_agent = {"id": "old-remote", "name": "old agent", "status": "error", "_host": target}
        self.store(None)
        self.io.agent_list = [old_agent]
        self.io.targets = [target]
        self.run_at(WED_10_05)
        self.store(self.failed())
        self.io.agent_list = []
        self.io.publish_error = digest.LinearError("Linear unavailable")
        for failed_call in ("agents", "permissions"):
            with self.subTest(rpc=failed_call), \
                 mock.patch.object(self.host, "agents", return_value=([], {})), \
                 mock.patch.object(self.host, "permissions", return_value={}), \
                 mock.patch.object(self.host, "limit_resumes", return_value={"pending": {}, "started": set()}), \
                 mock.patch.object(self.host, failed_call, side_effect=TimeoutError("SECRET_RPC")):
                snapshot = self.host.snapshot()
            self.assertIsNone(snapshot["plannerRecovery"], "failed agent collection must not publish recovery as successful-empty")
            receiver = digest.HostIO(sync_repo=False, remotes=False)
            receiver._targets = [target]
            receiver._remotes = [{**snapshot, "_host": target}]
            self.io.planner_sources = lambda: {target: receiver.planner_sources()[target]}
            self.io.unreachable_hosts = receiver.unreachable_hosts
            self.io.planner_recovery_sources = receiver.planner_recovery(WED_11_05)
            self.run_at(WED_11_05)
            saved = self.saved()
            self.assertIn(self.key(target), saved["pending"])
            self.assertFalse(saved["items"][self.key(target)]["stale"])
            self.assertTrue(saved["items"]["agent-error:old-remote"]["stale"])
            events = read_lines(os.path.join(self.history, "history.jsonl"))
            outcome = [event for event in events if event["event"] == "run"][-1]["units"]
            self.assertFalse(outcome[f"planner_recovery@{target}"])
            self.assertNotIn("SECRET_RPC", json.dumps(saved))

    def test_unreadable_and_malformed_source_retains_previous_alert_stale(self):
        self.store(self.failed())
        self.run_at(WED_10_05)
        for bad in ("{not json", "[]", json.dumps({self.PROJECT: "broken"}),
                    json.dumps({self.PROJECT: {"planner": {"ownerAsked": True}}})):
            with self.subTest(bad=bad):
                with open(self.projects, "w") as f:
                    f.write(bad)
                self.assertEqual(self.run_at(WED_11_05), 0)
                self.assertTrue(self.saved()["items"][self.key()]["stale"])
                self.assertIn("planners: unreadable response (previous items kept)", self.io.published[-1])
                self.assertIn("not refreshed since", self.io.published[-1])
        with mock.patch("builtins.open", side_effect=PermissionError("SECRET456")):
            unavailable = self.host.project_planners()
        self.io.planner_sources = lambda: {digest.HOST_NAME: unavailable}
        self.run_at(WED_11_05)
        self.assertTrue(self.saved()["items"][self.key()]["stale"])
        self.assertNotIn("SECRET456", self.io.published[-1])

    def test_missing_local_file_is_empty_and_clears_previous_failure(self):
        self.assertEqual(self.host.project_planners(), {"ok": True, "failures": []})
        self.store(self.failed())
        self.run_at(WED_10_05)
        os.remove(self.projects)
        self.run_at(WED_11_05)
        self.assertEqual(self.saved()["items"], {})
        self.assertIn("## Cleared since last update", self.io.published[-1])

    def test_running_retrying_resolved_closed_and_replaced_runs_clear(self):
        retry = {"id": self.RUN, "error": "429 usage limit", "restarts": 2,
                 "recovery": {"pending": {"resumeAt": "2026-09-30T12:05:00Z"}}}
        cases = [(None, {}), ({"id": self.RUN, "agentId": "running-agent"}, {}),
                 (retry, {}), (self.failed(ownerAsked=False), {}),
                 (self.failed(approved={"plan": "approved"}), {}),
                 (self.failed(), {"closedPlanner": self.RUN}),
                 ({"id": "new-run", "agentId": "replacement"}, {})]
        for planner, extra in cases:
            with self.subTest(planner=planner, extra=extra):
                self.store(self.failed())
                self.run_at(WED_10_05)
                self.store(planner, **extra)
                self.run_at(WED_11_05)
                self.assertNotIn(self.key(), self.saved()["items"])
                self.assertIn(self.key(), [e["payload"]["key"] for e in self.saved()["cleared"]])
        self.store(self.failed(id="new-failed-run"))
        self.run_at(WED_11_05)
        self.assertEqual(set(self.saved()["items"]), {self.key(run="new-failed-run")})
        self.assertIn(self.PROJECT, self.io.comments[-1][2])

    def test_pending_failure_survives_delivery_failure_even_after_resolution(self):
        self.store(self.failed())
        self.io.comment_error = digest.LinearError("cannot notify")
        self.run_at(WED_10_05)
        self.assertIn(self.key(), self.saved()["pending"])
        self.store(None)
        self.run_at(WED_11_05)
        self.assertEqual(self.saved()["items"], {})
        self.assertEqual(self.saved()["pending"][self.key()]["clearedAt"], WED_11_05)
        self.io.comment_error = None
        self.run_at(at("2026-09-30T10:05:00Z"))
        self.assertIn("cleared", self.io.comments[-1][2])
        self.assertIn(f"Plan / Skip on {digest.HOST_NAME}", self.io.comments[-1][2])
        self.assertEqual(self.saved()["pending"], {})

    def test_remote_snapshot_identity_and_unknown_sources_are_independent(self):
        self.store(self.failed())
        with mock.patch.object(self.host, "agents", return_value=([], {})), \
             mock.patch.object(self.host, "permissions", return_value={}), \
             mock.patch.object(self.host, "open_reviews", return_value={}), \
             mock.patch.object(self.host, "limit_resumes", return_value={"pending": {}, "started": set()}):
            snapshot = json.loads(json.dumps(self.host.snapshot()))
        self.assertNotIn("SECRET456", json.dumps(snapshot))
        remote = digest.HostIO(sync_repo=False)
        remote._targets = ["mirko@mac", "server087"]
        remote._remotes = None
        with mock.patch.object(digest, "run_cmd", return_value=json.dumps(snapshot)):
            remote.remotes()
        self.io.planner_sources = remote.planner_sources
        self.run_at(WED_10_05)
        self.assertEqual(set(self.saved()["items"]),
                         {self.key(), self.key("mirko@mac"), self.key("server087")})
        self.assertEqual(self.saved()["items"][self.key("mirko@mac")]["payload"]["unit"],
                         "planners@mirko@mac")
        self.assertIn("Plan / Skip on mirko@mac", self.io.published[-1])
        self.store(None)
        remote._remotes[0].pop("projectPlanners")  # old peer: unknown, not healthy/empty
        remote._remotes[1]["projectPlanners"] = {"ok": False, "category": "unreadable response"}
        self.run_at(WED_11_05)
        self.assertEqual(set(self.saved()["items"]), {self.key("mirko@mac"), self.key("server087")})
        self.assertTrue(all(e["stale"] for e in self.saved()["items"].values()))
        remote._remotes = []
        remote._unreachable = {"mirko@mac": "timeout", "server087": "network"}
        self.run_at(WED_11_05)
        self.assertTrue(all(e["stale"] for e in self.saved()["items"].values()))
        self.assertIn("planners@mirko@mac: timeout", self.io.published[-1])
        remote._unreachable = {}
        remote._remotes = [{"_host": h, "projectPlanners": {"ok": True, "failures": []}}
                           for h in remote._targets]
        self.run_at(at("2026-09-30T10:05:00Z"))
        self.assertEqual(self.saved()["items"], {})

    def test_unknown_local_source_does_not_keep_resolved_remote_failure(self):
        self.store(self.failed())
        source = self.host.project_planners()
        self.io.planner_sources = lambda: {digest.HOST_NAME: self.host.project_planners(), "mac": source}
        self.run_at(WED_10_05)
        source = {"ok": True, "failures": []}
        with open(self.projects, "w") as f:
            f.write("{not json")
        self.run_at(WED_11_05)
        self.assertEqual(set(self.saved()["items"]), {self.key()})
        self.assertTrue(self.saved()["items"][self.key()]["stale"])
        self.assertIn(self.key("mac"), [e["payload"]["key"] for e in self.saved()["cleared"]])

    def test_failed_replacement_has_new_identity_and_notification(self):
        self.store(self.failed())
        self.run_at(WED_10_05)
        self.store(self.failed(id="new-failed-run", agentId="replacement"))
        self.run_at(WED_11_05)
        self.assertEqual(set(self.saved()["items"]), {self.key(run="new-failed-run")})
        self.assertEqual(self.saved()["items"][self.key(run="new-failed-run")]["firstSeen"], WED_11_05)
        self.assertEqual(len(self.io.comments), 2)
        self.assertIn(self.key(), [e["payload"]["key"] for e in self.saved()["cleared"]])

    def test_malformed_remote_source_is_unknown_and_never_publishes_its_raw_error(self):
        self.store(self.failed())
        good = self.host.project_planners()
        source = good
        self.io.planner_sources = lambda: {digest.HOST_NAME: good, "mac": source}
        self.run_at(WED_10_05)
        for bad in ([], {"ok": True, "failures": "SECRET456"},
                    {"ok": True, "failures": [{"projectId": self.PROJECT, "runId": self.RUN,
                                               "category": "SECRET456"}]},
                    {"ok": False, "category": "SECRET456"}):
            with self.subTest(source=bad):
                source = bad
                self.run_at(WED_11_05)
                self.assertTrue(self.saved()["items"][self.key("mac")]["stale"])
                self.assertFalse(self.saved()["items"][self.key()]["stale"])
                self.assertNotIn("SECRET456", self.io.published[-1])

    def test_planner_collection_is_independent_of_agents_and_repository_reads(self):
        self.store(self.failed())
        self.run_at(WED_10_05)
        self.store(None)
        self.io.repo_error = TimeoutError()
        with mock.patch.object(self.io, "agents", side_effect=TimeoutError()):
            self.run_at(WED_11_05)
        self.assertNotIn(self.key(), self.saved()["items"])
        self.store(self.failed())
        with mock.patch.object(self.io, "agents", side_effect=TimeoutError()):
            self.run_at(at("2026-09-30T10:05:00Z"))
        self.assertFalse(self.saved()["items"][self.key()]["stale"])


class BackfillTest(unittest.TestCase):
    NOW = at("2026-10-07T09:00:00Z")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "state.json")
        self.lock = os.path.join(self.tmp.name, "lock")
        self.history = os.path.join(self.tmp.name, "history")
        deploy = deploy_item("batch-service")
        state = {**digest.empty_state(),
                 "items": {"pr:917:draft": {"payload": pr_item(917, "draft"), "firstSeen": WED_08_05,
                                            "lastSeen": WED_10_05, "stale": False}},
                 "pending": {deploy["key"]: {"payload": deploy, "firstSeen": WED_09_05, "clearedAt": WED_10_05}},
                 "cleared": [{"payload": deploy, "firstSeen": WED_09_05, "lastSeen": WED_09_05, "stale": False,
                              "clearedAt": WED_10_05},
                             {"payload": lock_item(), "firstSeen": WED_08_05, "lastSeen": WED_08_05, "stale": False,
                              "clearedAt": WED_09_05}]}
        with open(self.state, "w") as f:
            json.dump(state, f)
        with open(self.state, "rb") as f:
            self.state_bytes = f.read()

    def tearDown(self):
        self.tmp.cleanup()

    def backfill(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return digest.backfill_history(self.state, self.history, self.lock, self.NOW)

    def test_backfill_writes_opened_and_cleared_lines_once(self):  # AC-5
        self.assertEqual(self.backfill(), 0)
        lines = read_lines(os.path.join(self.history, "history-backfill.jsonl"))
        deploy_key = deploy_item("batch-service")["key"]
        self.assertEqual([(line["t"], line["event"], line["key"]) for line in lines], [
            ("2026-09-30T06:05:00Z", "opened", "lock-orphan:TUC-301"),
            ("2026-09-30T06:05:00Z", "opened", "pr:917:draft"),
            ("2026-09-30T07:05:00Z", "opened", deploy_key),
            ("2026-09-30T07:05:00Z", "cleared", "lock-orphan:TUC-301"),
            ("2026-09-30T08:05:00Z", "cleared", deploy_key)])
        for line in lines:
            self.assertEqual(set(line), ITEM_FIELDS | {"src"})
            self.assertEqual((line["src"], line["owner"], line["auto"], line["stale"]), ("backfill", None, None, False))
        self.assertEqual(lines[1]["kind"], "pulls: failed: ci / Lint")
        with open(f"{self.state}.bak-20261007-backfill", "rb") as f:
            self.assertEqual(f.read(), self.state_bytes)
        with open(self.state, "rb") as f:
            self.assertEqual(f.read(), self.state_bytes)
        self.assertEqual(self.backfill(), 1)  # ran already: refused
        self.assertEqual(read_lines(os.path.join(self.history, "history-backfill.jsonl")), lines)

    def test_failure_before_the_rename_leaves_no_file(self):  # AC-5
        with mock.patch.object(digest.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.backfill()
        self.assertEqual(os.listdir(self.history), [])

    def test_held_lock_exits_75(self):  # AC-5
        with open(self.lock, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.backfill(), 75)
        self.assertFalse(os.path.exists(self.history))


TREND = {"week": "2026-W41", "generatedAt": "2026-10-12T05:31:00Z",
         "window": {"this": {"from": "2026-10-05T05:31:00Z", "to": "2026-10-12T05:31:00Z"},
                    "last": {"from": "2026-09-28T05:31:00Z", "to": "2026-10-05T05:31:00Z"}},
         "headline": {
             "this": {"ownerTrue": 12, "mergedPrs": 29, "ownerPerMergedPr": 0.4138, "clearedWithoutOwner": 19,
                      "clearedKnownOwner": 30, "clearedUnknownOwner": 4, "shareClearedWithoutOwner": 0.6333,
                      "medianHoursToClear": 3.1, "complete": True},
             "last": {"ownerTrue": 10, "mergedPrs": None, "ownerPerMergedPr": None, "clearedWithoutOwner": 11,
                      "clearedKnownOwner": 20, "clearedUnknownOwner": 2, "shareClearedWithoutOwner": 0.55,
                      "medianHoursToClear": 4.0, "complete": False}},
         "kinds": [{"kind": "pulls: draft, not published", "thisWeek": 12, "lastWeek": 8, "complete": True},
                   {"kind": "agents: in error: rate limit", "thisWeek": 5, "lastWeek": 0, "complete": False}]}


class TrendTest(RunCase):
    def test_render_shows_headline_and_top_kinds(self):  # AC-13
        state = digest.empty_state()
        state["cleared"] = [{"payload": deploy_item("batch-service"), "firstSeen": WED_09_05, "clearedAt": WED_10_05}]
        out = digest.render(state, [], WED_10_05, trend=TREND)
        self.assertLess(out.index("## Decision candidates"), out.index("## Trend"))
        self.assertLess(out.index("## Trend"), out.index("## Cleared since last update"))

    def test_trend_metrics_keep_current_previous_and_unknown_evidence_distinct(self):
        out = digest.render(digest.empty_state(), [], WED_10_05, trend=TREND)
        lines = out.splitlines()
        per_pr = next(line for line in lines if line.startswith("- New problems with owner/wait flag per merged PR:"))
        current, previous = per_pr.split(" — last week ")
        self.assertIn("0.41 (12 flagged problems / 29 merged PRs)", current)
        self.assertNotIn("not enough data", current)
        self.assertIn("unknown (10 flagged problems / unknown merged PRs)", previous)
        self.assertIn("not enough data", previous)
        share = next(line for line in lines if line.startswith("- Share of cleared problems without recorded owner/wait flag:"))
        current, previous = share.split(" — last week ")
        self.assertIn("63 % (19 of 30 with known flag, 4 unknown)", current)
        self.assertNotIn("not enough data", current)
        self.assertIn("55 % (11 of 20 with known flag, 2 unknown)", previous)
        self.assertIn("not enough data", previous)
        median = next(line for line in lines if line.startswith("- Sampled median time to clear (all cleared, including backlog):"))
        current, previous = median.split(" — last week ")
        self.assertIn(": 3.1 h", current)
        self.assertNotIn("not enough data", current)
        self.assertIn("4.0 h", previous)
        self.assertIn("not enough data", previous)
        kinds = {line.strip().rsplit(": ", 1)[0]: line.rsplit(": ", 1)[1]
                 for line in lines if line.startswith("  - pulls:") or line.startswith("  - agents:")}
        self.assertEqual(kinds["- pulls: draft, not published"], "12 vs 8")
        self.assertIn("5 vs 0", kinds["- agents: in error: rate limit"])
        self.assertIn("not enough data", kinds["- agents: in error: rate limit"])

    def test_render_without_trend_says_not_computed_yet(self):  # AC-13
        out = digest.render(digest.empty_state(), [], WED_10_05)
        self.assertIn("## Trend\n\n- Trend: not computed yet\n", out)

    def test_run_publishes_the_trend_and_survives_a_bad_file(self):  # AC-13
        with open(self.trend, "w") as f:
            json.dump(TREND, f)
        self.run_at(WED_10_05)
        self.assertIn("## Trend (week to 12.10.2026)", self.io.published[-1])
        for bad in ("{not json", json.dumps({"week": "2026-W41"})):
            with open(self.trend, "w") as f:
                f.write(bad)
            self.assertEqual(self.run_at(WED_11_05), 0)
            self.assertIn("- Trend: not computed yet", self.io.published[-1])
        with open(digest.LOG) as f:
            self.assertEqual(f.read().count("WARN trend.json unreadable (unreadable response)"), 2)
        os.remove(self.trend)
        self.assertIsNone(digest.load_trend(self.trend))


def agent_payload(key, unit, group):
    return {"key": key, "unit": unit, "section": "agents", "group": group, "attention": True,
            "title": "agent x \"secret plan\"", "detail": "in error: other error", "ticket": "TUC-1"}


REMOTE = "mirko@x"
NO_RESUMES = {"pending": {}, "started": set()}


def evidence(pr=None, crashes=None, resumes=NO_RESUMES, remote_pr=None, remote_crashes=None, remote_resumes=None,
             planners=None):
    """Per-host evidence as HostIO.evidence() builds it ("" this host, REMOTE the other one):
    raw record files go through the same normalizers; None is an unreadable or absent source."""
    def rows(normalize, data):
        return None if data is None else normalize(data)
    return {"prWatch": {"": rows(digest.normalize_pr_watch, pr), REMOTE: rows(digest.normalize_pr_watch, remote_pr)},
            "crashes": {"": rows(digest.normalize_crashes, crashes),
                        REMOTE: rows(digest.normalize_crashes, remote_crashes)},
            "limitResumes": {"": resumes, REMOTE: remote_resumes},
            "plannerRecovery": planners or {}}


class EvidenceTest(unittest.TestCase):
    def events(self, evidence, units=({"unit": "agents", "ok": True},)):
        payloads = [agent_payload("agent-error:r1", f"agents@{REMOTE}", "error"),
                    agent_payload("agent-waiting:r2:p1", f"agents@{REMOTE}", "waiting"),
                    agent_payload("agent-error:l1", "agents", "error"),
                    agent_payload("agent-waiting:l2:2026-10-01T10:00:00Z", "agents", "waiting"),
                    pr_item(917, "draft"), pr_item(918, "draft"), lock_item()]
        merged = {"items": {p["key"]: {"payload": p, "firstSeen": WED_09_05, "lastSeen": WED_10_05, "stale": False}
                            for p in payloads}}
        return digest.history_events({}, merged, list(units), WED_10_05, host=digest.HOST_NAME,
                                     read_hosts=[digest.HOST_NAME, REMOTE], evidence=evidence)

    def flags(self, evidence):
        return {line["key"]: (line["owner"], line["auto"]) for line in self.events(evidence)[1:]}

    def test_owner_and_auto_come_from_the_records_at_this_run(self):  # AC-19
        lines = self.events(evidence(
            pr={digest.PULL_URL.format(917): {"nudges": {"draft": ["abc"]}, "escalated": False}}, remote_pr={},
            crashes={"l1": {"restarts": 2, "escalated": True, "error": "crash SECRET456"}}))
        self.assertEqual({line["key"]: (line["owner"], line["auto"]) for line in lines[1:]}, {
            "agent-error:r1": (None, None), "agent-waiting:r2:p1": (True, None), "agent-error:l1": (True, True),
            "agent-waiting:l2:2026-10-01T10:00:00Z": (True, False), "pr:917:draft": (False, True),
            "pr:918:draft": (False, False), "lock-orphan:TUC-301": (None, None)})
        hosts = {line["key"]: line["host"] for line in lines[1:]}
        self.assertEqual((hosts["agent-error:r1"], hosts["agent-waiting:r2:p1"], hosts["agent-error:l1"], hosts["pr:917:draft"]),
                         (REMOTE, REMOTE, digest.HOST_NAME, None))
        self.assertNotIn("SECRET456", json.dumps(lines))
        self.assertNotIn("secret plan", json.dumps(lines))

    def test_unreadable_records_give_unknown(self):  # AC-19
        self.assertEqual(self.flags(evidence()), {
            "agent-error:r1": (None, None), "agent-waiting:r2:p1": (True, None), "agent-error:l1": (None, None),
            "agent-waiting:l2:2026-10-01T10:00:00Z": (True, None), "pr:917:draft": (None, None),
            "pr:918:draft": (None, None), "lock-orphan:TUC-301": (None, None)})

    def test_started_limit_resume_credits_automation_others_and_an_unreadable_store_do_not(self):  # TUC-1206
        started = self.flags(evidence(crashes={}, resumes={"pending": {"l1": 1.0}, "started": {"l1"}}))
        self.assertEqual(started["agent-error:l1"], (False, True))
        self.assertEqual(started["agent-waiting:l2:2026-10-01T10:00:00Z"], (True, False))
        for schedules in ({"pending": {"l1": 1.0}, "started": set()}, {"pending": {}, "started": set()}):
            self.assertEqual(self.flags(evidence(crashes={}, resumes=schedules))["agent-error:l1"], (False, False))
        self.assertEqual(self.flags(evidence(crashes={}, resumes=None))["agent-error:l1"], (False, None))
        # A started schedule is known automation even when the crash record cannot be read.
        unreadable_crashes = self.flags(evidence(resumes={"pending": {}, "started": {"l1"}}))
        self.assertEqual(unreadable_crashes["agent-error:l1"], (None, True))
        self.assertEqual(unreadable_crashes["agent-error:r1"], (None, None))  # another host's item

    def test_a_remote_agent_reads_only_its_own_hosts_records(self):  # TUC-1252 AC-2
        escalated = {"r1": {"restarts": 0, "escalated": True}}
        completed = {REMOTE: planner_source(completed=[
            planner_confirmed("proj-1", "run-1", "req-1", "agent-n1", WED_09_05, failed="r1")])}
        # The crash record escalated the agent; its own host's planner restarted it.
        found = self.flags(evidence(remote_crashes=escalated, remote_resumes=NO_RESUMES, planners=completed))
        self.assertEqual(found["agent-error:r1"], (True, True))
        # The same restart proves automation while the crash records cannot be read.
        self.assertEqual(self.flags(evidence(remote_resumes=None, planners=completed))["agent-error:r1"], (None, True))
        self.assertEqual(self.flags(evidence(remote_crashes={"r1": {"restarts": 3}}))["agent-error:r1"], (False, True))
        self.assertEqual(self.flags(evidence(remote_crashes={}, remote_resumes={"pending": {}, "started": {"r1"}}))
                         ["agent-error:r1"], (False, True))
        # Records of the wrong host never credit: this host's crash, resume and planner evidence.
        elsewhere = evidence(crashes={"r1": {"restarts": 1, "escalated": True}}, resumes={"pending": {}, "started": {"r1"}},
                             remote_crashes={}, remote_resumes=NO_RESUMES,
                             planners={"": planner_source(completed=[
                                 planner_confirmed("proj-1", "run-1", "req-1", "agent-n1", WED_09_05, failed="r1")])})
        self.assertEqual(self.flags(elsewhere)["agent-error:r1"], (False, False))
        mirrored = evidence(crashes={}, remote_crashes={"l1": {"restarts": 1, "escalated": True}},
                            remote_resumes={"pending": {}, "started": {"l1"}})
        self.assertEqual(self.flags(mirrored)["agent-error:l1"], (False, False))

    def test_pull_request_flags_combine_per_flag_across_hosts(self):  # TUC-1252 AC-3
        nudged = {digest.PULL_URL.format(917): {"nudges": {"draft": ["abc"]}}}
        escalated = {digest.PULL_URL.format(917): {"escalated": True}}
        cases = [
            (evidence(pr={}, remote_pr=nudged), (False, True), (False, False)),
            (evidence(pr=None, remote_pr=escalated), (True, None), (None, None)),
            (evidence(pr=escalated, remote_pr=nudged), (True, True), (False, False)),
            (evidence(pr={}, remote_pr={}), (False, False), (False, False)),
            (evidence(pr={}, remote_pr=None), (None, None), (None, None)),
            # Another repository's pull request 917 never credits tuchel-platform's.
            (evidence(pr={"https://github.com/other/repo/pull/917": {"escalated": True, "nudges": {"x": ["a"]}}},
                      remote_pr={}), (False, False), (False, False)),
        ]
        for found, pr917, pr918 in cases:
            with self.subTest(prWatch=found["prWatch"]):
                lines = self.events(found)
                keys = [line["key"] for line in lines[1:]]
                self.assertEqual(len(keys), len(set(keys)))  # one line per item, however many hosts
                flags = {line["key"]: (line["owner"], line["auto"]) for line in lines[1:]}
                self.assertEqual((flags["pr:917:draft"], flags["pr:918:draft"]), (pr917, pr918))

    def test_a_pull_request_waiting_on_the_owner_stays_owner_true(self):
        payload = pr_item(917, "review")
        payload["group"] = "waiting"
        self.assertEqual(digest.item_evidence(payload["key"], payload, None, digest.HOST_NAME,
                                              evidence(pr={}, remote_pr={})), (True, False))

    def test_unit_listed_read_and_failed_counts_as_failed(self):
        lines = self.events(evidence(),
                            units=[{"unit": "pulls", "ok": True}, {"unit": "pulls", "ok": False, "category": "timeout"}])
        self.assertEqual(lines[0]["units"], {"pulls": False, "pulls/917": True, "pulls/918": True})

    def test_the_one_greptile_request_counts_as_automation(self):  # TUC-1208 AC-7, TUC-2427
        found = self.flags(evidence(pr={digest.PULL_URL.format(917): {"greptile": [{"head": "a" * 40, "at": WED_09_05}]},
                                        digest.PULL_URL.format(918): {"greptile": []}},
                                    remote_pr={}, crashes={}))
        self.assertEqual((found["pr:917:draft"], found["pr:918:draft"]), ((False, True), (False, False)))


def usage_bucket(*, requests=0, points=0, limits=(None, None), limited=0, blockedMs=0, callers=None, outside=None):
    """One pool of one UTC hour of linear-usage.json, as the plugin writes it (TUC-1291)."""
    return {"limits": {"requests": limits[0], "points": limits[1]}, "requests": requests, "points": points,
            "estimatedPoints": 0, "limited": limited, "blockedMs": blockedMs,
            "refused": {"background": 0, "interactive": 0},
            "minRemaining": {"requests": None, "points": None},
            "outside": outside or {"points": {"spent": 0, "observedMs": 0}, "requests": {"spent": 0, "observedMs": 0}},
            "callers": callers or {}}


def usage_file(hours):
    return {"version": 1, "hours": hours}


def usage_caller(requests, points, refused=0):
    return {"requests": requests, "points": points, "refused": refused}


def usage_outside(points=0, requests=0, observedMs=0):
    return {"points": {"spent": points, "observedMs": observedMs},
            "requests": {"spent": requests, "observedMs": observedMs}}


class LinearBudgetTest(RunCase):
    """The "## Linear budget" section and its items (TUC-1291). At 08:05 UTC the last full UTC
    hour is 07:00; WED_10_05 is 2026-09-30T08:05Z."""

    def test_section_shows_the_last_full_hour_callers_and_outside(self):  # AC-13
        self.io.usage_data = usage_file({
            "2026-09-30T07:00:00Z": {
                "app": usage_bucket(requests=124, points=460, limits=(200, 1500),
                                    callers={"ticket-agent": usage_caller(100, 300, refused=1),
                                             "review": usage_caller(20, 100), "digest": usage_caller(12, 56),
                                             "sidebar": usage_caller(2, 4)},
                                    outside=usage_outside(points=40, requests=5, observedMs=1_620_000)),
                "key": usage_bucket(requests=12, points=30)},
            "2026-09-29T22:00:00Z": {
                "app": usage_bucket(requests=300, points=900, limits=(200, 1500), limited=3, blockedMs=756_000,
                                    callers={"ticket-agent": usage_caller(280, 880)}),
                "key": usage_bucket(requests=40, points=90, limits=(60, 100), limited=1, blockedMs=300_000,
                                    callers={"digest": usage_caller(40, 90)})}})
        self.run_at(WED_10_05)
        self.assertIn(
            "## Linear budget\n\n"
            "- Paseo app: 124 requests (62 % of 200), 460 points (31 % of 1500) — last full hour 2026-09-30 07:00 UTC\n"
            "  - Top callers by points: ticket-agent 300 (65 %), review 100 (22 %), digest 56 (12 %)\n"
            "  - Sources: plugin 460 points / 134 requests, agent MCP none recorded\n"
            "  - Outside shared admission: ≈ 40 points (8 % of the hour), ≈ 5 requests (4 % of the hour)"
            " — observed 45 % of the hour\n"
            "- API key: 12 requests, 30 points — last full hour 2026-09-30 07:00 UTC\n"
            "  - Top callers by points: none\n"
            "  - Sources: plugin 0 points / 0 requests, agent MCP none recorded\n"
            "  - Outside shared admission: ≈ 0 points, ≈ 0 requests — observed 0 % of the hour\n"
            "\n"
            "### Limit reached (last 7 days)\n\n"
            "- 2026-09-29 22:00 UTC, Paseo app: blocked 13 min (3 rate-limited) — spender: ticket-agent\n"
            "- 2026-09-29 22:00 UTC, API key: blocked 5 min (1 rate-limited) — spender: digest\n",
            self.io.published[-1])
        self.assertEqual([key for key in self.saved()["items"] if key.startswith("linear-limit:")],
                         ["linear-limit:app:2026-09-29T22:00:00Z", "linear-limit:key:2026-09-29T22:00:00Z"])

    def test_outside_largest_is_named_as_the_spender(self):  # AC-13
        self.io.usage_data = usage_file({"2026-09-29T22:00:00Z": {"app": usage_bucket(
            requests=120, points=300, limits=(200, 1500), limited=5, blockedMs=1_800_000,
            callers={"ticket-agent": usage_caller(100, 300)},
            outside=usage_outside(points=900, requests=200, observedMs=3_600_000))}})
        self.run_at(WED_10_05)
        doc = self.io.published[-1]
        self.assertIn("- Paseo app: nothing recorded in the last full hour (2026-09-30 07:00 UTC)", doc)
        self.assertIn("- 2026-09-29 22:00 UTC, Paseo app: blocked 30 min (5 rate-limited) — "
                      "spender: outside shared admission (scripts, other hosts; agents' tools before the broker)", doc)
        item = self.saved()["items"]["linear-limit:app:2026-09-29T22:00:00Z"]["payload"]
        self.assertIn("spender: outside shared admission", item["detail"])

    def test_agent_mcp_is_measured_apart_from_the_plugin_and_outside(self):  # TUC-1323 AC-6
        self.io.usage_data = usage_file({
            "2026-09-30T07:00:00Z": {"app": usage_bucket(
                requests=60, points=1300, limits=(200, 1500),
                callers={"dispatch": usage_caller(40, 300), "mcp:get_issue": usage_caller(15, 900),
                         "mcp:add_comment": usage_caller(5, 100)},
                outside=usage_outside(points=50, requests=2, observedMs=3_600_000))},
            "2026-09-30T06:00:00Z": {"app": usage_bucket(
                requests=50, points=1400, limits=(200, 1500), limited=2, blockedMs=120_000,
                callers={"dispatch": usage_caller(30, 200), "mcp:search_issues": usage_caller(20, 1200)})}})
        self.run_at(WED_10_05)
        doc = self.io.published[-1]
        self.assertIn("  - Sources: plugin 300 points / 40 requests, agent MCP 1000 points / 20 requests\n"
                      "  - Outside shared admission: ≈ 50 points (4 % of the hour), ≈ 2 requests (3 % of the hour)", doc)
        self.assertIn("- 2026-09-30 06:00 UTC, Paseo app: blocked 2 min (2 rate-limited) — spender: mcp:search_issues", doc)

    def test_no_limited_hour_renders_none(self):  # AC-13
        self.io.usage_data = usage_file({"2026-09-30T07:00:00Z": {"app": usage_bucket(requests=5, points=5)}})
        self.run_at(WED_10_05)
        doc = self.io.published[-1]
        self.assertIn("- Paseo app: 5 requests, 5 points — last full hour 2026-09-30 07:00 UTC", doc)
        self.assertIn("### Limit reached (last 7 days)\n\n- none\n", doc)
        self.assertEqual(self.saved()["items"], {})

    def test_a_limited_hour_is_one_item_that_reaches_the_history_once(self):  # AC-14
        self.io.usage_data = usage_file({"2026-09-30T07:00:00Z": {"app": usage_bucket(
            requests=200, points=600, limits=(200, 1500), limited=2, blockedMs=120_000,
            callers={"ticket-agent": usage_caller(200, 600)})}})
        self.assertEqual(self.run_at(WED_10_05), 0)
        self.assertEqual(self.run_at(WED_11_05), 0)
        self.assertEqual([key for key in self.saved()["items"] if key.startswith("linear-limit:")],
                         ["linear-limit:app:2026-09-30T07:00:00Z"])
        item = self.saved()["items"]["linear-limit:app:2026-09-30T07:00:00Z"]["payload"]
        self.assertEqual(digest.item_kind(item), "linear: limit reached")
        self.assertFalse(item["attention"])
        self.assertIn("Paseo app 2026-09-30 07:00 UTC", item["title"])
        self.assertIn("2 min blocked", item["detail"])
        self.assertIn("spender: ticket-agent", item["detail"])
        self.assertEqual(self.saved()["pending"], {})
        self.assertEqual((self.io.comments, self.io.desktops), ([], []))
        lines = read_lines(os.path.join(self.history, "history.jsonl"))
        self.assertEqual([(line["event"], line["key"], line["kind"]) for line in lines if line["event"] != "run"],
                         [("opened", "linear-limit:app:2026-09-30T07:00:00Z", "linear: limit reached"),
                          ("open", "linear-limit:app:2026-09-30T07:00:00Z", "linear: limit reached")])

    def test_an_hour_older_than_a_day_is_listed_but_is_no_item(self):  # AC-14
        self.io.usage_data = usage_file({
            "2026-09-28T22:00:00Z": {"app": usage_bucket(limited=1, blockedMs=60_000)},   # 34 h before the run
            "2026-09-14T22:00:00Z": {"app": usage_bucket(limited=1, blockedMs=60_000)}})  # more than 7 days
        self.run_at(WED_10_05)
        doc = self.io.published[-1]
        self.assertIn("- 2026-09-28 22:00 UTC, Paseo app: blocked 1 min (1 rate-limited)", doc)
        self.assertNotIn("2026-09-14 22:00 UTC", doc)
        self.assertEqual(self.saved()["items"], {})

    def test_an_unreadable_file_marks_the_unit_and_keeps_previous_items(self):  # AC-13
        self.io.usage_data = usage_file({"2026-09-30T07:00:00Z": {"app": usage_bucket(
            limited=1, blockedMs=60_000, callers={"ticket-agent": usage_caller(10, 10)})}})
        self.assertEqual(self.run_at(WED_10_05), 0)
        for index, (error, category) in enumerate(((FileNotFoundError("no file"), "missing file"),
                                                 (digest.UsageUnreadable("version 2"), "unreadable response"))):
            self.io.usage_error = error
            self.assertEqual(self.run_at(WED_11_05 + index * digest.HOUR_S), 0)
            doc = self.io.published[-1]
            self.assertIn(f"- linear_budget: {category} (previous items kept)", doc)
            self.assertIn("- linear-usage.json not read this run (previous items kept)", doc)
            self.assertTrue(self.saved()["items"]["linear-limit:app:2026-09-30T07:00:00Z"]["stale"])
        runs = [line for line in read_lines(os.path.join(self.history, "history.jsonl")) if line["event"] == "run"]
        self.assertEqual([run["units"]["linear_budget"] for run in runs], [True, False, False])

    def test_run_without_usage_records_nothing(self):
        self.run_at(WED_10_05)
        doc = self.io.published[-1]
        self.assertIn("## Linear budget\n\n- nothing recorded yet\n", doc)
        self.assertIn("### Limit reached (last 7 days)\n\n- none\n", doc)
        self.assertEqual((self.saved()["items"], self.saved()["pending"]), ({}, {}))


class LinearUsageTest(unittest.TestCase):
    """The real reader of $PASEO_HOME/linear-tickets/linear-usage.json, without FakeIO."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "linear-usage.json")
        self._real_path = digest.LINEAR_USAGE
        digest.LINEAR_USAGE = self.path

    def tearDown(self):
        digest.LINEAR_USAGE = self._real_path
        self.tmp.cleanup()

    def write(self, content):
        with open(self.path, "w") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))

    def test_missing_bad_json_version_and_wrong_types_are_unreadable(self):  # AC-13
        io = digest.HostIO()
        with self.assertRaises(FileNotFoundError):
            io.linear_usage()
        good = usage_file({"2026-09-30T07:00:00Z": {"app": usage_bucket(requests=1, points=2)}})
        bad = ["{not json", {"version": 2, "hours": {}}, {"hours": {}}, {"version": 1, "hours": []},
               {"version": 1, "hours": {"yesterday": {"app": usage_bucket()}}},
               {"version": 1, "hours": {"2026-09-30T07:00:00Z": {"app": {**usage_bucket(), "points": "460"}}}},
               {"version": 1, "hours": {"2026-09-30T07:00:00Z": {"app": {**usage_bucket(), "outside": {}}}}}]
        for content in bad:
            self.write(content)
            with self.assertRaises(digest.UsageUnreadable):
                io.linear_usage()
        self.write(good)
        self.assertEqual(io.linear_usage(), good)
        self.assertEqual((digest.error_category(FileNotFoundError()), digest.error_category(digest.UsageUnreadable())),
                         ("missing file", "unreadable response"))

    def test_non_finite_counts_never_abort_digest_collection(self):
        valid = usage_file({"2026-09-30T07:00:00Z": {"app": usage_bucket(limited=1)}})
        for value in ("1e999", "NaN", "Infinity", "9" * 400):
            with self.subTest(value=value):
                self.write(json.dumps(valid).replace('"blockedMs": 0', '"blockedMs": ' + value))
                with self.assertRaises(digest.UsageUnreadable):
                    digest.HostIO().linear_usage()


def planner_row(project, run, resume, state="scheduled", failed=None):
    """One normalized pending planner row as the digest consumes it."""
    row = {"projectId": project, "runId": run, "resumeAt": iso(resume), "state": state}
    if failed:
        row["failedAgentId"] = failed
    return row


def planner_confirmed(project, run, request, agent, confirmed, failed=None):
    """One normalized completed planner restart (plannerLimitRestarts evidence)."""
    row = {"projectId": project, "runId": run, "requestId": request, "agentId": agent, "confirmedAt": iso(confirmed)}
    if failed:
        row["failedAgentId"] = failed
    return row


def planner_source(pending=(), completed=()):
    """One host's normalized version 1 planner recovery source."""
    return {"version": 1, "pending": list(pending), "completed": list(completed)}


def raw_planner_run(identity="root-1", resume_at="2026-09-30T12:05:00Z", *, handled=None, agent_id=None,
                    claim=None, owner_asked=False):
    """One raw projects.json run record as project-flow.ts writes it (TUC-1303/TUC-1346)."""
    run = {"id": "run-1", "listedAt": "2026-09-28T00:00:00Z", "tickets": 0}
    if agent_id is not None:
        run["agentId"] = agent_id
    if owner_asked:
        run["ownerAsked"] = True
    recovery = {"attempt": 0, "claims": [],
                "pending": {"identity": identity, "error": "usage limit", "model": None,
                            "failedAt": "2026-09-30T08:05:00Z", "resumeAt": resume_at,
                            "fallbackAt": resume_at, "jitterMs": 60_000, "basis": "default", "selector": None}}
    if handled is not None:
        recovery["handledAgentId"] = handled
    if claim is not None:
        recovery["claim"] = {"requestId": claim, "at": "2026-09-30T08:05:00Z"}
    run["recovery"] = recovery
    return run


class PlannerRecoveryParseTest(unittest.TestCase):
    """TUC-1346: projects.json evidence normalizes to opaque, versioned planner rows only."""

    def test_legacy_and_missing_evidence_is_an_empty_version_one_record(self):
        empty = {"version": 1, "pending": [], "completed": []}
        for raw in ({}, {"~repairs": None}, {"p1": {"planner": None}},
                    {"p1": {"planner": {"id": "run-1", "listedAt": "2026-09-28T00:00:00Z", "tickets": 0}}}):
            self.assertEqual(digest.parse_planner_recovery(raw, WED_10_05), empty)

    def test_a_malformed_consumed_field_rejects_the_whole_read(self):
        valid = raw_planner_run()
        bad = [None, [],
               {"p1": []},
               {"p1": {"planner": "run-1"}},
               {"p1": valid | {"plannerLimitRestarts": {}}},
               {"p1": {"planner": {"id": 7, "recovery": valid["recovery"]}}},
               {"p1": {"planner": {"id": "run-1", "ownerAsked": "yes", "recovery": valid["recovery"]}}},
               {"p1": {"planner": {"id": "run-1", "recovery": {"pending": "junk"}}}},
               {"p1": {"planner": {"id": "run-1", "recovery": {"pending": valid["recovery"]["pending"], "claim": {}}}}},
               {"p1": {"planner": {"id": "run-1", "recovery": {"pending": valid["recovery"]["pending"],
                                                               "claim": {"requestId": "saved", "at": "not a time"}}}}},
               {"p1": {"planner": {"id": "run-1", "recovery": {"pending": {"identity": "a", "resumeAt": "not a time"}}}}},
               {"p1": {"planner": None, "plannerLimitRestarts": ["junk"]}},
               {"p1": {"planner": None, "plannerLimitRestarts": [{"runId": "r", "requestId": "q"}]}},
               {"p1": {"planner": None, "plannerLimitRestarts": [{"runId": "r", "requestId": "q", "agentId": "a",
                                                                  "confirmedAt": "yesterday"}]}}]
        for raw in bad:
            self.assertIsNone(digest.parse_planner_recovery(raw, WED_10_05))

    def test_repairs_are_ignored_even_when_they_are_malformed(self):
        raw = {"~repairs": {"p1": {"planner": {"id": "run-9",
                                               "recovery": {"pending": {"identity": "x", "resumeAt": "garbage"}}}}},
               "p1": {"planner": None, "plannerLimitRestarts": []}}
        self.assertEqual(digest.parse_planner_recovery(raw, WED_10_05), {"version": 1, "pending": [], "completed": []})

    def test_pending_normalizes_state_and_only_an_explicit_failed_root(self):
        raw = {
            "p-scheduled": {"planner": raw_planner_run(identity="root-1", handled="root-1")},
            "p-claimed": {"planner": raw_planner_run(identity="root-1", handled="root-1", claim="planner-run-1-limit-1")},
            "p-held": {"planner": raw_planner_run(identity="root-1", handled="root-1", owner_asked=True)},
            "p-agent": {"planner": raw_planner_run(identity="root-2", agent_id="root-2")},
            "p-request": {"planner": raw_planner_run(identity="planner-run-1-limit-1")}}
        rows = {row["projectId"]: row for row in digest.parse_planner_recovery(raw, WED_10_05)["pending"]}
        self.assertEqual(rows["p-scheduled"], {"projectId": "p-scheduled", "runId": "run-1",
                                               "resumeAt": "2026-09-30T12:05:00Z", "state": "scheduled",
                                               "failedAgentId": "root-1"})
        self.assertEqual([rows[p]["state"] for p in ("p-claimed", "p-held")], ["claimed", "held"])
        self.assertEqual(rows["p-agent"]["failedAgentId"], "root-2")
        self.assertNotIn("failedAgentId", rows["p-request"])

    def test_only_structured_fields_survive_and_no_free_text_is_emitted(self):
        raw = {"p1": {
            "planner": {**raw_planner_run(identity="root-1", handled="root-1"),
                        "error": "usage limit SECRET-ERROR", "listed": ["TUC-1"], "approved": {"plan": "SECRET-PLAN"}},
            "waiting": {"TUC-2": "SECRET-WAITING"},
            "plannerLimitRestarts": [{"runId": "run-1", "requestId": "req-1", "agentId": "agent-1",
                                      "confirmedAt": "2026-09-30T07:00:00Z", "error": "SECRET-ERROR",
                                      "plan": "SECRET-PLAN"}]}}
        found = digest.parse_planner_recovery(raw, WED_10_05)
        text = json.dumps(found, sort_keys=True)
        for sentinel in ("SECRET-ERROR", "SECRET-PLAN", "SECRET-WAITING", "TUC-1", "TUC-2"):
            self.assertNotIn(sentinel, text)
        self.assertEqual(found["pending"], [{"projectId": "p1", "runId": "run-1", "resumeAt": "2026-09-30T12:05:00Z",
                                             "state": "scheduled", "failedAgentId": "root-1"}])
        self.assertEqual(found["completed"], [{"projectId": "p1", "runId": "run-1", "requestId": "req-1",
                                               "agentId": "agent-1", "confirmedAt": "2026-09-30T07:00:00Z"}])

    def test_completions_expire_at_read_time_and_the_eight_day_boundary_is_inclusive(self):
        now = at("2026-10-07T09:00:00Z")
        raw = {"p1": {"planner": None, "plannerLimitRestarts": [
            {"runId": "r-fresh", "requestId": "q1", "agentId": "a1", "confirmedAt": iso(now)},
            {"runId": "r-keep", "requestId": "q2", "agentId": "a2",
             "confirmedAt": iso(now - digest.PLANNER_HISTORY_S)},
            {"runId": "r-old", "requestId": "q3", "agentId": "a3",
             "confirmedAt": iso(now - digest.PLANNER_HISTORY_S - 1)},
            {"runId": "r-future", "requestId": "q4", "agentId": "a4", "confirmedAt": iso(now + 60)}]}}
        self.assertEqual([row["runId"] for row in digest.parse_planner_recovery(raw, now)["completed"]],
                         ["r-fresh", "r-keep"])

    def test_the_snapshot_form_rejects_unknown_versions_and_strips_extras(self):
        for version in (2, "1", True, 1.0, None):
            self.assertIsNone(digest.parse_planner_snapshot({"version": version, "pending": [], "completed": []},
                                                            WED_10_05))
        for bad in (None, {}, {"version": 1}, {"version": 1, "pending": {}, "completed": []},
                    {"version": 1, "pending": [{"projectId": "p1", "runId": "run-1", "resumeAt": "x",
                                                "state": "scheduled"}], "completed": []},
                    {"version": 1, "pending": [{"projectId": "p1", "runId": "run-1",
                                                "resumeAt": "2026-09-30T12:05:00Z", "state": "waiting"}],
                     "completed": []}):
            self.assertIsNone(digest.parse_planner_snapshot(bad, WED_10_05))
        good = {"version": 1,
                "pending": [{"projectId": "p1", "runId": "run-1", "resumeAt": "2026-09-30T12:05:00Z",
                             "state": "scheduled", "error": "SECRET"}],
                "completed": [{"projectId": "p1", "runId": "run-1", "requestId": "q1", "agentId": "a1",
                               "confirmedAt": "2026-09-30T07:00:00Z", "plan": "SECRET"}],
                "extra": "SECRET"}
        self.assertEqual(digest.parse_planner_snapshot(good, WED_10_05),
                         {"version": 1,
                          "pending": [{"projectId": "p1", "runId": "run-1",
                                       "resumeAt": "2026-09-30T12:05:00Z", "state": "scheduled"}],
                          "completed": [{"projectId": "p1", "runId": "run-1", "requestId": "q1",
                                         "agentId": "a1", "confirmedAt": "2026-09-30T07:00:00Z"}]})


class PlannerHostIOTest(unittest.TestCase):
    """The real HostIO reader of $PASEO_HOME/linear-tickets/projects.json (TUC-1346)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "projects.json")
        self._real = digest.PROJECTS
        digest.PROJECTS = self.path

    def tearDown(self):
        digest.PROJECTS = self._real
        self.tmp.cleanup()

    def write(self, data):
        with open(self.path, "w") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))

    def test_a_missing_file_is_empty_legacy_data_and_a_broken_one_is_not_read(self):
        self.assertEqual(digest.HostIO(sync_repo=False, remotes=False).planner_recovery(WED_10_05),
                         {"": {"version": 1, "pending": [], "completed": []}})
        for text in ("{not json",
                     json.dumps({"p1": {"planner": {"id": "run-1",
                                                    "recovery": {"pending": {"identity": "a",
                                                                             "resumeAt": "bad"}}}}}),
                     json.dumps({"p1": {"planner": None, "plannerLimitRestarts": {}}})):
            self.write(text)
            self.assertIsNone(digest.HostIO(sync_repo=False, remotes=False).planner_recovery(WED_10_05)[""])

    def test_the_file_is_read_once_and_the_normalized_expiry_is_cached(self):
        now = at("2026-10-07T09:00:00Z")
        self.write({"p1": {"planner": None, "plannerLimitRestarts": [
            {"runId": "r1", "requestId": "q1", "agentId": "a1",
             "confirmedAt": iso(now - digest.PLANNER_HISTORY_S)}]}})
        host = digest.HostIO(sync_repo=False, remotes=False)
        first = host.planner_recovery(now)
        self.assertEqual([row["runId"] for row in first[""]["completed"]], ["r1"])
        self.write({"p1": {"planner": None, "plannerLimitRestarts": [
            {"runId": "r2", "requestId": "q2", "agentId": "a2", "confirmedAt": iso(now)}]}})
        self.assertEqual(host.planner_recovery(now + digest.PLANNER_HISTORY_S + 1), first)
        self.assertEqual([row["runId"] for row in digest.HostIO(sync_repo=False, remotes=False)
                          .planner_recovery(now)[""]["completed"]], ["r2"])

    def test_the_snapshot_round_trips_normalized_planner_data_between_hosts(self):
        now = time.time()
        confirmed = iso(now - 3600)
        self.write({"p1": {"planner": None, "plannerLimitRestarts": [
            {"runId": "run-1", "requestId": "req-1", "agentId": "agent-1", "confirmedAt": confirmed}]}})
        with mock.patch.object(digest.HostIO, "agents", return_value=([], {})), \
             mock.patch.object(digest.HostIO, "permissions", return_value={}), \
             mock.patch.object(digest.HostIO, "open_reviews", return_value={}), \
             mock.patch.object(digest.HostIO, "limit_resumes", return_value={"pending": {}, "started": set()}):
            snapshot = json.loads(json.dumps(digest.HostIO(sync_repo=False, remotes=False).snapshot()))
        expected = {"version": 1, "pending": [], "completed": [
            {"projectId": "p1", "runId": "run-1", "requestId": "req-1", "agentId": "agent-1",
             "confirmedAt": confirmed}]}
        self.assertEqual(snapshot["plannerRecovery"], expected)
        remotes_file = os.path.join(self.tmp.name, "remotes")
        with open(remotes_file, "w") as f:
            f.write("mac\n")
        with mock.patch.object(digest, "REMOTES", remotes_file), \
             mock.patch.object(digest, "PROJECTS", os.path.join(self.tmp.name, "missing.json")), \
             mock.patch.object(digest.HostIO, "remotes", return_value=[{**snapshot, "_host": "mac"}]):
            sources = digest.HostIO(sync_repo=False).planner_recovery(now)
        self.assertEqual(sources["mac"], expected)
        self.assertEqual(sources[""], {"version": 1, "pending": [], "completed": []})

    def test_a_remote_snapshot_that_fails_agent_validation_is_not_read_for_either(self):
        now = time.time()
        valid = {"version": 1, "pending": [], "completed": [
            {"projectId": "p1", "runId": "run-1", "requestId": "req-1", "agentId": "agent-1",
             "confirmedAt": iso(now - 60)}]}
        remotes_file = os.path.join(self.tmp.name, "remotes")
        with open(remotes_file, "w") as f:
            f.write("mac\n")
        with mock.patch.object(digest, "REMOTES", remotes_file), \
             mock.patch.object(digest, "run_cmd", return_value=json.dumps({"plannerRecovery": valid})):
            host = digest.HostIO(sync_repo=False)
            self.assertEqual(host.remotes(), [])
            self.assertEqual(host.unreachable_hosts(), {"mac": "error"})
            self.assertIsNone(host.planner_recovery(now)["mac"])
        for response in ({"agents": [], "plannerRecovery": {"version": 2, "pending": [], "completed": []}},
                         {"agents": []},
                         {"agents": [], "plannerRecovery": None}):
            with mock.patch.object(digest, "REMOTES", remotes_file), \
                 mock.patch.object(digest, "run_cmd", return_value=json.dumps(response)):
                host = digest.HostIO(sync_repo=False)
                self.assertEqual(host.remotes(), [{**response, "_host": "mac"}])
                self.assertIsNone(host.planner_recovery(now)["mac"])
        with mock.patch.object(digest, "REMOTES", remotes_file), \
             mock.patch.object(digest, "run_cmd", return_value=json.dumps({"agents": [], "plannerRecovery": valid})):
            self.assertEqual(digest.HostIO(sync_repo=False).planner_recovery(now)["mac"], valid)


class PlannerDigestRunTest(RunCase):
    """TUC-1346: planner usage-limit recovery rows in a digest run (FakeIO, temp files)."""

    def planner_payloads(self, state):
        return {key: entry["payload"] for key, entry in state["items"].items() if key.startswith("planner-")}

    def history_lines(self):
        return read_lines(os.path.join(self.history, "history.jsonl"))

    def test_scheduled_claimed_and_held_rows_never_notify_and_keep_their_kind(self):
        self.io.planner_recovery_sources = {"": planner_source(pending=[
            planner_row("proj-1", "run-aaaa1111", at("2026-09-30T12:05:00Z")),
            planner_row("proj-1", "run-bbbb2222", at("2026-10-01T12:05:00Z"), state="claimed"),
            planner_row("proj-1", "run-cccc3333", at("2026-09-30T12:05:00Z"), state="held")])}
        self.assertEqual(self.run_at(WED_10_05), 0)
        state = self.saved()
        rows = self.planner_payloads(state)
        self.assertEqual(set(rows), {"planner-pending::proj-1:run-aaaa1111",
                                     "planner-pending::proj-1:run-bbbb2222",
                                     "planner-pending::proj-1:run-cccc3333"})
        self.assertEqual(rows["planner-pending::proj-1:run-aaaa1111"]["detail"],
                         "usage-limit restart scheduled (at 14:05; subject to automatic dispatch and the project trigger)")
        self.assertEqual(rows["planner-pending::proj-1:run-bbbb2222"]["detail"], "usage-limit restart in progress")
        self.assertEqual(rows["planner-pending::proj-1:run-cccc3333"]["detail"],
                         "usage-limit recovery held for owner")
        for row in rows.values():
            self.assertEqual((row["section"], row["group"], row["attention"], row["ticket"], row["unit"]),
                             ("agents", "planners", False, None, "planner_recovery"))
        self.assertEqual((state["pending"], self.io.comments, self.io.desktops), ({}, [], []))
        doc = self.io.published[-1]
        self.assertIn("## Needs attention (0)", doc)
        self.assertIn("**Project planners (usage-limit recovery)**", doc)
        lines = self.history_lines()
        self.assertEqual(set(lines[0]), {"t", "event", "host", "units", "hosts", "items"})
        self.assertEqual(lines[0]["units"]["planner_recovery"], True)
        for line in lines[1:]:
            self.assertEqual(set(line), ITEM_FIELDS)
        flags = {line["key"]: (line["owner"], line["auto"]) for line in lines
                 if line.get("key", "").startswith("planner-")}
        self.assertEqual(flags, {"planner-pending::proj-1:run-aaaa1111": (False, False),
                                 "planner-pending::proj-1:run-bbbb2222": (False, False),
                                 "planner-pending::proj-1:run-cccc3333": (True, False)})
        kinds = {line["key"]: line["kind"] for line in lines if line.get("key", "").startswith("planner-")}
        self.assertEqual(kinds, {"planner-pending::proj-1:run-aaaa1111": "agents: usage-limit restart scheduled",
                                 "planner-pending::proj-1:run-bbbb2222": "agents: usage-limit restart in progress",
                                 "planner-pending::proj-1:run-cccc3333": "agents: usage-limit recovery held for owner"})

    def test_planner_times_are_berlin_today_next_day_and_across_dst(self):
        self.io.planner_recovery_sources = {"": planner_source(pending=[
            planner_row("proj-1", "run-today111", at("2026-09-30T12:05:00Z")),
            planner_row("proj-1", "run-next2222", at("2026-10-01T12:05:00Z"))])}
        self.run_at(WED_10_05)
        doc = self.io.published[-1]
        self.assertIn("(at 14:05; subject to automatic dispatch and the project trigger)", doc)
        self.assertIn("(at 01.10. 14:05; subject to automatic dispatch and the project trigger)", doc)
        self.io.planner_recovery_sources = {"": planner_source(pending=[
            planner_row("proj-1", "run-dst-111", at("2026-10-25T09:00:00Z"))])}
        self.run_at(at("2026-10-24T10:00:00Z"))  # 12:00 CEST; the restart is 10:00 CET after the change
        self.assertIn("(at 25.10. 10:00; subject to automatic dispatch and the project trigger)",
                      self.io.published[-1])
        self.io.planner_recovery_sources = {"": planner_source(pending=[
            planner_row("proj-1", "run-dst-222", at("2026-10-25T14:00:00Z"))])}
        self.run_at(at("2026-10-25T08:00:00Z"))  # 09:00 CET: the same day, after the change
        self.assertIn("(at 15:00; subject to automatic dispatch and the project trigger)", self.io.published[-1])

    def test_closed_run_completions_and_each_request_stand_alone(self):
        self.io.planner_recovery_sources = {"": planner_source(completed=[
            planner_confirmed("proj-TUC-991-instead", "run-closed1", "req-1", "agent-new1",
                              at("2026-09-30T07:00:00Z")),
            planner_confirmed("proj-TUC-991-instead", "run-closed1", "req-2", "agent-new2",
                              at("2026-09-30T07:30:00Z"))])}
        self.run_at(WED_10_05)
        rows = self.planner_payloads(self.saved())
        self.assertEqual(set(rows), {"planner-confirmed::proj-TUC-991-instead:run-closed1:req-1",
                                     "planner-confirmed::proj-TUC-991-instead:run-closed1:req-2"})
        first = rows["planner-confirmed::proj-TUC-991-instead:run-closed1:req-1"]
        self.assertEqual(first["detail"], "usage-limit restart confirmed (at 09:00)")
        self.assertIsNone(first["ticket"])
        self.assertEqual(rows["planner-confirmed::proj-TUC-991-instead:run-closed1:req-2"]["detail"],
                         "usage-limit restart confirmed (at 09:30)")
        self.assertEqual((self.saved()["pending"], self.io.comments, self.io.desktops), ({}, [], []))
        lines = self.history_lines()
        self.assertEqual({line["kind"] for line in lines if line.get("key", "").startswith("planner-")},
                         {"agents: usage-limit restart confirmed"})
        self.assertEqual({line["auto"] for line in lines if line.get("key", "").startswith("planner-")}, {True})

    def test_a_confirmed_start_is_reported_beside_a_claimed_retry(self):
        self.io.planner_recovery_sources = {"": planner_source(
            pending=[planner_row("proj-1", "run-mixed11", at("2026-09-30T12:05:00Z"), state="claimed")],
            completed=[planner_confirmed("proj-1", "run-mixed11", "req-1", "agent-new1",
                                         at("2026-09-30T07:00:00Z"))])}
        self.run_at(WED_10_05)
        self.assertEqual(set(self.planner_payloads(self.saved())),
                         {"planner-pending::proj-1:run-mixed11",
                          "planner-confirmed::proj-1:run-mixed11:req-1"})
        self.assertEqual((self.saved()["pending"], self.io.comments, self.io.desktops), ({}, [], []))

    def test_a_failed_local_agent_read_keeps_agent_items_stale_while_planners_refresh(self):
        agent = {"id": "aaaaaaa111", "name": "TUC-301 work", "status": "error", "cwd": "/tmp"}
        self.io.agent_list = [agent]
        self.io.error_lines = {agent["id"]: "429 rate limit"}
        self.io.planner_recovery_sources = {"": planner_source(pending=[
            planner_row("proj-1", "run-1", at("2026-09-30T13:00:00Z"))])}
        self.run_at(WED_10_05)

        def broken():
            raise subprocess.CalledProcessError(1, ["paseo"])
        self.io.agents = broken
        self.run_at(WED_11_05)
        state = self.saved()
        self.assertEqual(set(state["items"]), {f"agent-error:{agent['id']}", "planner-pending::proj-1:run-1"})
        self.assertTrue(state["items"][f"agent-error:{agent['id']}"]["stale"])
        self.assertFalse(state["items"]["planner-pending::proj-1:run-1"]["stale"])
        doc = self.io.published[-1]
        self.assertIn("- agents: exit 1 (previous items kept)", doc)
        self.assertNotIn("- planner_recovery:", doc)

    def test_planner_units_are_isolated_per_host(self):
        self.io.planner_recovery_sources = {"": planner_source(pending=[
            planner_row("proj-1", "run-local1", at("2026-09-30T12:05:00Z"))]), "mac": planner_source(pending=[
            planner_row("proj-2", "run-remote", at("2026-09-30T12:05:00Z"))])}
        self.run_at(WED_10_05)
        self.io.planner_recovery_sources = {"": None, "mac": planner_source(pending=[
            planner_row("proj-2", "run-remote", at("2026-09-30T12:05:00Z"))])}
        self.run_at(WED_11_05)
        state = self.saved()
        self.assertTrue(state["items"]["planner-pending::proj-1:run-local1"]["stale"])
        self.assertFalse(state["items"]["planner-pending:mac:proj-2:run-remote"]["stale"])
        doc = self.io.published[-1]
        self.assertIn("- planner_recovery: planner data not read (previous items kept)", doc)
        self.assertNotIn("- planner_recovery@mac:", doc)
        run = [line for line in self.history_lines() if line["event"] == "run"][-1]
        self.assertEqual((run["units"]["planner_recovery"], run["units"]["planner_recovery@mac"]), (False, True))
        self.io.planner_recovery_sources = {"": planner_source(pending=[
            planner_row("proj-1", "run-local1", at("2026-09-30T12:05:00Z"))]), "mac": None}
        self.run_at(at("2026-09-30T10:05:00Z"))
        state = self.saved()
        self.assertFalse(state["items"]["planner-pending::proj-1:run-local1"]["stale"])
        self.assertTrue(state["items"]["planner-pending:mac:proj-2:run-remote"]["stale"])
        self.assertIn("- planner_recovery@mac: planner data not read (previous items kept)", self.io.published[-1])

    def test_an_unreachable_host_keeps_both_agent_and_planner_items_stale(self):
        local = {"id": "aaaaaaa111", "name": "TUC-301 work", "status": "error", "cwd": "/tmp"}
        remote = {"id": "bbbbbbb222", "name": "TUC-302 work", "status": "error", "cwd": "/tmp", "_host": "mac"}
        self.io.agent_list = [local, remote]
        self.io.targets = ["mac"]
        self.io.error_lines = {a["id"]: "429 rate limit" for a in (local, remote)}
        pending = planner_row("proj-1", "run-local1", at("2026-09-30T12:05:00Z"))
        remote_pending = planner_row("proj-2", "run-remote", at("2026-09-30T12:05:00Z"))
        self.io.planner_recovery_sources = {"": planner_source(pending=[pending]),
                                   "mac": planner_source(pending=[remote_pending])}
        self.run_at(WED_10_05)
        self.io.agent_list = [local]
        self.io.unreachable = {"mac": "timeout"}
        self.io.planner_recovery_sources = {"": planner_source(pending=[pending]), "mac": None}
        self.run_at(WED_11_05)
        state = self.saved()
        self.assertEqual(set(state["items"]), {f"agent-error:{local['id']}", f"agent-error:{remote['id']}",
                                               "planner-pending::proj-1:run-local1",
                                               "planner-pending:mac:proj-2:run-remote"})
        self.assertTrue(state["items"][f"agent-error:{remote['id']}"]["stale"])
        self.assertTrue(state["items"]["planner-pending:mac:proj-2:run-remote"]["stale"])
        self.assertFalse(state["items"][f"agent-error:{local['id']}"]["stale"])
        self.assertFalse(state["items"]["planner-pending::proj-1:run-local1"]["stale"])
        doc = self.io.published[-1]
        self.assertIn("- agents@mac: timeout (previous items kept)", doc)
        self.assertIn("- planner_recovery@mac: planner data not read (previous items kept)", doc)

    def test_only_a_scheduled_same_host_failed_root_gets_the_resume_suffix(self):
        agents = [{"id": "aaaaaaa111", "name": "TUC-1 work", "status": "error", "cwd": "/tmp"},
                  {"id": "bbbbbbb222", "name": "TUC-2 work", "status": "error", "cwd": "/tmp"},
                  {"id": "ccccccc333", "name": "TUC-3 work", "status": "error", "cwd": "/tmp"},
                  {"id": "ddddddd444", "name": "TUC-4 work", "status": "error", "cwd": "/tmp", "_host": "mac"},
                  {"id": "eeeeeee555", "name": "TUC-5 work", "status": "error", "cwd": "/tmp", "_host": "mac"}]
        self.io.agent_list = agents
        self.io.targets = ["mac"]
        self.io.error_lines = {a["id"]: "429 rate limit" for a in agents}
        self.io.planner_recovery_sources = {
            "": planner_source(pending=[
                planner_row("proj-1", "run-1", at("2026-09-30T12:05:00Z"), failed="aaaaaaa111"),
                planner_row("proj-1", "run-2", at("2026-09-30T12:05:00Z"), state="claimed", failed="bbbbbbb222"),
                planner_row("proj-1", "run-3", at("2026-09-30T12:05:00Z"), state="held", failed="ccccccc333"),
                planner_row("proj-2", "run-4", at("2026-09-30T12:05:00Z"), failed="eeeeeee555")]),
            "mac": planner_source(pending=[
                planner_row("proj-2", "run-5", at("2026-09-30T12:05:00Z"), failed="ddddddd444")])}
        self.run_at(WED_10_05)
        items = self.saved()["items"]
        self.assertEqual(items["agent-error:aaaaaaa111"]["payload"]["detail"],
                         "in error: rate limit (resumes at 14:05)")
        self.assertEqual(items["agent-error:bbbbbbb222"]["payload"]["detail"], "in error: rate limit")
        self.assertEqual(items["agent-error:ccccccc333"]["payload"]["detail"], "in error: rate limit")
        self.assertEqual(items["agent-error:ddddddd444"]["payload"]["detail"],
                         "in error: rate limit (resumes at 14:05)")
        self.assertEqual(items["agent-error:eeeeeee555"]["payload"]["detail"], "in error: rate limit")
        self.assertEqual(digest.item_kind(items["agent-error:aaaaaaa111"]["payload"]), "agents: in error: rate limit")

    def test_only_an_explicit_same_host_completion_credits_a_failed_root(self):
        a = {"id": "aaaaaaa111", "name": "TUC-1 work", "status": "error", "cwd": "/tmp"}
        b = {"id": "bbbbbbb222", "name": "TUC-2 work", "status": "error", "cwd": "/tmp"}
        c = {"id": "ccccccc333", "name": "TUC-3 work", "status": "error", "cwd": "/tmp"}
        d = {"id": "ddddddd444", "name": "TUC-4 work", "status": "error", "cwd": "/tmp", "_host": "mac"}
        e = {"id": "eeeeeee555", "name": "TUC-5 work", "status": "error", "cwd": "/tmp", "_host": "mac"}
        self.io.agent_list = [a, b, c, d, e]
        self.io.targets = ["mac"]
        self.io.error_lines = {agent["id"]: "429 rate limit" for agent in (a, b, c, d, e)}
        self.io.evidence_data = {"prWatch": {"": None}, "crashes": {"": {}},
                                 "limitResumes": {"": {"pending": {}, "started": set()}}}
        self.io.planner_recovery_sources = {
            "": planner_source(
                pending=[planner_row("proj-1", "run-1", at("2026-09-30T12:05:00Z"), failed=b["id"])],
                completed=[planner_confirmed("proj-1", "run-2", "req-1", "agent-n1",
                                             at("2026-09-30T07:00:00Z"), failed=a["id"]),
                           planner_confirmed("proj-1", "run-3", "req-2", "agent-n2",
                                             at("2026-09-30T07:00:00Z"), failed=d["id"])]),
            "mac": planner_source(completed=[
                planner_confirmed("proj-2", "run-4", "req-3", "agent-n3",
                                  at("2026-09-30T07:00:00Z"), failed=c["id"]),
                planner_confirmed("proj-2", "run-5", "req-4", "agent-n4",
                                  at("2026-09-30T07:00:00Z"), failed=e["id"])])}
        self.run_at(WED_10_05)
        auto = {line["key"]: line["auto"] for line in self.history_lines()
                if line.get("key", "").startswith("agent-error:")}
        self.assertEqual(auto, {f"agent-error:{a['id']}": True, f"agent-error:{b['id']}": False,
                                f"agent-error:{c['id']}": False, f"agent-error:{d['id']}": None,
                                f"agent-error:{e['id']}": True})
        self.assertEqual(self.saved()["items"][f"agent-error:{b['id']}"]["payload"]["detail"],
                         "in error: rate limit (resumes at 14:05)")

    def test_a_publication_failure_keeps_confirmations_and_writes_them_once(self):
        self.io.planner_recovery_sources = {"": planner_source(completed=[
            planner_confirmed("proj-1", "run-closed1", "req-1", "agent-new1", at("2026-09-30T07:00:00Z"))])}
        key = "planner-confirmed::proj-1:run-closed1:req-1"
        self.io.publish_error = digest.LinearError("down")
        self.assertEqual(self.run_at(WED_09_05), 1)
        self.assertIn(key, self.saved()["items"])
        self.assertEqual(self.io.published, [])
        self.assertEqual([(line["t"], line["event"], line["auto"]) for line in self.history_lines()
                          if line["event"] != "run"], [("2026-09-30T07:05:00Z", "opened", True)])
        self.io.publish_error = None
        self.assertEqual(self.run_at(WED_10_05), 0)
        self.assertEqual([(line["t"], line["event"], line["key"]) for line in self.history_lines()
                          if line.get("key") == key],
                         [("2026-09-30T07:05:00Z", "opened", key), ("2026-09-30T08:05:00Z", "open", key)])
        self.assertEqual(self.saved()["historyOutbox"], [])

    def test_a_torn_confirmation_line_is_completed_exactly_once(self):
        self.io.planner_recovery_sources = {"": planner_source(completed=[
            planner_confirmed("proj-1", "run-closed1", "req-1", "agent-new1", at("2026-09-30T07:00:00Z"))])}
        key = "planner-confirmed::proj-1:run-closed1:req-1"
        self.assertEqual(self.run_at(WED_09_05), 0)
        real = digest.append_history

        def torn(target, encoded):
            with open(target, "ab") as f:
                f.write(encoded[0] + encoded[1][:20])
            raise OSError("disk full")
        digest.append_history = torn
        try:
            self.assertEqual(self.run_at(WED_10_05), 0)
        finally:
            digest.append_history = real
        self.assertEqual(len(self.saved()["historyOutbox"]), 1)
        self.assertEqual(self.run_at(WED_11_05), 0)
        lines = self.history_lines()
        ids = [(line["t"], line["event"], line.get("key")) for line in lines]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual([line["t"] for line in lines if line["event"] == "opened" and line["key"] == key],
                         ["2026-09-30T07:05:00Z"])
        self.assertEqual(self.saved()["historyOutbox"], [])


# 2026-10-07 17:00 Berlin. Planning sessions of the 24 h before count.
PLAN_NOW = at("2026-10-07T15:00:00Z")
FRAMING = {"type": "custom_message", "customType": "plannotator-framing",
           "content": "[PLANNOTATOR - PLANNING PHASE]\n# Part 1 — Overview"}


def session_entries(*, cwd="/home/m/dev/tuchel-platform", launch=True, framing="before", reply=True,
                    user="Work on the Linear ticket TUC-1208 in the JSON snapshot below, using the current workspace."):
    """An omp session file's entries as a planning launch writes them (2026-10-07, server087)."""
    entries = [{"type": "title", "v": 1, "title": ""}, {"type": "session", "version": 3, "id": "x", "cwd": cwd},
               {"type": "custom", "customType": "plannotator", "data": {"phase": "planning"}}]
    if launch:
        entries.append({"type": "custom", "customType": "linear-tickets.plan-first",
                        "data": {"reason": "launch", "policy": "required"}})
    if framing == "before":
        entries.append(FRAMING)
    entries.append({"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": user}]}})
    if reply:
        entries.append({"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": "OK"}]}})
    if framing == "after":
        entries.append(FRAMING)
    return entries


def write_session(root, session_id, entries, *, start=PLAN_NOW - 3600, folder="-home-m-dev-tuchel-platform",
                  mtime=None, tail=""):
    """One omp session file `<root>/<cwd folder>/<UTC start>_<id>.jsonl`, modified a minute after its start."""
    directory = os.path.join(root, folder)
    os.makedirs(directory, exist_ok=True)
    stamp = datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H-%M-%S-%f")[:-3]
    path = os.path.join(directory, f"{stamp}Z_{session_id}.jsonl")
    with open(path, "w") as f:
        f.write("".join(json.dumps(entry) + "\n" for entry in entries) + tail)
    modified = mtime if mtime is not None else start + 60
    os.utime(path, (modified, modified))


class PlanningSessionsTest(unittest.TestCase):
    """Planning sessions started without Plannotator's planning instructions, from omp's files."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "sessions")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, session_id, entries, **options):
        write_session(self.root, session_id, entries, **options)

    def found(self):
        return {s["sessionId"]: s for s in digest.planning_sessions(self.root, PLAN_NOW)}

    def test_only_launches_whose_first_reply_came_without_the_instructions_count(self):
        self.write("s-missing", session_entries(framing=None))
        self.write("s-framed", session_entries())
        self.write("s-late", session_entries(framing="after"))  # instructions after the first reply: too late
        self.write("s-no-launch", session_entries(launch=False, framing=None))
        self.write("s-no-reply", session_entries(framing=None, reply=False))
        self.write("s-torn", session_entries(framing=None, reply=False),
                   tail='{"type": "message", "message": {"role": "assist')
        self.write("s-subagent", session_entries(framing=None),
                   folder=os.path.join("-home-m-dev-tuchel-platform", "01a116c4-parent"))
        self.write("s-old", session_entries(framing=None), start=PLAN_NOW - 25 * 3600, mtime=PLAN_NOW)
        self.write("s-untouched", session_entries(framing=None), mtime=PLAN_NOW - 25 * 3600)
        with open(os.path.join(self.root, "-home-m-dev-tuchel-platform", "notes.jsonl"), "w") as f:
            f.write(json.dumps(session_entries(framing=None)[-1]) + "\n")
        found = self.found()
        self.assertEqual(set(found), {"s-missing", "s-late"})
        self.assertEqual(found["s-missing"], {"sessionId": "s-missing", "startedAt": iso(PLAN_NOW - 3600),
                                              "ticket": "TUC-1208"})

    def test_ticket_from_the_launch_prompt_else_the_worktree_else_a_project_planner(self):
        self.write("s-handover", session_entries(
            framing=None, user="You are continuing work on Linear ticket TUC-7 that another Paseo agent started."))
        self.write("s-worktree", session_entries(
            framing=None, user="Plan it.", cwd="/home/m/.paseo/worktrees/21hi019m/tuc-42-fix-the-thing"))
        self.write("s-planner", session_entries(
            framing=None, user="Paseo hands the open tickets of **Agent tooling** to agents on its own.",
            cwd="/home/m/dev/paseo-plugins"))
        self.assertEqual({k: s["ticket"] for k, s in self.found().items()},
                         {"s-handover": "TUC-7", "s-worktree": "TUC-42", "s-planner": None})

    def test_a_missing_folder_is_no_sessions_and_an_unreadable_one_is_not_read(self):
        host = digest.HostIO(sync_repo=False, remotes=False)
        with mock.patch.object(digest, "OMP_SESSIONS", os.path.join(self.tmp.name, "missing")):
            self.assertEqual(host.planning_sessions(PLAN_NOW), {"ok": True, "sessions": []})
        not_a_folder = os.path.join(self.tmp.name, "file")
        with open(not_a_folder, "w") as f:
            f.write("x")
        with mock.patch.object(digest, "OMP_SESSIONS", not_a_folder):
            self.assertEqual(host.planning_sessions(PLAN_NOW), {"ok": False, "category": "error"})


SMOKE_FINGERPRINT = "a" * 64


def smoke_result(ok, failures=(), fingerprint=SMOKE_FINGERPRINT):
    """planning-smoke.json as `npm run smoke:planning` writes it (version 1 contract)."""
    return {"version": 1, "checkedAt": "2026-09-30T07:00:00Z", "fingerprint": fingerprint, "ok": ok,
            "failures": list(failures)}


class PlanningSmokeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "planning-smoke.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_passed_check_and_no_check_yet_are_no_item(self):
        self.assertEqual(digest.planning_smoke_items({"ok": True, "smoke": smoke_result(True)}, "mac"), [])
        self.assertEqual(digest.planning_smoke_items({"ok": True, "smoke": None}, "mac"), [])

    def test_a_failed_check_names_each_failure_in_plain_words_and_the_command(self):
        items = digest.planning_smoke_items({"ok": True, "smoke": smoke_result(False, [
            {"check": "framing", "detail": "instructions not delivered"},
            {"check": "system-prompt-hook", "detail": "hook `x` (returned systemPrompt)\nline two"}])}, "mac")
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual((item["key"], item["unit"], item["attention"]),
                         (f"planning-smoke:mac:{SMOKE_FINGERPRINT}", "planning_smoke@mac", True))
        self.assertEqual(item["detail"], "smoke check failed (framing: instructions not delivered; system-prompt-hook: "
                                         "hook x returned systemPrompt line two; checked 30.09. 09:00 Berlin; "
                                         "fix it, then run the smoke check again by hand)")
        self.assertEqual(item["command"], "cd ~/dev/paseo-plugins/linear-tickets && npm run smoke:planning")
        self.assertEqual(digest.item_kind(item), "planning: smoke check failed")

    def test_anything_but_the_version_1_contract_is_rejected(self):
        bad = [[], {**smoke_result(True), "version": 2}, {**smoke_result(True), "version": True},
               {**smoke_result(True), "checkedAt": "yesterday"}, {**smoke_result(True), "fingerprint": "abc"},
               {**smoke_result(True), "ok": "yes"}, smoke_result(True, [{"check": "framing", "detail": "x"}]),
               {**smoke_result(False), "failures": "framing"},
               smoke_result(False, [{"check": "Framing!", "detail": "x"}]),
               smoke_result(False, [{"check": "framing", "detail": 5}])]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(ValueError):
                digest.parse_planning_smoke(data)

    def test_host_reader_missing_file_is_not_checked_yet_and_a_bad_one_is_not_read(self):
        host = digest.HostIO(sync_repo=False, remotes=False)
        with mock.patch.object(digest, "PLANNING_SMOKE", self.path):
            self.assertEqual(host.planning_smoke(), {"ok": True, "smoke": None})
            for text in ("{not json", json.dumps({**smoke_result(True), "version": 2})):
                with open(self.path, "w") as f:
                    f.write(text)
                self.assertEqual(host.planning_smoke(), {"ok": False, "category": "unreadable response"})
            with open(self.path, "w") as f:
                json.dump(smoke_result(False, [{"check": "launch", "detail": "no launch marker"}]), f)
            self.assertEqual(host.planning_smoke()["smoke"]["failures"], [{"check": "launch", "detail": "no launch marker"}])


class PlanningRunTest(RunCase):
    TICKET_SESSION = {"sessionId": "01a116c4-60d1-7595-a7e9-731ebebbfe38", "startedAt": "2026-09-30T07:30:00Z",
                      "ticket": "TUC-1208"}
    PLANNER_SESSION = {"sessionId": "01a116c5-0000-7000-8000-000000000000", "startedAt": "2026-09-30T07:40:00Z",
                       "ticket": None}

    def key(self, session, host=None):
        return f"planning-missing:{host or digest.HOST_NAME}:{session['sessionId']}"

    def set(self, host, unit, source):
        self.io.planning_sources_data.setdefault(host, {
            "planning_sessions": {"ok": True, "sessions": []}, "planning_smoke": {"ok": True, "smoke": None}})[unit] = source

    def test_missing_instructions_notify_once_and_clear_when_the_session_leaves_the_window(self):
        self.set(digest.HOST_NAME, "planning_sessions", {"ok": True, "sessions": [self.TICKET_SESSION, self.PLANNER_SESSION]})
        self.run_at(WED_10_05)
        self.assertEqual(set(self.saved()["items"]), {self.key(self.TICKET_SESSION), self.key(self.PLANNER_SESSION)})
        self.assertEqual(len(self.io.comments), 1)
        body = self.io.comments[0][2]
        self.assertIn(f"- planning session 01a116c4 on {digest.HOST_NAME} TUC-1208: instructions missing (started 30.09. "
                      "09:30 Berlin; the agent planned without Plannotator's planning instructions: check that plan's "
                      "layout and send the plan back if it lacks their layout)", body)
        self.assertIn(f"- project planner session 01a116c5 on {digest.HOST_NAME}: instructions missing", body)
        self.assertIn("## Planning without Plannotator's instructions", self.io.published[-1])
        self.run_at(WED_11_05)
        self.assertEqual(len(self.io.comments), 1)
        opened = [line for line in read_lines(os.path.join(self.history, "history.jsonl")) if line["event"] == "opened"]
        self.assertEqual({(line["kind"], line["host"], line["ticket"]) for line in opened},
                         {("planning: instructions missing", digest.HOST_NAME, "TUC-1208"),
                          ("planning: instructions missing", digest.HOST_NAME, None)})
        self.set(digest.HOST_NAME, "planning_sessions", {"ok": True, "sessions": []})
        self.run_at(at("2026-09-30T10:05:00Z"))
        self.assertEqual(self.saved()["items"], {})
        self.assertEqual({e["payload"]["key"] for e in self.saved()["cleared"]},
                         {self.key(self.TICKET_SESSION), self.key(self.PLANNER_SESSION)})

    def test_an_unreadable_host_keeps_only_its_own_items_stale(self):
        self.set(digest.HOST_NAME, "planning_sessions", {"ok": True, "sessions": [self.TICKET_SESSION]})
        self.set("mac", "planning_sessions", {"ok": True, "sessions": [self.PLANNER_SESSION]})
        self.run_at(WED_10_05)
        self.set(digest.HOST_NAME, "planning_sessions", {"ok": False, "category": "error"})
        self.set("mac", "planning_sessions", {"ok": True, "sessions": []})
        self.run_at(WED_11_05)
        self.assertEqual(set(self.saved()["items"]), {self.key(self.TICKET_SESSION)})
        self.assertTrue(self.saved()["items"][self.key(self.TICKET_SESSION)]["stale"])
        self.assertIn(self.key(self.PLANNER_SESSION, "mac"), [e["payload"]["key"] for e in self.saved()["cleared"]])
        self.assertIn("- planning_sessions: error (previous items kept)", self.io.published[-1])

    def test_a_failed_smoke_check_is_one_item_per_host_and_fingerprint(self):
        failed = smoke_result(False, [{"check": "framing", "detail": "instructions not delivered"}])
        self.set("mac", "planning_smoke", {"ok": True, "smoke": failed})
        first = f"planning-smoke:mac:{SMOKE_FINGERPRINT}"
        self.run_at(WED_10_05)
        self.run_at(WED_11_05)
        self.assertEqual(set(self.saved()["items"]), {first})
        self.assertEqual(len(self.io.comments), 1)
        self.assertIn("planning smoke check on mac: smoke check failed (framing: instructions not delivered;", self.io.comments[0][2])
        self.set("mac", "planning_smoke", {"ok": True, "smoke": {**failed, "fingerprint": "b" * 64}})
        self.run_at(at("2026-09-30T10:05:00Z"))
        self.assertEqual(set(self.saved()["items"]), {f"planning-smoke:mac:{'b' * 64}"})
        self.assertEqual(len(self.io.comments), 2)
        self.set("mac", "planning_smoke", {"ok": True, "smoke": {**failed, "version": 2}})
        self.run_at(at("2026-09-30T11:05:00Z"))
        self.assertTrue(self.saved()["items"][f"planning-smoke:mac:{'b' * 64}"]["stale"])
        self.assertIn("- planning_smoke@mac: unreadable response (previous items kept)", self.io.published[-1])
        self.set("mac", "planning_smoke", {"ok": True, "smoke": smoke_result(True, fingerprint="b" * 64)})
        self.run_at(at("2026-09-30T12:05:00Z"))
        self.assertEqual(self.saved()["items"], {})

    def test_remote_snapshots_carry_both_sources_and_an_older_remote_is_not_read(self):
        sessions = os.path.join(self.tmp.name, "sessions")
        smoke = os.path.join(self.tmp.name, "planning-smoke.json")
        now = time.time()
        write_session(sessions, "01a116c4-60d1-7595-a7e9-731ebebbfe38", session_entries(framing=None), start=now - 3600)
        with open(smoke, "w") as f:
            json.dump(smoke_result(False, [{"check": "framing", "detail": "`cat secret` (raw)"}]), f)
        with mock.patch.object(digest, "OMP_SESSIONS", sessions), mock.patch.object(digest, "PLANNING_SMOKE", smoke), \
             mock.patch.object(digest, "PROJECTS", os.path.join(self.tmp.name, "missing.json")), \
             mock.patch.object(digest.HostIO, "agents", return_value=([], {})), \
             mock.patch.object(digest.HostIO, "permissions", return_value={}), \
             mock.patch.object(digest.HostIO, "open_reviews", return_value={}), \
             mock.patch.object(digest.HostIO, "limit_resumes", return_value={"pending": {}, "started": set()}):
            snapshot = json.loads(json.dumps(digest.HostIO(sync_repo=False, remotes=False).snapshot()))
        self.assertNotIn("`", json.dumps(snapshot["planningSmoke"]))
        receiver = digest.HostIO(sync_repo=False)
        receiver._targets = ["mirko@mac", "old@mini", "down@x"]
        receiver._remotes = [{**snapshot, "_host": "mirko@mac"}, {"agents": [], "_host": "old@mini"}]
        receiver._unreachable = {"down@x": "timeout"}
        with mock.patch.object(digest, "OMP_SESSIONS", os.path.join(self.tmp.name, "none")), \
             mock.patch.object(digest, "PLANNING_SMOKE", os.path.join(self.tmp.name, "none.json")):
            sources = receiver.planning_sources(now)
        self.io.planning_sources = lambda now: sources
        self.run_at(WED_10_05)
        self.assertEqual(set(self.saved()["items"]),
                         {"planning-missing:mirko@mac:01a116c4-60d1-7595-a7e9-731ebebbfe38",
                          f"planning-smoke:mirko@mac:{SMOKE_FINGERPRINT}"})
        run_line = read_lines(os.path.join(self.history, "history.jsonl"))[0]
        self.assertEqual({unit: ok for unit, ok in run_line["units"].items()
                          if unit.split("@")[0] in ("planning_sessions", "planning_smoke")}, {
            "planning_sessions": True, "planning_smoke": True,
            "planning_sessions@mirko@mac": True, "planning_smoke@mirko@mac": True,
            "planning_sessions@old@mini": False, "planning_smoke@old@mini": False,
            "planning_sessions@down@x": False, "planning_smoke@down@x": False})
        doc = self.io.published[-1]
        self.assertIn("- planning_sessions@old@mini: not in host snapshot (previous items kept)", doc)
        self.assertIn("- planning_smoke@down@x: timeout (previous items kept)", doc)
        self.assertNotIn("secret`", doc)


# ---------------------------------------------------------------------------- ticket responsibility (TUC-1290)

RESPONSIBILITY_HOME = "https://linear.app/tuchel/issue/{}"
RESPONSIBILITY_RECUR = at("2026-09-30T10:05:00Z")
RESPONSIBILITY_LATER = at("2026-09-30T11:05:00Z")


def responsibility_file(*, checked="2026-09-30T07:55:00Z", host=None, violations=(), unknown=(), repairs=None):
    return {"version": 1, "host": host or digest.HOST_NAME, "checkedAt": checked,
            "violations": list(violations), "unknown": list(unknown), "holds": {}, "repairs": repairs or {}}


def responsibility_violation(identifier, kind="review-missing", *, status="Plan review", why=None):
    row = {"issueId": f"issue-{identifier}", "identifier": identifier, "url": RESPONSIBILITY_HOME.format(identifier),
           "status": status, "kind": kind, "detail": digest.RESPONSIBILITY_KINDS[kind],
           "since": "2026-09-29T08:00:00Z", "seen": 2}
    if why:
        row["why"] = why
    return row


def responsibility_repair(identifier, kind="planning-no-agent", *, state="done", at="2026-09-30T07:50:00Z",
                          parked="2026-09-30T07:50:00Z", previous="Planning", why=None):
    row = {"issueId": f"issue-{identifier}", "identifier": identifier, "url": RESPONSIBILITY_HOME.format(identifier),
           "kind": kind, "detail": digest.RESPONSIBILITY_KINDS[kind], "revision": "a" * 40, "reviewId": "review-1",
           "agentId": "agent-1", "repairId": "repair-1", "previousStatus": previous, "parkedAt": parked,
           "state": state, "tries": 1, "at": at}
    if why:
        row["why"] = why
    return row


class ResponsibilityParseTest(unittest.TestCase):
    def test_the_check_is_reduced_to_what_the_document_renders(self):
        data = responsibility_file(host="mirko@mac",
                                   violations=[responsibility_violation("TUC-1", why="**needs** `a human`")],
                                   unknown=[{"issueId": "i2", "identifier": "TUC-2", "why": "no comments"}],
                                   repairs={"repair-1": responsibility_repair("TUC-3")})
        data["violations"][0]["secret"] = "must not leave the host"
        parsed = digest.parse_responsibility(data)
        self.assertEqual(parsed["checkedAt"], "2026-09-30T07:55:00Z")
        self.assertEqual(parsed["violations"], [{
            "identifier": "TUC-1", "url": RESPONSIBILITY_HOME.format("TUC-1"), "kind": "review-missing",
            "detail": "Plan review without a review", "status": "Plan review", "since": "2026-09-29T08:00:00Z",
            "seen": 2, "why": "needs a human"}])
        self.assertEqual(parsed["unknown"], [{"identifier": "TUC-2", "why": "no comments"}])
        self.assertEqual(parsed["repairs"]["repair-1"]["previousStatus"], "Planning")
        self.assertNotIn("must not leave", json.dumps(parsed))
        self.assertNotIn("issue-TUC-1", json.dumps(parsed))

    def test_a_record_outside_the_version_1_contract_is_rejected(self):
        good = responsibility_file()
        for broken in ({**good, "version": 2}, {**good, "host": ""}, {**good, "checkedAt": "yesterday"},
                       {**good, "violations": None},
                       {**good, "violations": [{"identifier": "TUC-1"}]},
                       {**good, "violations": [dict(responsibility_violation("TUC-1"), kind="unknown")]},
                       {**good, "violations": [dict(responsibility_violation("TUC-1"), url="javascript:alert(1)")]},
                       {**good, "violations": [dict(responsibility_violation("TUC-1"), seen=True)]},
                       {**good, "unknown": [{"identifier": "not a ticket", "why": "x"}]},
                       {**good, "repairs": {"r": dict(responsibility_repair("TUC-3"), state="maybe")}}):
            with self.subTest(broken=broken):
                with self.assertRaises(ValueError):
                    digest.parse_responsibility(broken)


class ResponsibilityRunTest(RunCase):
    def check(self, now, *, source=None, **kwargs):
        kwargs.setdefault("checked", iso(now - 300))
        self.io.responsibility_sources_data[source or digest.HOST_NAME] = {
            "ok": True, "check": responsibility_file(**kwargs)}

    def test_the_section_lists_kind_counts_ticket_links_and_unjuried_rows(self):
        self.check(WED_10_05, violations=[responsibility_violation("TUC-1"), responsibility_violation("TUC-2"),
                                          responsibility_violation("TUC-3", "planning-no-agent", status="Planning")],
                   unknown=[{"issueId": "i4", "identifier": "TUC-4", "why": "no comments"}])
        self.run_at(WED_10_05)
        doc = self.io.published[-1]
        section = doc.split("## Tickets without one responsible next step (3)", 1)[1].split("\n## ", 1)[0]
        self.assertIn("- Plan review without a review: 2", section)
        self.assertIn("- Planning without an agent: 1", section)
        self.assertLess(section.index("Plan review without a review: 2"), section.index("Planning without an agent: 1"))
        self.assertIn(f"- **new** [TUC-1]({RESPONSIBILITY_HOME.format('TUC-1')}) — Plan review TUC-1:"
                      " Plan review without a review", section)
        self.assertIn(f"[TUC-3]({RESPONSIBILITY_HOME.format('TUC-3')}) — Planning", section)
        self.assertIn("- Not judged (evidence missing): 1", section)
        self.assertNotIn("- nothing", section)
        attention = doc.split("## Needs attention (3)", 1)[1].split("\n## ", 1)[0]
        self.assertIn("[TUC-1]", attention)
        self.assertIn("[TUC-2]", attention)
        # One notification listing the problems; `once` items still notify the first time.
        self.assertEqual(len(self.io.comments), 1)
        self.assertIn("[TUC-1]", self.io.comments[0][2])

    def test_a_repair_of_the_last_day_is_one_item_and_a_persisting_violation_wins(self):
        self.check(WED_10_05, violations=[responsibility_violation("TUC-1")],
                   repairs={"r1": responsibility_repair("TUC-2"),
                            "r2": responsibility_repair("TUC-1", kind="review-missing", previous="Plan review"),
                            "r3": responsibility_repair("TUC-3", at=iso(WED_10_05 - digest.RESPONSIBILITY_REPAIR_S - 60)),
                            "r4": responsibility_repair("TUC-4", state="report-only")})
        self.run_at(WED_10_05)
        items = self.saved()["items"]
        self.assertEqual(set(items), {"responsibility:TUC-1:review-missing",
                                      "responsibility:TUC-2:planning-no-agent"})
        self.assertEqual(items["responsibility:TUC-1:review-missing"]["payload"]["title"],
                         f"[TUC-1]({RESPONSIBILITY_HOME.format('TUC-1')}) — Plan review")
        self.assertEqual(items["responsibility:TUC-2:planning-no-agent"]["payload"]["title"],
                         f"[TUC-2]({RESPONSIBILITY_HOME.format('TUC-2')}) — Planning · parked again 09:50")
        self.assertEqual(items["responsibility:TUC-2:planning-no-agent"]["payload"]["detail"],
                         "Planning without an agent")
        self.assertEqual(digest.item_kind(items["responsibility:TUC-2:planning-no-agent"]["payload"]),
                         "responsibility: Planning without an agent")

    def test_a_remote_check_merges_as_its_own_unit_and_an_older_remote_is_not_read(self):
        self.io.responsibility_sources_data[digest.HOST_NAME] = {"ok": True, "check": None}
        self.check(WED_10_05, source="mirko@mac", host="mac", violations=[responsibility_violation("TUC-7")])
        self.io.responsibility_sources_data["old@mini"] = None
        self.run_at(WED_10_05)
        item = self.saved()["items"]["responsibility:TUC-7:review-missing"]
        self.assertEqual(item["payload"]["unit"], "responsibility@mirko@mac")
        self.assertTrue(item["payload"]["attention"])
        self.assertTrue(item["payload"]["once"])
        doc = self.io.published[-1]
        self.assertIn("## Tickets without one responsible next step (1)", doc)
        self.assertIn(f"[TUC-7]({RESPONSIBILITY_HOME.format('TUC-7')}) — Plan review", doc)
        self.assertIn("- responsibility@old@mini: not in host snapshot (previous items kept)", doc)
        lines = read_lines(os.path.join(self.history, "history.jsonl"))
        opened = [line for line in lines if line["event"] == "opened"]
        self.assertEqual([(line["key"], line["kind"], line["unit"], line["host"], line["attention"]) for line in opened],
                         [("responsibility:TUC-7:review-missing", "responsibility: Plan review without a review",
                           "responsibility@mirko@mac", "mirko@mac", True)])
        self.assertEqual({unit: ok for unit, ok in lines[0]["units"].items() if unit.startswith("responsibility")},
                         {"responsibility": True, "responsibility@mirko@mac": True, "responsibility@old@mini": False})

    def test_a_once_item_is_announced_once_across_clear_and_recurrence(self):
        self.check(WED_10_05, violations=[responsibility_violation("TUC-1")])
        self.run_at(WED_10_05)
        self.assertEqual(len(self.io.comments), 1)
        self.assertEqual(list(self.saved()["notifiedOnce"]), ["responsibility:TUC-1:review-missing"])
        self.check(WED_11_05)
        self.run_at(WED_11_05)  # solved: cleared
        self.assertEqual(self.saved()["items"], {})
        self.check(RESPONSIBILITY_RECUR, violations=[responsibility_violation("TUC-1")])
        self.run_at(RESPONSIBILITY_RECUR)  # back, a new occurrence
        state = self.saved()
        self.assertTrue(state["items"]["responsibility:TUC-1:review-missing"]["payload"]["attention"])
        self.assertEqual(state["pending"], {})
        self.assertEqual(len(self.io.comments), 1)
        self.assertIn("## Tickets without one responsible next step (1)", self.io.published[-1])
        opened = [line for line in read_lines(os.path.join(self.history, "history.jsonl")) if line["event"] == "opened"]
        self.assertEqual(len(opened), 2)
        self.assertTrue(all(line["attention"] and line["host"] == digest.HOST_NAME for line in opened))

    def test_a_failed_send_keeps_the_key_pending_then_announces_it_once(self):
        self.check(WED_10_05, violations=[responsibility_violation("TUC-1")])
        self.io.comment_error = digest.LinearError("down")
        self.run_at(WED_10_05)
        self.assertEqual(list(self.saved()["pending"]), ["responsibility:TUC-1:review-missing"])
        self.assertEqual(self.saved()["notifiedOnce"], {})
        self.io.comment_error = None
        self.check(WED_11_05, violations=[responsibility_violation("TUC-1")])
        self.run_at(WED_11_05)
        self.assertEqual(len(self.io.comments), 1)
        self.assertIn("[TUC-1]", self.io.comments[0][2])
        self.assertEqual(list(self.saved()["notifiedOnce"]), ["responsibility:TUC-1:review-missing"])
        self.assertEqual(self.saved()["pending"], {})
        self.check(RESPONSIBILITY_RECUR)
        self.run_at(RESPONSIBILITY_RECUR)
        self.check(RESPONSIBILITY_LATER, violations=[responsibility_violation("TUC-1")])
        self.run_at(RESPONSIBILITY_LATER)
        self.assertEqual(len(self.io.comments), 1)
        self.assertEqual(self.saved()["pending"], {})
        self.assertIn("responsibility:TUC-1:review-missing", self.saved()["items"])

    def test_a_stale_or_malformed_check_keeps_previous_items_stale(self):
        self.check(WED_10_05, violations=[responsibility_violation("TUC-1")])
        self.run_at(WED_10_05)
        self.check(WED_11_05, checked=iso(WED_11_05 - digest.RESPONSIBILITY_STALE_S - 60))
        self.run_at(WED_11_05)
        self.assertTrue(self.saved()["items"]["responsibility:TUC-1:review-missing"]["stale"])
        self.assertIn("- responsibility: stale check (previous items kept)", self.io.published[-1])
        self.assertIn("_(not refreshed since 10:05)_", self.io.published[-1])
        self.io.responsibility_sources_data[digest.HOST_NAME] = {"ok": False, "category": "unreadable response"}
        self.run_at(RESPONSIBILITY_RECUR)
        self.assertTrue(self.saved()["items"]["responsibility:TUC-1:review-missing"]["stale"])
        self.assertIn("- responsibility: unreadable response (previous items kept)", self.io.published[-1])
        self.io.responsibility_sources_data[digest.HOST_NAME] = {
            "ok": True, "check": responsibility_file(checked=None, violations=[])}
        self.run_at(RESPONSIBILITY_LATER)
        self.assertTrue(self.saved()["items"]["responsibility:TUC-1:review-missing"]["stale"])
        self.assertIn("- responsibility: stale check (previous items kept)", self.io.published[-1])

    def test_a_host_without_a_check_yet_is_read_and_clears_its_items(self):
        self.check(WED_10_05, violations=[responsibility_violation("TUC-1")])
        self.run_at(WED_10_05)
        self.io.responsibility_sources_data[digest.HOST_NAME] = {"ok": True, "check": None}
        self.run_at(WED_11_05)
        self.assertEqual(self.saved()["items"], {})
        doc = self.io.published[-1]
        section = doc.split("## Tickets without one responsible next step (0)", 1)[1].split("\n## ", 1)[0]
        self.assertIn("- nothing", section)
        self.assertNotIn("Not judged", section)
        self.assertNotIn("- responsibility:", doc)
        self.assertEqual(len(self.io.comments), 1)

    def test_a_state_file_from_before_the_field_still_loads_and_notifies(self):
        with open(self.state, "w") as f:
            json.dump({"items": {}, "pending": {}, "cleared": []}, f)
        self.check(WED_10_05, violations=[responsibility_violation("TUC-1")])
        self.run_at(WED_10_05)
        self.assertEqual(len(self.io.comments), 1)
        self.assertEqual(list(self.saved()["notifiedOnce"]), ["responsibility:TUC-1:review-missing"])

    def test_a_check_that_cannot_be_read_is_listed_and_the_others_still_render(self):
        self.io.responsibility_sources_data[digest.HOST_NAME] = {"ok": False, "category": "timeout"}
        self.io.responsibility_sources_data["mac"] = {"ok": True, "check": responsibility_file(
            checked=iso(WED_10_05 - 60), violations=[responsibility_violation("TUC-5")])}
        self.run_at(WED_10_05)
        doc = self.io.published[-1]
        section = doc.split("## Tickets without one responsible next step (1)", 1)[1].split("\n## ", 1)[0]
        self.assertIn("[TUC-5]", section)
        self.assertNotIn("- nothing", section)
        self.assertIn("- responsibility: timeout (previous items kept)", doc)


class ResponsibilitySnapshotTest(unittest.TestCase):
    def patches(self, directory):
        return [
            mock.patch.object(digest, "RESPONSIBILITY", os.path.join(directory, "responsibility.json")),
            mock.patch.object(digest, "PROJECTS", os.path.join(directory, "projects.json")),
            mock.patch.object(digest, "OMP_SESSIONS", os.path.join(directory, "sessions")),
            mock.patch.object(digest, "PLANNING_SMOKE", os.path.join(directory, "planning-smoke.json")),
            mock.patch.object(digest, "LIMIT_RESUMES", os.path.join(directory, "limit-resumes.json")),
            mock.patch.object(digest.HostIO, "agents", return_value=([], {})),
            mock.patch.object(digest.HostIO, "permissions", return_value={}),
            mock.patch.object(digest.HostIO, "open_reviews", return_value={}),
        ]

    def test_a_remote_snapshot_becomes_a_source_and_an_older_remote_is_not_read(self):
        bare = responsibility_file(host="mac", violations=[responsibility_violation("TUC-1")])
        self.assertIsNone(digest.responsibility_remote(None))
        self.assertEqual(digest.responsibility_remote({"ok": False, "category": "timeout"}),
                         {"ok": False, "category": "timeout"})
        receiver = digest.HostIO(sync_repo=False)
        receiver._targets = ["mirko@mac", "old@mini", "down@x"]
        receiver._remotes = [{"_host": "mirko@mac", "ticketResponsibility": digest.responsibility_remote(bare)},
                             {"_host": "old@mini"}]
        receiver._unreachable = {"down@x": "timeout"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(digest, "RESPONSIBILITY", os.path.join(tmp, "none")):
            sources = receiver.responsibility_sources(time.time())
        self.assertEqual(sources[digest.HOST_NAME], {"ok": True, "check": None})
        self.assertEqual(sources["mirko@mac"], {"ok": True, "check": bare})
        self.assertIsNone(sources["old@mini"])
        self.assertEqual(sources["down@x"], {"ok": False, "category": "timeout"})

    def test_the_agents_json_snapshot_carries_the_sanitized_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "responsibility.json"), "w") as f:
                json.dump(responsibility_file(violations=[responsibility_violation("TUC-1", why="`secret`")]), f)
            with contextlib.ExitStack() as stack:
                for patch in self.patches(tmp):
                    stack.enter_context(patch)
                snapshot = json.loads(json.dumps(digest.HostIO(sync_repo=False, remotes=False).snapshot()))
        self.assertEqual(snapshot["ticketResponsibility"]["ok"], True)
        check = snapshot["ticketResponsibility"]["check"]
        self.assertEqual([row["identifier"] for row in check["violations"]], ["TUC-1"])
        self.assertEqual(check["violations"][0]["why"], "secret")
        self.assertNotIn("issue-TUC-1", json.dumps(snapshot))

    def test_the_agents_json_flag_prints_the_check_without_agents_or_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, ".paseo")
            os.makedirs(os.path.join(home, "linear-tickets"))
            with open(os.path.join(home, "linear-tickets", "responsibility.json"), "w") as f:
                json.dump(responsibility_file(host="server087", violations=[responsibility_violation("TUC-1")]), f)
            done = subprocess.run([sys.executable, digest.__file__, "--agents-json"], capture_output=True, text=True,
                                  env={**os.environ, "HOME": tmp}, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            snapshot = json.loads(done.stdout)
            self.assertEqual([row["identifier"] for row in snapshot["ticketResponsibility"]["check"]["violations"]],
                             ["TUC-1"])

    def test_a_malformed_file_leaves_the_snapshot_unread_not_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "responsibility.json"), "w") as f:
                f.write(json.dumps({"version": 1, "host": "x"}))
            with contextlib.ExitStack() as stack:
                for patch in self.patches(tmp):
                    stack.enter_context(patch)
                snapshot = digest.HostIO(sync_repo=False, remotes=False).snapshot()
        self.assertEqual(snapshot["ticketResponsibility"], {"ok": False, "category": "unreadable response"})


def pull_record(**fields):
    return {"headSha": "SECRET", "title": "SECRET", **fields}


OWNER_AUTO = {"owner": True, "auto": True}
NEITHER = {"owner": False, "auto": False}


class PluginEvidenceTest(unittest.TestCase):
    """TUC-1252: the linear-tickets plugin's pull request watch and crash recovery as owner/auto
    flags, read on each host and carried by its `--agents-json` snapshot."""

    def patches(self, directory):
        return ResponsibilitySnapshotTest.patches(self, directory) + [
            mock.patch.object(digest, "PR_WATCH", os.path.join(directory, "pr-watch.json")),
            mock.patch.object(digest, "CRASHES", os.path.join(directory, "crash-recovery.json")),
        ]

    def write(self, directory, name, data):
        with open(os.path.join(directory, name), "w") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))

    def test_pull_request_records_reduce_to_flags_and_a_bad_relevant_record_makes_the_source_unknown(self):
        url = digest.PULL_URL.format
        self.assertEqual(digest.normalize_pr_watch({
            url(917): pull_record(escalated=True, nudges={"ci": [{"head": "SECRET", "at": 1}]}),
            url(918): pull_record(greptile=[]),
            url(919): pull_record(drops=[{"head": "x"}]),
            url(920): pull_record(nudges={"ci": []}, actions=[], escalated=False),
            "https://github.com/other/repo/pull/5": "garbage",
            "not a url": {"escalated": "yes"},
        }), {"917": OWNER_AUTO, "918": NEITHER, "919": {"owner": False, "auto": True}, "920": NEITHER})
        self.assertEqual(digest.normalize_pr_watch({}), {})
        for bad in ({"escalated": None}, {"escalated": "true"}, {"nudges": []}, {"nudges": {"ci": "x"}},
                    {"drops": {}}, {"actions": "x"}, {"greptile": None}):
            self.assertIsNone(digest.normalize_pr_watch({url(1): pull_record(), url(2): bad}), bad)
        self.assertIsNone(digest.normalize_pr_watch({url(1): "garbage"}))
        for data in ([], "x", None):
            self.assertIsNone(digest.normalize_pr_watch(data))

    def test_crash_records_reduce_to_flags_and_any_bad_record_makes_the_source_unknown(self):
        self.assertEqual(digest.normalize_crashes({
            "agent-1": {"restarts": 2, "escalated": False, "lastError": "SECRET"},
            "agent-2": {"restarts": 0, "escalated": True},
            "agent-3": {"restarts": 0.5},
            "agent-4": {},
        }), {"agent-1": {"owner": False, "auto": True}, "agent-2": {"owner": True, "auto": False},
             "agent-3": {"owner": False, "auto": True}, "agent-4": NEITHER})
        for bad in ({"restarts": True}, {"restarts": float("nan")}, {"restarts": float("inf")}, {"restarts": -1},
                    {"restarts": 10**400}, {"restarts": "2"}, {"escalated": None}, {"escalated": 1}, "garbage"):
            self.assertIsNone(digest.normalize_crashes({"agent-1": {}, "agent-2": bad}), bad)
        self.assertIsNone(digest.normalize_crashes({"a b": {}}))
        self.assertIsNone(digest.normalize_crashes({"x" * 257: {}}))
        for data in ([], "x", None):
            self.assertIsNone(digest.normalize_crashes(data))

    def test_a_snapshot_component_is_read_strictly_and_stripped_to_two_flags(self):
        unknown = {"prWatch": None, "crashes": None}
        for data in (None, [], {}, {"prWatch": {}, "crashes": {}}, {"version": True, "prWatch": {}},
                     {"version": "1", "prWatch": {}}, {"version": 2, "prWatch": {}}, {"version": 1.0, "prWatch": {}}):
            self.assertEqual(digest.parse_plugin_evidence(data), unknown, data)
        self.assertEqual(digest.parse_plugin_evidence({"version": 1, "prWatch": {}, "crashes": {}}),
                         {"prWatch": {}, "crashes": {}})
        self.assertEqual(digest.parse_plugin_evidence({"version": 1}), unknown)
        crashes = {"agent-1": {"owner": False, "auto": True}}
        for key in ("0", "abc", "12345678901", "-1", "01", " 1"):
            self.assertEqual(digest.parse_plugin_evidence({"version": 1, "prWatch": {"7": NEITHER, key: NEITHER},
                                                           "crashes": crashes}),
                             {"prWatch": None, "crashes": crashes}, key)
        self.assertEqual(digest.parse_plugin_evidence(
            {"version": 1, "prWatch": {"7": {"owner": True, "auto": False, "url": "SECRET"}},
             "crashes": {"agent 1": NEITHER}, "extra": "SECRET"}),
            {"prWatch": {"7": {"owner": True, "auto": False}}, "crashes": None})
        for row in ({"owner": 1, "auto": False}, {"owner": True}, {"owner": None, "auto": None}, [True, True], True):
            self.assertEqual(digest.parse_plugin_evidence({"version": 1, "prWatch": {"7": row}, "crashes": {}}),
                             {"prWatch": None, "crashes": {}}, row)

    def test_a_snapshot_carries_only_flags_and_the_receiver_reads_them_per_host(self):  # AC-1, AC-5
        with tempfile.TemporaryDirectory() as sender, tempfile.TemporaryDirectory() as receiving:
            self.write(sender, "pr-watch.json", {
                digest.PULL_URL.format(917): pull_record(escalated=True, nudges={"ci": [{"head": "SECRET", "at": 1}]}),
                digest.PULL_URL.format(918): pull_record(greptile=[]),
                "https://github.com/other/repo/pull/5": pull_record(escalated=True)})
            self.write(sender, "crash-recovery.json", {"agent-1": {"restarts": 2, "escalated": False, "lastError": "SECRET"}})
            with contextlib.ExitStack() as stack:
                for patch in self.patches(sender):
                    stack.enter_context(patch)
                text = json.dumps(digest.HostIO(sync_repo=False, remotes=False).snapshot())
            self.assertNotIn("SECRET", text)
            snapshot = json.loads(text)
            self.assertEqual(snapshot["pluginEvidence"], {
                "version": 1, "prWatch": {"917": OWNER_AUTO, "918": NEITHER},
                "crashes": {"agent-1": {"owner": False, "auto": True}}})
            receiver = digest.HostIO(sync_repo=False)
            receiver._targets = ["mirko@mac", "old@mini", "down@x"]
            receiver._remotes = [{**snapshot, "_host": "mirko@mac"}, {"_host": "old@mini", "agents": []}]
            receiver._unreachable = {"down@x": "timeout"}
            with contextlib.ExitStack() as stack:
                for patch in self.patches(receiving):
                    stack.enter_context(patch)
                found = receiver.evidence()
        self.assertEqual(found["prWatch"], {"": None, "mirko@mac": {"917": OWNER_AUTO, "918": NEITHER},
                                            "old@mini": None, "down@x": None})
        self.assertEqual(found["crashes"], {"": None, "mirko@mac": {"agent-1": {"owner": False, "auto": True}},
                                            "old@mini": None, "down@x": None})
        self.assertEqual(found["limitResumes"], {"": {"pending": {}, "started": set()},
                                                 "mirko@mac": {"pending": {}, "started": set()},
                                                 "old@mini": None, "down@x": None})

    def test_one_unreadable_record_file_leaves_the_other_known(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write(tmp, "pr-watch.json", {digest.PULL_URL.format(917): pull_record(escalated=True)})
            self.write(tmp, "crash-recovery.json", "{")
            with contextlib.ExitStack() as stack:
                for patch in self.patches(tmp):
                    stack.enter_context(patch)
                found = digest.HostIO(sync_repo=False, remotes=False).evidence()
        self.assertEqual((found["prWatch"], found["crashes"]), ({"": {"917": {"owner": True, "auto": False}}}, {"": None}))

    def test_an_oversized_number_makes_its_source_unknown_without_aborting(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write(tmp, "pr-watch.json", {digest.PULL_URL.format(917): pull_record(escalated=True)})
            self.write(tmp, "crash-recovery.json", {"agent-1": {"restarts": 10**400}})
            receiver = digest.HostIO(sync_repo=False)
            receiver._targets = ["mirko@mac"]
            receiver._remotes = [{"_host": "mirko@mac", "agents": [],
                                  "limitResumes": {"pending": {"a": 10**400}, "started": []}}]
            with contextlib.ExitStack() as stack:
                for patch in self.patches(tmp):
                    stack.enter_context(patch)
                snapshot = digest.HostIO(sync_repo=False, remotes=False).snapshot()
                found = receiver.evidence()
        self.assertEqual(snapshot["pluginEvidence"]["prWatch"], {"917": {"owner": True, "auto": False}})
        self.assertIsNone(snapshot["pluginEvidence"]["crashes"])
        self.assertEqual(found["crashes"], {"": None, "mirko@mac": None})
        self.assertIsNone(found["limitResumes"]["mirko@mac"])

    def test_one_run_reads_the_record_files_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write(tmp, "pr-watch.json", {digest.PULL_URL.format(917): pull_record(escalated=True)})
            self.write(tmp, "crash-recovery.json", {})
            with contextlib.ExitStack() as stack:
                for patch in self.patches(tmp):
                    stack.enter_context(patch)
                host = digest.HostIO(sync_repo=False, remotes=False)
                first = host.plugin_evidence()
                os.remove(os.path.join(tmp, "pr-watch.json"))
                os.remove(os.path.join(tmp, "crash-recovery.json"))
                self.assertEqual(host.plugin_evidence(), first)
                found = host.evidence()
        self.assertEqual(first, {"prWatch": {"917": {"owner": True, "auto": False}}, "crashes": {}})
        self.assertEqual((found["prWatch"][""], found["crashes"][""]), (first["prWatch"], {}))

    def test_a_snapshot_whose_agent_read_fails_still_carries_the_flags(self):  # AC-6
        with tempfile.TemporaryDirectory() as tmp:
            self.write(tmp, "crash-recovery.json", {"agent-1": {"restarts": 1}})
            with contextlib.ExitStack() as stack:
                for patch in self.patches(tmp):
                    stack.enter_context(patch)
                stack.enter_context(mock.patch.object(digest.HostIO, "agents", side_effect=TimeoutError()))
                snapshot = digest.HostIO(sync_repo=False, remotes=False).snapshot()
        self.assertEqual(snapshot["agentSource"], {"ok": False, "category": "timeout"})
        self.assertEqual(snapshot["pluginEvidence"],
                         {"version": 1, "prWatch": None, "crashes": {"agent-1": {"owner": False, "auto": True}}})


class PluginEvidenceHistoryTest(RunCase):
    def test_flags_reach_new_lines_and_older_lines_keep_their_bytes(self):  # AC-3, AC-5
        os.makedirs(self.history)
        older = {"history.jsonl": json.dumps({"t": "2026-09-29T09:05:00Z", "event": "opened", "key": "pr:917:check-failed",
                                              "owner": None, "auto": None}) + "\n",
                 "history-2026-08.jsonl": json.dumps({"t": "2026-08-31T09:05:00Z", "event": "run"}) + "\n"}
        for name, text in older.items():
            with open(os.path.join(self.history, name), "w") as f:
                f.write(text)
        self.io.targets = ["mirko@mac"]
        self.io.evidence_data = {"prWatch": {"": {"917": OWNER_AUTO}, "mirko@mac": None},
                                 "crashes": {"": {}, "mirko@mac": None},
                                 "limitResumes": {"": {"pending": {}, "started": set()}, "mirko@mac": None}}
        self.io.repo_items = [pr_item(917), pr_item(918)]
        self.assertEqual(self.run_at(WED_10_05), 0)
        for name, text in older.items():
            with open(os.path.join(self.history, name)) as f:
                written = f.read()
            self.assertTrue(written.startswith(text), name)
        with open(os.path.join(self.history, "history-2026-08.jsonl")) as f:
            self.assertEqual(f.read(), older["history-2026-08.jsonl"])
        lines = read_lines(os.path.join(self.history, "history.jsonl"))[1:]
        flags = {line["key"]: (line["owner"], line["auto"]) for line in lines if line["event"] == "opened"}
        self.assertEqual(flags, {"pr:917:check-failed": (True, True), "pr:918:check-failed": (None, None)})


if __name__ == "__main__":
    unittest.main()
