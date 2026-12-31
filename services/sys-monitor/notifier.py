"""Multi-channel async notification dispatcher for the Battery Guard.

All external channels are disabled and unset by default. Raw tokens, webhook
URLs, and auth headers are never returned by ``redact_channels`` or error text.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Callable

import httpx

CHANNEL_NAMES = ("telegram", "discord", "ntfy", "webhook", "termux_local")


def utc_iso(epoch: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def default_channels() -> dict[str, dict[str, Any]]:
    return {
        "telegram": {"enabled": False, "bot_token": "", "chat_id": ""},
        "discord": {"enabled": False, "webhook_url": ""},
        "ntfy": {
            "enabled": False,
            "server_url": "https://ntfy.sh",
            "topic": "",
            "token": "",
        },
        "webhook": {"enabled": False, "url": "", "auth_header": ""},
        "termux_local": {"enabled": True},
    }


def merge_channel_config(
    base: dict[str, Any] | None = None,
    secrets: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Merge policy channel flags with secrets/env values into full channel configs."""
    merged = default_channels()
    base_source = base.get("channels") if isinstance(base, dict) and isinstance(base.get("channels"), dict) else base
    secret_source = secrets if isinstance(secrets, dict) else {}
    for name in CHANNEL_NAMES:
        base_item = base_source.get(name) if isinstance(base_source, dict) else None
        secret_item = secret_source.get(name) if isinstance(secret_source, dict) else None
        if isinstance(base_item, dict):
            for key, value in base_item.items():
                merged[name][key] = value
        if isinstance(secret_item, dict):
            for key, value in secret_item.items():
                if value is not None and value != "":
                    merged[name][key] = value
        if secrets is not None and isinstance(secret_source, dict):
            # Allow flat secret dictionaries as a convenience in tests.
            pass
    return merged


def _mask_value(value: Any, *, visible: int = 4) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    if len(text) <= visible:
        return "***"
    return "***" + text[-visible:]


def redact_channels(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Return a safe public view of every notification channel (never secrets)."""
    source = config or {}
    if not isinstance(source, dict):
        source = {}
    if isinstance(source.get("channels"), dict):
        if isinstance(source.get("secrets"), dict):
            source = merge_channel_config(source["channels"], source["secrets"])
        else:
            source = source["channels"]
    view: dict[str, dict[str, Any]] = {}
    for name in CHANNEL_NAMES:
        item = source.get(name) if isinstance(source, dict) else None
        if not isinstance(item, dict):
            item = {}
        enabled = bool(item.get("enabled", name == "termux_local"))
        masked_target = ""
        configured = False
        if name == "telegram":
            bot_token = str(item.get("bot_token") or "").strip()
            chat_id = str(item.get("chat_id") or "").strip()
            configured = bool(bot_token and chat_id)
            if chat_id:
                masked_target = f"chat:{_mask_value(chat_id)}"
            elif bot_token:
                masked_target = "bot:***"
        elif name == "discord":
            webhook_url = str(item.get("webhook_url") or "").strip()
            configured = bool(webhook_url)
            masked_target = _mask_value(webhook_url) if webhook_url else ""
        elif name == "ntfy":
            server_url = str(item.get("server_url") or "https://ntfy.sh").strip().rstrip("/")
            topic = str(item.get("topic") or "").strip()
            configured = bool(topic)
            if topic:
                masked_target = _mask_value(f"{server_url}/{topic}")
            elif server_url:
                masked_target = _mask_value(server_url)
        elif name == "webhook":
            url = str(item.get("url") or "").strip()
            configured = bool(url)
            masked_target = _mask_value(url) if url else ""
        elif name == "termux_local":
            configured = True
            masked_target = "local"
        view[name] = {
            "enabled": enabled,
            "configured": configured,
            "masked_target": masked_target,
        }
    return view


class Notifier:
    """Dispatches Battery Guard alerts across configured channels."""

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        client_factory: Callable[[], Any] | None = None,
        command_runner: Callable[..., Any] | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.config = merge_channel_config(config)
        self._client_factory = client_factory
        self._command_runner = command_runner
        self.now_fn = now_fn

    def _http_channels(self) -> list[str]:
        enabled: list[str] = []
        for name in ("telegram", "discord", "ntfy", "webhook"):
            cfg = self.config.get(name, {})
            if not cfg.get("enabled"):
                continue
            if name == "telegram" and cfg.get("bot_token") and cfg.get("chat_id"):
                enabled.append(name)
            elif name == "discord" and cfg.get("webhook_url"):
                enabled.append(name)
            elif name == "ntfy" and cfg.get("topic"):
                enabled.append(name)
            elif name == "webhook" and cfg.get("url"):
                enabled.append(name)
        return enabled

    def _build_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(timeout=5.0, follow_redirects=False)

    async def _close_client(self, client: Any) -> None:
        close = getattr(client, "aclose", None)
        if callable(close):
            try:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # noqa: BLE001
                pass

    async def _post(
        self,
        client: Any,
        channel: str,
        url: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        try:
            response = await client.post(url, **kwargs)
            status = int(getattr(response, "status_code", 0))
            sent = 200 <= status < 300
            return {"enabled": True, "sent": sent, "detail": f"http_{status}" if status else "no_status"}
        except Exception as exc:  # noqa: BLE001 - sanitized, never include URL/token
            return {"enabled": True, "sent": False, "detail": exc.__class__.__name__}

    async def _run_termux(
        self,
        title: str,
        message: str,
    ) -> dict[str, Any]:
        cmd = [
            "termux-notification",
            "--id",
            "homelab-battery-guard",
            "--priority",
            "high",
            "--title",
            title,
            "--content",
            message,
        ]
        runner = self._command_runner or subprocess.run
        try:
            try:
                result = runner(cmd, timeout=3.0)
            except TypeError:
                result = runner(cmd)
            if asyncio.iscoroutine(result):
                result = await result
            returncode = getattr(result, "returncode", 0)
            if returncode is None:
                returncode = 0
            return {
                "enabled": True,
                "sent": returncode == 0,
                "detail": "sent" if returncode == 0 else f"exit_{returncode}",
            }
        except Exception:  # noqa: BLE001 - graceful no-op off-Android
            return {"enabled": True, "sent": False, "detail": "unavailable"}

    async def notify(
        self,
        message: str,
        *,
        event: str = "battery_guard",
        tier: str | None = None,
        battery_percent: float | None = None,
        timestamp_utc: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        timestamp = timestamp_utc or utc_iso(self.now_fn())
        alert_title = title or "Battery Guard"
        results: dict[str, dict[str, Any]] = {}

        http_targets = self._http_channels()
        for name in ("telegram", "discord", "ntfy", "webhook", "termux_local"):
            if name != "termux_local" and name not in http_targets:
                results[name] = {
                    "enabled": bool(self.config.get(name, {}).get("enabled", False)),
                    "sent": False,
                    "detail": "disabled_or_unconfigured",
                }

        if http_targets:
            client = self._build_client()
            try:
                if "telegram" in http_targets:
                    cfg = self.config["telegram"]
                    url = f"https://api.telegram.org/bot{cfg['bot_token']}/sendMessage"
                    results["telegram"] = await self._post(
                        client,
                        "telegram",
                        url,
                        json={"chat_id": cfg["chat_id"], "text": message},
                    )
                if "discord" in http_targets:
                    results["discord"] = await self._post(
                        client,
                        "discord",
                        str(self.config["discord"]["webhook_url"]),
                        json={"content": message},
                    )
                if "ntfy" in http_targets:
                    cfg = self.config["ntfy"]
                    server = str(cfg.get("server_url") or "https://ntfy.sh").rstrip("/")
                    topic = str(cfg["topic"])
                    headers: dict[str, str] = {}
                    token = str(cfg.get("token") or "").strip()
                    if token:
                        headers["Authorization"] = f"Bearer {token}"
                    results["ntfy"] = await self._post(
                        client,
                        "ntfy",
                        f"{server}/{topic}",
                        content=message.encode("utf-8"),
                        headers=headers or None,
                    )
                if "webhook" in http_targets:
                    cfg = self.config["webhook"]
                    payload = {
                        "event": event,
                        "tier": tier,
                        "battery_percent": battery_percent,
                        "message": message,
                        "timestamp_utc": timestamp,
                    }
                    headers = {}
                    auth_header = str(cfg.get("auth_header") or "").strip()
                    if auth_header:
                        headers["Authorization"] = auth_header
                    results["webhook"] = await self._post(
                        client,
                        "webhook",
                        str(cfg["url"]),
                        json=payload,
                        headers=headers or None,
                    )
            finally:
                await self._close_client(client)

        if self.config.get("termux_local", {}).get("enabled", True):
            results["termux_local"] = await self._run_termux(alert_title, message)
        else:
            results["termux_local"] = {
                "enabled": False,
                "sent": False,
                "detail": "disabled",
            }
        return results

    async def dispatch(self, message: str, **kwargs: Any) -> dict[str, Any]:
        return await self.notify(message, **kwargs)

    async def send(self, message: str, **kwargs: Any) -> dict[str, Any]:
        return await self.notify(message, **kwargs)


# Friendly aliases for callers/tests using alternate names.
NotificationDispatcher = Notifier


def redact_channels_json(config: dict[str, Any] | None) -> str:
    return json.dumps(redact_channels(config), sort_keys=True)
