"""The dispatcher: rule evaluation, once-a-day queueing, quiet hours, digest delivery and failures."""

from datetime import UTC, datetime

from solo_notifications import dispatch

NOON = datetime(2026, 10, 10, 5, 0, tzinfo=UTC)  # 12:00 in Bangkok
NIGHT = datetime(2026, 10, 10, 16, 0, tzinfo=UTC)  # 23:00 in Bangkok


class FakeTasks:
    def __init__(self, tasks):
        self.tasks, self.acks = tasks, []

    def reminder_delivered(self, task_uuid, reminder_at, channel):
        self.acks.append((task_uuid, reminder_at, channel))

    def list(self, **params):
        rows = self.tasks
        if "status" in params:
            rows = [t for t in rows if t["status"] in params["status"]]
        if "due_before" in params:
            rows = [
                t
                for t in rows
                if t["due_date"] and t["due_date"] < params["due_before"]
            ]
        if "reminder_due_before" in params:
            rows = [
                t
                for t in rows
                if t.get("reminder_at")
                and t["reminder_at"] <= params["reminder_due_before"]
            ]
        return rows


class FakeNotes:
    def __init__(self, rules):
        self.rules_list, self.entries, self.keys, self.touched, self.records = (
            rules,
            [],
            {},
            [],
            [],
        )

    def rules(self):
        return self.rules_list

    def touch_rule(self, rule_id, fields):
        self.touched.append((rule_id, fields))
        for r in self.rules_list:
            if r["id"] == rule_id:
                r.update(fields)

    def queue(self, fields):
        if getattr(self, "queue_down", False):
            raise dispatch.ApiError(503, "POST /v1/notifications")
        if fields["dedupe_key"] in self.keys:
            return "existing"
        entry = {
            **fields,
            "id": len(self.entries) + 1,
            "delivered_at": None,
            "delivery_attempts": 0,
        }
        self.entries.append(entry)
        self.keys[fields["dedupe_key"]] = entry["id"]
        return "created"

    def delivered_reminders(self, task_id):
        return [
            e
            for e in self.entries
            if e["notification_type"] == "reminder"
            and e["task_id"] == task_id
            and e["delivered_at"]
        ]

    def pending(self, kinds, since, offset=0):
        return [
            e
            for e in self.entries
            if e["notification_type"] in kinds
            and not e["delivered_at"]
            and e["delivery_attempts"] < dispatch.MAX_ATTEMPTS
        ][offset:]

    def pending_all(self, kinds, since):
        return self.pending(kinds, since)

    def record(self, entry_id, outcome, *, channel=None, error=None):
        if entry_id in getattr(self, "broken", ()):
            raise dispatch.ApiError(503, "POST delivery")
        e = self.entries[entry_id - 1]
        e["delivery_attempts"] += 1
        if outcome == "delivered":
            e["delivered_at"] = "now"
        self.records.append((entry_id, outcome, channel, error))


def task(n, **extra):
    return {
        "id": n,
        "number": n,
        "uuid": f"uuid-{n}",
        "title": f"Task {n}",
        "status": "todo",
        "priority": 3,
        "due_date": None,
        "project": "ops",
        **extra,
    }


def rule(rid, kind, **extra):
    return {
        "id": rid,
        "legacy_id": rid,
        "rule_type": kind,
        "config": {},
        "check_interval_minutes": 60,
        "last_checked_at": None,
        **extra,
    }


def test_rules_match_like_the_local_runner():
    tasks = FakeTasks(
        [
            task(1, due_date="2026-10-01", priority=1),
            task(2, due_date="2026-10-11"),
            task(3, status="blocked"),
            task(4, status="done", due_date="2026-10-01"),
            task(5, status="in_progress", priority=2),
        ]
    )
    kinds = {
        k: sorted(m["task_id"] for m in dispatch.evaluate(rule(1, k), tasks, NOON))
        for k in ("overdue", "due_soon", "high_priority", "blocked")
    }
    assert kinds == {
        "overdue": [1],
        "due_soon": [2],
        "high_priority": [1, 5],
        "blocked": [3],
    }
    assert (
        dispatch.evaluate(rule(1, "overdue"), tasks, NOON)[0]["severity"] == "critical"
    )


def test_queue_once_a_day_and_respect_the_check_interval():
    notes = FakeNotes([rule(1, "overdue")])
    tasks = FakeTasks([task(1, due_date="2026-10-01")])
    first = dispatch.run_rules(notes, tasks, NOON, dry_run=False)
    assert (first["queued"], notes.rules_list[0]["last_triggered_at"]) == (
        1,
        NOON.isoformat(),
    )
    notes.rules_list[0]["last_checked_at"] = None  # force a re-check the same day
    again = dispatch.run_rules(notes, tasks, NOON, dry_run=False)
    assert again == {"rules": 1, "matched": 1, "queued": 0, "errors": 0}
    skipped = dispatch.run_rules(
        notes, tasks, NOON, dry_run=False
    )  # checked a moment ago
    assert skipped["rules"] == 0


def test_dry_run_queues_and_touches_nothing():
    notes = FakeNotes([rule(1, "overdue")])
    counts = dispatch.run_rules(
        notes, FakeTasks([task(1, due_date="2026-10-01")]), NOON, dry_run=True
    )
    assert counts["matched"] == 1
    assert notes.entries == []
    assert notes.touched == []


def test_digest_delivery_quiet_hours_and_failures():
    notes = FakeNotes([rule(1, "overdue")])
    dispatch.run_rules(
        notes,
        FakeTasks([task(n, due_date="2026-10-01") for n in range(1, 25)]),
        NOON,
        dry_run=False,
    )
    notes.entries.append(
        {
            "id": len(notes.entries) + 1,
            "notification_type": "engagement_review",
            "title": "Review",
            "message": "3 engagements",
            "delivered_at": None,
            "delivery_attempts": 0,
        }
    )
    sent = []
    assert (
        dispatch.deliver(notes, sent.append, NIGHT, dry_run=False, clock=lambda: NIGHT)[
            "waiting"
        ]
        == 25
    )
    assert sent == []
    counts = dispatch.deliver(
        notes, sent.append, NOON, dry_run=False, clock=lambda: NOON
    )
    assert counts == {"delivered": 21, "failed": 0, "waiting": 4, "errors": 0}
    assert len(sent) == 2
    assert sent[0].startswith("🔔 Solo Empire")
    assert sent[0].count("\n") == 20
    assert all(
        channel == "telegram"
        for _, outcome, channel, _ in notes.records
        if outcome == "delivered"
    )

    def broken(text):
        raise RuntimeError("telegram_http_502")

    failed = dispatch.deliver(notes, broken, NOON, dry_run=False, clock=lambda: NOON)
    assert failed["failed"] == 4
    assert notes.records[-1][1:] == (
        "failed",
        None,
        "telegram_http_502",
    )


def test_without_telegram_nothing_is_marked_delivered():
    notes = FakeNotes([rule(1, "blocked")])
    dispatch.run_rules(
        notes, FakeTasks([task(1, status="blocked")]), NOON, dry_run=False
    )
    assert dispatch.deliver(notes, None, NOON, dry_run=False) == {
        "delivered": 0,
        "failed": 0,
        "waiting": 1,
        "errors": 0,
    }
    assert notes.records == []


def test_main_reports_missing_config(capsys, monkeypatch):
    for key in (
        "EMPIRE_TASKS_API",
        "EMPIRE_NOTIFICATIONS_API",
        "NOTIFICATIONS_DISPATCH_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    assert dispatch.main([]) == 2
    assert "missing_config" in capsys.readouterr().out


def test_long_titles_never_drop_lines_silently():
    notes = FakeNotes([rule(1, "blocked")])
    dispatch.run_rules(
        notes,
        FakeTasks(
            [task(n, status="blocked", title="x" * 499 + str(n)) for n in range(1, 21)]
        ),
        NOON,
        dry_run=False,
    )
    assert all(len(e["title"]) <= dispatch.TITLE for e in notes.entries)
    sent = []
    counts = dispatch.deliver(
        notes, sent.append, NOON, dry_run=False, clock=lambda: NOON
    )
    assert len(sent[0]) <= dispatch.MAX_MESSAGE
    assert counts["delivered"] + counts["waiting"] == 20
    assert counts["delivered"] == sent[0].count(
        "\n"
    )  # every recorded entry is in the message


def test_long_reviews_are_split_not_cut():
    notes = FakeNotes([])
    notes.entries.append(
        {
            "id": 1,
            "notification_type": "engagement_review",
            "title": "Review",
            "message": "y" * 9000,
            "delivered_at": None,
            "delivery_attempts": 0,
        }
    )
    sent = []
    dispatch.deliver(notes, sent.append, NOON, dry_run=False, clock=lambda: NOON)
    assert len(sent) == 3
    assert sum(map(len, sent)) == len("Review\n\n") + 9000


def test_a_failed_record_does_not_stop_the_others(monkeypatch):
    monkeypatch.setattr(dispatch.time, "sleep", lambda _s: None)
    notes = FakeNotes([rule(1, "blocked")])
    dispatch.run_rules(
        notes,
        FakeTasks([task(n, status="blocked") for n in (1, 2, 3)]),
        NOON,
        dry_run=False,
    )
    notes.broken = {2}
    counts = dispatch.deliver(notes, [].append, NOON, dry_run=False, clock=lambda: NOON)
    assert counts["errors"] == 1
    assert [e["delivered_at"] for e in notes.entries] == [
        "now",
        None,
        "now",
    ]


def test_a_broken_rule_config_is_skipped():
    notes = FakeNotes(
        [
            rule(1, "due_soon", config={"hours": None}),
            rule(2, "stale", config={"days": "x"}),
            rule(3, "blocked"),
        ]
    )
    counts = dispatch.run_rules(
        notes, FakeTasks([task(1, status="blocked")]), NOON, dry_run=False
    )
    assert counts["queued"] == 1
    assert counts["errors"] == 0


def test_delivered_reminders_are_acknowledged_on_the_task():
    tasks = FakeTasks([task(7, reminder_at="2026-10-10T04:00:00+00:00")])
    notes = FakeNotes([rule(1, "reminder")])
    dispatch.run_rules(notes, tasks, NOON, dry_run=False)
    dispatch.deliver(
        notes, [].append, NOON, dry_run=False, tasks=tasks, clock=lambda: NOON
    )
    assert tasks.acks == [("uuid-7", "2026-10-10T04:00:00+00:00", "telegram")]


def test_quiet_hours_are_checked_before_each_message():
    notes = FakeNotes([rule(1, "blocked")])
    dispatch.run_rules(
        notes, FakeTasks([task(1, status="blocked")]), NOON, dry_run=False
    )
    counts = dispatch.deliver(
        notes, [].append, NOON, dry_run=False, clock=lambda: NIGHT
    )
    assert counts["delivered"] == 0
    assert counts["waiting"] == 1


def test_a_malformed_bot_token_is_refused_without_echo(capsys):
    import pytest

    with pytest.raises(SystemExit) as exc:
        dispatch.telegram_sender("bad token/../x", "1")
    assert "bad token" not in str(exc.value)


def test_a_failed_queue_keeps_the_rule_due():
    notes = FakeNotes([rule(1, "blocked")])
    notes.queue_down = True
    counts = dispatch.run_rules(
        notes, FakeTasks([task(1, status="blocked")]), NOON, dry_run=False
    )
    assert counts["errors"] == 1
    assert notes.touched == []


def test_a_lost_reminder_ack_is_retried_without_resending():
    tasks = FakeTasks([task(7, reminder_at="2026-10-10T04:00:00+00:00")])
    notes = FakeNotes([rule(1, "reminder")])
    dispatch.run_rules(notes, tasks, NOON, dry_run=False)
    dispatch.deliver(
        notes, [].append, NOON, dry_run=False, clock=lambda: NOON
    )  # no tasks: the ack is lost
    later = NOON + dispatch.timedelta(days=1)
    notes.rules_list[0]["last_checked_at"] = None
    counts = dispatch.run_rules(notes, tasks, later, dry_run=False)
    assert counts["queued"] == 0
    assert len(notes.entries) == 1
    assert tasks.acks == [("uuid-7", "2026-10-10T04:00:00+00:00", "telegram")]


def test_a_partly_sent_review_is_not_resent():
    notes = FakeNotes([])
    notes.entries.append(
        {
            "id": 1,
            "notification_type": "engagement_review",
            "title": "Review",
            "message": "y" * 9000,
            "delivered_at": None,
            "delivery_attempts": 0,
        }
    )
    calls = []

    def flaky(text):
        calls.append(text)
        if len(calls) == 2:
            raise RuntimeError("telegram_http_502")

    dispatch.deliver(notes, flaky, NOON, dry_run=False, clock=lambda: NOON)
    assert notes.entries[0]["delivered_at"] == "now"


def test_platform_check_is_sent_as_its_own_message():
    notes = FakeNotes([])
    notes.entries.append(
        {
            "id": 1,
            "notification_type": "platform_check",
            "title": "Tasks platform: warning",
            "message": "- warn token_expiring",
            "delivered_at": None,
            "delivery_attempts": 0,
        }
    )
    sent = []
    counts = dispatch.deliver(
        notes, sent.append, NOON, dry_run=False, clock=lambda: NOON
    )
    assert counts["delivered"] == 1
    assert sent == ["Tasks platform: warning\n\n- warn token_expiring"]


def test_agent_session_is_sent_as_its_own_message():
    notes = FakeNotes([])
    notes.entries.append(
        {
            "id": 1,
            "notification_type": "agent_session",
            "title": "AI waits",
            "message": "session x needs an answer",
            "delivered_at": None,
            "delivery_attempts": 0,
        }
    )
    sent = []
    counts = dispatch.deliver(
        notes, sent.append, NOON, dry_run=False, clock=lambda: NOON
    )
    assert counts["delivered"] == 1
    assert sent == ["AI waits\n\nsession x needs an answer"]


def test_sentry_issue_is_sent_as_its_own_message():
    notes = FakeNotes([])
    notes.entries.append(
        {
            "id": 1,
            "notification_type": "sentry_issue",
            "title": "Sentry: api: ValueError",
            "message": "api: ValueError\nhttps://sentry.example/issues/1/",
            "delivered_at": None,
            "delivery_attempts": 0,
        }
    )
    sent = []
    counts = dispatch.deliver(
        notes, sent.append, NOON, dry_run=False, clock=lambda: NOON
    )
    assert counts["delivered"] == 1
    assert sent == [
        "Sentry: api: ValueError\n\napi: ValueError\nhttps://sentry.example/issues/1/"
    ]


def test_sales_lead_is_sent_as_its_own_message():
    notes = FakeNotes([])
    notes.entries.append(
        {
            "id": 1,
            "notification_type": "sales_lead",
            "title": "lead",
            "message": "name 0812345678",
            "delivered_at": None,
            "delivery_attempts": 0,
        }
    )
    sent = []
    counts = dispatch.deliver(
        notes, sent.append, NOON, dry_run=False, clock=lambda: NOON
    )
    assert counts["delivered"] == 1
    assert sent == ["lead\n\nname 0812345678"]


class _Recorder:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, request, timeout):
        import json as _json
        import urllib.error

        if self.fail:
            raise urllib.error.URLError("down")
        self.calls.append(
            (
                request.full_url,
                request.get_header("Authorization"),
                _json.loads(request.data),
            )
        )

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return _Resp()


MONITOR = {"MONITOR_URL": "https://monitor.test/", "HEARTBEAT_TOKEN": "hb"}


def test_heartbeat_reports_ok_and_failed_parts(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(dispatch, "_post", rec)
    assert dispatch._finish(MONITOR, False, 0, []) == 0
    assert dispatch._finish(MONITOR, False, 1, ["rules", "telegram"]) == 1
    assert rec.calls == [
        (
            "https://monitor.test/heartbeat/notifications-dispatcher",
            "Bearer hb",
            {"ok": True, "failed": []},
        ),
        (
            "https://monitor.test/heartbeat/notifications-dispatcher",
            "Bearer hb",
            {"ok": False, "failed": ["rules", "telegram"]},
        ),
    ]


def test_heartbeat_fails_when_exit_is_zero_but_a_part_is_missing(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(dispatch, "_post", rec)
    dispatch._finish(MONITOR, False, 0, ["telegram"])
    assert rec.calls[0][2] == {"ok": False, "failed": ["telegram"]}


def test_heartbeat_skipped_on_dry_run_or_without_config(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(dispatch, "_post", rec)
    dispatch._finish(MONITOR, True, 0, [])
    dispatch._finish({}, False, 0, [])
    dispatch._finish({"MONITOR_URL": "https://monitor.test"}, False, 0, [])
    assert rec.calls == []


def test_heartbeat_network_error_keeps_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(dispatch, "_post", _Recorder(fail=True))
    assert dispatch._finish(MONITOR, False, 0, []) == 0
    assert "heartbeat_failed" in capsys.readouterr().err


def test_main_missing_config_sends_failed_heartbeat(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(dispatch, "_post", rec)
    for key in (
        "EMPIRE_TASKS_API",
        "EMPIRE_NOTIFICATIONS_API",
        "NOTIFICATIONS_DISPATCH_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in MONITOR.items():
        monkeypatch.setenv(key, value)
    assert dispatch.main([]) == 2
    assert rec.calls[0][2] == {"ok": False, "failed": ["config"]}


def test_heartbeat_refuses_plain_http_and_survives_bad_urls(monkeypatch, capsys):
    rec = _Recorder()
    monkeypatch.setattr(dispatch, "_post", rec)
    http = {"MONITOR_URL": "http://monitor.test", "HEARTBEAT_TOKEN": "hb"}
    no_scheme = {"MONITOR_URL": "monitor.test", "HEARTBEAT_TOKEN": "hb"}
    assert dispatch._finish(http, False, 2, ["config"]) == 2
    assert dispatch._finish(no_scheme, False, 2, ["config"]) == 2
    assert rec.calls == []
    assert "heartbeat_refused" in capsys.readouterr().err


def test_heartbeat_never_follows_redirects():
    import urllib.request

    handler = dispatch._NoRedirect()
    req = urllib.request.Request("https://monitor.test/heartbeat/x")
    assert (
        handler.redirect_request(req, None, 302, "Found", {}, "https://evil.test/")
        is None
    )


def test_main_unusable_config_sends_failed_heartbeat_and_still_exits(monkeypatch):
    import pytest

    rec = _Recorder()
    monkeypatch.setattr(dispatch, "_post", rec)
    monkeypatch.setenv(
        "EMPIRE_TASKS_API", "http://tasks.example"
    )  # not https: Http refuses it
    monkeypatch.setenv("EMPIRE_NOTIFICATIONS_API", "https://notes.example")
    monkeypatch.setenv("NOTIFICATIONS_DISPATCH_TOKEN", "t")
    for key, value in MONITOR.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit):
        dispatch.main([])
    assert rec.calls[0][2] == {"ok": False, "failed": ["config"]}


def test_failed_parts_lists_every_known_failure():
    assert dispatch._failed_parts(1, True, 1, None, True) == [
        "rules",
        "delivery",
        "tibo_reset",
        "telegram",
        "morning",
    ]
    assert dispatch._failed_parts(0, 0, 0, object(), False) == []


def test_main_crash_sends_failed_heartbeat_and_reraises(monkeypatch):
    import pytest

    rec = _Recorder()
    monkeypatch.setattr(dispatch, "_post", rec)
    for key, value in MONITOR.items():
        monkeypatch.setenv(key, value)

    def boom(argv):
        raise ValueError("not json")

    monkeypatch.setattr(dispatch, "_main", boom)
    with pytest.raises(ValueError, match="not json"):
        dispatch.main([])
    with pytest.raises(ValueError, match="not json"):
        dispatch.main(["--dry-run"])
    with pytest.raises(ValueError, match="not json"):
        dispatch.main(
            ["--dry"]
        )  # argparse accepts the abbreviation, so must the crash path
    assert [c[2] for c in rec.calls] == [{"ok": False, "failed": ["crash"]}]


def test_partial_send_counts_as_an_error():
    notes = FakeNotes([])
    notes.entries.append(
        {
            "id": 1,
            "notification_type": "engagement_review",
            "title": "Review",
            "message": "y" * 9000,
            "delivered_at": None,
            "delivery_attempts": 0,
        }
    )
    calls = []

    def send(text):
        calls.append(text)
        if len(calls) > 1:
            raise RuntimeError("telegram 400")

    counts = dispatch.deliver(notes, send, NOON, dry_run=False, clock=lambda: NOON)
    assert counts["errors"] == 1
    assert len(calls) == 2  # the first part went out and is not resent


def test_heartbeat_sends_its_own_user_agent(monkeypatch):
    agents = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def post(request, timeout):
        agents.append(request.get_header("User-agent"))
        return _Resp()

    monkeypatch.setattr(dispatch, "_post", post)
    dispatch._finish(MONITOR, False, 0, [])
    assert agents == [
        "solo-notifications-dispatcher"
    ]  # Python-urllib gets 403 at the edge


def test_a_queued_reminder_acks_only_a_reminder_tasks_reports_due():
    # Any notifications.notification:write caller can queue a "reminder" with any
    # metadata; the dispatcher must not acknowledge a task reminder on its behalf.
    real = task(7, reminder_at="2026-10-10T08:00:00+00:00")  # not due at NOON
    other = task(8, reminder_at="2026-10-10T04:00:00+00:00")  # due
    tasks = FakeTasks([real, other])
    notes = FakeNotes([])
    for fake_id, (uuid, at, task_id) in enumerate(
        [
            ("uuid-7", "2026-10-10T08:00:00+00:00", 7),  # the real, future reminder
            ("uuid-8", "2026-10-10T03:00:00+00:00", 8),  # a time the task does not have
            ("uuid-8", "2026-10-10T04:00:00+00:00", 7),  # another task's reminder
        ]
    ):
        notes.queue(
            {
                "task_id": task_id,
                "title": "forged",
                "message": "forged",
                "notification_type": "reminder",
                "severity": "info",
                "dedupe_key": f"forged-{fake_id}",
                "metadata": {"task_uuid": uuid, "reminder_at": at},
            }
        )
    counts = dispatch.deliver(
        notes, [].append, NOON, dry_run=False, tasks=tasks, clock=lambda: NOON
    )
    assert counts["delivered"] == 3
    assert tasks.acks == []


def test_a_reminder_ack_refuses_a_task_id_that_is_not_a_uuid():
    calls = []

    class Http:
        def call(self, method, path, body=None, params=None):
            calls.append(path)

    import pytest

    tasks = dispatch.Tasks(Http())
    for bad in ("../../v1/admin", "uuid-7", "6F9619FF-8B86-D011-B42D-00C04FC964FF/x"):
        with pytest.raises(dispatch.ApiError):
            tasks.reminder_delivered(bad, "2026-10-10T04:00:00+00:00", "telegram")
    tasks.reminder_delivered(
        "6f9619ff-8b86-d011-b42d-00c04fc964ff", "2026-10-10T04:00:00+00:00", "telegram"
    )
    assert calls == [
        "/v1/tasks/6f9619ff-8b86-d011-b42d-00c04fc964ff/reminders/delivered"
    ]


class _FakeOpener:
    def __init__(self, error=None):
        self.requests, self.error = [], error

    def open(self, request, timeout=None):
        import io

        self.requests.append(request)
        if self.error:
            raise self.error
        return io.BytesIO(b"ok")


SLACK_URL = "https://hooks.slack.com/services/T000/B000/abcDEF123"


def _mirror(monkeypatch, send, error=None):
    opener = _FakeOpener(error)
    monkeypatch.setattr(dispatch.urllib.request, "build_opener", lambda *a: opener)
    monkeypatch.setattr(dispatch, "SLACK_PAUSE", 0)
    return dispatch.SlackMirror(send, SLACK_URL), opener


def test_slack_gets_the_message_only_at_flush_after_telegram(monkeypatch):
    import json

    sent = []
    mirror, opener = _mirror(monkeypatch, sent.append)
    mirror("hello")
    assert sent == ["hello"]
    assert opener.requests == []  # nothing between Telegram messages
    mirror.flush()
    (request,) = opener.requests
    assert request.full_url == SLACK_URL
    assert json.loads(request.data) == {
        "text": "hello",
        "mrkdwn": False,
        "unfurl_links": False,
        "unfurl_media": False,
    }
    mirror.flush()
    assert len(opener.requests) == 1  # flushed once


def test_slack_failure_is_logged_without_the_url_and_never_raised(monkeypatch, capsys):
    import urllib.error

    for error in (
        urllib.error.HTTPError(SLACK_URL, 404, "no_service", {}, None),
        OSError(f"cannot reach {SLACK_URL}"),
    ):
        mirror, opener = _mirror(monkeypatch, lambda text: None, error)
        for text in ("one", "two", "three"):
            mirror(text)
        mirror.flush()
        assert len(opener.requests) == 1  # the rest of the copies are dropped
    err = capsys.readouterr().err
    assert "slack_http_404" in err
    assert "slack_OSError" in err
    assert "hooks.slack.com" not in err
    assert "abcDEF123" not in err


def test_a_slack_rate_limit_drops_the_rest_like_any_failure(monkeypatch, capsys):
    import urllib.error

    mirror, opener = _mirror(
        monkeypatch,
        lambda text: None,
        urllib.error.HTTPError(SLACK_URL, 429, "slow", {}, None),
    )
    mirror("one")
    mirror("two")
    mirror.flush()
    assert len(opener.requests) == 1
    assert '"dropped": 2' in capsys.readouterr().err


def test_slack_copies_stop_when_the_time_budget_is_spent(monkeypatch, capsys):
    mirror, opener = _mirror(monkeypatch, lambda text: None)
    monkeypatch.setattr(dispatch, "SLACK_BUDGET", -1)
    mirror("one")
    mirror("two")
    mirror.flush()
    assert opener.requests == []
    err = capsys.readouterr().err
    assert "slack_dropped" in err
    assert '"reason": "budget"' in err


def test_slack_copies_are_dropped_in_quiet_hours(monkeypatch, capsys):
    mirror, opener = _mirror(monkeypatch, lambda text: None)
    mirror("late")
    dispatch._slack_mirrors.append(mirror)
    monkeypatch.setattr(dispatch, "quiet", lambda now: True)
    dispatch.flush_slack()
    assert opener.requests == []
    assert mirror.pending == []
    assert '"reason": "quiet"' in capsys.readouterr().err


def test_a_message_telegram_refused_is_not_copied_to_slack(monkeypatch):
    import pytest

    def refuse(text):
        raise RuntimeError("telegram_http_500")

    mirror, opener = _mirror(monkeypatch, refuse)
    with pytest.raises(RuntimeError):
        mirror("hello")
    mirror.flush()
    assert opener.requests == []


def test_a_malformed_slack_url_is_refused_without_echo():
    import pytest

    for bad in (
        "https://evil.test/services/T0/B0/x",
        SLACK_URL + "?a=1",
        "https://hooks.slack.com/services/",
    ):
        with pytest.raises(ValueError, match="unexpected format") as exc:
            dispatch.SlackMirror(lambda text: None, bad)
        assert "evil" not in str(exc.value)
        assert "T000" not in str(exc.value)


def test_slack_text_cannot_mention_the_channel_or_hide_a_link(monkeypatch):
    import json

    mirror, opener = _mirror(monkeypatch, lambda text: None)
    mirror("<!channel> pay <https://evil.test|bank.test> & go")
    mirror.flush()
    body = json.loads(opener.requests[0].data)
    assert body["text"] == (
        "&lt;!channel&gt; pay &lt;https://evil.test|bank.test&gt; &amp; go"
    )
    assert body["mrkdwn"] is False


def test_main_flushes_slack_after_the_run_even_when_it_crashes(monkeypatch):
    import pytest

    mirror, opener = _mirror(monkeypatch, lambda text: None)
    mirror("kept")
    dispatch._slack_mirrors.append(mirror)

    def crash(argv):
        raise RuntimeError("boom")

    monkeypatch.setattr(dispatch, "_main", crash)
    monkeypatch.setattr(dispatch, "quiet", lambda now: False)
    with pytest.raises(RuntimeError):
        dispatch.main(["--dry-run"])
    assert len(opener.requests) == 1
    assert dispatch._slack_mirrors == []


def test_a_malformed_slack_url_does_not_stop_telegram(monkeypatch, capsys):
    """`_main` keeps the Telegram sender and only logs that Slack was refused."""
    import pytest

    seen = {}

    class Stop(Exception):
        pass

    def morning_from_env(env):
        raise Stop

    monkeypatch.setenv("EMPIRE_TASKS_API", "https://tasks.test")
    monkeypatch.setenv("EMPIRE_NOTIFICATIONS_API", "https://notes.test")
    monkeypatch.setenv("NOTIFICATIONS_DISPATCH_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://evil.test/hook")
    monkeypatch.setattr(
        dispatch, "telegram_sender", lambda *a: seen.setdefault("telegram", a)
    )
    monkeypatch.setattr(dispatch.Morning, "from_env", morning_from_env)
    with pytest.raises(Stop):
        dispatch._main(["--dry-run"])
    err = capsys.readouterr().err
    assert "telegram" in seen
    assert "slack_refused" in err
    assert "evil.test" not in err
    assert dispatch._slack_mirrors == []
