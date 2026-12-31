"""Background Clock Alarm / Timer scheduler and Android notification adapters."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

_TZ_NAME_RE = re.compile(r"^[A-Za-z0-9_+\-]+(?:/[A-Za-z0-9_+\-]+)*$")
_FIXED_OFFSET_FALLBACK_HOURS = {
    "Asia/Jakarta": 7,
    "Asia/Pontianak": 7,
    "Asia/Makassar": 8,
    "Asia/Jayapura": 9,
}


def run_command(cmd: list[str], timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def _is_auto_timezone(tz_name: str | None) -> bool:
    text = "" if tz_name is None else str(tz_name).strip()
    return not text or text.lower() == "auto"


def _valid_timezone_name(name: str | None) -> str | None:
    text = "" if name is None else str(name).strip()
    if not text or text.lower() == "auto":
        return None
    if text.upper() == "UTC":
        return "UTC"
    if _TZ_NAME_RE.fullmatch(text):
        return text
    return None


def detect_timezone_name(
    *,
    env: Mapping[str, str] | None = None,
    command_runner: Callable[..., Any] | None = None,
) -> str:
    """Resolve auto timezone: TZ env -> Android getprop -> UTC."""
    source = os.environ if env is None else env
    tz_env = source.get("TZ") if isinstance(source, Mapping) else None
    if tz_env is None:
        tz_env = os.environ.get("TZ")
    from_tz = _valid_timezone_name(tz_env)
    if from_tz:
        return from_tz
    runner = command_runner or run_command
    try:
        try:
            result = runner(["getprop", "persist.sys.timezone"], timeout=1.5)
        except TypeError:
            result = runner(["getprop", "persist.sys.timezone"])
        if result is not None and getattr(result, "returncode", 1) == 0:
            candidate = _valid_timezone_name(getattr(result, "stdout", "") or "")
            if candidate:
                return candidate
    except Exception:  # noqa: BLE001 - getprop is Android-only
        pass
    return "UTC"


def resolve_timezone_name(
    tz_name: str | None,
    *,
    env: Mapping[str, str] | None = None,
    command_runner: Callable[..., Any] | None = None,
) -> str:
    if _is_auto_timezone(tz_name):
        return detect_timezone_name(env=env, command_runner=command_runner)
    text = str(tz_name).strip()
    if text.upper() == "UTC":
        return "UTC"
    if _valid_timezone_name(text):
        return text
    return "UTC"


def resolve_timezone(
    tz_name: str | None,
    *,
    env: Mapping[str, str] | None = None,
    command_runner: Callable[..., Any] | None = None,
):
    name = resolve_timezone_name(tz_name, env=env, command_runner=command_runner)
    if name.upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except Exception:
        hours = _FIXED_OFFSET_FALLBACK_HOURS.get(name)
        if hours is not None:
            return timezone(timedelta(hours=hours), name)
        return timezone.utc


def compute_next_trigger(alarm: dict[str, Any], now_epoch: float, tz) -> float | None:
    """Return the next trigger epoch for a Clock Alarm, or None when disabled."""
    if not alarm.get("enabled"):
        return None
    snoozed = alarm.get("snoozed_until_utc")
    if snoozed is not None:
        snoozed_val = float(snoozed)
        return snoozed_val if snoozed_val > now_epoch else None
    hour = int(alarm["hour"])
    minute = int(alarm["minute"])
    repeat_days = [int(day) for day in (alarm.get("repeat_days") or [])]
    now_local = datetime.fromtimestamp(float(now_epoch), tz=tz)
    for day_offset in range(0, 8):
        candidate_date = (now_local + timedelta(days=day_offset)).date()
        if repeat_days and candidate_date.weekday() not in repeat_days:
            continue
        candidate = datetime(
            candidate_date.year,
            candidate_date.month,
            candidate_date.day,
            hour,
            minute,
            0,
            tzinfo=tz,
        )
        candidate_epoch = candidate.timestamp()
        if candidate_epoch >= float(now_epoch):
            return candidate_epoch
    return None


def alarm_due_key(alarm: dict[str, Any], now_epoch: float, tz) -> str | None:
    """Return a unique trigger key if the alarm is due at now_epoch."""
    if alarm.get("ringing"):
        return None
    now = float(now_epoch)
    snoozed = alarm.get("snoozed_until_utc")
    if snoozed is not None:
        snoozed_val = float(snoozed)
        if now >= snoozed_val:
            key = f"snooze:{int(round(snoozed_val * 1000))}"
            if alarm.get("last_triggered_key") != key:
                return key
        return None
    if not alarm.get("enabled"):
        return None
    local_now = datetime.fromtimestamp(now, tz=tz)
    repeat_days = [int(day) for day in (alarm.get("repeat_days") or [])]
    if repeat_days and local_now.weekday() not in repeat_days:
        return None
    occurrence = datetime(
        local_now.year,
        local_now.month,
        local_now.day,
        int(alarm["hour"]),
        int(alarm["minute"]),
        0,
        tzinfo=tz,
    )
    occurrence_epoch = occurrence.timestamp()
    if occurrence_epoch <= now <= occurrence_epoch + 120.0:
        key = (
            f"schedule:{local_now.date().isoformat()}T"
            f"{int(alarm['hour']):02d}:{int(alarm['minute']):02d}"
        )
        if alarm.get("last_triggered_key") == key:
            return None
        last_at = alarm.get("last_triggered_at_utc")
        if last_at is not None and float(last_at) >= occurrence_epoch:
            # Another trigger (e.g. a snooze) already fired for this occurrence.
            return None
        return key
    return None


class AlarmNotifier:
    """Injectable Termux audio + high-priority notification adapter."""

    def __init__(
        self,
        command_runner: Callable[..., Any] | None = None,
        *,
        default_sound_uri: str = "alarm",
        base_url: str = "http://127.0.0.1:8003",
    ) -> None:
        self._custom_runner = command_runner
        self._runner = command_runner or run_command
        self.default_sound_uri = default_sound_uri
        self.base_url = base_url.rstrip("/")

    def _run(self, cmd: list[str]) -> Any:
        try:
            try:
                return self._runner(cmd, timeout=5.0)
            except TypeError:
                return self._runner(cmd)
        except Exception:  # noqa: BLE001 - Termux commands are optional off-Android
            return None

    def build_alarm_notification_command(self, alarm: dict[str, Any]) -> list[str]:
        alarm_id = alarm["id"]
        action_header = "Authorization: Bearer $API_BEARER_TOKEN"
        dismiss_cmd = (
            f"curl -s -X POST -H '{action_header}' "
            f"{self.base_url}/api/alarms/{alarm_id}/dismiss"
        )
        snooze_cmd = (
            f"curl -s -X POST -H '{action_header}' -H 'Content-Type: application/json' "
            f"-d '{{\"minutes\":5}}' {self.base_url}/api/alarms/{alarm_id}/snooze"
        )
        return [
            "termux-notification",
            "--id",
            f"clock-alarm-{alarm_id}",
            "--title",
            "Clock Alarm",
            "--content",
            str(alarm.get("label") or "Clock Alarm"),
            "--priority",
            "high",
            "--ongoing",
            "--button1",
            "Stop",
            "--button1-action",
            dismiss_cmd,
            "--button2",
            "Snooze",
            "--button2-action",
            snooze_cmd,
        ]

    def build_timer_notification_command(self, timer: dict[str, Any]) -> list[str]:
        timer_id = timer["id"]
        action_header = "Authorization: Bearer $API_BEARER_TOKEN"
        dismiss_cmd = (
            f"curl -s -X POST -H '{action_header}' "
            f"{self.base_url}/api/timers/{timer_id}/dismiss"
        )
        return [
            "termux-notification",
            "--id",
            f"clock-timer-{timer_id}",
            "--title",
            "Timer",
            "--content",
            str(timer.get("label") or "Timer"),
            "--priority",
            "high",
            "--ongoing",
            "--button1",
            "Stop",
            "--button1-action",
            dismiss_cmd,
        ]

    def ring_alarm(self, alarm: dict[str, Any]) -> dict[str, Any]:
        audio_cmd = [
            "termux-media-player",
            "play",
            str(alarm.get("sound_uri") or self.default_sound_uri),
        ]
        notification_cmd = self.build_alarm_notification_command(alarm)
        self._run(audio_cmd)
        self._run(notification_cmd)
        return {"audio_command": audio_cmd, "notification_command": notification_cmd}

    def stop_alarm(self, alarm_id: int) -> None:
        self._run(["termux-media-player", "stop"])
        self._run(["termux-notification-remove", f"clock-alarm-{int(alarm_id)}"])

    def ring_timer(self, timer: dict[str, Any]) -> dict[str, Any]:
        audio_cmd = ["termux-media-player", "play", self.default_sound_uri]
        notification_cmd = self.build_timer_notification_command(timer)
        self._run(audio_cmd)
        self._run(notification_cmd)
        return {"audio_command": audio_cmd, "notification_command": notification_cmd}

    def stop_timer(self, timer_id: int) -> None:
        self._run(["termux-media-player", "stop"])
        self._run(["termux-notification-remove", f"clock-timer-{int(timer_id)}"])


class SamsungClockMirror:
    """Optional one-way mirror into Samsung Clock via Android SET_ALARM intent."""

    def __init__(self, command_runner: Callable[..., Any] | None = None) -> None:
        self._custom_runner = command_runner
        self._runner = command_runner or run_command

    @staticmethod
    def build_command(alarm: dict[str, Any]) -> list[str]:
        cmd = [
            "am",
            "start",
            "-a",
            "android.intent.action.SET_ALARM",
            "--ei",
            "android.intent.extra.alarm.HOUR",
            str(int(alarm["hour"])),
            "--ei",
            "android.intent.extra.alarm.MINUTES",
            str(int(alarm["minute"])),
            "--es",
            "android.intent.extra.alarm.MESSAGE",
            str(alarm.get("label") or "Clock Alarm"),
            "--ez",
            "android.intent.extra.alarm.SKIP_UI",
            "true",
        ]
        sound_uri = alarm.get("sound_uri")
        if sound_uri:
            cmd.extend(["--es", "android.intent.extra.alarm.RINGTONE", str(sound_uri)])
        return cmd

    def mirror(self, alarm: dict[str, Any]) -> str:
        cmd = self.build_command(alarm)
        if self._custom_runner is None and shutil.which("am") is None:
            return "skipped_not_android"
        try:
            try:
                result = self._runner(cmd, timeout=5.0)
            except TypeError:
                result = self._runner(cmd)
        except Exception:  # noqa: BLE001
            return "skipped_not_android"
        if result is not None and getattr(result, "returncode", 1) == 0:
            return "mirrored"
        return "skipped_not_android"


class ClockScheduler:
    """Background tick loop checking due Clock Alarms and expired Timers."""

    def __init__(
        self,
        store,
        *,
        notifier: AlarmNotifier | None = None,
        mirror: SamsungClockMirror | None = None,
        tz_name: str = "UTC",
        now_fn: Callable[[], float] | None = None,
        tick_seconds: float = 1.0,
    ) -> None:
        self.store = store
        self.notifier = notifier or AlarmNotifier()
        self.mirror = mirror or SamsungClockMirror()
        self.tz = resolve_timezone(tz_name)
        self.tz_name = tz_name
        self.now_fn = now_fn
        self.tick_seconds = float(tick_seconds)
        self._task: asyncio.Task | None = None

    def now(self) -> float:
        import time

        return float(self.now_fn()) if self.now_fn is not None else time.time()

    async def tick(self, now: float | None = None) -> dict[str, list[int]]:
        moment = self.now() if now is None else float(now)
        fired_alarms: list[int] = []
        fired_timers: list[int] = []
        for alarm in self.store.list_alarms():
            key = alarm_due_key(alarm, moment, self.tz)
            if key is None:
                continue
            updated = self.store.mark_alarm_ringing(
                alarm["id"],
                moment,
                key,
                disable_one_shot=not bool(alarm.get("repeat_days")),
            )
            if updated is not None:
                self.notifier.ring_alarm(updated)
                fired_alarms.append(updated["id"])
        for timer in self.store.find_due_timers(moment):
            updated = self.store.mark_timer_ringing(timer["id"], moment)
            if updated is not None:
                self.notifier.ring_timer(updated)
                fired_timers.append(updated["id"])
        return {"fired_alarm_ids": fired_alarms, "fired_timer_ids": fired_timers}

    async def run_forever(self) -> None:
        while True:
            await asyncio.sleep(self.tick_seconds)
            try:
                await self.tick()
            except Exception:
                pass

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run_forever())
        return self._task

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
