"""Miora media capability contracts, task envelopes and static model fallbacks.

The capability cache and parsers stay free of gateway configuration so image and
video endpoints share one contract implementation.
"""
from __future__ import annotations

import copy
import math
import re
import threading
import time

from . import media_generation

MIORA_PREFIX = "/miora/v1"
CAPABILITIES_PATH = MIORA_PREFIX + "/capabilities"
UPLOADS_PATH = MIORA_PREFIX + "/uploads"
TASKS_PATH = MIORA_PREFIX + "/tasks"
TASKS_BATCH_PATH = TASKS_PATH + "/batch-get"
CAPABILITY_IMAGE = "image.generate"
CAPABILITY_VIDEO = "video.generate"
CAPABILITY_MERGE_LAYERS = "image.merge_layers"
TOOL_TEXT_TO_IMAGE = "text_to_image"
TOOL_EDIT_IMAGE = "edit_image"

DEFAULT_UPLOAD_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_ARTIFACT_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_POLL_AFTER_MS = 2000
MIN_POLL_SECONDS = 0.5
MAX_POLL_SECONDS = 10.0
IMAGE_TIMEOUT_SECONDS = 600
CAPABILITY_CACHE_TTL_SECONDS = 60.0
CAPABILITY_FAILURE_BACKOFF_SECONDS = 15.0

ALLOWED_REFERENCE_MIMES = ("image/png", "image/jpeg", "image/webp")
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
_ASPECT_RATIO_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*[:：/xX×*]\s*(\d+(?:\.\d+)?)\s*$")
_SIZE_INPUT_RE = re.compile(r"^\s*(\d{1,5})\s*[xX×*]\s*(\d{1,5})\s*$")
_SIZE_OUTPUT_RE = re.compile(r"^(\d+)x(\d+)$")
_RESOLUTION_RANKS = {"1k": 1080, "1.5k": 1280, "2k": 1440, "4k": 2160}
_EXTENSION_MIMES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                    "webp": "image/webp"}

# Compact known-model fallback from the verified CN and international capability payloads.
STATIC_IMAGE_MODEL_CAPABILITIES = {
    "hy-image-3.5": {
        "label": "Hy Image3.5",
        "description": "HY Image 3.5 正式版，支持 2K 同步文生图与 1～5 张参考图编辑。Workbuddy 生成透明背景图能力即将上线",
        "default": True,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("2K",),
        "aspect_ratios": ("1:1", "4:5", "3:4", "2:3", "9:16", "1:4", "1:8", "5:4",
                          "4:3", "3:2", "16:9", "21:9", "4:1", "8:1"),
        "default_aspect_ratio": "1:1",
        "default_resolution": "2K",
        "min_reference_images": 1,
        "max_reference_images": 5,
        "max_size_bytes": 20971520,
        "supports_background": False,
        "supports_watermark": False,
        "size_constraint": {"maxEdge": 8192, "maxPixels": 4194304,
                            "minPixels": 3686400, "pixelMultiple": 1},
        "prompt_length_limit": None,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("cn",),
    },
    "hy-image-3.5-preview": {
        "label": "Hy Image3.5 preview",
        "description": "支持文生图与图片编辑，兼顾速度与质量。",
        "default": False,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("1K", "1.5K", "2K"),
        "aspect_ratios": ("1:1", "2:3", "3:2", "3:4", "4:3", "9:16", "16:9", "21:9",
                          "8:1", "5:4", "4:5", "4:1", "1:8", "1:4"),
        "default_aspect_ratio": "1:1",
        "default_resolution": "1.5K",
        "min_reference_images": 1,
        "max_reference_images": 10,
        "max_size_bytes": 20971520,
        "supports_background": False,
        "supports_watermark": True,
        "size_constraint": None,
        "prompt_length_limit": None,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("cn",),
    },
    "hy-image-3.5-f": {
        "label": "Hy Image3.5 preview",
        "description": "支持文生图与图片编辑，兼顾速度与质量。",
        "default": True,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("1K", "1.5K", "2K"),
        "aspect_ratios": ("1:1", "2:3", "3:2", "3:4", "4:3", "9:16", "16:9", "21:9",
                          "8:1", "5:4", "4:5", "4:1", "1:8", "1:4"),
        "default_aspect_ratio": "1:1",
        "default_resolution": "1.5K",
        "min_reference_images": 1,
        "max_reference_images": 20,
        "max_size_bytes": 20971520,
        "supports_background": False,
        "supports_watermark": False,
        "size_constraint": None,
        "prompt_length_limit": None,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("intl",),
    },
    "hy-image-3.5-official": {
        "label": "Hy Image3.5",
        "description": "HY Image 3.5 正式版，支持 2K 同步文生图与 1～5 张参考图编辑。Workbuddy 生成透明背景图能力即将上线",
        "default": False,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("2K",),
        "aspect_ratios": ("1:1", "4:5", "3:4", "2:3", "9:16", "1:4", "1:8", "5:4",
                          "4:3", "3:2", "16:9", "21:9", "4:1", "8:1"),
        "default_aspect_ratio": "1:1",
        "default_resolution": "2K",
        "min_reference_images": 1,
        "max_reference_images": 5,
        "max_size_bytes": 20971520,
        "supports_background": False,
        "supports_watermark": False,
        "size_constraint": {"maxEdge": 8192, "maxPixels": 4194304,
                            "minPixels": 3686400, "pixelMultiple": 1},
        "prompt_length_limit": None,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("intl",),
    },
    "minimax-image-h3": {
        "label": "MiniMax H3 Image",
        "description": "MiniMax 标准版图像模型，支持文生图与多图参考编辑。",
        "default": False,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("1K", "2K", "4K"),
        "aspect_ratios": ("1:1", "3:2", "2:3", "3:4", "4:3", "4:5", "5:4",
                          "16:9", "9:16", "21:9"),
        "default_aspect_ratio": "1:1",
        "default_resolution": "2K",
        "min_reference_images": 1,
        "max_reference_images": 16,
        "max_size_bytes": 20971520,
        "supports_background": False,
        "supports_watermark": False,
        "size_constraint": None,
        "prompt_length_limit": None,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("cn", "intl"),
    },
    "minimax-image-h3-highspeed": {
        "label": "MiniMax H3 Image Highspeed",
        "description": "MiniMax 高速版图像模型，生成更快，支持文生图与多图参考编辑。",
        "default": False,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("1K", "2K", "4K"),
        "aspect_ratios": ("1:1", "3:2", "2:3", "3:4", "4:3", "4:5", "5:4",
                          "16:9", "9:16", "21:9"),
        "default_aspect_ratio": "1:1",
        "default_resolution": "2K",
        "min_reference_images": 1,
        "max_reference_images": 16,
        "max_size_bytes": 20971520,
        "supports_background": False,
        "supports_watermark": False,
        "size_constraint": None,
        "prompt_length_limit": None,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("cn", "intl"),
    },
    "kling-image-v4": {
        "label": "Kling Image 4.0",
        "description": "支持文生图与参考图生图。",
        "default": False,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("2K", "4K", "8K"),
        "aspect_ratios": ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"),
        "default_aspect_ratio": "16:9",
        "default_resolution": "2K",
        "min_reference_images": 1,
        "max_reference_images": 10,
        "max_size_bytes": 31457280,
        "supports_background": False,
        "supports_watermark": False,
        "size_constraint": None,
        "prompt_length_limit": None,
        "max_n": 1,
        "input_file_formats": {"referenceImage": ("jpg", "jpeg", "png")},
        "regions": ("cn",),
    },
    "seedream-image-v5.5": {
        "label": "Seedream 5.5",
        "description": "支持文生图、1～10 张参考图生图与原生透明背景，单次固定输出 1 张图。",
        "default": False,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("1K", "1.5K", "2K"),
        "aspect_ratios": ("1:1", "3:4", "4:3", "2:3", "3:2", "9:16", "16:9", "21:9"),
        "default_aspect_ratio": "1:1",
        "default_resolution": "2K",
        "min_reference_images": 1,
        "max_reference_images": 10,
        "max_size_bytes": 20971520,
        "supports_background": True,
        "supports_watermark": False,
        "size_constraint": None,
        "prompt_length_limit": None,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("intl",),
    },
    "seedream-5.0-pro": {
        "label": "Seedream 5.0 Pro",
        "description": "支持文生图、单图/多图生图，单次固定输出 1 张图。",
        "default": False,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("1K", "1.5K", "2K"),
        "aspect_ratios": ("1:1", "3:2", "2:3", "3:4", "4:3", "16:9", "9:16", "21:9"),
        "default_aspect_ratio": "16:9",
        "default_resolution": "2K",
        "min_reference_images": 1,
        "max_reference_images": 10,
        "max_size_bytes": 20971520,
        "supports_background": False,
        "supports_watermark": False,
        "size_constraint": None,
        "prompt_length_limit": None,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("intl",),
    },
    "nano-banana-3": {
        "label": "Nano Banana 3",
        "description": "顶级写实与文字渲染，支持极端比例与多图融合",
        "default": False,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("1K", "2K", "4K"),
        "aspect_ratios": ("1:1", "1:4", "4:1", "1:8", "8:1", "3:2", "2:3",
                          "3:4", "4:3", "4:5", "5:4", "16:9", "9:16", "21:9"),
        "default_aspect_ratio": "1:1",
        "default_resolution": "1K",
        "min_reference_images": 1,
        "max_reference_images": 14,
        "max_size_bytes": 20971520,
        "supports_background": False,
        "supports_watermark": False,
        "size_constraint": None,
        "prompt_length_limit": None,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("intl",),
    },
    "nano-banana-2.1": {
        "label": "Nano Banana 2.1",
        "description": "顶级写实与文字渲染，支持极端比例与多图融合",
        "default": False,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("1K", "2K", "4K"),
        "aspect_ratios": ("1:1", "1:4", "4:1", "1:8", "8:1", "3:2", "2:3",
                          "3:4", "4:3", "4:5", "5:4", "16:9", "9:16", "21:9"),
        "default_aspect_ratio": "1:1",
        "default_resolution": "1K",
        "min_reference_images": 1,
        "max_reference_images": 14,
        "max_size_bytes": 20971520,
        "supports_background": False,
        "supports_watermark": False,
        "size_constraint": None,
        "prompt_length_limit": None,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("intl",),
    },
    "midjourney-v7": {
        "label": "Midjourney v7",
        "description": "经典风格化模型，输出稳定，适合成熟艺术创作流程",
        "default": False,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("720P",),
        "aspect_ratios": ("1:1", "2:3", "4:3", "16:9", "9:16"),
        "default_aspect_ratio": "1:1",
        "default_resolution": "720P",
        "min_reference_images": 0,
        "max_reference_images": 1,
        "max_size_bytes": 20971520,
        "supports_background": False,
        "supports_watermark": False,
        "size_constraint": None,
        "prompt_length_limit": 800,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("intl",),
    },
    "midjourney-v8.1": {
        "label": "Midjourney v8.1",
        "description": "新一代风格化模型，兼顾画面质量与出图速度",
        "default": False,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("720P",),
        "aspect_ratios": ("1:1", "2:3", "4:3", "16:9", "9:16"),
        "default_aspect_ratio": "1:1",
        "default_resolution": "720P",
        "min_reference_images": 0,
        "max_reference_images": 4,
        "max_size_bytes": 20971520,
        "supports_background": False,
        "supports_watermark": False,
        "size_constraint": None,
        "prompt_length_limit": None,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("intl",),
    },
    "midjourney-v8.2": {
        "label": "Midjourney v8.2",
        "description": "最新旗舰风格化模型，顶级艺术表现力和细节还原",
        "default": False,
        "supported_tools": ("text_to_image", "edit_image"),
        "allowed_resolutions": ("720P",),
        "aspect_ratios": ("1:1", "2:3", "4:3", "16:9", "9:16"),
        "default_aspect_ratio": "1:1",
        "default_resolution": "720P",
        "min_reference_images": 0,
        "max_reference_images": 4,
        "max_size_bytes": 20971520,
        "supports_background": False,
        "supports_watermark": False,
        "size_constraint": None,
        "prompt_length_limit": None,
        "max_n": None,
        "input_file_formats": None,
        "regions": ("intl",),
    },
}


class MioraUpstreamError(Exception):
    """Miora business-envelope failure with the upstream error code and retry hints."""

    def __init__(self, code, message: str, *, error_code=None, retryable=None,
                 retry_after_seconds=None):
        self.code = code
        self.upstream_code = code if error_code in (None, "") else error_code
        self.message = message
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"Miora error {self.upstream_code}: {message}")


class CapabilityCache:
    """Cache successful capability snapshots for 60s and failed lookups for a short backoff."""

    def __init__(self, ttl_seconds: float = CAPABILITY_CACHE_TTL_SECONDS, clock=None,
                 failure_ttl_seconds: float = CAPABILITY_FAILURE_BACKOFF_SECONDS):
        self.ttl_seconds = ttl_seconds
        self.failure_ttl_seconds = failure_ttl_seconds
        self._clock = clock
        self._lock = threading.RLock()
        self._items: dict[str, tuple[float, dict]] = {}
        self._failures: dict[str, tuple[float, Exception]] = {}
        self._locks: dict[str, threading.Lock] = {}

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    def get(self, key: str):
        with self._lock:
            row = self._items.get(key)
            if row is None:
                return None
            if self._now() - row[0] >= self.ttl_seconds:
                self._items.pop(key, None)
                return None
            return row[1]

    def put(self, key: str, capabilities: dict) -> None:
        with self._lock:
            self._items[key] = (self._now(), capabilities)
            self._failures.pop(key, None)

    def get_failure(self, key: str):
        with self._lock:
            row = self._failures.get(key)
            if row is None:
                return None
            if self._now() - row[0] >= self.failure_ttl_seconds:
                self._failures.pop(key, None)
                return None
            return row[1]

    def put_failure(self, key: str, error: Exception) -> None:
        with self._lock:
            self._failures[key] = (self._now(), error)

    def lock_for(self, key: str) -> threading.Lock:
        """Return the per-key lock used to keep a cold capability lookup single-flight."""
        with self._lock:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._failures.clear()


def _text(value, limit=256) -> str:
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else ""


def _strings(value) -> tuple:
    if not isinstance(value, list):
        return ()
    return tuple(dict.fromkeys(item.strip() for item in value
                                if isinstance(item, str) and item.strip()))


def _positive_int(value):
    return value if type(value) is int and value > 0 else None


def _nonnegative_int(value):
    return value if type(value) is int and value >= 0 else None


def _nonnegative_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def _retryable(value):
    return value if type(value) is bool else None


def check_envelope(payload) -> None:
    """Raise MioraUpstreamError when a reply envelope carries a non-zero business code."""
    if not isinstance(payload, dict):
        raise ValueError("上游 Miora 响应必须是 JSON 对象")
    code = payload.get("code")
    if code in (None, 0, "0"):
        return
    message = payload.get("msg") or payload.get("message") or ""
    if isinstance(message, dict):
        message = message.get("message") or message.get("msg") or ""
    if not isinstance(message, str):
        message = str(message)
    error_code = payload.get("error_code")
    raise MioraUpstreamError(
        code, message.strip()[:500] or "上游 Miora 媒体接口错误",
        error_code=error_code if error_code not in (None, "") else code,
        retryable=_retryable(payload.get("retryable")),
        retry_after_seconds=_nonnegative_number(payload.get("retry_after_seconds")))


def _envelope_data(payload) -> dict:
    check_envelope(payload)
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


def normalize_model_entry(raw, *, default_model=None) -> dict:
    """Normalize one Miora model row while retaining the fields needed by media APIs."""
    if not isinstance(raw, dict):
        raise ValueError("上游 Miora 能力模型条目必须是对象")
    model_id = raw.get("model_id")
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("上游 Miora 能力模型缺少 model_id")
    model_id = model_id.strip()
    caps = raw.get("capabilities") if isinstance(raw.get("capabilities"), dict) else {}

    range_raw = caps.get("referenceImagesRange")
    range_raw = range_raw if isinstance(range_raw, dict) else {}
    max_ref = _positive_int(caps.get("maxReferenceImages"))
    if max_ref is None:
        max_ref = _nonnegative_int(range_raw.get("max"))
    min_ref = _nonnegative_int(range_raw.get("min"))
    preprocess = caps.get("referenceImagePreprocess")
    preprocess = preprocess if isinstance(preprocess, dict) else {}
    max_size = _positive_int(preprocess.get("maxSizeBytes")) or DEFAULT_UPLOAD_MAX_BYTES
    supports_ref = caps.get("supportsReferenceImages")
    if type(supports_ref) is not bool:
        supports_ref = bool(max_ref)

    aspect_ratio_sizes = {}
    raw_sizes = caps.get("aspectRatioSizes")
    if isinstance(raw_sizes, dict):
        for ratio, by_resolution in raw_sizes.items():
            if not isinstance(ratio, str) or not ratio.strip() or not isinstance(by_resolution, dict):
                continue
            row = {}
            for resolution, size in by_resolution.items():
                if (isinstance(resolution, str) and resolution.strip()
                        and isinstance(size, str) and size.strip()):
                    row[resolution.strip()] = size.strip()
            if row:
                aspect_ratio_sizes[ratio.strip()] = row

    size_constraint = None
    raw_constraint = caps.get("sizeConstraint")
    if isinstance(raw_constraint, dict):
        cleaned = {}
        for key in ("maxEdge", "maxPixels", "minPixels", "pixelMultiple"):
            value = _positive_int(raw_constraint.get(key))
            if value is not None:
                cleaned[key] = value
        size_constraint = cleaned or None

    input_formats = None
    raw_formats = caps.get("inputFileFormats")
    if isinstance(raw_formats, dict):
        cleaned_formats = {}
        for key, values in raw_formats.items():
            if isinstance(key, str) and key.strip():
                formats = tuple(str(item).strip().lower() for item in values
                                if isinstance(item, str) and item.strip()) \
                    if isinstance(values, list) else ()
                if formats:
                    cleaned_formats[key.strip()] = formats
        input_formats = cleaned_formats or None

    return {
        "model_id": model_id,
        "label": _text(raw.get("label"), 256) or model_id,
        "description": _text(raw.get("description"), 1024),
        "content_type": _text(raw.get("content_type") or raw.get("contentType"), 32) or "image",
        "default": raw.get("default") is True or model_id == default_model,
        "supported_tools": _strings(caps.get("supportedTools")),
        "allowed_resolutions": _strings(caps.get("allowedResolutions")),
        "aspect_ratios": _strings(caps.get("aspectRatios")),
        "aspect_ratio_sizes": aspect_ratio_sizes,
        "default_aspect_ratio": _text(caps.get("defaultAspectRatio"), 32) or None,
        "default_resolution": _text(caps.get("defaultResolution"), 32) or None,
        "min_reference_images": min_ref,
        "max_reference_images": max_ref,
        "max_size_bytes": max_size,
        "supports_reference_images": supports_ref,
        "supports_background": caps.get("supportsBackground") is True,
        "supports_watermark": caps.get("supportsWatermark") is True,
        "size_constraint": size_constraint,
        "prompt_length_limit": _positive_int(caps.get("promptLengthLimit")),
        "max_n": _positive_int(caps.get("maxN")),
        "input_file_formats": input_formats,
    }


def parse_capabilities(payload) -> dict:
    """Parse one capabilities reply into ``{capability_key: {default_model, models}}``."""
    if not isinstance(payload, dict):
        raise ValueError("上游 Miora 能力目录必须是 JSON 对象")
    check_envelope(payload)
    capabilities = None
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("capabilities"), list):
        capabilities = data["capabilities"]
    elif isinstance(payload.get("capabilities"), list):
        capabilities = payload["capabilities"]
    if capabilities is None:
        raise ValueError("上游 Miora 能力目录缺少 capabilities 列表")
    parsed = {}
    for row in capabilities:
        if not isinstance(row, dict):
            raise ValueError("上游 Miora 能力条目必须是对象")
        key = row.get("key")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("上游 Miora 能力条目缺少 key")
        key = key.strip()
        raw_models = row.get("models")
        if not isinstance(raw_models, list):
            raise ValueError(f"上游 Miora 能力 {key} 缺少 models 列表")
        default_model = _text(row.get("default_model"), 128) or None
        models = {}
        for raw_model in raw_models:
            info = normalize_model_entry(raw_model, default_model=default_model)
            models[info["model_id"]] = info
        parsed[key] = {
            "key": key,
            "title": _text(row.get("title"), 128),
            "billing": _text(row.get("billing"), 32),
            "default_model": default_model,
            "models": models,
        }
    return parsed


def static_image_model_info(model_id):
    """Return the known static capability description for one model, or None."""
    raw = STATIC_IMAGE_MODEL_CAPABILITIES.get(model_id)
    if raw is None:
        return None
    info = copy.deepcopy(raw)
    info["model_id"] = model_id
    info.setdefault("aspect_ratio_sizes", {})
    info.setdefault("supports_reference_images", bool(info.get("max_reference_images")))
    return info


def static_image_capability_payload(region: str = "cn") -> dict:
    """Build a raw capability row for one region from the verified static metadata."""
    models, default_model = [], None
    for model_id, info in STATIC_IMAGE_MODEL_CAPABILITIES.items():
        if region not in info.get("regions", ()):
            continue
        if info.get("default") and default_model is None:
            default_model = model_id
        caps = {
            "allowedResolutions": list(info.get("allowed_resolutions") or ()),
            "aspectRatios": list(info.get("aspect_ratios") or ()),
            "defaultAspectRatio": info.get("default_aspect_ratio"),
            "defaultResolution": info.get("default_resolution"),
            "supportedTools": list(info.get("supported_tools") or ()),
            "supportsReferenceImages": bool(info.get("max_reference_images") or 0),
            "supportsBackground": bool(info.get("supports_background")),
            "supportsWatermark": bool(info.get("supports_watermark")),
            "maxReferenceImages": info.get("max_reference_images"),
            "referenceImagesRange": {
                "min": info.get("min_reference_images") or 0,
                "max": info.get("max_reference_images") or 0,
            },
            "referenceImagePreprocess": {"maxSizeBytes": info.get("max_size_bytes")},
        }
        if info.get("size_constraint"):
            caps["sizeConstraint"] = dict(info["size_constraint"])
        if info.get("prompt_length_limit"):
            caps["promptLengthLimit"] = info["prompt_length_limit"]
        if info.get("max_n"):
            caps["maxN"] = info["max_n"]
        if info.get("input_file_formats"):
            caps["inputFileFormats"] = {key: list(values)
                                        for key, values in info["input_file_formats"].items()}
        models.append({
            "model_id": model_id,
            "label": info.get("label") or model_id,
            "description": info.get("description") or "",
            "content_type": "image",
            "capability_keys": [CAPABILITY_IMAGE],
            "capabilities": caps,
            "default": bool(info.get("default")),
        })
    return {"key": CAPABILITY_IMAGE, "title": "生图", "content_type": "image",
            "requires_model": True, "billing": "modelhub",
            "default_model": default_model, "models": models}


def capability_model_info(capabilities, model: str, *,
                          capability_key: str = CAPABILITY_IMAGE):
    """Return the normalized model entry advertised by one capability snapshot."""
    if not isinstance(capabilities, dict) or not isinstance(model, str):
        return None
    entry = capabilities.get(capability_key)
    if not isinstance(entry, dict):
        return None
    models = entry.get("models")
    return models.get(model) if isinstance(models, dict) else None


def model_supports_tool(info, tool: str) -> bool:
    return isinstance(info, dict) and tool in (info.get("supported_tools") or ())


def validate_reference_count(info, count: int) -> None:
    """Enforce the capability model's reference-count range."""
    model_id = (info or {}).get("model_id") or "当前模型"
    if count <= 0:
        return
    if not info.get("supports_reference_images"):
        raise ValueError(f"模型 {model_id} 不支持参考图片")
    maximum = info.get("max_reference_images")
    if isinstance(maximum, int) and maximum >= 0 and count > maximum:
        raise ValueError(f"模型 {model_id} 最多支持 {maximum} 张参考图片，当前 {count} 张")
    minimum = info.get("min_reference_images")
    if isinstance(minimum, int) and count < minimum:
        raise ValueError(f"模型 {model_id} 至少需要 {minimum} 张参考图片，当前 {count} 张")


def reference_allowed_mimes(info) -> tuple:
    """Return accepted reference MIME types derived from the model's input formats."""
    allowed = set(ALLOWED_REFERENCE_MIMES)
    formats = (info or {}).get("input_file_formats")
    if isinstance(formats, dict):
        selected = formats.get("referenceImage") or formats.get("reference_image")
        if isinstance(selected, (list, tuple)) and selected:
            mapped = {_EXTENSION_MIMES[str(item).lower()] for item in selected
                      if str(item).lower() in _EXTENSION_MIMES}
            if mapped:
                allowed = mapped
    return tuple(sorted(allowed))


def reference_max_bytes(info) -> int:
    value = (info or {}).get("max_size_bytes")
    return value if type(value) is int and value > 0 else DEFAULT_UPLOAD_MAX_BYTES


def effective_max_n(info) -> int:
    """Return the model's declared n cap, defaulting to one image when undeclared."""
    value = (info or {}).get("max_n")
    return value if type(value) is int and value >= 1 else 1


def _format_ratio_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return format(float(value), "g")


def canonical_ratio(value):
    """Return the reduced a:b form of an aspect-ratio value when it parses."""
    if not isinstance(value, str):
        return None
    match = _ASPECT_RATIO_RE.fullmatch(value)
    if match is None:
        return None
    first, second = float(match.group(1)), float(match.group(2))
    if not (first > 0 and second > 0):
        return None
    if first.is_integer() and second.is_integer():
        left, right = int(first), int(second)
        divisor = math.gcd(left, right)
        return f"{left // divisor}:{right // divisor}"
    return f"{_format_ratio_number(first)}:{_format_ratio_number(second)}"


def resolution_rank(value):
    """Mirror the CLI's resolution rank comparison for names such as 2K and 1440p."""
    if not isinstance(value, str):
        return None
    key = value.strip().lower()
    if key in _RESOLUTION_RANKS:
        return _RESOLUTION_RANKS[key]
    candidate = key[:-1] if key.endswith("p") else key
    try:
        number = float(candidate)
    except ValueError:
        return None
    if not math.isfinite(number) or not number.is_integer() or number <= 0:
        return None
    return int(number)


def normalize_resolution(value, allowed=()):
    """Match a resolution case-insensitively and by rank against capabilities."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    choices = tuple(item for item in (allowed or ()) if isinstance(item, str))
    if not choices:
        return text.upper() if resolution_rank(text) is not None else text
    lowered = text.lower()
    for candidate in choices:
        if candidate.lower() == lowered:
            return candidate
    rank = resolution_rank(text)
    if rank is not None:
        for candidate in choices:
            if resolution_rank(candidate) == rank:
                return candidate
    return text


def normalize_aspect_ratio(value, allowed=()):
    """Canonicalize common aspect-ratio separators and match allowed capability values."""
    if not isinstance(value, str):
        return value
    trimmed = value.strip()
    match = _ASPECT_RATIO_RE.fullmatch(value)
    canonical = canonical_ratio(value)
    if match is None or canonical is None:
        return trimmed
    for candidate in allowed or ():
        if isinstance(candidate, str) and canonical_ratio(candidate) == canonical:
            return candidate
    first, second = float(match.group(1)), float(match.group(2))
    return f"{_format_ratio_number(first)}:{_format_ratio_number(second)}"


def normalize_size(value):
    """Normalize WIDTHxHEIGHT spacing/separators the way the official CLI does."""
    if not isinstance(value, str):
        return value
    match = _SIZE_INPUT_RE.fullmatch(value)
    if match is not None:
        return f"{int(match.group(1))}x{int(match.group(2))}"
    return value.strip()


def reference_params(info, references) -> list:
    """Validate and shape uploaded reference keys as Miora {file_key} objects."""
    if references is None:
        return []
    if not isinstance(references, (list, tuple)):
        raise ValueError("references 必须是数组")
    validate_reference_count(info, len(references))
    shaped = []
    for item in references:
        if isinstance(item, str):
            key = item.strip()
        elif isinstance(item, dict) and isinstance(item.get("file_key"), str):
            key = item["file_key"].strip()
        else:
            key = ""
        if not key:
            raise ValueError("references 每项必须包含有效的 file_key")
        shaped.append({"file_key": key})
    return shaped


def validate_image_params(info, prompt: str, *, tool: str, size=None, resolution=None,
                          aspect_ratio=None, background=None, quality=None,
                          references=None, n=None, output_format=None,
                          footnote=None) -> dict:
    """Shape and validate one Miora ``image.generate`` params object."""
    model_id = (info or {}).get("model_id") or "当前模型"
    if not model_supports_tool(info, tool):
        action = "图片编辑" if tool == TOOL_EDIT_IMAGE else "文生图"
        raise ValueError(f"模型 {model_id} 不支持{action}")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt 必须是非空字符串")
    limit = info.get("prompt_length_limit")
    max_chars = media_generation.MAX_PROMPT_CHARS
    if isinstance(limit, int) and limit > 0:
        max_chars = min(max_chars, limit)
    if len(prompt) > max_chars:
        if isinstance(limit, int) and limit > 0 and limit <= media_generation.MAX_PROMPT_CHARS:
            raise ValueError(f"prompt 超过模型 {model_id} 的上限 {max_chars} 字符")
        raise ValueError(f"prompt 长度超过上限 {media_generation.MAX_PROMPT_CHARS} 字符")
    if media_generation.has_control_chars(prompt):
        raise ValueError("prompt 包含无效控制字符")
    if n is not None:
        if type(n) is not int or n < 1:
            raise ValueError("n 必须是正整数")
        cap = effective_max_n(info)
        if n > cap:
            if cap == 1:
                raise ValueError(f"模型 {model_id} 最多支持生成 1 张图片，n 必须为 1")
            raise ValueError(f"模型 {model_id} 最多支持生成 {cap} 张图片，n 不能超过 {cap}")

    def clean_optional(value, field):
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip() or len(value) > 64:
            raise ValueError(f"{field} 必须是非空字符串")
        return value.strip()

    size = clean_optional(size, "size")
    resolution = clean_optional(resolution, "resolution")
    aspect_ratio = clean_optional(aspect_ratio, "aspect_ratio")
    background = clean_optional(background, "background")
    quality = clean_optional(quality, "quality")

    if size is not None and (resolution is not None or aspect_ratio is not None):
        raise ValueError("size 与 resolution/aspect_ratio 不能同时指定")

    params = {"prompt": prompt}
    if size is not None:
        size = normalize_size(size)
        match = _SIZE_OUTPUT_RE.fullmatch(size)
        if match is None:
            raise ValueError("size 必须是 WxH 格式的像素尺寸")
        width, height = int(match.group(1)), int(match.group(2))
        if width <= 0 or height <= 0:
            raise ValueError("size 的宽高必须是正整数")
        constraint = info.get("size_constraint") or {}
        max_edge = constraint.get("maxEdge")
        if isinstance(max_edge, int) and (width > max_edge or height > max_edge):
            raise ValueError(f"模型 {model_id} 的图片边长不能超过 {max_edge}")
        pixels = width * height
        min_pixels = constraint.get("minPixels")
        if isinstance(min_pixels, int) and pixels < min_pixels:
            raise ValueError(f"模型 {model_id} 的图片像素不能少于 {min_pixels}")
        max_pixels = constraint.get("maxPixels")
        if isinstance(max_pixels, int) and pixels > max_pixels:
            raise ValueError(f"模型 {model_id} 的图片像素不能超过 {max_pixels}")
        multiple = constraint.get("pixelMultiple")
        if isinstance(multiple, int) and multiple > 1 and (width % multiple or height % multiple):
            raise ValueError(f"模型 {model_id} 的图片宽高必须为 {multiple} 的倍数")
        params["size"] = size

    if resolution is not None:
        allowed = info.get("allowed_resolutions") or ()
        resolution = normalize_resolution(resolution, allowed)
        if allowed and resolution not in allowed:
            raise ValueError(f"模型 {model_id} 不支持分辨率 {resolution}，可选：{'、'.join(allowed)}")
        params["resolution"] = resolution

    if aspect_ratio is not None:
        allowed = info.get("aspect_ratios") or ()
        aspect_ratio = normalize_aspect_ratio(aspect_ratio, allowed)
        if allowed and aspect_ratio not in allowed:
            raise ValueError(f"模型 {model_id} 不支持宽高比 {aspect_ratio}，可选：{'、'.join(allowed)}")
        params["aspect_ratio"] = aspect_ratio

    if resolution is not None and aspect_ratio is not None:
        sizes = info.get("aspect_ratio_sizes") or {}
        if sizes:
            row = sizes.get(aspect_ratio)
            if not isinstance(row, dict) or resolution not in row:
                raise ValueError(f"模型 {model_id} 不支持 {aspect_ratio} 搭配分辨率 {resolution}")

    if background is not None:
        if background != "transparent":
            raise ValueError("background 仅支持 transparent")
        if not info.get("supports_background"):
            raise ValueError(f"模型 {model_id} 不支持透明背景")
        params["background"] = "transparent"

    if quality is not None:
        params["quality"] = quality

    if n is not None and n > 1:
        params["n"] = n

    if output_format is not None:
        if not isinstance(output_format, str):
            raise ValueError("output_format 必须是字符串")
        normalized = output_format.strip().lower()
        if normalized not in ("png", "jpeg", "jpg", "webp"):
            raise ValueError("output_format 仅支持 png、jpeg、jpg、webp")
        params["output_format"] = normalized

    if footnote is not None:
        if not info.get("supports_watermark"):
            raise ValueError(f"模型 {model_id} 不支持水印控制参数 footnote")
        if type(footnote) is bool:
            text = "true" if footnote else "false"
        elif isinstance(footnote, str):
            text = footnote.strip()
            if not text or len(text) > 32 or media_generation.has_control_chars(text):
                raise ValueError("footnote 必须是不超过 32 字符的非空字符串")
        else:
            raise ValueError("footnote 必须是字符串或布尔值")
        params["footnote"] = text

    if references is not None:
        references = reference_params(info, references)
        if references:
            params["references"] = references
    return params


def validate_merge_layers_params(payload: dict) -> dict:
    """Validate one public merge-layers request and return normalized layer fields."""
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    allowed_fields = {"width", "height", "background", "layers", "response_format"}
    unsupported = sorted(str(key) for key in payload if key not in allowed_fields)
    if unsupported:
        raise ValueError(f"图层合并接口不支持字段：{'、'.join(unsupported)}")

    def dimension(value, field):
        if type(value) is not int or not 1 <= value <= 8192:
            raise ValueError(f"{field} 必须是 1 到 8192 的整数")
        return value

    width = dimension(payload.get("width"), "width")
    height = dimension(payload.get("height"), "height")
    background = payload.get("background")
    if background is not None:
        if (not isinstance(background, str) or not background.strip()
                or len(background) > 64 or media_generation.has_control_chars(background)):
            raise ValueError("background 必须是不超过 64 字符的非空字符串")
        background = background.strip()
    raw_layers = payload.get("layers")
    if not isinstance(raw_layers, list) or not 1 <= len(raw_layers) <= 32:
        raise ValueError("layers 必须是 1 到 32 项的数组")
    allowed_layer_fields = {"image", "bbox", "z_index", "rotation", "flip_h", "flip_v", "opacity"}
    layers = []
    for index, raw in enumerate(raw_layers, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"layers[{index}] 必须是对象")
        unknown = sorted(str(key) for key in raw if key not in allowed_layer_fields)
        if unknown:
            raise ValueError(f"layers[{index}] 不支持字段：{'、'.join(unknown)}")
        image = raw.get("image")
        if (not isinstance(image, str) or not image.strip()
                or len(image) > media_generation.MAX_IMAGE_REF_CHARS
                or any(ord(char) < 32 or ord(char) == 127 for char in image)):
            raise ValueError(f"layers[{index}].image 必须是非空的图片地址或 data URI")
        bbox = raw.get("bbox")
        if (not isinstance(bbox, list) or len(bbox) != 4
                or any(type(value) is not int for value in bbox)):
            raise ValueError(f"layers[{index}].bbox 必须是 4 个整数的数组")
        layer = {"image": image.strip(), "bbox": list(bbox)}
        z_index = raw.get("z_index")
        if z_index is not None:
            if type(z_index) is not int:
                raise ValueError(f"layers[{index}].z_index 必须是整数")
            layer["z_index"] = z_index
        rotation = raw.get("rotation")
        if rotation is not None:
            if (isinstance(rotation, bool) or not isinstance(rotation, (int, float))
                    or not math.isfinite(rotation)):
                raise ValueError(f"layers[{index}].rotation 必须是有限数字")
            layer["rotation"] = rotation
        for field in ("flip_h", "flip_v"):
            value = raw.get(field)
            if value is not None:
                if type(value) is not bool:
                    raise ValueError(f"layers[{index}].{field} 必须是布尔值")
                layer[field] = value
        opacity = raw.get("opacity")
        if opacity is not None:
            if (isinstance(opacity, bool) or not isinstance(opacity, (int, float))
                    or not math.isfinite(opacity) or not 0 <= opacity <= 1):
                raise ValueError(f"layers[{index}].opacity 必须是 0 到 1 的数字")
            layer["opacity"] = opacity
        layers.append(layer)
    params = {"width": width, "height": height}
    if background is not None:
        params["background"] = background
    params["layers"] = layers
    return params


def merge_layers_task_params(request: dict, file_keys: list) -> dict:
    """Build Miora ``image.merge_layers`` params from validated layers and uploaded keys."""
    if not isinstance(file_keys, list) or len(file_keys) != len(request.get("layers") or []):
        raise ValueError("图层上传结果数量不匹配")
    layers = []
    for layer, key in zip(request["layers"], file_keys):
        if not isinstance(key, str) or not key.strip():
            raise ValueError("图层上传缺少 file_key")
        shaped = {"media": {"file_key": key.strip()}, "bbox": list(layer["bbox"])}
        for field in ("z_index", "rotation", "flip_h", "flip_v", "opacity"):
            if field in layer:
                shaped[field] = layer[field]
        layers.append(shaped)
    params = {"width": request["width"], "height": request["height"]}
    if "background" in request:
        params["background"] = request["background"]
    params["layers"] = layers
    return params


def parse_upload_reply(payload) -> dict:
    """Parse one upload-init reply and the optional signed upload target."""
    data = _envelope_data(payload)
    file_key = data.get("file_key")
    if not isinstance(file_key, str) or not file_key.strip():
        raise ValueError("上传响应缺少 file_key")
    upload = None
    raw_upload = data.get("upload")
    if isinstance(raw_upload, dict):
        url = raw_upload.get("url")
        method = raw_upload.get("method") or "PUT"
        raw_headers = raw_upload.get("headers")
        headers = {}
        if isinstance(raw_headers, dict):
            headers = {key: value for key, value in raw_headers.items()
                       if isinstance(key, str) and isinstance(value, str)}
        upload = {
            "url": url if isinstance(url, str) and url.strip() else "",
            "method": str(method).upper() if isinstance(method, str) and method.strip() else "PUT",
            "headers": headers,
        }
    return {"file_key": file_key.strip(), "reused": data.get("reused") is True, "upload": upload}


def _task_error(raw: dict) -> tuple[str, object]:
    message, code = "", None
    value = raw.get("error")
    if isinstance(value, dict):
        code = value.get("code") if value.get("code") not in (None, "") else value.get("error_code")
        message = value.get("message") or value.get("msg") or ""
    elif isinstance(value, str):
        message = value
    if raw.get("error_code") not in (None, ""):
        code = raw.get("error_code")
    if isinstance(message, str):
        message = message.strip()[:500]
    else:
        message = str(message).strip()[:500] if message else ""
    if not message:
        message = "任务失败" if str(raw.get("status") or "").strip().lower() == "failed" else ""
    return message, code


def normalize_task(raw) -> dict:
    """Normalize one task row from submit, batch-get or cancel replies."""
    if not isinstance(raw, dict):
        raise ValueError("上游 Miora 任务条目必须是对象")
    task_id = raw.get("task_id")
    task_id = task_id.strip() if isinstance(task_id, str) and task_id.strip() else None
    status = raw.get("status")
    status = status.strip().lower() if isinstance(status, str) and status.strip() else ""
    raw_artifacts = raw.get("artifacts")
    artifacts = [item for item in raw_artifacts if isinstance(item, dict)] \
        if isinstance(raw_artifacts, list) else []
    billing = raw.get("billing")
    credit = _nonnegative_number(billing.get("actual_credit")) \
        if isinstance(billing, dict) else None
    if credit is not None:
        credit = float(credit)
    error, error_code = _task_error(raw)
    return {
        "task_id": task_id,
        "status": status,
        "next_poll_after_ms": _nonnegative_number(raw.get("next_poll_after_ms")),
        "artifacts": artifacts,
        "error": error,
        "error_code": error_code,
        "credit": credit,
    }


def parse_task_submit(payload) -> dict:
    data = _envelope_data(payload)
    task = normalize_task(data)
    if not task["task_id"]:
        raise ValueError("上游 Miora 任务响应缺少 task_id")
    return task


def parse_task_batch(payload) -> list:
    data = _envelope_data(payload)
    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, list):
        raise ValueError("上游 Miora 批量任务响应缺少 tasks 列表")
    return [normalize_task(item) for item in raw_tasks if isinstance(item, dict)]


def task_is_terminal(task: dict) -> bool:
    return (task or {}).get("status") in TERMINAL_STATUSES


def poll_delay_seconds(task: dict) -> float:
    value = (task or {}).get("next_poll_after_ms")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        value = DEFAULT_POLL_AFTER_MS
    seconds = float(value) / 1000.0
    return min(MAX_POLL_SECONDS, max(MIN_POLL_SECONDS, seconds))


def image_artifacts(task: dict) -> list:
    """Return image artifacts with a usable URL from a succeeded task."""
    artifacts = []
    for item in (task or {}).get("artifacts") or []:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        kind = item.get("kind")
        if isinstance(url, str) and url.strip() and kind in (None, "", "image"):
            artifacts.append(item)
    return artifacts
