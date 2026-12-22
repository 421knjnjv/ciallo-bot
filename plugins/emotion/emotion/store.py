"""Atomic local persistence with HMAC pseudonyms and bounded retention."""

import copy
import hashlib
import hmac
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Dict, Optional, Tuple

from .config import (
    ATOMIC_FILE_MODE,
    FAMILIARITY_WINDOW_DAYS,
    HMAC_SECRET,
    MAX_STATE_FILE_BYTES,
    RECENT_TTL_MS,
    RELATION_IDLE_DAYS,
    REPLAY_TTL_DAYS,
    SCHEMA_VERSION,
)
from .schemas import canonical_json


class StoreError(Exception):
    pass


def pseudonym(channel: str, user: str, secret: bytes = HMAC_SECRET) -> str:
    material = (str(channel) + "\x00" + str(user)).encode("utf-8")
    return hmac.new(secret, material, hashlib.sha256).hexdigest()[:32]


def _migrate(value: Dict[str, Any]) -> Dict[str, Any]:
    data = copy.deepcopy(dict(value))
    schema = int(data.get("schema", 0) or 0)
    if schema <= 0:
        # v0 snapshots were one-channel dictionaries with top-level axes.
        channel = str(data.get("channel", "default"))
        state = {
            "channel": channel,
            "private": bool(data.get("private", False)),
            "S": float(data.get("S", 0.20)),
            "W": float(data.get("W", 0.45)),
            "J": float(data.get("J", 0.45)),
            "last_at": float(data.get("clock", 0.0) or 0.0),
            "last_msg_at": float(data.get("clock", 0.0) or 0.0),
            "gap_samples": [],
            "gap_median": float(data.get("gap_median", 300.0)),
            "protect_until": float(data.get("protect_until", 0.0)),
            "recent": list(data.get("recent", [])),
            "repair": None,
        }
        data = {
            "schema": SCHEMA_VERSION,
            "saved_at": float(data.get("saved_at", 0.0) or 0.0),
            "clock": float(data.get("clock", 0.0) or 0.0),
            "p": float(data.get("p", 0.0) or 0.0),
            "counters": dict(data.get("counters", {})),
            "states": {channel: state},
            "relations": dict(data.get("relations", {})),
            "history": list(data.get("history", [])),
            "group_closed": list(data.get("group_closed", [])),
        }
    if int(data.get("schema", 0)) < SCHEMA_VERSION:
        data["schema"] = SCHEMA_VERSION
    data.setdefault("saved_at", 0.0)
    data.setdefault("clock", 0.0)
    data.setdefault("p", 0.0)
    data.setdefault("counters", {})
    data.setdefault("states", {})
    data.setdefault("relations", {})
    data.setdefault("history", [])
    data.setdefault("group_closed", [])
    return data


def prune_snapshot(data: Dict[str, Any], now_ms: float) -> Dict[str, Any]:
    result = copy.deepcopy(data)
    relation_cutoff = float(now_ms) - RELATION_IDLE_DAYS * 24 * 60 * 60 * 1000
    relations = result.get("relations", {})
    for pid in list(relations):
        try:
            if float(relations[pid].get("last_seen", 0.0)) < relation_cutoff:
                del relations[pid]
        except (TypeError, ValueError):
            del relations[pid]
    recent_cutoff = float(now_ms) - RECENT_TTL_MS
    for state in result.get("states", {}).values():
        recent = []
        for item in state.get("recent", []):
            try:
                if float(item.get("at", 0.0)) >= recent_cutoff:
                    recent.append(item)
            except (TypeError, ValueError):
                continue
        state["recent"] = recent[-32:]
    replay_cutoff = float(now_ms) - REPLAY_TTL_DAYS * 24 * 60 * 60 * 1000
    history = []
    for item in result.get("history", []):
        try:
            if float(item.get("at", 0.0)) >= replay_cutoff:
                history.append(item)
        except (TypeError, ValueError):
            continue
    result["history"] = history
    return result


class Store:
    def __init__(
        self,
        path: Optional[str] = None,
        *,
        secret: bytes = HMAC_SECRET,
        ttl_seconds: Optional[float] = REPLAY_TTL_DAYS * 24 * 60 * 60,
        max_bytes: int = MAX_STATE_FILE_BYTES,
    ) -> None:
        self.path = Path(path) if path else None
        self.secret = secret
        self.ttl_seconds = ttl_seconds
        self.max_bytes = int(max_bytes)
        self.last_error: Optional[str] = None

    def pseudonym(self, channel: str, user: str) -> str:
        return pseudonym(channel, user, self.secret)

    def save(self, snapshot: Dict[str, Any]) -> bool:
        if self.path is None:
            return True
        payload = canonical_json(snapshot).encode("utf-8")
        if len(payload) > self.max_bytes:
            self.last_error = "state_too_large"
            return False

        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix="." + self.path.name + ".", suffix=".tmp", dir=str(parent)
        )
        try:
            try:
                os.fchmod(fd, ATOMIC_FILE_MODE)
            except AttributeError:
                os.chmod(temp_name, ATOMIC_FILE_MODE)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, str(self.path))
            os.chmod(str(self.path), ATOMIC_FILE_MODE)
        except Exception as exc:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            self.last_error = str(exc)
            return False
        self.last_error = None
        return True

    def load(self, now_ms: Optional[float] = None) -> Optional[Dict[str, Any]]:
        if self.path is None or not self.path.exists():
            return None
        try:
            stat = self.path.stat()
            if now_ms is not None and self.ttl_seconds is not None:
                file_ms = stat.st_mtime * 1000.0
                if float(now_ms) - file_ms > float(self.ttl_seconds) * 1000.0:
                    self.last_error = "expired"
                    return None
            if stat.st_size > self.max_bytes:
                self.last_error = "state_too_large"
                return None
            raw = self.path.read_text(encoding="utf-8")
            value = json.loads(raw)
            if not isinstance(value, dict):
                self.last_error = "not_an_object"
                return None
            data = _migrate(value)
            if now_ms is not None:
                data = prune_snapshot(data, now_ms)
            self.last_error = None
            return data
        except Exception as exc:
            self.last_error = str(exc)
            return None

    def delete(self) -> bool:
        if self.path is None:
            return True
        try:
            if self.path.exists():
                self.path.unlink()
            return True
        except OSError as exc:
            self.last_error = str(exc)
            return False

    def forget(
        self, snapshot: Dict[str, Any], channel: str, user: str
    ) -> Dict[str, Any]:
        pid = self.pseudonym(channel, user)
        result = copy.deepcopy(snapshot)
        result.get("relations", {}).pop(pid, None)
        for state in result.get("states", {}).values():
            state["recent"] = [
                item
                for item in state.get("recent", [])
                if item.get("author") != pid
            ]
            repair = state.get("repair")
            if repair and repair.get("author") == pid:
                state["repair"] = None
        result["history"] = [
            item
            for item in result.get("history", [])
            if item.get("user_pid") != pid
        ]
        return result

