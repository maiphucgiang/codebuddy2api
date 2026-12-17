"""Reusable WorkBuddy Miora media capability, upload and task API helpers."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import ipaddress
import json
import re
import socket
import time
from urllib.parse import quote, urljoin, urlsplit

import httpcore
import httpx

from . import media_generation, web_fetch
from .site_routing import PROFILE_ENDPOINTS, profile_for_headers

MIORA_PREFIX = "/miora/v1"
CAPABILITIES_PATH = MIORA_PREFIX + "/capabilities"
UPLOADS_PATH = MIORA_PREFIX + "/uploads"
TASKS_PATH = MIORA_PREFIX + "/tasks"
TASKS_BATCH_GET_PATH = MIORA_PREFIX + "/tasks/batch-get"

CAPABILITIES_TTL = 60.0
CAPABILITIES_FAILURE_TTL = 20.0
CAPABILITIES_TIMEOUT = 20.0
CAPABILITIES_LISTING_TIMEOUT = 5.0
CAPABILITIES_LEGACY_TIMEOUT = 3.0
UPLOAD_TIMEOUT = 120.0
INPUT_DOWNLOAD_TIMEOUT = 60.0
DNS_TIMEOUT = 2.5
MAX_REFERENCE_CHARS = media_generation.MAX_IMAGE_REF_CHARS
MAX_INPUT_BYTES = {"image": 30 * 1024 * 1024, "video": 300 * 1024 * 1024, "audio": 50 * 1024 * 1024}

ALLOWED_FORMATS = {
    "image": frozenset({"png", "jpeg", "webp"}),
    "video": frozenset({"mp4", "mov"}),
    "audio": frozenset({"mp3", "wav"}),
}
MIME_BY_FORMAT = {
    "png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp",
    "mp4": "video/mp4", "mov": "video/quicktime",
    "mp3": "audio/mpeg", "wav": "audio/wav",
}
FORMAT_BY_MIME = {mime: fmt for fmt, mime in MIME_BY_FORMAT.items()}
_MIME_ALIASES = {
    "image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg", "image/x-png": "image/png",
    "audio/mp3": "audio/mpeg", "audio/x-mpeg": "audio/mpeg", "audio/mpeg3": "audio/mpeg",
    "audio/x-wav": "audio/wav", "audio/wave": "audio/wav", "audio/vnd.wave": "audio/wav",
}
_DATA_URI = re.compile(r"^data:([^;,]+)((?:;[^;,]*)*),(.*)$", re.S | re.I)


class MioraHTTPError(RuntimeError):
    """A Miora endpoint answered with an HTTP or business error."""

    def __init__(self, status: int, raw: bytes = b"", *, code=None, message: str = ""):
        self.status = status
        self.raw = raw
        self.code = code
        self.message = message or f"上游 HTTP {status}"
        super().__init__(self.message)


def url_for_headers(headers: dict, path: str) -> str:
    """Resolve one `/miora/v1` path against the credential's fixed product endpoint."""
    return PROFILE_ENDPOINTS[profile_for_headers(headers)].rstrip("/") + path


def task_cancel_path(task_id: str) -> str:
    return f"{TASKS_PATH}/{quote(str(task_id), safe='')}/cancel"


def cache_key(profile: str, identity: str) -> str:
    return f"{profile}:{identity}"


def parse_capabilities(payload) -> dict:
    """Parse `{code:0,data:{capabilities:[...]}}` into a keyed capability mapping."""
    if not isinstance(payload, dict):
        raise ValueError("能力列表响应必须是 JSON 对象")
    media_generation.check_envelope(payload)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    items = data.get("capabilities")
    if not isinstance(items, list):
        raise ValueError("能力列表响应缺少 capabilities")
    parsed = {}
    for raw in items:
        if not isinstance(raw, dict):
            continue
        key = raw.get("key")
        if not isinstance(key, str) or not key.strip():
            continue
        key = key.strip()
        models = {}
        raw_models = raw.get("models")
        if isinstance(raw_models, list):
            for model in raw_models:
                if not isinstance(model, dict):
                    continue
                model_id = model.get("model_id")
                if not isinstance(model_id, str) or not model_id.strip():
                    continue
                model_id = model_id.strip()
                capabilities = model.get("capabilities")
                models[model_id] = {**model, "model_id": model_id,
                                    "capabilities": dict(capabilities) if isinstance(capabilities, dict) else {}}
        capability = dict(raw)
        capability["models"] = models
        parsed[key] = capability
    return parsed


def cached_capabilities(store, key: str, *, now=None):
    """Return a fresh cached capability mapping, or None when missing or expired."""
    if not isinstance(store, dict):
        return None
    entry = store.get(key)
    if not isinstance(entry, dict):
        return None
    expires = entry.get("expires")
    capabilities = entry.get("capabilities")
    if entry.get("failed") is True:
        return None
    if not isinstance(expires, (int, float)) or expires <= (time.time() if now is None else now):
        return None
    return capabilities if isinstance(capabilities, dict) else None


def cached_capability_failure(store, key: str, *, now=None):
    """Return the cached failure message while a negative-cache entry is fresh."""
    if not isinstance(store, dict):
        return None
    entry = store.get(key)
    if not isinstance(entry, dict) or entry.get("failed") is not True:
        return None
    expires = entry.get("expires")
    if not isinstance(expires, (int, float)) or expires <= (time.time() if now is None else now):
        return None
    message = entry.get("message")
    return message if isinstance(message, str) and message else "能力列表获取失败"


def store_capabilities(store: dict, key: str, capabilities: dict, *, now=None, ttl=None) -> None:
    ttl = CAPABILITIES_TTL if ttl is None else ttl
    store[key] = {"expires": (time.time() if now is None else now) + float(ttl),
                  "capabilities": capabilities}


def store_capability_failure(store: dict, key: str, message: str = "", *, now=None, ttl=None) -> None:
    """Cache one failed capability discovery for a short backoff window."""
    ttl = CAPABILITIES_FAILURE_TTL if ttl is None else ttl
    text = message.strip()[:500] if isinstance(message, str) and message.strip() else "能力列表获取失败"
    store[key] = {"expires": (time.time() if now is None else now) + float(ttl),
                  "failed": True, "message": text}


def clear_capabilities(store, key: str | None = None) -> None:
    if not isinstance(store, dict):
        return
    if key is None:
        store.clear()
    else:
        store.pop(key, None)


def _error_from_raw(status: int, raw: bytes) -> MioraHTTPError:
    code = message = None
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, UnicodeError, RecursionError):
        payload = None
    if isinstance(payload, dict):
        code = payload.get("code") or payload.get("error_code")
        value = payload.get("msg") or payload.get("message")
        if isinstance(value, str):
            message = value.strip()[:500]
    return MioraHTTPError(status, raw, code=code, message=message or f"上游 HTTP {status}")


def _parse_capability_reply(status: int, raw: bytes) -> dict:
    if status != 200:
        raise _error_from_raw(status, raw)
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("能力列表响应不是有效的 JSON") from None
    try:
        return parse_capabilities(payload)
    except media_generation.MediaUpstreamError as error:
        raise MioraHTTPError(status, raw, code=error.upstream_code, message=error.message) from None


async def fetch_capabilities_async(headers: dict, *, timeout: float = CAPABILITIES_TIMEOUT) -> dict:
    """Fetch and parse one account capability list; callers apply success and failure TTLs."""
    url = url_for_headers(headers, CAPABILITIES_PATH)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            response = await client.get(url, headers=headers)
    except httpx.HTTPError as error:
        raise MioraHTTPError(0, message=f"网络错误：{type(error).__name__}") from error
    return _parse_capability_reply(response.status_code, response.content)


def fetch_capabilities_sync(headers: dict, *, timeout: float = CAPABILITIES_TIMEOUT) -> dict:
    """Synchronous capability fetch used when publishing the model table."""
    url = url_for_headers(headers, CAPABILITIES_PATH)
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            response = client.get(url, headers=headers)
    except httpx.HTTPError as error:
        raise MioraHTTPError(0, message=f"网络错误：{type(error).__name__}") from error
    return _parse_capability_reply(response.status_code, response.content)


def parse_upload_reply(payload) -> dict:
    """Parse one `/miora/v1/uploads` reply into a normalized upload descriptor."""
    if not isinstance(payload, dict):
        raise ValueError("上传响应必须是 JSON 对象")
    media_generation.check_envelope(payload)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else None
    if data is None:
        raise ValueError("上传响应缺少 data")
    file_key = data.get("file_key")
    if not isinstance(file_key, str) or not file_key.strip():
        raise ValueError("上传响应缺少 file_key")
    reused = data.get("reused") is True
    upload = data.get("upload")
    normalized = None
    if upload is not None:
        if not isinstance(upload, dict):
            raise ValueError("上传响应 upload 字段无效")
        url = upload.get("url")
        method = upload.get("method")
        headers = upload.get("headers")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("上传响应缺少上传地址")
        method = str(method or "PUT").upper()
        if method not in ("PUT", "POST"):
            raise ValueError("上传方式不受支持")
        if headers is None:
            headers = {}
        if not isinstance(headers, dict) or any(
                not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()):
            raise ValueError("上传响应 headers 字段无效")
        normalized = {"url": url.strip(), "method": method, "headers": dict(headers)}
    if not reused and normalized is None:
        raise ValueError("上传响应缺少上传信息")
    return {"file_key": file_key.strip(), "reused": reused, "upload": normalized}


def parse_task_submit(payload) -> str:
    """Return the task id from a Miora task submission reply."""
    if not isinstance(payload, dict):
        raise ValueError("视频响应必须是 JSON 对象")
    media_generation.check_envelope(payload)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    task_id = data.get("task_id") or data.get("id") or payload.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("视频响应缺少任务 ID")
    return task_id.strip()


def parse_batch_get(payload) -> list:
    """Return the task rows from a `/miora/v1/tasks/batch-get` reply."""
    if not isinstance(payload, dict):
        raise ValueError("视频任务响应必须是 JSON 对象")
    media_generation.check_envelope(payload)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        raise ValueError("视频任务响应缺少 tasks 列表")
    return [task for task in tasks if isinstance(task, dict)]


def parse_cancel_reply(payload):
    """Validate a cancel reply envelope and return its data payload."""
    if not isinstance(payload, dict):
        raise ValueError("取消任务响应必须是 JSON 对象")
    media_generation.check_envelope(payload)
    return payload.get("data")


# -- media inputs -------------------------------------------------------------------

def normalize_format(value) -> str:
    if not isinstance(value, str):
        return ""
    fmt = value.strip().lower().lstrip(".")
    return "jpeg" if fmt == "jpg" else fmt


def _is_mp3_frame(data: bytes) -> bool:
    """Validate an MPEG Audio Layer III frame header (sync, version, layer, rates)."""
    if len(data) < 4 or data[0] != 0xFF or (data[1] & 0xE0) != 0xE0:
        return False
    version = (data[1] >> 3) & 0x03
    if version == 0x01:  # Reserved MPEG version.
        return False
    if ((data[1] >> 1) & 0x03) != 0x01:  # Layer III only; rejects ADTS and other layers.
        return False
    bitrate_index = (data[2] >> 4) & 0x0F
    if bitrate_index in (0x00, 0x0F):
        return False
    sample_rate_index = (data[2] >> 2) & 0x03
    return sample_rate_index != 0x03


def sniff_media(data: bytes):
    """Identify an upload-capable image, video or audio format from its header."""
    if not isinstance(data, bytes) or not data:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg", "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        return ("mov", "video/quicktime") if brand.startswith(b"qt") else ("mp4", "video/mp4")
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav", "audio/wav"
    if data.startswith(b"ID3") or _is_mp3_frame(data):
        return "mp3", "audio/mpeg"
    return None


def _media_input(data: bytes, kind: str, *, max_bytes: int) -> dict:
    if kind not in ALLOWED_FORMATS:
        raise ValueError("媒体引用类型无效")
    if len(data) > max_bytes:
        raise ValueError(f"媒体引用超过大小上限（{max_bytes} 字节）")
    sniffed = sniff_media(data)
    if sniffed is None:
        raise ValueError("媒体引用格式不受支持")
    fmt, mime = sniffed
    if fmt not in ALLOWED_FORMATS[kind]:
        raise ValueError("媒体引用的类型与字段不匹配")
    return {"data": data, "format": fmt, "mime": mime, "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest()}


def parse_data_uri(ref: str, kind: str, *, max_bytes: int) -> dict:
    """Decode a base64 data URI and validate its declared type against its bytes."""
    match = _DATA_URI.match(ref)
    if not match:
        raise ValueError("data URI 格式无效")
    declared = _MIME_ALIASES.get(match.group(1).strip().lower(), match.group(1).strip().lower())
    if ";base64" not in match.group(2).lower():
        raise ValueError("data URI 必须使用 base64 编码")
    if declared not in FORMAT_BY_MIME:
        raise ValueError("data URI 媒体类型不受支持")
    fmt = FORMAT_BY_MIME[declared]
    if fmt not in ALLOWED_FORMATS[kind]:
        raise ValueError("data URI 媒体类型与字段不匹配")
    try:
        data = base64.b64decode(match.group(3), validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("data URI base64 内容无效") from None
    if len(data) > max_bytes:
        raise ValueError(f"媒体引用超过大小上限（{max_bytes} 字节）")
    sniffed = sniff_media(data)
    if sniffed is None:
        raise ValueError("媒体引用格式不受支持")
    if sniffed[1] != declared:
        raise ValueError("data URI 声明类型与内容不一致")
    return _media_input(data, kind, max_bytes=max_bytes)


def _normalize_host(host) -> str:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    text = str(host).strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return text.rstrip(".").casefold()


def _public_ip(ip) -> str:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise ValueError("媒体引用地址不能指向内网")
    return str(ip)


def _reference_port(url: str) -> int:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ValueError("媒体引用地址端口无效") from None
    if port is None:
        return 443 if parts.scheme.lower() == "https" else 80
    if not 1 <= port <= 65535:
        raise ValueError("媒体引用地址端口无效")
    return port


def _validated_reference_url(url: str) -> str:
    try:
        text = web_fetch.validate_url(url)
    except ValueError as error:
        message = str(error)
        if "内网" in message:
            raise ValueError("媒体引用地址不能指向内网") from None
        raise ValueError("媒体引用必须是有效的 http(s) 地址") from None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        raise ValueError("媒体引用地址端口无效") from None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("媒体引用地址端口无效")
    if parts.username is not None or parts.password is not None:
        raise ValueError("媒体引用地址不能包含登录信息")
    return text


async def _resolve_public_host(host: str, port: int, timeout: float | None = None) -> str:
    """Resolve a hostname once, require every address to be public and return the pinned IP."""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return _public_ip(literal)
    dns_timeout = DNS_TIMEOUT if timeout is None else max(0.0, min(float(timeout), DNS_TIMEOUT))
    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM),
            timeout=dns_timeout)
    except Exception:
        raise ValueError("媒体引用域名解析失败") from None
    if not isinstance(infos, (list, tuple)) or not infos:
        raise ValueError("媒体引用域名解析失败")
    addresses = []
    for info in infos:
        try:
            raw_address = info[4][0]
            ip = ipaddress.ip_address(str(raw_address).split("%")[0])
        except (ValueError, TypeError, IndexError):
            raise ValueError("媒体引用域名解析失败") from None
        addresses.append(_public_ip(ip))
    if not addresses:
        raise ValueError("媒体引用域名解析失败")
    return addresses[0]


async def _check_resolved_host(url: str, timeout: float | None = None) -> str:
    """Resolve one reference host fail-closed and return the pinned public IP."""
    host = web_fetch.canonical_host(url)
    if not host:
        raise ValueError("媒体引用地址无效")
    port = _reference_port(url)
    return await _resolve_public_host(host, port, timeout=timeout)


class PinnedNetworkBackend(httpcore.AnyIOBackend):
    """Connect only to pre-verified IPs mapped from specific hostnames."""

    def __init__(self, addresses: dict):
        self._addresses = {}
        for host, address in (addresses or {}).items():
            key = _normalize_host(host)
            if not key:
                raise ValueError("媒体引用域名无效")
            try:
                ip = ipaddress.ip_address(str(address))
            except ValueError:
                raise ValueError("媒体引用解析地址无效") from None
            self._addresses[key] = _public_ip(ip)

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        target = self._addresses.get(_normalize_host(host))
        if target is None:
            raise httpcore.ConnectError("媒体引用连接目标未固定")
        return await super().connect_tcp(
            target, port, timeout=timeout, local_address=local_address, socket_options=socket_options)


class _PinnedAsyncTransport(httpx.AsyncHTTPTransport):
    """AsyncHTTPTransport using an injected pinned httpcore pool."""

    def __init__(self, pool):
        self._pool = pool


def _pinned_transport(host: str, address: str) -> httpx.AsyncHTTPTransport:
    backend = PinnedNetworkBackend({host: address})
    ssl_context = httpx.create_ssl_context(verify=True, trust_env=False)
    pool = httpcore.AsyncConnectionPool(
        ssl_context=ssl_context,
        max_connections=1,
        max_keepalive_connections=0,
        http1=True,
        http2=False,
        retries=0,
        network_backend=backend,
    )
    return _PinnedAsyncTransport(pool)


def _download_remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("媒体引用下载超时")
    return remaining


async def download_media_url(url: str, kind: str, *, max_bytes: int,
                             timeout: float = INPUT_DOWNLOAD_TIMEOUT) -> dict:
    """Download one user-supplied media URL with SSRF checks and per-hop DNS pinning."""
    if kind not in ALLOWED_FORMATS:
        raise ValueError("媒体引用类型无效")
    deadline = time.monotonic() + float(timeout)
    current = url
    for _ in range(4):
        _download_remaining(deadline)  # Shared deadline across every redirect hop.
        current = _validated_reference_url(current)
        host = web_fetch.canonical_host(current)
        if not host:
            raise ValueError("媒体引用地址无效")
        dns_budget = min(_download_remaining(deadline), DNS_TIMEOUT)
        try:
            pinned_address = await _check_resolved_host(current, timeout=dns_budget)
        except ValueError:
            if time.monotonic() >= deadline:
                raise ValueError("媒体引用下载超时") from None
            raise
        remaining = _download_remaining(deadline)
        transport = _pinned_transport(host, pinned_address)
        redirect_to = None
        try:
            async with httpx.AsyncClient(timeout=remaining, follow_redirects=False,
                                         trust_env=False, transport=transport) as client:
                async with client.stream("GET", current) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError("媒体引用下载失败")
                        redirect_to = urljoin(current, location)
                    elif response.status_code != 200:
                        raise ValueError(f"媒体引用下载失败（HTTP {response.status_code}）")
                    else:
                        declared_length = response.headers.get("content-length")
                        if declared_length and declared_length.isdigit() and int(declared_length) > max_bytes:
                            raise ValueError(f"媒体引用超过大小上限（{max_bytes} 字节）")
                        data = bytearray()
                        chunks = response.aiter_bytes(64 * 1024).__aiter__()
                        while True:
                            remaining = _download_remaining(deadline)
                            try:
                                chunk = await asyncio.wait_for(chunks.__anext__(), timeout=remaining)
                            except StopAsyncIteration:
                                break
                            except TimeoutError:
                                raise ValueError("媒体引用下载超时") from None
                            _download_remaining(deadline)
                            data.extend(chunk)
                            if len(data) > max_bytes:
                                raise ValueError(f"媒体引用超过大小上限（{max_bytes} 字节）")
                        return _media_input(bytes(data), kind, max_bytes=max_bytes)
        except ValueError:
            raise
        except httpx.InvalidURL:
            raise ValueError("媒体引用地址无效") from None
        except httpx.TimeoutException:
            raise ValueError("媒体引用下载超时") from None
        except httpx.HTTPError as error:
            raise ValueError(f"媒体引用下载失败：{type(error).__name__}") from None
        if redirect_to is not None:
            current = redirect_to
            continue
        raise ValueError("媒体引用下载失败")
    raise ValueError("媒体引用重定向次数过多")


async def prepare_media_input(ref: str, kind: str, *, max_bytes: int) -> dict:
    """Turn one public URL or data URI reference into validated upload bytes."""
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("媒体引用必须是非空字符串")
    ref = ref.strip()
    if len(ref) > MAX_REFERENCE_CHARS:
        raise ValueError("媒体引用超过长度上限")
    if any(ord(char) < 32 or ord(char) == 127 for char in ref):
        raise ValueError("媒体引用包含无效字符")
    if ref.lower().startswith("data:"):
        return parse_data_uri(ref, kind, max_bytes=max_bytes)
    if ref.lower().startswith(("http://", "https://")):
        return await download_media_url(ref, kind, max_bytes=max_bytes)
    raise ValueError("媒体引用必须是 http(s) 地址或 data URI")
