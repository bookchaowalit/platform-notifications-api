"""Evaluate notification rules against the Tasks API and deliver what is due by Telegram.

Runs as the cell's cron service (``notifications-dispatch``), so reminders work
without the owner's machine. Every read and write goes through the HTTP APIs
with the dispatcher's delegated automation token (``reminder-worker``), the
same authorization and audit path as any other client.

Each run:

1. **Rules.** Every active rule whose check interval has passed is evaluated
   against open tasks (Leantime tasks excluded) and its matches are queued with
   one ``dedupe_key`` per rule, task snapshot and Bangkok day, so a task is
   queued at most once a day per rule (the same key the old local runner used).
2. **Delivery.** Outside quiet hours (22:00-07:00 Asia/Bangkok), undelivered
   task notifications from the last two days go out as one Telegram digest
   (at most ``MAX_PER_DIGEST`` lines; the rest wait for the next run), and each
   pending engagement review digest as its own message. Every entry gets its
   delivery result recorded (delivered, or failed with the error, up to three
   attempts). A delivered explicit reminder is acknowledged on the task
   (``/reminders/delivered``) so it does not fire again, only when the Tasks API
   itself reports that task and reminder time as due (never from the entry alone).

One broken rule or entry is logged and skipped; it never blocks the others.
Delivery is at-least-once: a message whose result cannot be recorded (after
retries) may be sent again on the next run, never silently dropped.

    notifications-dispatch [--dry-run]

Environment: ``EMPIRE_TASKS_API``, ``EMPIRE_NOTIFICATIONS_API``,
``NOTIFICATIONS_DISPATCH_TOKEN`` (reminder-worker), and for delivery
``TELEGRAM_BOT_TOKEN`` + ``TELEGRAM_CHAT_ID``. Nothing secret is printed.
With ``SLACK_WEBHOOK_URL`` (a Slack incoming webhook) every message Telegram
accepted is also posted to that Slack channel at the end of the run; a Slack
failure or a malformed URL is logged and never changes delivery or the exit code.
With ``MONITOR_URL`` + ``HEARTBEAT_TOKEN`` every run that is not a dry run
reports heartbeat ``notifications-dispatcher`` to the uptime Worker, which
alerts when runs stop or fail (``failed`` lists the parts: config, rules,
delivery, telegram, tibo_reset, morning). A heartbeat that cannot be sent is logged
and never changes the exit code.
"""

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.client import HTTPException, HTTPMessage
from typing import IO, Any
from zoneinfo import ZoneInfo

from solo_notifications._sentry import capture
from solo_notifications.morning import MORNING_KINDS, Morning
from solo_notifications.tibo_reset import run_monitor as run_tibo_monitor

BANGKOK = ZoneInfo("Asia/Bangkok")
CLOSED = ("done", "cancelled", "archived")
TASK_KINDS = ("overdue", "due_soon", "high_priority", "stale", "blocked", "reminder")
WHOLE_MESSAGE_KINDS = (
    "engagement_review",
    "platform_check",
    "tibo_reset",
    "sales_lead",  # a show request from a product site (Suanklang /contact)
    "agent_session",  # an AI session waits for the owner or a deploy check failed (hub agent hooks)
    "sentry_issue",  # a new production error (platform-empire backlog-sync, once per issue)
)  # sent as their own message, not in the digest
MAX_PER_DIGEST = 20
MAX_MESSAGE = 4000  # Telegram allows 4096 characters
TITLE = 500  # the notifications API limit for title and task_title
MAX_ATTEMPTS = 3
CALL_TRIES = 3  # one API call: the first try and two more
WAIT_BUDGET = 60.0  # seconds a run may wait between tries, for each API
UNREACHABLE_LIMIT = 3  # calls in a row without an answer before the run stops asking
QUIET = (22, 7)  # from 22:00 until 07:00 Bangkok time


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:  # never forward a token
        return None


class ApiError(RuntimeError):
    """``status`` is 0 when no answer came: the call may or may not have been carried out."""

    def __init__(
        self, status: int, where: str, reason: str = "", retry_after: float = 0
    ) -> None:
        super().__init__(f"{where}: {reason or f'HTTP {status}'}")
        self.status, self.retry_after = status, retry_after

    @property
    def transient(self) -> bool:
        return self.status in (0, 429) or self.status >= 500


def _retry_after(headers: Any) -> float:
    """The seconds form of Retry-After; 0 when absent or a date."""
    value = str((headers or {}).get("Retry-After") or "").strip()
    return float(value) if value.isascii() and value.isdigit() else 0


class Http:
    """Bearer JSON client for one API (https only, no redirects).

    A call that is safe to repeat is tried again after a network failure, a 429 or
    a 5xx. The waits share one budget for the run, and an API that keeps giving no
    answer is not asked again, so an outage cannot hold the run.
    """

    def __init__(self, base: str, token: str, timeout: float = 30.0) -> None:
        parts = urllib.parse.urlsplit(base)
        if parts.scheme != "https" and parts.hostname not in (
            "127.0.0.1",
            "localhost",
            "::1",
        ):
            raise SystemExit("API URLs must be https")
        self.base, self.token, self.timeout = base.rstrip("/"), token, timeout
        self.opener = urllib.request.build_opener(_NoRedirect)
        self.wait_left, self.unanswered = WAIT_BUDGET, 0

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        params: dict[str, Any] | None = None,
        *,
        repeatable: bool | None = None,
    ) -> Any:
        """``repeatable``: carrying it out twice does no harm (default: GET and PATCH)."""
        if repeatable is None:
            repeatable = method in ("GET", "PATCH")
        for attempt in range(1, CALL_TRIES + 1):
            if self.unanswered >= UNREACHABLE_LIMIT:
                raise ApiError(0, f"{method} {path}", "not tried, the API is down")
            try:
                result = self._once(method, path, body, params)
            except ApiError as exc:
                self.unanswered = self.unanswered + 1 if exc.status == 0 else 0
                wait = max(2.0 * attempt, exc.retry_after)
                if (
                    not (repeatable and exc.transient)
                    or attempt == CALL_TRIES
                    or wait > self.wait_left
                ):
                    raise
                self.wait_left -= wait
                time.sleep(wait)
            else:
                self.unanswered = 0
                return result
        raise AssertionError("unreachable")

    def _once(
        self, method: str, path: str, body: Any, params: dict[str, Any] | None
    ) -> Any:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        query = f"?{urllib.parse.urlencode(clean, doseq=True)}" if clean else ""
        request = urllib.request.Request(
            f"{self.base}{path}{query}",
            method=method,
            data=json.dumps(body, default=str).encode() if body is not None else None,
            headers={
                "Authorization": f"Bearer {self.token}",
                "X-Empire-Channel": "workflow",
                "Content-Type": "application/json",
            },
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            raise ApiError(
                error.code,
                f"{method} {path}",
                retry_after=_retry_after(error.headers),
            ) from None
        except (OSError, HTTPException) as error:  # URLError and timeouts are OSErrors
            raise ApiError(
                0, f"{method} {path}", f"no answer ({type(error).__name__})"
            ) from None


def _is_uuid(value: Any) -> bool:
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


class Tasks:
    def __init__(self, http: Http) -> None:
        self.http = http

    def list(self, **params: Any) -> list[dict[str, Any]]:
        """Open tasks matching the filters, as {id (number), title, status, priority, due_date, ...}."""
        items, after = [], None
        while True:
            page = self.http.call(
                "GET", "/v1/tasks", params={**params, "limit": 200, "after": after}
            )["items"]
            items.extend(page)
            if len(page) < 200:
                break
            after = page[-1]["number"]
        return [
            {
                **t,
                "id": t["number"],
                "uuid": t["id"],
                "due_date": (t.get("due_date") or None) and str(t["due_date"])[:10],
            }
            for t in items
            if (t.get("external_source") or "") != "leantime"
        ]

    def reminder_delivered(
        self, task_uuid: str, reminder_at: str, channel: str
    ) -> None:
        # The id goes into the URL path: only a canonical UUID, never a caller's path.
        if not _is_uuid(task_uuid):
            raise ApiError(400, "reminder ack: task id is not a UUID")
        self.http.call(
            "POST",
            f"/v1/tasks/{task_uuid}/reminders/delivered",
            {"reminder_at": reminder_at, "channel": channel},
        )


class Notifications:
    def __init__(self, http: Http) -> None:
        self.http = http

    def rules(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = self.http.call(
            "GET", "/v1/notification-rules", params={"active": "true"}
        )["items"]
        return items

    def touch_rule(self, rule_id: int, fields: dict[str, Any]) -> None:
        self.http.call("PATCH", f"/v1/notification-rules/{rule_id}", fields)

    def queue(self, fields: dict[str, Any]) -> str:
        # The dedupe key makes a repeat return the stored entry.
        answer = self.http.call("POST", "/v1/notifications", fields, repeatable=True)
        return str(answer["outcome"])

    def lookup(self, key: str) -> dict[str, Any] | None:
        items = self.http.call(
            "GET", "/v1/notifications", params={"dedupe_key": key, "limit": 1}
        )["items"]
        return items[0] if items else None

    def pending(
        self, kinds: list[str], since: str, offset: int = 0
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = self.http.call(
            "GET",
            "/v1/notifications",
            params={
                "notification_type": kinds,
                "undelivered": "true",
                "max_attempts": MAX_ATTEMPTS,
                "since": since,
                "order": "asc",
                "limit": 500,
                **({"offset": offset} if offset else {}),
            },
        )["items"]
        return items

    def pending_all(self, kinds: list[str], since: str) -> list[dict[str, Any]]:
        """Every pending entry of these kinds (paged; at most 20 pages)."""
        items: list[dict[str, Any]] = []
        for _ in range(20):
            page = self.pending(kinds, since, offset=len(items))
            items.extend(page)
            if len(page) < 500:
                break
        return items

    def delivered_reminders(self, task_id: int) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = self.http.call(
            "GET",
            "/v1/notifications",
            params={
                "notification_type": "reminder",
                "task_id": task_id,
                "undelivered": "false",
                "order": "desc",
                "limit": 50,
            },
        )["items"]
        return items

    def record(
        self,
        entry_id: int,
        outcome: str,
        *,
        channel: str | None = None,
        error: str | None = None,
    ) -> None:
        self.http.call(
            "POST",
            f"/v1/notifications/{entry_id}/delivery",
            {"outcome": outcome, "channel": channel, "error": error},
            # A lost "delivered" sends the message again next run; a repeated
            # "failed" would use up two of the entry's attempts.
            repeatable=outcome == "delivered",
        )


# --- rules ---------------------------------------------------------------------------------------


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _number(config: dict[str, Any], key: str, default: int, top: int) -> int:
    try:
        raw = config.get(key)
        value = int(raw if raw is not None else default)
    except (TypeError, ValueError, OverflowError):
        return default
    return value if 0 < value <= top else default


def _entry(
    task: dict[str, Any], kind: str, title: str, message: str, severity: str
) -> dict[str, Any]:
    entry = {
        "task_id": task["id"],
        "title": _clip(title, TITLE),
        "message": _clip(message, 8000),
        "notification_type": kind,
        "severity": severity,
        "task_title": _clip(task["title"], TITLE),
        "task_status": task["status"],
        "task_priority": task["priority"],
        "task_due_date": task["due_date"],
        "task_project": task.get("project"),
    }
    if kind == "reminder":  # what the delivery acknowledges on the task
        entry["metadata"] = {
            "task_uuid": task["uuid"],
            "reminder_at": str(task.get("reminder_at")),
        }
    return entry


def evaluate(rule: dict[str, Any], tasks: Tasks, now: datetime) -> list[dict[str, Any]]:
    """The matches of one rule (the same rules the local runner applied)."""
    config, kind = rule.get("config") or {}, rule["rule_type"]
    today = now.astimezone(BANGKOK).date()
    if kind == "overdue":
        rows = [
            t
            for t in tasks.list(due_before=today.isoformat())
            if t["status"] not in CLOSED
        ]
        return [
            _entry(
                t,
                kind,
                f"Overdue: {t['title']}",
                f'Task "{t["title"]}" is overdue (due: {t["due_date"]})',
                "critical" if (t["priority"] or 9) <= 2 else "warning",
            )
            for t in sorted(rows, key=lambda t: t["due_date"] or "")
        ]
    if kind == "due_soon":
        hours = _number(config, "hours", 24, 24 * 365)
        cutoff = (now.astimezone(BANGKOK) + timedelta(hours=hours)).date()
        rows = [
            t
            for t in tasks.list(due_before=(cutoff + timedelta(days=1)).isoformat())
            if t["due_date"]
            and today.isoformat() <= t["due_date"] <= cutoff.isoformat()
            and t["status"] not in CLOSED
        ]
        return [
            _entry(
                t,
                kind,
                f"Due soon: {t['title']}",
                f'Task "{t["title"]}" is due within {hours}h (due: {t["due_date"]})',
                "warning",
            )
            for t in sorted(rows, key=lambda t: t["due_date"])
        ]
    if kind == "high_priority":
        top, horizon = (
            _number(config, "max_priority", 2, 10),
            (today + timedelta(days=7)).isoformat(),
        )
        rows = [
            t
            for t in tasks.list(status=["todo", "in_progress"])
            if t["priority"] is not None
            and t["priority"] <= top
            and (
                t["status"] == "in_progress"
                or (t["due_date"] and t["due_date"] <= horizon)
            )
        ]
        return [
            _entry(
                t,
                kind,
                f"High priority: {t['title']}",
                f'Task "{t["title"]}" has priority {t["priority"]}',
                "info",
            )
            for t in sorted(rows, key=lambda t: (t["priority"], t["due_date"] or ""))
        ]
    if kind == "stale":
        stale_before = (
            now - timedelta(days=_number(config, "days", 7, 3650))
        ).isoformat()
        rows = [
            t
            for t in tasks.list(status=["todo", "in_progress"])
            if (t["status"] == "in_progress" or t["due_date"])
            and (not t.get("updated_at") or str(t["updated_at"]) < stale_before)
        ]
        return [
            _entry(
                t,
                kind,
                f"Stale: {t['title']}",
                f'Task "{t["title"]}" has had no update since'
                f" {str(t.get('updated_at') or 'never')[:10]}",
                "warning",
            )
            for t in rows
        ]
    if kind == "blocked":
        return [
            _entry(
                t,
                kind,
                f"Blocked: {t['title']}",
                f'Task "{t["title"]}" is blocked',
                "critical",
            )
            for t in tasks.list(status=["blocked"])
        ]
    if kind == "reminder":
        rows = [
            t
            for t in tasks.list(reminder_due_before=now.astimezone(UTC).isoformat())
            if t["status"] not in ("done", "cancelled")
        ]
        return [
            _entry(
                t,
                kind,
                f"เตือนงาน: {t['title']}",
                f"ถึงเวลาเตือนงานที่ตั้งไว้: {t.get('reminder_at')}",
                "info",
            )
            for t in rows
        ]
    return []


def dedupe_key(*parts: Any) -> str:
    """Same construction as solo-empire notifications_store.dedupe_key."""
    return (
        "k-"
        + hashlib.sha256(
            json.dumps(parts, default=str, ensure_ascii=False).encode()
        ).hexdigest()[:60]
    )


def due(rule: dict[str, Any], now: datetime) -> bool:
    last = rule.get("last_checked_at")
    if not last:
        return True
    checked = datetime.fromisoformat(str(last).replace("Z", "+00:00"))  # noqa: FURB162 - keeps Z-normalisation; removing it changes which inputs are accepted
    return now - checked >= timedelta(
        minutes=int(rule.get("check_interval_minutes") or 60)
    )


def _log(event: str, **fields: Any) -> None:
    print(
        json.dumps({"event": f"notifications.dispatch.{event}", **fields}),
        file=sys.stderr,
    )


_reported: set[str] = set()


def _report_once(kind: str, exc: BaseException) -> None:
    """Send a per-row failure to Sentry at most once per kind and run (cron: one run per process)."""
    if kind not in _reported:
        _reported.add(kind)
        capture(exc)


def _already_delivered(
    notes: Notifications, tasks: Tasks, match: dict[str, Any]
) -> bool:
    """A reminder delivered earlier whose task acknowledgement failed: acknowledge it now, send nothing."""
    at, task_uuid = match["metadata"]["reminder_at"], match["metadata"]["task_uuid"]
    for entry in notes.delivered_reminders(match["task_id"]):
        meta = entry.get("metadata") or {}
        if meta.get("reminder_at") == at and meta.get("task_uuid") == task_uuid:
            tasks.reminder_delivered(task_uuid, at, "telegram")
            return True
    return False


def run_rules(
    notes: Notifications,
    tasks: Tasks,
    now: datetime,
    *,
    dry_run: bool,
    force: bool = False,
    current: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Evaluate due rules and queue their matches. ``current`` collects every match
    (the live task picture the morning digest shows)."""
    counts = {"rules": 0, "matched": 0, "queued": 0, "errors": 0}
    bangkok_day = now.astimezone(BANGKOK).date().isoformat()
    for rule in notes.rules():
        if not force and not due(rule, now):  # the morning digest evaluates every rule
            continue
        counts["rules"] += 1
        try:
            matches = evaluate(rule, tasks, now)
        except (
            ApiError,
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
        ) as exc:  # one broken rule never blocks the rest
            counts["errors"] += 1
            _report_once("rule_failed", exc)
            _log(
                "rule_failed",
                rule_id=rule.get("id"),
                error=type(exc).__name__,
                detail=str(exc)[:200],
            )
            continue
        counts["matched"] += len(matches)
        if current is not None:
            current.extend(matches)
        queued, failed = 0, False
        for m in matches:
            parts = [
                "notification-runner",
                rule["legacy_id"] or rule["id"],
                m["task_id"],
                m["notification_type"],
                m["task_status"],
                m["task_due_date"],
                m["task_priority"],
                bangkok_day,
            ]
            if (
                m["notification_type"] == "reminder"
            ):  # a new reminder time the same day is a new notification
                parts.append(m["metadata"]["reminder_at"])
            if dry_run:
                continue
            try:
                if m["notification_type"] == "reminder" and _already_delivered(
                    notes, tasks, m
                ):
                    continue
                if (
                    notes.queue(
                        {**m, "rule_id": rule["id"], "dedupe_key": dedupe_key(*parts)}
                    )
                    == "created"
                ):
                    queued += 1
            except ApiError as exc:
                counts["errors"] += 1
                failed = True
                _report_once("queue_failed", exc)
                _log(
                    "queue_failed",
                    rule_id=rule["id"],
                    task_id=m["task_id"],
                    detail=str(exc),
                )
        counts["queued"] += queued
        if (
            not dry_run and not failed
        ):  # a failed queue is retried on the next run, not after the interval
            stamp = {"last_checked_at": now.isoformat()}
            if queued:
                stamp["last_triggered_at"] = now.isoformat()
            notes.touch_rule(rule["id"], stamp)
    return counts


# --- delivery --------------------------------------------------------------------------------------


def quiet(now: datetime) -> bool:
    hour = now.astimezone(BANGKOK).hour
    return hour >= QUIET[0] or hour < QUIET[1]


ICONS = {
    "overdue": "⏰",
    "due_soon": "📅",
    "high_priority": "🔥",
    "stale": "🕸️",
    "blocked": "⛔",
    "reminder": "🔔",
}


def digest(
    entries: list[dict[str, Any]], header: str = "🔔 Solo Empire — แจ้งเตือนงาน"
) -> tuple[list[dict[str, Any]], str]:
    """The entries that fit in one message, and the message. Only these count as delivered."""
    lines: list[str] = []
    taken: list[dict[str, Any]] = []
    for e in entries[:MAX_PER_DIGEST]:
        due_text = f" (due {e['task_due_date']})" if e.get("task_due_date") else ""
        line = f"{ICONS.get(e['notification_type'], '•')} {_clip(e.get('task_title') or e['title'], 200)}{due_text}"
        if len("\n".join([*lines, line])) + 60 > MAX_MESSAGE:
            break
        lines.append(line)
        taken.append(e)
    return taken, "\n".join([f"{header} ({len(taken)})", *lines])


def chunks(text: str) -> list[str]:
    """A long message as consecutive Telegram-sized parts (nothing is cut off)."""
    return [text[i : i + MAX_MESSAGE] for i in range(0, len(text), MAX_MESSAGE)] or [""]


def telegram_sender(bot_token: str, chat_id: str) -> Callable[[str], None]:
    bot_token, chat_id = bot_token.strip(), chat_id.strip()
    if not bot_token.replace(":", "").replace("_", "").replace("-", "").isalnum():
        raise SystemExit("TELEGRAM_BOT_TOKEN has an unexpected format")  # never echo it
    opener = urllib.request.build_opener(_NoRedirect)

    def send(text: str) -> None:
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            method="POST",
            data=json.dumps(
                {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        for attempt in (1, 2):
            try:
                with opener.open(request, timeout=20) as response:
                    response.read()
                return
            except (
                urllib.error.HTTPError
            ) as error:  # never include the URL: it carries the bot token
                raise RuntimeError(f"telegram_http_{error.code}") from None
            except Exception as error:  # noqa: BLE001 - messages of URL errors may carry the token
                # A URLError means the request never got through, so a second try cannot
                # repeat the message. A timeout while waiting for the answer can.
                if attempt == 2 or not isinstance(error, urllib.error.URLError):
                    raise RuntimeError(f"telegram_{type(error).__name__}") from None
            time.sleep(2)

    return send


SLACK_PREFIX = "https://hooks.slack.com/services/"
SLACK_TIMEOUT = 5  # seconds
SLACK_PAUSE = 1.0  # seconds between Slack posts
SLACK_BUDGET = 60.0  # seconds a run may spend on Slack copies in all


class SlackMirror:
    """A sender that also keeps each delivered message for a Slack incoming webhook.

    Telegram stays the channel of record. Calling the mirror sends by Telegram and,
    once Telegram accepted the message, only remembers the text; ``flush`` posts the
    remembered texts to Slack after the run's Telegram work, so Slack can never
    delay a Telegram message, a recorded result or the quiet-hours check. A Slack
    failure is logged and never raised. After any failure (a rate limit too), or
    once ``SLACK_BUDGET`` seconds are spent, the rest is dropped and counted in the
    log: these are copies, not deliveries. The text is sent as plain text
    with Slack's control characters escaped and link previews off: a notification
    title cannot mention the channel or dress a link up as something else.

    Raises ``ValueError`` (without the URL) when the webhook URL is not a Slack one.
    """

    def __init__(self, send: Callable[[str], None], webhook_url: str) -> None:
        webhook_url = webhook_url.strip()
        rest = webhook_url.removeprefix(SLACK_PREFIX)
        if rest == webhook_url or not rest.replace("/", "").isalnum():
            raise ValueError(
                "SLACK_WEBHOOK_URL has an unexpected format"
            )  # never echo it
        self._send, self._url = send, webhook_url
        self._opener = urllib.request.build_opener(_NoRedirect)
        self.pending: list[str] = []

    def __call__(self, text: str) -> None:
        self._send(text)
        self.pending.append(text)

    def flush(self) -> None:
        texts, self.pending = self.pending, []
        deadline = time.monotonic() + SLACK_BUDGET
        for index, text in enumerate(texts):
            if index:
                time.sleep(SLACK_PAUSE)  # Slack allows about one message a second
            if time.monotonic() > deadline:
                _log("slack_dropped", reason="budget", count=len(texts) - index)
                return
            safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            request = urllib.request.Request(
                self._url,
                method="POST",
                data=json.dumps(
                    {
                        "text": safe,
                        "mrkdwn": False,
                        "unfurl_links": False,
                        "unfurl_media": False,
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
            )
            try:
                with self._opener.open(request, timeout=SLACK_TIMEOUT) as response:
                    response.read()
            except (
                urllib.error.HTTPError
            ) as error:  # never log the URL: it is the secret
                error_name = f"slack_http_{error.code}"
            except Exception as error:  # noqa: BLE001 - messages of URL errors may carry the URL
                error_name = f"slack_{type(error).__name__}"
            else:
                continue
            _log("slack_failed", error=error_name, dropped=len(texts) - index)
            return


_slack_mirrors: list[SlackMirror] = []


def flush_slack() -> None:
    """Post what this run's mirrors kept. Called once, after everything else.

    Quiet hours hold for Slack too: copies of a run that ends inside them are dropped.
    """
    is_quiet = quiet(datetime.now(UTC))
    while _slack_mirrors:
        mirror = _slack_mirrors.pop()
        if is_quiet:
            if mirror.pending:
                _log("slack_dropped", reason="quiet", count=len(mirror.pending))
            mirror.pending = []
        else:
            mirror.flush()


def _record(
    notes: Notifications,
    entry: dict[str, Any],
    outcome: str,
    counts: dict[str, int],
    **kw: Any,
) -> bool:
    """False when the API is down (no answer, 502-504) or refuses more calls (429), also after
    retries. A 500 can be this entry's own fault, so it does not hold back the others."""
    try:
        notes.record(entry["id"], outcome, **kw)
    except ApiError as exc:  # keep going: the other entries were delivered too
        counts["errors"] += 1
        _report_once("record_failed", exc)
        _log(
            "record_failed",
            notification_id=entry["id"],
            outcome=outcome,
            detail=str(exc),
        )
        return exc.status not in (0, 429, 502, 503, 504)
    return True


def deliver(
    notes: Notifications,
    send: Callable[[str], None] | None,
    now: datetime,
    *,
    dry_run: bool,
    tasks: Tasks | None = None,
    clock: Callable[[], datetime] | None = None,
    morning: Morning | None = None,
    morning_due: bool = False,
    current: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Send what is pending. With ``morning``, task kinds other than explicit reminders
    wait for the morning digest (sent when ``morning_due``) instead of going out every run."""
    counts = {"delivered": 0, "failed": 0, "waiting": 0, "errors": 0}
    due_reminders: set[tuple[str, str, Any]] | None = None
    since = (now - timedelta(days=2)).isoformat()
    held: list[dict[str, Any]] = []
    if morning is None:
        task_entries = notes.pending(list(TASK_KINDS), since)
    else:  # held kinds never crowd reminders out of a page
        task_entries = notes.pending(
            [k for k in TASK_KINDS if k not in MORNING_KINDS], since
        )
        held = (
            notes.pending_all(list(MORNING_KINDS), since)
            if morning_due
            else notes.pending(list(MORNING_KINDS), since)
        )
    # Whole-message kinds: an engagement review, the daily platform check
    # (warning/breach) from empire-platform, a Tibo reset post and a sales lead.
    reviews = notes.pending(list(WHOLE_MESSAGE_KINDS), since)
    if send is None or quiet(now) or dry_run:
        counts["waiting"] = len(task_entries) + len(reviews) + len(held)
        return counts
    batches = []
    if morning is not None:
        if morning_due:
            _send_morning(
                notes, send, now, morning, held, current, counts, clock or _utcnow
            )
        else:
            counts["waiting"] += len(held)
    if task_entries:
        taken, text = (
            digest(task_entries, "🔔 เตือนงาน")
            if morning is not None
            else digest(task_entries)
        )
        batches.append((taken, [text]))
        counts["waiting"] += len(task_entries) - len(taken)
    batches += [([r], chunks(f"{r['title']}\n\n{r['message']}")) for r in reviews]
    clock = clock or (lambda: datetime.now(UTC))
    reachable = True
    for entries, texts in batches:
        # A long run that reaches quiet hours stops sending. So does one that cannot
        # record results: each further message would be sent again by the next run.
        if not reachable or quiet(clock()):
            counts["waiting"] += len(entries)
            continue
        sent = 0
        try:
            for text in texts:
                send(text)
                sent += 1
        except RuntimeError as exc:
            _report_once("send_failed", exc)
            if sent:  # part of a long review went out: resending would repeat it
                counts["errors"] += (
                    1  # recorded as delivered, but the reader got it cut short
                )
                _log(
                    "partial_send",
                    notification_id=entries[0]["id"],
                    parts=len(texts),
                    sent=sent,
                    detail=str(exc),
                )
            else:
                for e in entries:
                    if not _record(notes, e, "failed", counts, error=str(exc)):
                        reachable = False
                counts["failed"] += len(entries)
                continue
        for e in entries:
            if not _record(notes, e, "delivered", counts, channel="telegram"):
                reachable = False
            meta = e.get("metadata") or {}
            if (
                e["notification_type"] == "reminder"
                and tasks is not None
                and meta.get("task_uuid")
            ):
                try:
                    if due_reminders is None:
                        due_reminders = _due_reminders(tasks, now)
                    # Any notification writer can queue a "reminder" with any metadata:
                    # acknowledge only a reminder the Tasks API itself reports as due.
                    if (
                        meta["task_uuid"],
                        str(meta.get("reminder_at")),
                        e.get("task_id"),
                    ) not in due_reminders:
                        _log(
                            "reminder_ack_skipped",
                            notification_id=e.get("id"),
                            task_id=e.get("task_id"),
                        )
                        continue
                    tasks.reminder_delivered(
                        meta["task_uuid"], meta["reminder_at"], "telegram"
                    )
                except ApiError as exc:
                    counts["errors"] += 1
                    _report_once("reminder_ack_failed", exc)
                    _log(
                        "reminder_ack_failed", task_id=e.get("task_id"), detail=str(exc)
                    )
        counts["delivered"] += len(entries)
    return counts


def _due_reminders(tasks: Tasks, now: datetime) -> set[tuple[str, str, Any]]:
    """(task uuid, reminder time, task number) of every reminder the Tasks API reports due now."""
    return {
        (t["uuid"], str(t.get("reminder_at")), t["id"])
        for t in tasks.list(reminder_due_before=now.astimezone(UTC).isoformat())
        if t["status"] not in ("done", "cancelled")
    }


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _send_morning(
    notes: Notifications,
    send: Callable[[str], None],
    now: datetime,
    morning: Morning,
    held: list[dict[str, Any]],
    current: list[dict[str, Any]] | None,
    counts: dict[str, int],
    clock: Callable[[], datetime],
) -> None:
    """The morning digest: one message, every held entry recorded, then today's marker."""
    local = now.astimezone(BANGKOK)
    # The digest lists this run's evaluation (every rule, just now), not the queue:
    # an entry queued earlier for a task closed since is recorded but not shown.
    source = current if current is not None else held
    shown = [m for m in source if m["notification_type"] in MORNING_KINDS]
    text = morning.render(shown, local.date())
    if quiet(
        clock()
    ):  # a slow run that reaches quiet hours sends nothing, marks nothing
        counts["waiting"] += len(held)
        return
    try:
        send(text)
    except RuntimeError as exc:
        _report_once("send_failed", exc)
        counts["errors"] += 1  # the message failed even on a day with no task entries
        _log("morning_send_failed", detail=str(exc))
        for e in held:
            _record(notes, e, "failed", counts, error=str(exc))
        counts["failed"] += len(held)
        try:  # bounds the retries: after MAX_TRIES the digest waits for tomorrow
            morning.mark_failed(notes, local)
        except ApiError as mark_exc:
            _log("morning_mark_failed", detail=str(mark_exc))
        return
    # The message went out: every held entry it covers is recorded, and the digest counts as one
    # delivery even on a day whose entries had all used up their attempts.
    for e in held:
        _record(notes, e, "delivered", counts, channel="telegram")
    counts["delivered"] += len(held)
    counts["morning_sent"] = counts.get("morning_sent", 0) + 1
    try:
        morning.mark(notes, local, len(held))
    except ApiError as exc:  # the next run may send the digest again; never skip it
        counts["errors"] += 1
        _report_once("morning_mark_failed", exc)
        _log("morning_mark_failed", detail=str(exc))


HEARTBEAT_JOB = "notifications-dispatcher"


def _post(request: urllib.request.Request, timeout: float) -> Any:
    # No redirects: a 3xx must never carry the heartbeat token to another host.
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)


def heartbeat(env: Any, ok: bool, detail: dict[str, Any]) -> None:
    url, token = env.get("MONITOR_URL"), env.get("HEARTBEAT_TOKEN")
    if not url or not token:
        return
    try:
        if urllib.parse.urlsplit(url).scheme != "https":
            _log("heartbeat_refused", reason="MONITOR_URL must be https")
            return
        request = urllib.request.Request(
            f"{url.rstrip('/')}/heartbeat/{HEARTBEAT_JOB}",
            data=json.dumps({"ok": ok, **detail}).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                # The edge WAF scanner rule answers 403 to the default Python-urllib agent.
                "User-Agent": "solo-notifications-dispatcher",
            },
            method="POST",
        )
        with _post(request, 15):
            pass
    except Exception as exc:  # noqa: BLE001 - a lost heartbeat never changes the run's outcome
        _log("heartbeat_failed", error=type(exc).__name__)


def _failed_parts(
    rules: Any, delivery: Any, tibo: Any, send: Any, morning: bool
) -> list[str]:
    return [
        part
        for part, bad in (
            ("rules", rules),
            ("delivery", delivery),
            ("tibo_reset", tibo),
            # Without a sender nothing is ever delivered: silent, so it must alert.
            ("telegram", send is None),
            ("morning", morning),
        )
        if bad
    ]


def _finish(env: Any, dry_run: bool, code: int, failed: list[str]) -> int:
    if not dry_run:
        heartbeat(env, code == 0 and not failed, {"failed": failed})
    return code


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except SystemExit:
        raise
    except Exception:
        # Anything the steps do not catch (a 200 with a non-JSON body, a bug): report the run as
        # failed, then raise as before so the exit code and traceback stay the same.
        if (
            not _parser().parse_known_args(argv)[0].dry_run
        ):  # same reading as _main (--dry too)
            heartbeat(os.environ, False, {"failed": ["crash"]})
        raise
    finally:
        flush_slack()  # after the Telegram work, the records and the heartbeat


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="notifications-dispatch", description=__doc__.splitlines()[0]
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="evaluate only: queue nothing, send nothing",
    )
    return parser


def _main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    env = os.environ
    missing = [
        k
        for k in (
            "EMPIRE_TASKS_API",
            "EMPIRE_NOTIFICATIONS_API",
            "NOTIFICATIONS_DISPATCH_TOKEN",
        )
        if not env.get(k)
    ]
    if missing:
        print(
            json.dumps(
                {
                    "event": "notifications.dispatch",
                    "error": "missing_config",
                    "missing": missing,
                }
            )
        )
        return _finish(env, args.dry_run, 2, ["config"])
    token = env["NOTIFICATIONS_DISPATCH_TOKEN"]
    try:
        tasks = Tasks(Http(env["EMPIRE_TASKS_API"], token))
        notes = Notifications(Http(env["EMPIRE_NOTIFICATIONS_API"], token))
        send = (
            telegram_sender(env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"])
            if env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_CHAT_ID")
            else None
        )
        if send is not None and env.get("SLACK_WEBHOOK_URL"):
            try:
                mirror = SlackMirror(send, env["SLACK_WEBHOOK_URL"])
            except ValueError:  # a bad Slack setting must not stop Telegram
                _log("slack_refused", error="unexpected_format")
            else:
                _slack_mirrors.append(mirror)
                send = mirror
        morning = Morning.from_env(env)
    except (
        SystemExit
    ):  # set but unusable (http URL, malformed token): report, then exit as before
        _finish(env, args.dry_run, 2, ["config"])
        raise
    now = datetime.now(UTC)
    morning_due = False
    morning_failed = False
    if morning is not None and send is not None and not quiet(now) and not args.dry_run:
        try:
            morning_due = morning.due(notes, now.astimezone(BANGKOK))
            # Out of tries today: nothing to send, but a clean run must not read as recovered.
            morning_failed = not morning_due and morning.gave_up(
                notes, now.astimezone(BANGKOK)
            )
        except Exception as exc:  # noqa: BLE001 - a failed lookup only postpones the digest
            capture(exc)
            morning_failed = True
            _log("morning_lookup_failed", error=type(exc).__name__)
    rules = {"rules": 0, "matched": 0, "queued": 0, "errors": 0}
    monitor = {"enabled": False, "matched": 0, "queued": 0, "errors": 0}
    current: list[dict[str, Any]] = []
    try:
        rules = run_rules(
            notes, tasks, now, dry_run=args.dry_run, force=morning_due, current=current
        )
    except (ApiError, OSError, urllib.error.URLError) as exc:
        capture(exc)
        rules["errors"] += 1
        _log("rules_failed", error=type(exc).__name__)
    if morning_due and rules["errors"]:  # an incomplete picture waits for the next run
        morning_due = False
        _log("morning_postponed", errors=rules["errors"])
    try:
        monitor = run_tibo_monitor(notes, now, dry_run=args.dry_run)
    except Exception as exc:  # noqa: BLE001 - preserve existing delivery even if monitor setup fails
        capture(exc)
        monitor["errors"] += 1
        _log("tibo_monitor_failed", error=type(exc).__name__)
    try:
        delivery = deliver(
            notes,
            send,
            now,
            dry_run=args.dry_run,
            tasks=tasks,
            morning=morning,
            morning_due=morning_due,
            current=current,
        )
    except (ApiError, OSError, urllib.error.URLError) as exc:
        capture(exc)
        print(
            json.dumps(
                {
                    "event": "notifications.dispatch",
                    "error": type(exc).__name__,
                    "detail": str(exc),
                }
            )
        )
        return _finish(
            env,
            args.dry_run,
            1,
            _failed_parts(
                rules["errors"], True, monitor["errors"], send, morning_failed
            ),
        )
    print(
        json.dumps(
            {
                "event": "notifications.dispatch",
                "dry_run": args.dry_run,
                "telegram": send is not None,
                "quiet": quiet(now),
                "morning_digest": morning_due,
                **rules,
                **delivery,
                "tibo_reset": monitor,
                "errors": rules["errors"] + delivery["errors"] + monitor["errors"],
            }
        )
    )
    failed = _failed_parts(
        rules["errors"],
        delivery["failed"] or delivery["errors"],
        monitor["errors"],
        send,
        morning_failed,
    )
    code = (
        1
        if delivery["failed"]
        or rules["errors"]
        or delivery["errors"]
        or monitor["errors"]
        else 0
    )
    return _finish(env, args.dry_run, code, failed)


if __name__ == "__main__":
    sys.exit(main())
