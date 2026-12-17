"""Tracked client versions, local overrides and GitHub sync service."""
from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

import httpx

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows uses msvcrt.
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX uses fcntl.
    msvcrt = None

from .updates import REPOSITORY, REPOSITORY_URL

SCHEMA = 1
BRANCH = "main"
REMOTE_URL = f"https://raw.githubusercontent.com/{REPOSITORY}/{BRANCH}/client_versions.json"
CHECK_INTERVAL = 6 * 3600
REQUEST_TIMEOUT = 15
MAX_CONFIG_BYTES = 64 * 1024
VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+)+\Z")
DEFAULT_PATH = Path(__file__).resolve().parents[1] / "client_versions.json"
OVERRIDE_FILENAME = "client_versions.local.json"
LOCK_FILENAME = ".client-version-override.lock"

CLIENT_FIELDS = {
    "cn-cli": ("cli_version",),
    "intl-cli": ("cli_version",),
    "cn-work": ("client_version", "cli_version"),
    "intl-work": ("client_version", "cli_version"),
}
CLIENT_IDS = tuple(CLIENT_FIELDS)


class ClientVersionError(ValueError):
    """A user-facing client version configuration or sync failure."""


def _json_pairs(items):
    value = {}
    for key, item in items:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = item
    return value


def _reject_constant(_):
    raise ValueError("invalid constant")


def _validate_version(value, client_id, field, label):
    if (not isinstance(value, str) or len(value) > 64
            or not VERSION_RE.fullmatch(value)):
        raise ClientVersionError(f"{label}中客户端 {client_id} 的 {field} 版本号格式无效")


def validate_config(payload, *, partial=False, label="客户端版本配置"):
    """Validate a strict version config; partial overrides may omit clients and fields."""
    if not isinstance(payload, dict):
        raise ClientVersionError(f"{label}必须是 JSON 对象")
    unknown = set(payload) - {"schema", "clients"}
    if unknown:
        raise ClientVersionError(f"{label}包含未知字段")
    schema = payload.get("schema")
    if type(schema) is not int or schema != SCHEMA:
        raise ClientVersionError(f"{label}的 schema 必须为 {SCHEMA}")
    clients = payload.get("clients")
    if not isinstance(clients, dict):
        raise ClientVersionError(f"{label}缺少 clients 对象")
    unknown_clients = set(clients) - set(CLIENT_IDS)
    if unknown_clients:
        raise ClientVersionError(f"{label}包含未知客户端")
    if not partial:
        missing_clients = [client for client in CLIENT_IDS if client not in clients]
        if missing_clients:
            raise ClientVersionError(f"{label}缺少客户端 {', '.join(missing_clients)}")
    normalized = {"schema": SCHEMA, "clients": {}}
    for client_id in CLIENT_IDS:
        if client_id not in clients:
            continue
        fields = clients[client_id]
        if not isinstance(fields, dict):
            raise ClientVersionError(f"{label}中客户端 {client_id} 必须是 JSON 对象")
        allowed = CLIENT_FIELDS[client_id]
        unknown_fields = set(fields) - set(allowed)
        if unknown_fields:
            raise ClientVersionError(f"{label}中客户端 {client_id} 包含未知字段")
        if partial and not fields:
            raise ClientVersionError(f"{label}中客户端 {client_id} 缺少版本字段")
        if not partial:
            for field in allowed:
                if field not in fields:
                    raise ClientVersionError(f"{label}中客户端 {client_id} 缺少 {field}")
        normalized["clients"][client_id] = {}
        for field in allowed:
            if field in fields:
                _validate_version(fields[field], client_id, field, label)
                normalized["clients"][client_id][field] = fields[field]
    return normalized


def parse_config_bytes(raw, *, partial=False, label="客户端版本配置"):
    if len(raw) > MAX_CONFIG_BYTES:
        raise ClientVersionError(f"{label}超过大小限制")
    try:
        text = bytes(raw).decode("utf-8")
        payload = json.loads(text, object_pairs_hook=_json_pairs, parse_constant=_reject_constant)
    except (UnicodeError, ValueError, RecursionError):
        raise ClientVersionError(f"{label}不是有效 JSON") from None
    return validate_config(payload, partial=partial, label=label)


def read_config_file(path, *, partial=False, label="客户端版本配置"):
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        raise ClientVersionError(f"无法读取{label}") from None
    return parse_config_bytes(raw, partial=partial, label=label)


def load_defaults(path=None):
    """Read and validate the tracked defaults without consulting any override."""
    return read_config_file(path or DEFAULT_PATH, partial=False, label="内置客户端版本配置")


@contextlib.contextmanager
def _override_file_lock(path):
    if path is None:
        yield
        return
    lock_path = Path(path).parent / LOCK_FILENAME
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+b")
    except OSError:
        raise ClientVersionError("无法锁定本地客户端版本覆盖配置") from None
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:  # pragma: no cover - Windows.
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - Windows.
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            handle.close()


def _merge(defaults, override):
    merged = copy.deepcopy(defaults)
    for client_id, fields in override["clients"].items():
        merged["clients"][client_id].update(fields)
    return merged


def _segment(value):
    if not isinstance(value, str):
        value = "" if value is None else str(value)
    match = re.match(r"([0-9]+)(.*)\Z", value)
    if match is None:
        return 0, value
    return int(match.group(1)), match.group(2)


def compare_versions(left, right):
    """Compare dotted versions numerically; malformed segments never raise."""
    if not isinstance(left, str):
        left = "" if left is None else str(left)
    if not isinstance(right, str):
        right = "" if right is None else str(right)
    a = [_segment(part) for part in left.split(".")]
    b = [_segment(part) for part in right.split(".")]
    for index in range(max(len(a), len(b))):
        x = a[index] if index < len(a) else (0, "")
        y = b[index] if index < len(b) else (0, "")
        if x != y:
            return -1 if x < y else 1
    return 0


def _versions_text(client_id, fields):
    if client_id.endswith("-cli"):
        return fields["cli_version"]
    return f"{fields['client_version']}:{fields['cli_version']}"


class ClientVersionStore:
    """Effective versions from tracked defaults plus an optional local override file."""

    def __init__(self, defaults_path=None, override_path=None):
        self.defaults_path = Path(defaults_path) if defaults_path is not None else DEFAULT_PATH
        self.override_path = Path(override_path) if override_path is not None else None
        self._lock = threading.RLock()
        self._defaults = read_config_file(self.defaults_path, partial=False,
                                          label="内置客户端版本配置")
        self._override = {"schema": SCHEMA, "clients": {}}
        self._effective = copy.deepcopy(self._defaults)
        self._override_error = None
        self._override_raw = None
        self._override_loaded = False
        if self.override_path is not None:
            self._load_override()

    def _reset_override_locked(self, *, error=None, raw=None):
        self._override = {"schema": SCHEMA, "clients": {}}
        self._effective = copy.deepcopy(self._defaults)
        self._override_error = error
        self._override_raw = raw
        self._override_loaded = raw is not None

    def _refresh_override_locked(self, *, force=False):
        if self.override_path is None:
            if not self._override_loaded:
                self._reset_override_locked()
                self._override_loaded = True
            return
        try:
            with self.override_path.open("rb") as handle:
                raw = handle.read(MAX_CONFIG_BYTES + 1)
        except FileNotFoundError:
            if not self._override_loaded or self._override_raw is not None:
                self._reset_override_locked()
            self._override_loaded = True
            return
        except OSError:
            self._reset_override_locked(error="无法读取本地客户端版本覆盖配置", raw=None)
            self._override_loaded = False
            return
        if not force and self._override_loaded and raw == self._override_raw:
            return
        self._override_loaded = True
        self._override_raw = raw
        try:
            override = parse_config_bytes(raw, partial=True, label="本地客户端版本覆盖配置")
        except ClientVersionError as error:
            self._override = {"schema": SCHEMA, "clients": {}}
            self._effective = copy.deepcopy(self._defaults)
            self._override_error = str(error)
            return
        self._override = override
        self._effective = _merge(self._defaults, override)
        self._override_error = None

    def _load_override(self):
        with self._lock:
            self._refresh_override_locked(force=True)

    @property
    def override_error(self):
        with self._lock:
            self._refresh_override_locked()
            return self._override_error

    def defaults(self):
        with self._lock:
            return copy.deepcopy(self._defaults)

    def effective(self):
        with self._lock:
            self._refresh_override_locked()
            return copy.deepcopy(self._effective)

    def effective_for_profile(self, profile):
        with self._lock:
            self._refresh_override_locked()
            fields = self._effective["clients"].get(profile)
            if fields is None:
                raise ValueError("Unknown credential profile")
            return dict(fields)

    def update_client(self, client_id, fields):
        """Replace one client's fields in the local override, preserving other clients."""
        if client_id not in CLIENT_FIELDS:
            raise ClientVersionError("未知客户端")
        if not isinstance(fields, dict):
            raise ClientVersionError("客户端版本字段无效")
        allowed = set(CLIENT_FIELDS[client_id])
        if set(fields) != allowed:
            raise ClientVersionError(f"客户端 {client_id} 的版本字段不完整")
        candidate = {"schema": SCHEMA, "clients": {client_id: dict(fields)}}
        validate_config(candidate, partial=True, label="客户端版本配置")
        with self._lock:
            if self.override_path is None:
                raise ClientVersionError("未配置本地客户端版本覆盖路径")
            with _override_file_lock(self.override_path):
                self._refresh_override_locked(force=True)
                if self._override_error is not None:
                    raise ClientVersionError("本地客户端版本覆盖配置无效，请修复或删除后重试")
                merged_override = copy.deepcopy(self._override)
                merged_override["clients"][client_id] = dict(fields)
                validated = validate_config(merged_override, partial=True,
                                            label="客户端版本覆盖配置")
                content = self._write_override(validated)
                self._override = validated
                self._override_raw = content
                self._override_loaded = True
                self._effective = _merge(self._defaults, validated)
                self._override_error = None
                return dict(self._effective["clients"][client_id])

    def _write_override(self, payload):
        path = self.override_path
        temp_path = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            content = json.dumps(payload, ensure_ascii=True, indent=2) + "\n"
            fd, temp_path = tempfile.mkstemp(prefix=".client_versions.", suffix=".tmp",
                                             dir=str(path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(temp_path, 0o600)
            except OSError:
                pass
            os.replace(temp_path, path)
            temp_path = None
            written = content.encode("utf-8")
            try:
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                pass
        except OSError:
            if temp_path is not None:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
            raise ClientVersionError("无法写入本地客户端版本覆盖配置") from None
        return written


_store_lock = threading.RLock()
_store = None


def configure(*, defaults_path=None, override_path=None):
    """Install the process-wide store used by client_profiles."""
    global _store
    store = ClientVersionStore(defaults_path=defaults_path, override_path=override_path)
    with _store_lock:
        _store = store
    return store


def current_store():
    global _store
    with _store_lock:
        if _store is None:
            _store = ClientVersionStore()
        return _store


def effective_for_profile(profile):
    return current_store().effective_for_profile(profile)


class ClientVersionSync:
    """Fetch the main-branch version config, compare clients and apply one client."""

    def __init__(self, config=None, *, store=None, transport=None, remote_url=REMOTE_URL,
                 clock=time.time, interval=CHECK_INTERVAL, version=""):
        self.config = config if isinstance(config, dict) else {}
        self.store = store or current_store()
        self.remote_url = remote_url
        self._transport = transport
        self._clock = clock
        self._interval = interval
        self._version = version
        self._lock = threading.RLock()
        self._check_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._remote = None
        self._checked_at = None
        self._error = None

    def _client(self):
        headers = {"User-Agent": f"codebuddy2api/{self._version or 'client-versions'}",
                   "Accept": "application/json"}
        return httpx.Client(transport=self._transport, timeout=REQUEST_TIMEOUT,
                            follow_redirects=True, headers=headers)

    def _fetch_url(self, url):
        try:
            with self._client() as client, client.stream("GET", url) as response:
                response.raise_for_status()
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_CONFIG_BYTES:
                        raise ClientVersionError("远程客户端版本配置超过大小限制")
        except httpx.HTTPStatusError as failure:
            code = failure.response.status_code
            raise ClientVersionError(f"检查客户端版本失败（HTTP {code}）") from None
        except httpx.HTTPError:
            raise ClientVersionError("无法连接 GitHub，请检查网络或代理设置（HTTPS_PROXY）") from None
        return parse_config_bytes(data, partial=False, label="远程客户端版本配置")

    def _fetch(self):
        mirror = str(self.config.get("update_mirror") or "").strip()
        if mirror and not mirror.endswith("/"):
            mirror += "/"
        candidates = [f"{mirror}{self.remote_url}"] if mirror else []
        candidates.append(self.remote_url)
        last_error = None
        for url in candidates:
            try:
                return self._fetch_url(url)
            except ClientVersionError as error:
                last_error = error
        raise last_error or ClientVersionError("检查客户端版本失败")

    def _record_fetch_error(self, message):
        with self._lock:
            self._error = message
        return None, message

    def _fetch_snapshot(self):
        """Fetch one remote snapshot, update shared state and return (remote, error)."""
        try:
            remote = self._fetch()
        except ClientVersionError as error:
            return self._record_fetch_error(str(error))
        except Exception:
            return self._record_fetch_error("检查客户端版本失败")
        now = self._clock()
        with self._lock:
            self._remote = remote
            self._checked_at = now
            self._error = None
        return copy.deepcopy(remote), None

    def check(self, force=False):
        """Refresh from GitHub when stale or forced; failures keep the last snapshot."""
        with self._check_lock:
            now = self._clock()
            with self._lock:
                checked_at = self._checked_at
            if not force and checked_at is not None and now - checked_at < self._interval:
                return self.view()
            self._fetch_snapshot()
        return self.view()

    def check_loop(self):
        while True:
            try:
                self.check()
            except Exception:
                with self._lock:
                    self._error = "检查客户端版本失败"
            time.sleep(self._interval)

    def view(self):
        with self._lock:
            remote = copy.deepcopy(self._remote)
            checked_at = self._checked_at
            error = self._error
        local = self.store.effective()
        defaults = self.store.defaults()
        rows = []
        any_update = False
        for client_id in CLIENT_IDS:
            local_fields = dict(local["clients"][client_id])
            default_fields = dict(defaults["clients"][client_id])
            remote_fields = (dict(remote["clients"][client_id])
                             if remote is not None and client_id in remote["clients"] else None)
            update_available = False
            different = False
            if remote_fields is not None:
                for field in CLIENT_FIELDS[client_id]:
                    remote_value = remote_fields[field]
                    local_value = local_fields[field]
                    if remote_value != local_value:
                        different = True
                    if compare_versions(remote_value, local_value) > 0:
                        update_available = True
            status = ("unchecked" if remote_fields is None else
                      "update" if update_available else "different" if different else "current")
            any_update = any_update or update_available
            rows.append({
                "id": client_id,
                "local": local_fields,
                "defaults": default_fields,
                "remote": remote_fields,
                "update_available": update_available,
                "different": different,
                "status": status,
            })
        return {
            "repository": REPOSITORY_URL,
            "source": self.remote_url,
            "branch": BRANCH,
            "checked_at": checked_at,
            "error": error,
            "local_error": self.store.override_error,
            "update_available": any_update,
            "clients": rows,
        }

    def _refresh_profile_catalogs(self, client_id):
        pool = self.config.get("cred_pool")
        if pool is None:
            return
        lock = getattr(pool, "_lock", None)
        acquired = False
        if lock is not None and callable(getattr(lock, "acquire", None)) \
                and callable(getattr(lock, "release", None)):
            lock.acquire()
            acquired = True
        targets = []
        matched = False
        try:
            entries = getattr(pool, "_entries", None)
            if not isinstance(entries, (list, tuple)):
                source = getattr(pool, "entries", None)
                if callable(source):
                    source = source()
                entries = source if isinstance(source, (list, tuple)) else []
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("profile") != client_id:
                    continue
                matched = True
                entry["catalog_dirty"] = True
                cid = entry.get("id")
                if cid is not None:
                    targets.append(cid)
        finally:
            if acquired:
                lock.release()
        if not matched:
            return
        queue = getattr(pool, "_queue_sync", None)
        if callable(queue):
            for cid in targets:
                try:
                    queue(cid)
                except Exception:
                    continue
        event = getattr(pool, "_sync_event", None)
        if event is not None and callable(getattr(event, "set", None)):
            try:
                event.set()
            except Exception:
                pass

    def _apply_client(self, client_id, fields):
        """Write one client's fields, refresh its catalogs and return audit details."""
        before = self.store.effective_for_profile(client_id)
        applied = self.store.update_client(client_id, fields)
        self._refresh_profile_catalogs(client_id)
        return {
            "client": client_id,
            "from": _versions_text(client_id, before),
            "to": _versions_text(client_id, applied),
        }

    def sync(self, client_id):
        """Fetch the latest remote config and apply only the requested client atomically."""
        if not isinstance(client_id, str) or client_id not in CLIENT_FIELDS:
            raise ClientVersionError("未知客户端")
        with self._sync_lock:
            remote, error = self._fetch_snapshot()
            if error:
                raise ClientVersionError(error)
            if remote is None:
                raise ClientVersionError("尚未获取远程客户端版本配置")
            target = dict(remote["clients"][client_id])
            details = self._apply_client(client_id, target)
            audit = self.config.get("audit_store")
            if audit is not None and hasattr(audit, "event"):
                try:
                    audit.event("admin", "client_versions.synced", details)
                except Exception:
                    pass
            return self.view()

    def update(self, client_id, fields):
        """Apply manually supplied versions to one client without fetching GitHub."""
        if not isinstance(client_id, str) or client_id not in CLIENT_FIELDS:
            raise ClientVersionError("未知客户端")
        if not isinstance(fields, dict):
            raise ClientVersionError("客户端版本字段无效")
        with self._sync_lock:
            details = self._apply_client(client_id, fields)
            audit = self.config.get("audit_store")
            if audit is not None and hasattr(audit, "event"):
                try:
                    audit.event("admin", "client_versions.updated", details)
                except Exception:
                    pass
            return self.view()
