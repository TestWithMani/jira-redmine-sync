"""Sync decisions without calling Jira or Redmine."""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from redmine_client import RedmineError, subject_matches_jira_key
from sync import Config, SyncError, SyncService, adf_to_text, build_redmine_subject


class FakeRedmine:
    def __init__(self) -> None:
        self.subjects: dict[str, dict] = {}
        self.created: list[dict] = []
        self._lock = threading.Lock()
        self._next_id = 1

    def find_by_jira_key(self, jira_key: str):
        with self._lock:
            for subject, issue in self.subjects.items():
                if subject_matches_jira_key(subject, jira_key):
                    return issue
            return None

    def find_by_subject(self, subject: str):
        with self._lock:
            return self.subjects.get(subject)

    def create_issue(self, subject, description, parent_issue_id=None, subtask=False):
        with self._lock:
            if subject in self.subjects:
                raise AssertionError(f"duplicate create for {subject}")
            issue = {
                "id": self._next_id,
                "subject": subject,
                "description": description,
                "parent_issue_id": parent_issue_id,
                "subtask": subtask,
            }
            self._next_id += 1
            self.subjects[subject] = issue
            self.created.append(issue)
            return issue


class FakeSearch:
    def search_created(self, project_keys, lookback_days):
        return [
            {
                "key": "SUP-2000",
                "fields": {
                    "summary": "Polled",
                    "description": "From poll",
                    "created": "2026-09-30T12:00:00.000-0400",
                    "project": {"key": "SUP"},
                    "issuetype": {"name": "Task", "subtask": False},
                },
            }
        ]


class FakeJira:
    configured = True

    def __init__(self) -> None:
        self.fetched: list[str] = []

    def get_issue(self, key: str):
        self.fetched.append(key)
        return {
            "key": key,
            "fields": {
                "summary": "Fetched parent",
                "description": {
                    "type": "doc",
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": "From Jira"}],
                        }
                    ],
                },
                "created": "2026-11-01T10:00:00.000-0400",
                "project": {"key": "SUP"},
                "issuetype": {"name": "Task", "subtask": False},
            },
        }


def service(redmine: FakeRedmine, jira=None) -> SyncService:
    return SyncService(
        redmine=redmine,
        project_keys={"SUP"},
        jira_base_url="https://drafttemp.atlassian.net",
        jira=jira,
    )


def _env(**overrides: str) -> dict[str, str]:
    values = {
        "REDMINE_URL": "https://redmine.example.com",
        "REDMINE_API_KEY": "redmine-key",
        "REDMINE_PROJECT": "dakota-sf",
        "REDMINE_TRACKER_NAME": "Task",
        "JIRA_WEBHOOK_SECRET": "secret",
        "JIRA_PROJECT_KEYS": "sup, ABC",
    }
    values.update(overrides)
    return values


def created_payload(
    key="SUP-1460",
    project="SUP",
    description="Body text",
    summary="Add filter",
    created="2026-11-03T12:00:00.000-0400",
):
    return {
        "webhookEvent": "jira:issue_created",
        "issue": {
            "key": key,
            "fields": {
                "summary": summary,
                "description": description,
                "created": created,
                "project": {"key": project},
                "issuetype": {"name": "Task", "subtask": False},
            },
        },
    }


def subtask_payload(
    key="SUP-1461",
    parent_key="SUP-1460",
    parent_summary="Parent summary",
    created="2026-11-03T13:00:00.000-0400",
):
    return {
        "webhookEvent": "jira:issue_created",
        "issue": {
            "key": key,
            "fields": {
                "summary": "Child work",
                "description": "Child body",
                "created": created,
                "project": {"key": "SUP"},
                "issuetype": {"name": "Sub-task", "subtask": True},
                "parent": {
                    "key": parent_key,
                    "fields": {"summary": parent_summary},
                },
            },
        },
    }


class SyncTests(unittest.TestCase):
    def test_creates_issue_named_with_jira_key_and_month(self) -> None:
        redmine = FakeRedmine()
        result = service(redmine).handle(created_payload())
        self.assertEqual(result["action"], "created")
        self.assertEqual(result["jiraKey"], "SUP-1460")
        self.assertEqual(redmine.created[0]["subject"], "SUP-1460 – Nov")
        description = redmine.created[0]["description"]
        self.assertIn("Jira: https://drafttemp.atlassian.net/browse/SUP-1460", description)
        self.assertIn("Summary: Add filter", description)
        self.assertIn("Body text", description)
        self.assertIsNone(redmine.created[0]["parent_issue_id"])

    def test_build_redmine_subject_uses_jira_created_month(self) -> None:
        self.assertEqual(
            build_redmine_subject("SUP-1591", "2026-11-15T09:00:00.000-0500"),
            "SUP-1591 – Nov",
        )
        self.assertEqual(
            build_redmine_subject("MC-10", "2026-12-01T00:00:00.000+0000"),
            "MC-10 – Dec",
        )

    def test_skips_duplicate_legacy_key_subject(self) -> None:
        redmine = FakeRedmine()
        redmine.subjects["SUP-1460"] = {"id": 5, "subject": "SUP-1460"}
        result = service(redmine).handle(created_payload())
        self.assertEqual(result["action"], "skipped")
        self.assertEqual(result["reason"], "duplicate")
        self.assertEqual(result["redmineId"], 5)
        self.assertEqual(redmine.created, [])

    def test_skips_duplicate_key_with_month_subject(self) -> None:
        redmine = FakeRedmine()
        redmine.subjects["SUP-1460 – Nov"] = {"id": 6, "subject": "SUP-1460 – Nov"}
        result = service(redmine).handle(created_payload())
        self.assertEqual(result["action"], "skipped")
        self.assertEqual(result["reason"], "duplicate")
        self.assertEqual(result["redmineId"], 6)
        self.assertEqual(redmine.created, [])

    def test_second_lookup_skips_create(self) -> None:
        class AppearsOnSecondLookup(FakeRedmine):
            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            def find_by_jira_key(self, jira_key: str):
                self.calls += 1
                if self.calls == 1:
                    return None
                return {"id": 4, "subject": f"{jira_key} – Nov"}

        redmine = AppearsOnSecondLookup()
        result = service(redmine).handle(created_payload())
        self.assertEqual(result["action"], "skipped")
        self.assertEqual(result["redmineId"], 4)
        self.assertEqual(redmine.created, [])
        self.assertGreaterEqual(redmine.calls, 2)

    def test_creates_child_under_existing_parent(self) -> None:
        redmine = FakeRedmine()
        redmine.subjects["SUP-1460"] = {"id": 9, "subject": "SUP-1460"}
        result = service(redmine).handle(subtask_payload())
        self.assertEqual(result["action"], "created")
        self.assertEqual(result["parentRedmineId"], 9)
        self.assertFalse(result["parentCreated"])
        self.assertEqual(len(redmine.created), 1)
        child = redmine.created[0]
        self.assertEqual(child["subject"], "SUP-1461 – Nov")
        self.assertEqual(child["parent_issue_id"], 9)
        self.assertTrue(child["subtask"])

    def test_creates_parent_when_missing_then_child(self) -> None:
        redmine = FakeRedmine()
        result = service(redmine).handle(subtask_payload())
        self.assertEqual(result["action"], "created")
        self.assertTrue(result["parentCreated"])
        # Parent synthesized without created → current UTC month; child has Nov.
        self.assertEqual(len(redmine.created), 2)
        parent, child = redmine.created
        self.assertTrue(subject_matches_jira_key(parent["subject"], "SUP-1460"))
        self.assertEqual(child["subject"], "SUP-1461 – Nov")
        self.assertIsNone(parent["parent_issue_id"])
        self.assertIn("Summary: Parent summary", parent["description"])
        self.assertIn("https://drafttemp.atlassian.net/browse/SUP-1460", parent["description"])
        self.assertEqual(child["parent_issue_id"], parent["id"])
        self.assertEqual(result["parentRedmineId"], parent["id"])

    def test_parent_missing_uses_jira_when_configured(self) -> None:
        redmine = FakeRedmine()
        jira = FakeJira()
        service(redmine, jira).handle(subtask_payload())
        self.assertEqual(jira.fetched, ["SUP-1460"])
        self.assertEqual(redmine.created[0]["subject"], "SUP-1460 – Nov")
        self.assertIn("Summary: Fetched parent", redmine.created[0]["description"])
        self.assertIn("From Jira", redmine.created[0]["description"])

    def test_does_not_fetch_parent_when_it_already_exists(self) -> None:
        redmine = FakeRedmine()
        redmine.subjects["SUP-1460 – Nov"] = {"id": 9, "subject": "SUP-1460 – Nov"}
        jira = FakeJira()
        service(redmine, jira).handle(subtask_payload())
        self.assertEqual(jira.fetched, [])

    def test_does_not_create_child_when_parent_create_fails(self) -> None:
        class ParentFails(FakeRedmine):
            def create_issue(self, subject, description, parent_issue_id=None, subtask=False):
                if parent_issue_id is None:
                    raise RedmineError("parent failed", status=422)
                return super().create_issue(subject, description, parent_issue_id, subtask)

        redmine = ParentFails()
        with self.assertRaises(RedmineError):
            service(redmine).handle(subtask_payload())
        self.assertEqual(redmine.created, [])

    def test_child_failure_leaves_parent_for_retry(self) -> None:
        class ChildFails(FakeRedmine):
            def create_issue(self, subject, description, parent_issue_id=None, subtask=False):
                if parent_issue_id is not None:
                    raise RedmineError("child failed", status=422)
                return super().create_issue(subject, description, parent_issue_id, subtask)

        redmine = ChildFails()
        with self.assertRaises(RedmineError):
            service(redmine).handle(subtask_payload())
        self.assertEqual(len(redmine.created), 1)
        self.assertTrue(subject_matches_jira_key(redmine.created[0]["subject"], "SUP-1460"))

    def test_ignores_updates_and_other_projects(self) -> None:
        redmine = FakeRedmine()
        updated = created_payload()
        updated["webhookEvent"] = "jira:issue_updated"
        self.assertEqual(service(redmine).handle(updated)["reason"], "event")
        self.assertEqual(service(redmine).handle(created_payload(project="OTHER"))["reason"], "project")
        self.assertEqual(redmine.created, [])

    def test_subtask_without_parent_key_fails(self) -> None:
        payload = subtask_payload()
        del payload["issue"]["fields"]["parent"]
        with self.assertRaises(SyncError):
            service(FakeRedmine()).handle(payload)

    def test_concurrent_creates_only_one_issue(self) -> None:
        redmine = FakeRedmine()
        original_create = redmine.create_issue

        def slow_create(subject, description, parent_issue_id=None, subtask=False):
            time.sleep(0.2)
            return original_create(subject, description, parent_issue_id, subtask)

        redmine.create_issue = slow_create  # type: ignore[method-assign]
        sync = service(redmine)
        gate = threading.Barrier(2)
        results: list[dict] = []
        errors: list[BaseException] = []

        def run() -> None:
            try:
                gate.wait(timeout=2)
                results.append(sync.handle(created_payload()))
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=run), threading.Thread(target=run)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(len(redmine.created), 1)
        actions = sorted(result["action"] for result in results)
        self.assertEqual(actions, ["created", "skipped"])

    def test_poll_creates_unseen_issue_and_remembers_it(self) -> None:
        redmine = FakeRedmine()
        sync = service(redmine)
        jira = FakeSearch()
        seen = Path(__file__).resolve().parent / "_seen_keys.txt"
        if seen.exists():
            seen.unlink()
        self.addCleanup(lambda: seen.unlink(missing_ok=True))
        first = sync.poll_recent(jira, 2, seen)
        second = sync.poll_recent(jira, 2, seen)
        self.assertEqual([item["action"] for item in first], ["created"])
        self.assertEqual(redmine.created[0]["subject"], "SUP-2000 – Sep")
        self.assertEqual(second, [])
        self.assertEqual(len(redmine.created), 1)

    def test_accepts_issue_created_event_name(self) -> None:
        redmine = FakeRedmine()
        payload = created_payload()
        del payload["webhookEvent"]
        payload["issue_event_type_name"] = "issue_created"
        result = service(redmine).handle(payload)
        self.assertEqual(result["action"], "created")
        self.assertEqual(redmine.created[0]["subject"], "SUP-1460 – Nov")

    def test_missing_issue_key_raises(self) -> None:
        payload = created_payload()
        del payload["issue"]["key"]
        with self.assertRaises(SyncError):
            service(FakeRedmine()).handle(payload)

    def test_self_parent_is_rejected(self) -> None:
        with self.assertRaises(SyncError):
            service(FakeRedmine()).handle(subtask_payload(key="SUP-1461", parent_key="SUP-1461"))

    def test_subtask_name_alone_marks_a_child(self) -> None:
        redmine = FakeRedmine()
        redmine.subjects["SUP-1460"] = {"id": 9, "subject": "SUP-1460"}
        payload = subtask_payload()
        payload["issue"]["fields"]["issuetype"] = {"name": "Sub-task", "subtask": False}
        result = service(redmine).handle(payload)
        self.assertEqual(result["action"], "created")
        self.assertTrue(redmine.created[0]["subtask"])
        self.assertEqual(redmine.created[0]["parent_issue_id"], 9)

    def test_empty_description_keeps_link_and_summary(self) -> None:
        redmine = FakeRedmine()
        service(redmine).handle(created_payload(description=""))
        description = redmine.created[0]["description"]
        self.assertEqual(
            description,
            "Jira: https://drafttemp.atlassian.net/browse/SUP-1460\nSummary: Add filter",
        )

    def test_parent_chain_too_deep_creates_nothing(self) -> None:
        parent: dict = {"key": "SUP-TOP", "fields": {"summary": "top"}}
        for number in range(10, -1, -1):
            parent = {
                "key": f"SUP-{number}",
                "fields": {
                    "summary": "nested",
                    "created": "2026-11-03T12:00:00.000-0400",
                    "project": {"key": "SUP"},
                    "issuetype": {"name": "Sub-task", "subtask": True},
                    "parent": parent,
                },
            }
        redmine = FakeRedmine()
        with self.assertRaises(SyncError):
            service(redmine).handle({"webhookEvent": "jira:issue_created", "issue": parent})
        self.assertEqual(redmine.created, [])

    def test_poll_creates_parent_before_child(self) -> None:
        class ReversedSearch:
            def search_created(self, project_keys, lookback_days):
                self.project_keys = project_keys
                self.lookback_days = lookback_days
                return [
                    {
                        "key": "SUP-2",
                        "fields": {
                            "summary": "Child",
                            "description": "child",
                            "created": "2026-09-30T13:00:00.000-0400",
                            "project": {"key": "SUP"},
                            "issuetype": {"name": "Sub-task", "subtask": True},
                            "parent": {"key": "SUP-1", "fields": {"summary": "Parent"}},
                        },
                    },
                    {
                        "key": "SUP-1",
                        "fields": {
                            "summary": "Parent",
                            "description": "parent",
                            "created": "2026-09-30T12:00:00.000-0400",
                            "project": {"key": "SUP"},
                            "issuetype": {"name": "Task", "subtask": False},
                        },
                    },
                ]

        redmine = FakeRedmine()
        jira = ReversedSearch()
        seen = Path(__file__).resolve().parent / "_seen_order.txt"
        self.addCleanup(lambda: seen.unlink(missing_ok=True))
        results = service(redmine).poll_recent(jira, 2, seen)
        self.assertEqual(jira.project_keys, ["SUP"])
        self.assertEqual(jira.lookback_days, 2)
        self.assertEqual(
            [issue["subject"] for issue in redmine.created],
            ["SUP-1 – Sep", "SUP-2 – Sep"],
        )
        self.assertEqual(redmine.created[1]["parent_issue_id"], redmine.created[0]["id"])
        self.assertEqual([item["jiraKey"] for item in results], ["SUP-1", "SUP-2"])

    def test_poll_remembers_only_issues_synced_before_a_failure(self) -> None:
        class FailSecond(FakeRedmine):
            def create_issue(self, subject, description, parent_issue_id=None, subtask=False):
                if subject_matches_jira_key(subject, "SUP-2"):
                    raise RedmineError("second failed", status=500)
                return super().create_issue(subject, description, parent_issue_id, subtask)

        class TwoIssues:
            def search_created(self, project_keys, lookback_days):
                return [
                    {
                        "key": "SUP-1",
                        "fields": {
                            "summary": "First",
                            "description": "one",
                            "created": "2026-09-30T12:00:00.000-0400",
                            "project": {"key": "SUP"},
                            "issuetype": {"name": "Task", "subtask": False},
                        },
                    },
                    {
                        "key": "SUP-2",
                        "fields": {
                            "summary": "Second",
                            "description": "two",
                            "created": "2026-09-30T13:00:00.000-0400",
                            "project": {"key": "SUP"},
                            "issuetype": {"name": "Task", "subtask": False},
                        },
                    },
                ]

        redmine = FailSecond()
        seen = Path(__file__).resolve().parent / "_seen_fail.txt"
        self.addCleanup(lambda: seen.unlink(missing_ok=True))
        with self.assertRaises(RedmineError):
            service(redmine).poll_recent(TwoIssues(), 2, seen)
        self.assertEqual([issue["subject"] for issue in redmine.created], ["SUP-1 – Sep"])
        self.assertEqual(seen.read_text(encoding="utf-8").split(), ["SUP-1"])

    def test_mc_dsc_and_dps_issues_are_created(self) -> None:
        redmine = FakeRedmine()
        sync = SyncService(
            redmine=redmine,
            project_keys={"SUP", "MC", "DSC", "DPS"},
            jira_base_url="https://drafttemp.atlassian.net",
        )
        for key, project in (("MC-10", "MC"), ("DSC-11", "DSC"), ("DPS-12", "DPS")):
            result = sync.handle(created_payload(key=key, project=project, summary=key))
            self.assertEqual(result["action"], "created")
            self.assertEqual(result["jiraKey"], key)
        ignored = sync.handle(created_payload(key="ZZ-1", project="ZZ"))
        self.assertEqual(ignored["action"], "ignored")
        self.assertEqual(ignored["reason"], "project")
        self.assertEqual(
            [issue["subject"] for issue in redmine.created],
            ["MC-10 – Nov", "DSC-11 – Nov", "DPS-12 – Nov"],
        )

    def test_default_project_keys_cover_the_watched_boards(self) -> None:
        env = _env()
        del env["JIRA_PROJECT_KEYS"]
        config = Config.from_env(env)
        self.assertEqual(config.jira_project_keys, {"SUP", "MC", "DSC", "DPS"})

    def test_config_requires_settings_and_a_project_key(self) -> None:
        with self.assertRaises(SyncError):
            Config.from_env({})
        with self.assertRaises(SyncError):
            Config.from_env(_env(JIRA_PROJECT_KEYS=" , "))
        config = Config.from_env(_env())
        self.assertEqual(config.jira_project_keys, {"SUP", "ABC"})
        self.assertIsNone(config.jira_email)
        self.assertIsNone(config.jira_api_token)

    def test_adf_description_flattens_to_text(self) -> None:
        text = adf_to_text(
            {
                "type": "doc",
                "content": [
                    {
                        "type": "paragraph",
                        "content": [{"type": "text", "text": "Hello"}],
                    },
                    {
                        "type": "bulletList",
                        "content": [
                            {
                                "type": "listItem",
                                "content": [
                                    {
                                        "type": "paragraph",
                                        "content": [{"type": "text", "text": "One"}],
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        )
        self.assertIn("Hello", text)
        self.assertIn("- One", text)

    def test_reconcile_creates_missing_and_skips_existing(self) -> None:
        class TwoIssues:
            def search_created(self, project_keys, lookback_days):
                self.lookback_days = lookback_days
                return [
                    {
                        "key": "SUP-1",
                        "fields": {
                            "summary": "Exists",
                            "description": "one",
                            "created": "2026-09-30T12:00:00.000-0400",
                            "project": {"key": "SUP"},
                            "issuetype": {"name": "Task", "subtask": False},
                        },
                    },
                    {
                        "key": "SUP-2",
                        "fields": {
                            "summary": "Missing",
                            "description": "two",
                            "created": "2026-09-30T13:00:00.000-0400",
                            "project": {"key": "SUP"},
                            "issuetype": {"name": "Task", "subtask": False},
                        },
                    },
                ]

        redmine = FakeRedmine()
        redmine.subjects["SUP-1"] = {"id": 11, "subject": "SUP-1"}
        jira = TwoIssues()
        summary = service(redmine).reconcile_missing(jira, 7)
        self.assertEqual(jira.lookback_days, 7)
        self.assertEqual(summary["action"], "reconcile")
        self.assertEqual(summary["scanned"], 2)
        self.assertEqual(summary["created"], 1)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["createdKeys"], ["SUP-2"])
        self.assertEqual(summary["skippedKeys"], ["SUP-1"])
        self.assertEqual([issue["subject"] for issue in redmine.created], ["SUP-2 – Sep"])

    def test_reconcile_ignores_seen_keys_file_and_uses_redmine(self) -> None:
        """A key recorded as seen must still be created when Redmine has no subject."""
        redmine = FakeRedmine()
        jira = FakeSearch()
        seen = Path(__file__).resolve().parent / "_seen_reconcile.txt"
        seen.write_text("SUP-2000\n", encoding="utf-8")
        self.addCleanup(lambda: seen.unlink(missing_ok=True))
        summary = service(redmine).reconcile_missing(jira, 7)
        self.assertEqual(summary["createdKeys"], ["SUP-2000"])
        self.assertEqual(redmine.created[0]["subject"], "SUP-2000 – Sep")
        self.assertEqual(seen.read_text(encoding="utf-8"), "SUP-2000\n")

    def test_reconcile_continues_after_a_failure(self) -> None:
        class FailFirst(FakeRedmine):
            def create_issue(self, subject, description, parent_issue_id=None, subtask=False):
                if subject_matches_jira_key(subject, "SUP-1"):
                    raise RedmineError("first failed", status=500)
                return super().create_issue(subject, description, parent_issue_id, subtask)

        class TwoIssues:
            def search_created(self, project_keys, lookback_days):
                return [
                    {
                        "key": "SUP-1",
                        "fields": {
                            "summary": "First",
                            "description": "one",
                            "created": "2026-09-30T12:00:00.000-0400",
                            "project": {"key": "SUP"},
                            "issuetype": {"name": "Task", "subtask": False},
                        },
                    },
                    {
                        "key": "SUP-2",
                        "fields": {
                            "summary": "Second",
                            "description": "two",
                            "created": "2026-09-30T13:00:00.000-0400",
                            "project": {"key": "SUP"},
                            "issuetype": {"name": "Task", "subtask": False},
                        },
                    },
                ]

        summary = service(FailFirst()).reconcile_missing(TwoIssues(), 7)
        self.assertEqual(summary["scanned"], 2)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["created"], 1)
        self.assertEqual(summary["failedKeys"], ["SUP-1"])
        self.assertEqual(summary["createdKeys"], ["SUP-2"])

    def test_reconcile_processes_parents_before_subtasks(self) -> None:
        class ChildFirst:
            def search_created(self, project_keys, lookback_days):
                return [
                    {
                        "key": "SUP-2",
                        "fields": {
                            "summary": "Child",
                            "description": "child",
                            "created": "2026-09-30T11:00:00.000-0400",
                            "project": {"key": "SUP"},
                            "issuetype": {"name": "Sub-task", "subtask": True},
                            "parent": {"key": "SUP-1", "fields": {"summary": "Parent"}},
                        },
                    },
                    {
                        "key": "SUP-1",
                        "fields": {
                            "summary": "Parent",
                            "description": "parent",
                            "created": "2026-09-30T14:00:00.000-0400",
                            "project": {"key": "SUP"},
                            "issuetype": {"name": "Task", "subtask": False},
                        },
                    },
                ]

        redmine = FakeRedmine()
        summary = service(redmine).reconcile_missing(ChildFirst(), 7)
        self.assertEqual(
            [issue["subject"] for issue in redmine.created],
            ["SUP-1 – Sep", "SUP-2 – Sep"],
        )
        self.assertEqual(redmine.created[1]["parent_issue_id"], redmine.created[0]["id"])
        self.assertEqual(summary["createdKeys"], ["SUP-1", "SUP-2"])


if __name__ == "__main__":
    unittest.main()
