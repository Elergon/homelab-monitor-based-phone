"""Portable Snapshot builder, manifest/SHA-256 hashing, listing, and retention pruning."""

from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import sqlite3
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DATA_JSON_FILES = ("registry.json", "dashboard_prefs.json", "display_state.json")
EXTERNAL_STATE_LABELS = ("home_agent_state", "personal_agent_state", "paperclip_state")


def utc_iso(epoch: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | os.PathLike[str]) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_excluded_secret_name(name: str) -> bool:
    """Strict secrets hygiene: never archive plaintext env files, keys, or APKs."""
    value = str(name or "")
    if not value:
        return False
    lowered = value.lower()
    if lowered == ".env" or lowered.startswith(".env."):
        return True
    if lowered.endswith(".key") or lowered.endswith(".pem") or lowered.endswith(".apk"):
        return True
    if lowered.startswith("id_rsa") or lowered.startswith("id_ed25519"):
        return True
    return False


def is_excluded_secret_path(relative_path: str | os.PathLike[str]) -> bool:
    path = Path(relative_path)
    return any(is_excluded_secret_name(part) for part in path.parts)


def _sqlite_backup_bytes(src_path: Path) -> bytes:
    """Use SQLite online backup API so active WAL databases are copied consistently."""
    with tempfile.TemporaryDirectory(prefix="portable-snapshot-db-") as tmp_dir:
        dest_path = Path(tmp_dir) / "backup.sqlite"
        source = sqlite3.connect(str(src_path))
        try:
            dest = sqlite3.connect(str(dest_path))
            try:
                source.backup(dest)
            finally:
                dest.close()
        finally:
            source.close()
        return dest_path.read_bytes()


def _collect_archive_files(
    *,
    data_dir: Path,
    state_dirs: dict[str, Path | None] | None,
    scope: str,
    include_encrypted_env: bool,
) -> tuple[dict[str, bytes], list[str]]:
    files: dict[str, bytes] = {}
    sections: list[str] = ["dashboard_state"]

    if data_dir.exists() and data_dir.is_dir():
        for db_path in sorted(data_dir.glob("*.db")):
            if not db_path.is_file() or db_path.is_symlink():
                continue
            try:
                files[f"data/{db_path.name}"] = _sqlite_backup_bytes(db_path)
            except (sqlite3.Error, OSError):
                continue
        for json_name in DATA_JSON_FILES:
            candidate = data_dir / json_name
            if candidate.is_file() and not candidate.is_symlink():
                try:
                    files[f"data/{json_name}"] = candidate.read_bytes()
                except OSError:
                    continue

    if scope == "portable_snapshot" and state_dirs:
        for label, directory in state_dirs.items():
            if not directory:
                continue
            root = Path(directory)
            if not root.exists() or not root.is_dir() or root.is_symlink():
                continue
            added = 0
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                current = Path(dirpath)
                dirnames[:] = sorted(d for d in dirnames if not (current / d).is_symlink())
                for filename in sorted(filenames):
                    candidate = current / filename
                    try:
                        if candidate.is_symlink():
                            continue
                        relative = candidate.relative_to(root)
                        if is_excluded_secret_path(relative):
                            continue
                        if not candidate.is_file():
                            continue
                        files[f"{label}/{relative.as_posix()}"] = candidate.read_bytes()
                        added += 1
                    except (OSError, ValueError):
                        continue
            if added > 0:
                sections.append(label)

    # Plaintext env files are always excluded, even when include_encrypted_env=true.
    _ = include_encrypted_env
    return files, sections


def create_portable_snapshot(
    *,
    data_dir: str | os.PathLike[str],
    snapshots_dir: str | os.PathLike[str],
    state_dirs: dict[str, str | os.PathLike[str] | None] | None = None,
    scope: str = "portable_snapshot",
    schedule_id: str | None = None,
    include_encrypted_env: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    if scope not in {"portable_snapshot", "dashboard_state"}:
        raise ValueError(f"Unsupported snapshot scope: {scope}")
    moment = float(time.time() if now is None else now)
    data_path = Path(data_dir)
    snapshots_path = Path(snapshots_dir)
    snapshots_path.mkdir(parents=True, exist_ok=True)
    resolved_snapshots = snapshots_path.resolve()

    normalized_dirs: dict[str, Path | None] = {}
    for label in EXTERNAL_STATE_LABELS:
        raw = (state_dirs or {}).get(label)
        normalized_dirs[label] = Path(raw) if raw else None

    files, sections = _collect_archive_files(
        data_dir=data_path,
        state_dirs=normalized_dirs,
        scope=scope,
        include_encrypted_env=bool(include_encrypted_env),
    )

    file_manifest: list[dict[str, Any]] = []
    total_bytes = 0
    for arcname in sorted(files):
        content = files[arcname]
        total_bytes += len(content)
        file_manifest.append(
            {
                "path": arcname,
                "size_bytes": len(content),
                "sha256": sha256_bytes(content),
            }
        )
    manifest = {
        "version": 1,
        "created_at_utc": utc_iso(moment),
        "created_at_epoch": moment,
        "scope": scope,
        "schedule_id": schedule_id,
        "included_sections": sections,
        "include_encrypted_env": bool(include_encrypted_env),
        "secrets_excluded": True,
        "files": file_manifest,
        "total_files": len(file_manifest),
        "total_bytes": total_bytes,
    }
    manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
    files["manifest.json"] = manifest_bytes

    stamp = datetime.fromtimestamp(moment, tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
    final_path: Path | None = None
    for _ in range(20):
        short_id = secrets.token_hex(3)
        candidate = snapshots_path / f"portable-snapshot-{scope}-v{stamp}-{short_id}.tar.gz"
        if candidate.exists():
            continue
        tmp_path = candidate.with_name(f"{candidate.name}.tmp.{os.getpid()}")
        try:
            with tarfile.open(tmp_path, "w:gz") as archive:
                for arcname in sorted(files):
                    payload = files[arcname]
                    info = tarfile.TarInfo(name=arcname)
                    info.size = len(payload)
                    info.mtime = int(moment)
                    info.mode = 0o600
                    info.type = tarfile.REGTYPE
                    archive.addfile(info, io.BytesIO(payload))
            if not str(tmp_path.resolve()).startswith(str(resolved_snapshots)):
                raise ValueError("snapshot path escapes snapshots directory")
            os.replace(tmp_path, candidate)
            final_path = candidate
            break
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
    if final_path is None:
        raise RuntimeError("Unable to allocate unique snapshot filename")

    archive_sha = sha256_file(final_path)
    size_bytes = final_path.stat().st_size
    return {
        "filename": final_path.name,
        "path": str(final_path),
        "size_bytes": size_bytes,
        "sha256": archive_sha,
        "created_at_utc": manifest["created_at_utc"],
        "created_at_epoch": moment,
        "scope": scope,
        "schedule_id": schedule_id,
        "manifest": manifest,
        "manifest_sections": sections,
    }


def _read_manifest_from_archive(archive_path: Path) -> dict[str, Any] | None:
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            member = archive.getmember("manifest.json")
            extracted = archive.extractfile(member)
            if extracted is None:
                return None
            payload = extracted.read()
            parsed = json.loads(payload.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
    except (tarfile.TarError, KeyError, OSError, ValueError, UnicodeDecodeError):
        return None


def list_staged_snapshots(snapshots_dir: str | os.PathLike[str]) -> list[dict[str, Any]]:
    directory = Path(snapshots_dir)
    if not directory.exists() or not directory.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for archive_path in directory.glob("*.tar.gz"):
        try:
            if not archive_path.is_file() or archive_path.is_symlink():
                continue
            manifest = _read_manifest_from_archive(archive_path)
            if manifest is None:
                continue
            items.append(
                {
                    "filename": archive_path.name,
                    "size_bytes": archive_path.stat().st_size,
                    "sha256": sha256_file(archive_path),
                    "created_at_utc": manifest.get("created_at_utc"),
                    "created_at_epoch": float(manifest.get("created_at_epoch") or 0.0),
                    "scope": manifest.get("scope"),
                    "schedule_id": manifest.get("schedule_id"),
                    "manifest_sections": list(manifest.get("included_sections") or []),
                    "file_count": int(manifest.get("total_files") or len(manifest.get("files") or [])),
                    "total_bytes": int(manifest.get("total_bytes") or 0),
                }
            )
        except OSError:
            continue
    items.sort(key=lambda item: (item["created_at_epoch"], item["filename"]), reverse=True)
    return items


def prune_snapshots(
    snapshots_dir: str | os.PathLike[str],
    *,
    scope: str | None = None,
    schedule_id: str | None = None,
    retention_count: int,
) -> list[str]:
    """Prune oldest snapshots beyond retention_count (per schedule/scope)."""
    directory = Path(snapshots_dir)
    if not directory.exists():
        return []
    base = directory.resolve()
    keep = max(0, int(retention_count))
    candidates = []
    for item in list_staged_snapshots(directory):
        if scope is not None and item.get("scope") != scope:
            continue
        if schedule_id is not None and item.get("schedule_id") != schedule_id:
            continue
        candidates.append(item)
    # Oldest first.
    candidates.sort(key=lambda item: (item["created_at_epoch"], item["filename"]))
    excess = len(candidates) - keep
    pruned: list[str] = []
    if excess <= 0:
        return pruned
    for item in candidates[:excess]:
        path = directory / item["filename"]
        try:
            resolved = path.resolve()
            if not str(resolved).startswith(str(base)):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            path.unlink()
            pruned.append(item["filename"])
        except OSError:
            continue
    return pruned
