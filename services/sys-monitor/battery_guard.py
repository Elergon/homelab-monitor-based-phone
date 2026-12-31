"""Phone-only 3-tier Battery Guard state machine and atomic persistence."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from notifier import Notifier, merge_channel_config, redact_channels, utc_iso

TIER_NORMAL = "normal"
TIER1 = "tier1_shed"
TIER2 = "tier2_stop_all"
TIER3 = "tier3_shutdown"
VALID_TIERS = (TIER_NORMAL, TIER1, TIER2, TIER3)
TIER_ACTIONS = {
    TIER_NORMAL: "normal",
    TIER1: "shed_non_essential",
    TIER2: "stop_all",
    TIER3: "shutdown_phone",
}
VALID_ACTIONS = {"normal", "shed_non_essential", "stop_all", "shutdown_phone"}

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "only_when_discharging": True,
    "tier1_shed_percent": 65,
    "tier2_stop_all_percent": 50,
    "tier3_shutdown_percent": 40,
    "non_essential_services": ["cctv-bridge", "go2rtc", "net-monitor", "backup-sync"],
    "attempt_device_poweroff": True,
    "channels": {
        "telegram": {"enabled": False, "label": ""},
        "discord": {"enabled": False, "label": ""},
        "ntfy": {"enabled": False, "label": "", "server_url": "https://ntfy.sh"},
        "webhook": {"enabled": False, "label": ""},
        "termux_local": {"enabled": True},
    },
}

DEFAULT_SECRETS: dict[str, dict[str, str]] = {
    "telegram": {"bot_token": "", "chat_id": ""},
    "discord": {"webhook_url": ""},
    "ntfy": {"topic": "", "token": ""},
    "webhook": {"url": "", "auth_header": ""},
}

ENV_SECRET_FALLBACKS = {
    ("telegram", "bot_token"): "TELEGRAM_BOT_TOKEN",
    ("telegram", "chat_id"): "TELEGRAM_CHAT_ID",
    ("discord", "webhook_url"): "DISCORD_WEBHOOK_URL",
    ("ntfy", "topic"): "NTFY_TOPIC",
    ("ntfy", "token"): "NTFY_TOKEN",
    ("webhook", "url"): "ALERT_WEBHOOK_URL",
    ("webhook", "auth_header"): "ALERT_WEBHOOK_AUTH_HEADER",
}

DEFAULT_STATE: dict[str, Any] = {
    "current_tier": TIER_NORMAL,
    "manual_start_required": False,
    "last_battery_percent": None,
    "last_plugged": None,
    "last_transition_utc": None,
    "last_notified_tier": None,
    "poweroff_attempted": False,
    "poweroff_result": None,
    "recent_events": [],
}

SECRET_CHANNEL_FIELDS = {
    "bot_token",
    "chat_id",
    "webhook_url",
    "topic",
    "token",
    "url",
    "auth_header",
}


def _read_json(path: Path, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError, json.JSONDecodeError):
        return copy.deepcopy(default)


def _atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
        os.replace(tmp, path)
        if mode is not None:
            try:
                os.chmod(path, mode)
            except OSError:
                pass
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _atomic_write_json(path: Path, payload: Any, *, mode: int | None = None) -> None:
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    _atomic_write_text(path, text, mode=mode)


def _merge_defaults(defaults: dict[str, Any], loaded: Any) -> dict[str, Any]:
    result = copy.deepcopy(defaults)
    if not isinstance(loaded, dict):
        return result
    for key, value in loaded.items():
        if key == "channels" and isinstance(value, dict) and isinstance(result.get("channels"), dict):
            for channel, channel_value in value.items():
                if isinstance(channel_value, dict) and isinstance(result["channels"].get(channel), dict):
                    result["channels"][channel].update(channel_value)
                else:
                    result["channels"][channel] = channel_value
        else:
            result[key] = value
    return result


class _AwaitableDict(dict):
    def __init__(self, data: Mapping[str, Any], task: Any = None) -> None:
        super().__init__(data)
        self._task = task

    def __await__(self):
        async def _resolve() -> dict[str, Any]:
            if self._task is not None:
                try:
                    await self._task
                except Exception:  # noqa: BLE001
                    pass
            return dict(self)

        return _resolve().__await__()


class BatteryGuard:
    """Persistent 3-tier phone-only Battery Guard."""

    def __init__(
        self,
        data_dir: str | os.PathLike[str],
        *,
        env: Mapping[str, str] | None = None,
        now_fn: Callable[[], float] = time.time,
        notifier: Any | None = None,
        client_factory: Callable[[], Any] | None = None,
        command_runner: Callable[..., Any] | None = None,
        battery_reader: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.env = os.environ if env is None else env
        self.now_fn = now_fn
        self._notifier = notifier
        self._client_factory = client_factory
        self._command_runner = command_runner
        self._battery_reader = battery_reader
        self._lock = threading.RLock()
        self.config_path = self.data_dir / "battery_guard_config.json"
        self.secrets_path = self.data_dir / "battery_guard_secrets.json"
        self.state_path = self.data_dir / "battery_guard_state.json"
        self.action_path = self.data_dir / "battery_guard.action"
        self._ensure_files()

    # -- persistence ------------------------------------------------------
    def _ensure_files(self) -> None:
        with self._lock:
            if not self.config_path.exists():
                _atomic_write_json(self.config_path, DEFAULT_CONFIG)
            if not self.secrets_path.exists():
                _atomic_write_json(self.secrets_path, DEFAULT_SECRETS, mode=0o600)
            else:
                try:
                    os.chmod(self.secrets_path, 0o600)
                except OSError:
                    pass
            if not self.state_path.exists():
                _atomic_write_json(self.state_path, DEFAULT_STATE)
            if not self.action_path.exists():
                _atomic_write_text(self.action_path, "normal\n")

    def load_config(self) -> dict[str, Any]:
        raw = _read_json(self.config_path, DEFAULT_CONFIG)
        config = _merge_defaults(DEFAULT_CONFIG, raw)
        for key in ("tier1_shed_percent", "tier2_stop_all_percent", "tier3_shutdown_percent"):
            try:
                config[key] = float(config[key])
            except (TypeError, ValueError):
                config[key] = float(DEFAULT_CONFIG[key])
        config["enabled"] = bool(config.get("enabled", True))
        config["only_when_discharging"] = bool(config.get("only_when_discharging", True))
        config["attempt_device_poweroff"] = bool(config.get("attempt_device_poweroff", True))
        services = config.get("non_essential_services")
        if not isinstance(services, list):
            services = list(DEFAULT_CONFIG["non_essential_services"])
        config["non_essential_services"] = [str(item) for item in services]
        return config

    def load_secrets(self, *, include_env: bool = True) -> dict[str, dict[str, str]]:
        raw = _read_json(self.secrets_path, DEFAULT_SECRETS)
        merged: dict[str, dict[str, str]] = copy.deepcopy(DEFAULT_SECRETS)
        if isinstance(raw, dict):
            for channel, defaults in merged.items():
                loaded = raw.get(channel)
                if isinstance(loaded, dict):
                    for key in defaults:
                        value = loaded.get(key)
                        if value is not None:
                            defaults[key] = str(value)
        if include_env:
            for (channel, key), env_name in ENV_SECRET_FALLBACKS.items():
                if not merged[channel].get(key):
                    env_value = self.env.get(env_name) if isinstance(self.env, Mapping) else None
                    if env_value is None:
                        env_value = os.environ.get(env_name)
                    if env_value:
                        merged[channel][key] = str(env_value)
        return merged

    def load_state(self) -> dict[str, Any]:
        raw = _read_json(self.state_path, DEFAULT_STATE)
        state = _merge_defaults(DEFAULT_STATE, raw)
        if state.get("current_tier") not in VALID_TIERS:
            state["current_tier"] = TIER_NORMAL
        if not isinstance(state.get("recent_events"), list):
            state["recent_events"] = []
        state["recent_events"] = state["recent_events"][-30:]
        return state

    def save_state(self, state: dict[str, Any]) -> None:
        state["recent_events"] = list(state.get("recent_events") or [])[-30:]
        _atomic_write_json(self.state_path, state)

    def read_action(self) -> str:
        try:
            action = self.action_path.read_text(encoding="utf-8").strip()
        except OSError:
            action = ""
        if action in VALID_ACTIONS:
            return action
        return TIER_ACTIONS.get(self.load_state().get("current_tier", TIER_NORMAL), "normal")

    def write_action(self, action: str) -> None:
        if action not in VALID_ACTIONS:
            action = "normal"
        _atomic_write_text(self.action_path, f"{action}\n")

    def effective_channels(self) -> dict[str, dict[str, Any]]:
        config = self.load_config()
        secrets = self.load_secrets()
        return merge_channel_config(config.get("channels"), secrets)

    # -- status views -----------------------------------------------------
    def _summary_from(
        self,
        state: dict[str, Any],
        config: dict[str, Any],
        action: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        moment = self.now_fn() if now is None else now
        tier = state.get("current_tier", TIER_NORMAL)
        return {
            "enabled": bool(config.get("enabled", True)),
            "tier": tier,
            "current_tier": tier,
            "manual_start_required": bool(state.get("manual_start_required", False)),
            "action": action,
            "last_battery_percent": state.get("last_battery_percent"),
            "last_plugged": state.get("last_plugged"),
            "last_transition_utc": state.get("last_transition_utc"),
            "last_notified_tier": state.get("last_notified_tier"),
            "poweroff_attempted": bool(state.get("poweroff_attempted", False)),
            "poweroff_result": state.get("poweroff_result"),
            "recent_events": list(state.get("recent_events") or [])[-30:],
            "checked_at_utc": utc_iso(moment),
        }

    def summary(self) -> dict[str, Any]:
        config = self.load_config()
        state = self.load_state()
        return self._summary_from(state, config, self.read_action())

    def status(self) -> dict[str, Any]:
        config = self.load_config()
        state = self.load_state()
        action = self.read_action()
        channels = redact_channels(self.effective_channels())
        result = self._summary_from(state, config, action)
        result.update(
            {
                "only_when_discharging": bool(config.get("only_when_discharging", True)),
                "tier1_shed_percent": float(config.get("tier1_shed_percent", 65)),
                "tier2_stop_all_percent": float(config.get("tier2_stop_all_percent", 50)),
                "tier3_shutdown_percent": float(config.get("tier3_shutdown_percent", 40)),
                "non_essential_services": list(config.get("non_essential_services") or []),
                "attempt_device_poweroff": bool(config.get("attempt_device_poweroff", True)),
                "channels": channels,
                "config": {
                    "enabled": bool(config.get("enabled", True)),
                    "only_when_discharging": bool(config.get("only_when_discharging", True)),
                    "tier1_shed_percent": float(config.get("tier1_shed_percent", 65)),
                    "tier2_stop_all_percent": float(config.get("tier2_stop_all_percent", 50)),
                    "tier3_shutdown_percent": float(config.get("tier3_shutdown_percent", 40)),
                    "non_essential_services": list(config.get("non_essential_services") or []),
                    "attempt_device_poweroff": bool(config.get("attempt_device_poweroff", True)),
                },
            }
        )
        return result

    # -- config updates ---------------------------------------------------
    def update_config(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            config = self.load_config()
            secrets = self.load_secrets(include_env=False)
            for key in (
                "enabled",
                "only_when_discharging",
                "attempt_device_poweroff",
            ):
                if key in payload and payload[key] is not None:
                    config[key] = bool(payload[key])
            for key in (
                "tier1_shed_percent",
                "tier2_stop_all_percent",
                "tier3_shutdown_percent",
            ):
                if key in payload and payload[key] is not None:
                    value = float(payload[key])
                    if value < 0 or value > 100:
                        raise ValueError(f"{key} must be between 0 and 100")
                    config[key] = value
            if "non_essential_services" in payload and payload["non_essential_services"] is not None:
                if not isinstance(payload["non_essential_services"], list):
                    raise ValueError("non_essential_services must be a list")
                config["non_essential_services"] = [
                    str(item) for item in payload["non_essential_services"]
                ]
            updates: dict[str, Any] = {}
            if isinstance(payload.get("channels"), dict):
                updates = payload["channels"]
            else:
                for channel in ("telegram", "discord", "ntfy", "webhook", "termux_local"):
                    if isinstance(payload.get(channel), dict):
                        updates[channel] = payload[channel]
            for channel, channel_payload in updates.items():
                if channel not in config["channels"] or not isinstance(channel_payload, dict):
                    continue
                for key, value in channel_payload.items():
                    if value is None:
                        continue
                    if key in SECRET_CHANNEL_FIELDS:
                        if channel in secrets and key in secrets[channel]:
                            secrets[channel][key] = str(value)
                        elif channel in secrets:
                            secrets[channel][key] = str(value)
                    elif key in {"enabled", "label", "server_url"}:
                        if key == "enabled":
                            config["channels"][channel]["enabled"] = bool(value)
                        else:
                            config["channels"][channel][key] = str(value)
            # Strip any accidental secret fields from the persisted non-secret policy file.
            for channel_config in config.get("channels", {}).values():
                if isinstance(channel_config, dict):
                    for secret_key in SECRET_CHANNEL_FIELDS:
                        channel_config.pop(secret_key, None)
            _atomic_write_json(self.config_path, config)
            _atomic_write_json(self.secrets_path, secrets, mode=0o600)
            return self.status()

    # -- notifications ----------------------------------------------------
    def _get_notifier(self) -> Any:
        if self._notifier is not None:
            return self._notifier
        config = self.load_config()
        secrets = self.load_secrets()
        merged = merge_channel_config(config.get("channels"), secrets)
        return Notifier(
            merged,
            client_factory=self._client_factory,
            command_runner=self._command_runner,
            now_fn=self.now_fn,
        )

    def _build_alert(
        self,
        tier: str,
        percentage: float,
        plugged: str,
        status: str,
        now_iso: str,
    ) -> dict[str, Any]:
        pct_text = f"{float(percentage):.0f}%"
        if tier == TIER3:
            message = (
                f"SOS: Battery critical at {pct_text}. Shutting down Phone; all Services stopped. "
                "Manual start is required to resume."
            )
            title = "Battery Guard SOS"
        elif tier == TIER2:
            message = (
                f"Battery at {pct_text}. Stopping all Services (stop_all); manual start required "
                "to resume."
            )
            title = "Battery Guard Critical"
        else:
            message = (
                f"Battery at {pct_text}. Shedding non-essential load (CCTV Bridge, go2rtc, "
                "net-monitor, backup-sync)."
            )
            title = "Battery Guard Warning"
        return {
            "message": message,
            "title": title,
            "event": "battery_guard",
            "tier": tier,
            "battery_percent": float(percentage),
            "timestamp_utc": now_iso,
            "plugged": plugged,
            "status": status,
        }

    async def _dispatch_alert_async(self, alert: dict[str, Any]) -> dict[str, Any]:
        notifier = self._get_notifier()
        payload = {
            "event": alert.get("event", "battery_guard"),
            "tier": alert["tier"],
            "battery_percent": alert.get("battery_percent"),
            "timestamp_utc": alert["timestamp_utc"],
            "title": alert["title"],
        }
        for method_name in ("notify", "dispatch", "send"):
            method = getattr(notifier, method_name, None)
            if callable(method):
                try:
                    result = method(alert["message"], **payload)
                except TypeError:
                    result = method(alert["message"])
                if inspect.isawaitable(result):
                    result = await result
                return result if isinstance(result, dict) else {"result": result}
        return {}

    def _dispatch_alert_sync(self, alert: dict[str, Any]) -> tuple[dict[str, Any], Any]:
        coro = self._dispatch_alert_async(alert)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro), None
        task = asyncio.create_task(coro)
        return {"scheduled": True}, task

    # -- poweroff ---------------------------------------------------------
    def _attempt_poweroff(self) -> str:
        commands = [
            ["svc", "power", "shutdown"],
            ["reboot", "-p"],
        ]
        runner = self._command_runner

        def _run(cmd: list[str]) -> Any:
            if runner is not None:
                try:
                    return runner(cmd, timeout=3.0)
                except TypeError:
                    return runner(cmd)
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )

        for cmd in commands:
            try:
                result = _run(cmd)
                if inspect.isawaitable(result):
                    result = asyncio.run(result)
                if result is not None and getattr(result, "returncode", 1) == 0:
                    return "poweroff_requested"
            except Exception:  # noqa: BLE001
                continue
        return "denied_staying_idle_all_services_off"

    # -- core state machine ----------------------------------------------
    def _apply_evaluation(
        self,
        percentage: float,
        plugged: str,
        status: str,
        *,
        now: float | None = None,
        dry_run: bool = False,
        allow_poweroff: bool = True,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        with self._lock:
            moment = self.now_fn() if now is None else float(now)
            now_iso = utc_iso(moment)
            config = self.load_config()
            state = self.load_state()
            previous_tier = str(state.get("current_tier") or TIER_NORMAL)
            previous_action = self.read_action()
            previous_manual = bool(state.get("manual_start_required", False))

            pct = float(percentage)
            plugged_text = str(plugged if plugged is not None else "UNKNOWN")
            status_text = str(status if status is not None else "UNKNOWN")
            is_discharging = (
                plugged_text.strip().upper() in {"UNPLUGGED", "NONE", ""}
                or status_text.strip().upper() == "DISCHARGING"
            )
            enabled = bool(config.get("enabled", True))
            only_when_discharging = bool(config.get("only_when_discharging", True))
            tier1 = float(config.get("tier1_shed_percent", 65))
            tier2 = float(config.get("tier2_stop_all_percent", 50))
            tier3 = float(config.get("tier3_shutdown_percent", 40))

            target_tier = previous_tier
            if previous_manual:
                # Locked in a shutdown tier until explicit resume. Allow tier2 -> tier3
                # escalation while still discharging, never auto-recovery on charging.
                if previous_tier not in {TIER2, TIER3}:
                    target_tier = TIER2
                if (
                    enabled
                    and (not only_when_discharging or is_discharging)
                    and pct <= tier3
                    and previous_tier != TIER3
                ):
                    target_tier = TIER3
                else:
                    target_tier = previous_tier if previous_tier in {TIER2, TIER3} else TIER2
            else:
                if not enabled:
                    target_tier = TIER_NORMAL
                elif only_when_discharging and not is_discharging:
                    target_tier = TIER_NORMAL
                elif pct <= tier3:
                    target_tier = TIER3
                elif pct <= tier2:
                    target_tier = TIER2
                elif pct < tier1:
                    target_tier = TIER1
                else:
                    target_tier = TIER_NORMAL

            target_action = TIER_ACTIONS[target_tier]
            target_manual = target_tier in {TIER2, TIER3}
            transitioned = target_tier != previous_tier or target_manual != previous_manual
            should_notify = (
                target_tier != TIER_NORMAL
                and state.get("last_notified_tier") != target_tier
            )
            alert = (
                self._build_alert(target_tier, pct, plugged_text, status_text, now_iso)
                if should_notify
                else None
            )
            should_poweroff = (
                target_tier == TIER3
                and transitioned
                and bool(config.get("attempt_device_poweroff", True))
                and allow_poweroff
            )

            state["last_battery_percent"] = pct
            state["last_plugged"] = plugged_text
            if target_tier != previous_tier:
                state["last_transition_utc"] = now_iso
            state["current_tier"] = target_tier
            state["manual_start_required"] = bool(target_manual)
            if should_notify:
                state["last_notified_tier"] = target_tier
            elif target_tier == TIER_NORMAL and previous_tier != TIER_NORMAL:
                state["last_notified_tier"] = None

            poweroff_result_this_run: str | None = None
            if should_poweroff and not dry_run:
                poweroff_result_this_run = self._attempt_poweroff()
                state["poweroff_attempted"] = True
                state["poweroff_result"] = poweroff_result_this_run
            elif dry_run and should_poweroff:
                poweroff_result_this_run = "dry_run_not_attempted"

            event = {
                "timestamp_utc": now_iso,
                "event": "tier_transition" if target_tier != previous_tier else "evaluation",
                "from_tier": previous_tier,
                "to_tier": target_tier,
                "battery_percent": pct,
                "plugged": plugged_text,
                "status": status_text,
                "is_discharging": is_discharging,
                "action": target_action,
                "manual_start_required": bool(target_manual),
                "notified": bool(should_notify),
            }
            if poweroff_result_this_run is not None:
                event["poweroff_result"] = poweroff_result_this_run
            events = list(state.get("recent_events") or [])
            events.append(event)
            state["recent_events"] = events[-30:]

            result = self._summary_from(state, config, target_action, now=moment)
            result.update(
                {
                    "dry_run": bool(dry_run),
                    "transitioned": bool(transitioned),
                    "previous_tier": previous_tier,
                    "previous_action": previous_action,
                    "is_discharging": bool(is_discharging),
                    "notified": bool(should_notify) if not dry_run else False,
                    "would_notify": bool(should_notify),
                    "would_poweroff": bool(should_poweroff),
                }
            )
            if poweroff_result_this_run is not None:
                result["poweroff_result"] = poweroff_result_this_run
            if dry_run:
                return result, alert
            self.save_state(state)
            self.write_action(target_action)
            return result, alert

    def evaluate(
        self,
        percentage: float,
        plugged: str = "UNPLUGGED",
        status: str = "DISCHARGING",
        *,
        now: float | None = None,
        allow_poweroff: bool = True,
    ) -> _AwaitableDict:
        result, alert = self._apply_evaluation(
            percentage,
            plugged,
            status,
            now=now,
            dry_run=False,
            allow_poweroff=allow_poweroff,
        )
        task = None
        if alert is not None:
            notification, task = self._dispatch_alert_sync(alert)
            result["notification"] = notification
        return _AwaitableDict(result, task)

    async def evaluate_async(
        self,
        percentage: float,
        plugged: str = "UNPLUGGED",
        status: str = "DISCHARGING",
        *,
        now: float | None = None,
        allow_poweroff: bool = True,
    ) -> dict[str, Any]:
        result, alert = self._apply_evaluation(
            percentage,
            plugged,
            status,
            now=now,
            dry_run=False,
            allow_poweroff=allow_poweroff,
        )
        if alert is not None:
            try:
                result["notification"] = await self._dispatch_alert_async(alert)
            except Exception as exc:  # noqa: BLE001
                result["notification"] = {"error": exc.__class__.__name__}
        return result

    # Aliases used by some callers/tests.
    evaluate_battery = evaluate
    tick = evaluate

    def simulate(
        self,
        percentage: float,
        plugged: str = "UNPLUGGED",
        status: str = "DISCHARGING",
        dry_run: bool = True,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        if dry_run:
            result, _alert = self._apply_evaluation(
                percentage,
                plugged,
                status,
                now=now,
                dry_run=True,
                allow_poweroff=False,
            )
            return result
        result, alert = self._apply_evaluation(
            percentage,
            plugged,
            status,
            now=now,
            dry_run=False,
            allow_poweroff=True,
        )
        if alert is not None:
            notification, task = self._dispatch_alert_sync(alert)
            result["notification"] = notification
            if task is not None:
                result["_notification_task"] = task
        return result

    def resume(self, *, now: float | None = None) -> dict[str, Any]:
        with self._lock:
            moment = self.now_fn() if now is None else float(now)
            now_iso = utc_iso(moment)
            state = self.load_state()
            previous_tier = state.get("current_tier")
            state["manual_start_required"] = False
            state["current_tier"] = TIER_NORMAL
            state["last_notified_tier"] = None
            state["last_transition_utc"] = now_iso
            state["poweroff_attempted"] = False
            state["poweroff_result"] = None
            events = list(state.get("recent_events") or [])
            events.append(
                {
                    "timestamp_utc": now_iso,
                    "event": "manual_resume",
                    "from_tier": previous_tier,
                    "to_tier": TIER_NORMAL,
                    "action": "normal",
                    "manual_start_required": False,
                }
            )
            state["recent_events"] = events[-30:]
            self.save_state(state)
            self.write_action("normal")
            return self.status()

    def test_notification(
        self,
        *,
        message: str = "Test notification from Pocket Homelab Battery Guard.",
        tier: str = "test",
        title: str = "Battery Guard Test",
        event: str = "battery_guard_test",
        battery_percent: float | None = None,
    ) -> _AwaitableDict:
        alert = {
            "message": message,
            "title": title,
            "tier": tier,
            "event": event,
            "battery_percent": battery_percent,
            "timestamp_utc": utc_iso(self.now_fn()),
        }
        notification, task = self._dispatch_alert_sync(alert)
        return _AwaitableDict(
            {
                "sent": True,
                "message": message,
                "tier": tier,
                "results": notification,
                "channels": redact_channels(self.effective_channels()),
            },
            task,
        )

    async def test_notification_async(
        self,
        *,
        message: str = "Test notification from Pocket Homelab Battery Guard.",
        tier: str = "test",
        title: str = "Battery Guard Test",
        event: str = "battery_guard_test",
        battery_percent: float | None = None,
    ) -> dict[str, Any]:
        alert = {
            "message": message,
            "title": title,
            "tier": tier,
            "event": event,
            "battery_percent": battery_percent,
            "timestamp_utc": utc_iso(self.now_fn()),
        }
        try:
            results = await self._dispatch_alert_async(alert)
        except Exception as exc:  # noqa: BLE001
            results = {"error": exc.__class__.__name__}
        return {
            "sent": True,
            "message": message,
            "tier": tier,
            "results": results,
            "channels": redact_channels(self.effective_channels()),
        }


# Friendly alias for callers/tests using a manager-style name.
BatteryGuardManager = BatteryGuard
