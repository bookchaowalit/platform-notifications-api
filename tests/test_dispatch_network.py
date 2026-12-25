"""A network blip or a rate limit: retried, bounded, and never the end of the run."""

import email.message
import io
import json
import urllib.error

import pytest
from test_dispatch import NOON, FakeNotes, FakeTasks, rule, task

from solo_notifications import dispatch


class Answer(io.BytesIO):
    def __init__(self, body):
        super().__init__(json.dumps(body).encode())


def http_error(status, retry_after=None):
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://api.test/", status, "x", headers, None)


class Opener:
    """Plays back answers and failures in order; the last one repeats."""

    def __init__(self, *script):
        self.script, self.calls = list(script), 0

    def open(self, _request, timeout):
        step = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        if isinstance(step, BaseException):
            raise step
        return Answer(step)


@pytest.fixture
def slept(monkeypatch):
    waits = []
    monkeypatch.setattr(dispatch.time, "sleep", waits.append)
    return waits


def client(*script):
    http = dispatch.Http("https://api.test", "t")
    http.opener = Opener(*script)
    return http


DOWN = urllib.error.URLError("down")


@pytest.mark.parametrize(
    "failure", [DOWN, TimeoutError("slow"), http_error(502), http_error(429)]
)
def test_a_read_survives_one_transient_failure(slept, failure):
    http = client(failure, {"items": [1]})
    assert http.call("GET", "/x") == {"items": [1]}
    assert slept == [2]


def test_queueing_is_retried_because_its_dedupe_key_makes_it_safe(slept):
    http = client(http_error(502), {"outcome": "created"})
    assert dispatch.Notifications(http).queue({"dedupe_key": "k"}) == "created"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_a_refusal_is_not_retried(slept, status):
    http = client(http_error(status))
    with pytest.raises(dispatch.ApiError) as error:
        http.call("GET", "/x")
    assert (error.value.status, http.opener.calls, slept) == (status, 1, [])


def test_retry_after_is_respected(slept):
    http = client(http_error(429, "7"), {})
    http.call("GET", "/x")
    assert slept == [7]


def test_a_retry_after_longer_than_the_budget_gives_up(slept):
    http = client(http_error(429, "3600"))
    with pytest.raises(dispatch.ApiError):
        http.call("GET", "/x")
    assert slept == []


def test_a_lost_delivered_result_is_recorded_again(slept):
    http = client(TimeoutError("slow"), {})
    dispatch.Notifications(http).record(1, "delivered", channel="telegram")
    assert http.opener.calls == 2


def test_a_lost_failed_result_is_not_counted_twice(slept):
    http = client(TimeoutError("slow"))
    with pytest.raises(dispatch.ApiError):
        dispatch.Notifications(http).record(1, "failed", error="x")
    assert http.opener.calls == 1


def test_an_unknown_post_is_sent_once(slept):
    http = client(DOWN)
    with pytest.raises(dispatch.ApiError):
        http.call("POST", "/v1/reminders/delivered", {})
    assert http.opener.calls == 1


def test_an_api_that_stays_down_fails_fast(slept):
    http = client(DOWN)
    for _ in range(50):
        with pytest.raises(dispatch.ApiError) as error:
            http.call("GET", "/x")
        assert error.value.status == 0
    assert http.opener.calls <= 9
    assert sum(slept) <= dispatch.WAIT_BUDGET


def test_a_busy_api_cannot_hold_the_run(slept):
    http = client(http_error(503))
    for _ in range(100):
        with pytest.raises(dispatch.ApiError):
            http.call("GET", "/x")
    assert sum(slept) <= dispatch.WAIT_BUDGET


@pytest.mark.parametrize("status", [0, 429, 502, 503, 504])
def test_an_api_that_cannot_record_stops_new_messages(monkeypatch, status):
    """What cannot be recorded would be sent again by every later run."""
    notes = FakeNotes([])
    for n in (1, 2, 3):
        notes.queue(
            {
                "dedupe_key": str(n),
                "notification_type": "agent_session",
                "title": f"t{n}",
                "message": "m",
            }
        )

    def lost(*_a, **_k):
        raise dispatch.ApiError(status, "POST delivery")

    monkeypatch.setattr(notes, "record", lost)
    sent = []
    counts = dispatch.deliver(
        notes, sent.append, NOON, dry_run=False, clock=lambda: NOON
    )
    assert len(sent) == 1
    assert (counts["errors"], counts["waiting"]) == (1, 2)


def test_a_rule_whose_tasks_cannot_be_read_does_not_stop_the_next(slept):
    class Flaky(FakeTasks):
        def list(self, **params):
            if params.get("status") == ["blocked"]:
                return super().list(**params)
            raise dispatch.ApiError(0, "GET /v1/tasks")

    notes = FakeNotes([rule(1, "stale", config={"days": 1}), rule(2, "blocked")])
    counts = dispatch.run_rules(
        notes, Flaky([task(1, status="blocked")]), NOON, dry_run=False
    )
    assert (counts["errors"], counts["queued"]) == (1, 1)


def sender(monkeypatch, *script):
    opener = Opener(*script)
    monkeypatch.setattr(dispatch.urllib.request, "build_opener", lambda *_a: opener)
    return dispatch.telegram_sender("123:abc", "1"), opener


def test_telegram_is_tried_again_when_the_connection_failed(monkeypatch, slept):
    send, opener = sender(monkeypatch, DOWN, {"ok": True})
    send("hi")
    assert opener.calls == 2


def test_telegram_gives_up_after_the_second_connection_failure(monkeypatch, slept):
    send, opener = sender(monkeypatch, DOWN)
    with pytest.raises(RuntimeError, match=r"^telegram_URLError$"):
        send("hi")
    assert opener.calls == 2


@pytest.mark.parametrize("failure", [TimeoutError("slow"), http_error(500)])
def test_telegram_is_not_tried_again_when_the_message_may_be_out(
    monkeypatch, slept, failure
):
    send, opener = sender(monkeypatch, failure)
    with pytest.raises(RuntimeError):
        send("hi")
    assert opener.calls == 1
