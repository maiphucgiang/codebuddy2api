"""Audio contracts for OpenAI-compatible speech and transcription endpoints."""
from __future__ import annotations

import base64
import binascii
import json
import math
import re
import struct

from . import media_generation

TTS_MODEL = "hunyuan-tts-2.5"
TTS_UPSTREAM_MODELS = frozenset({
    "tts-1", "tts-1-hd", "gpt-4o-mini-tts", "gpt-4o-mini-tts-2025-12-15", TTS_MODEL,
})
TTS_DEFAULT_VOICE = "f191_female_cn_tts2.5_flash"
TTS_OPENAI_VOICES = frozenset({
    "alloy", "ash", "ballad", "coral", "echo", "fable", "onyx", "nova", "sage",
    "shimmer", "verse", "marin", "cedar",
})
TTS_FORMATS = ("mp3", "wav", "pcm")
TTS_SAMPLE_RATE = 24000
TTS_MAX_INPUT_CHARS = 4096
TTS_ALLOWED_FIELDS = frozenset({
    "model", "input", "voice", "response_format", "speed", "stream_format",
})

ASR_MODEL = "wb-asr"
ASR_MAX_UPLOAD_BYTES = 64 * 1024 * 1024
ASR_SYNC_MAX_BYTES = 24 * 1024 * 1024
ASR_POLL_INTERVAL = 4.0
ASR_POLL_TIMEOUT = 900.0
ASR_RATE_LIMIT_DELAY = 6.0
ASR_AUTO_FAILOVER_CODE = "15053"
ASR_RATE_LIMIT_CODE = "14003"
SUPPORTED_AUDIO_EXTENSIONS = (
    "wav", "mp3", "m4a", "flv", "mp4", "wma", "3gp", "amr", "aac", "opus", "ogg", "flac",
)
AUDIO_MIME_BY_EXT = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
    "flv": "video/x-flv",
    "mp4": "audio/mp4",
    "wma": "audio/x-ms-wma",
    "3gp": "audio/3gpp",
    "amr": "audio/amr",
    "aac": "audio/aac",
    "opus": "audio/ogg",
    "ogg": "audio/ogg",
    "flac": "audio/flac",
}
_AUDIO_EXT_BY_MIME = {
    "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/vnd.wave": "wav",
    "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/x-mpeg": "mp3", "audio/mpeg3": "mp3",
    "audio/mp4": "m4a", "audio/x-m4a": "m4a", "m4a": "m4a",
    "video/x-flv": "flv", "audio/x-flv": "flv", "audio/flv": "flv",
    "video/mp4": "mp4",
    "audio/x-ms-wma": "wma", "audio/wma": "wma",
    "audio/3gpp": "3gp", "audio/3gp": "3gp",
    "audio/amr": "amr",
    "audio/aac": "aac", "audio/x-aac": "aac",
    "audio/ogg": "ogg", "application/ogg": "ogg", "audio/opus": "opus",
    "audio/flac": "flac", "audio/x-flac": "flac",
}
_TIMESTAMP_PREFIX = re.compile(
    r"^\[\d+:\d{1,2}(?:\.\d+)?,\d+:\d{1,2}(?:\.\d+)?(?:,[^\]\r\n]+)?\][ \t]*"
)


def _has_any_control(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _speech_model(value) -> str:
    if value is None:
        return TTS_MODEL
    if not isinstance(value, str) or value.strip() not in TTS_UPSTREAM_MODELS:
        raise ValueError("model 必须是受支持的语音模型")
    return TTS_MODEL


def _speech_voice(value) -> str:
    if value is None:
        return TTS_DEFAULT_VOICE
    if not isinstance(value, str):
        raise ValueError("voice 必须是不超过 64 字符的安全字符串")
    text = value.strip()
    if not text or len(text) > 64 or _has_any_control(text):
        raise ValueError("voice 必须是不超过 64 字符的安全字符串")
    if text.lower() in TTS_OPENAI_VOICES:
        return TTS_DEFAULT_VOICE
    return text


def parse_speech_request(payload: dict) -> dict:
    """Validate one OpenAI-compatible speech request and return normalized fields."""
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    unsupported = sorted(str(key) for key in payload if key not in TTS_ALLOWED_FIELDS)
    if unsupported:
        raise ValueError(f"语音合成接口不支持字段：{'、'.join(unsupported)}")
    input_text = payload.get("input")
    if not isinstance(input_text, str) or not input_text.strip():
        raise ValueError("input 必须是非空字符串")
    if len(input_text) > TTS_MAX_INPUT_CHARS:
        raise ValueError(f"input 不能超过 {TTS_MAX_INPUT_CHARS} 字符")
    if media_generation.has_control_chars(input_text):
        raise ValueError("input 包含无效控制字符")
    model = _speech_model(payload.get("model"))
    voice = _speech_voice(payload.get("voice"))
    raw_format = payload.get("response_format")
    if raw_format is None:
        response_format = "mp3"
    elif isinstance(raw_format, str):
        response_format = raw_format.strip().lower()
    else:
        response_format = ""
    if response_format not in TTS_FORMATS:
        raise ValueError("response_format 仅支持 mp3、wav、pcm；上游不支持 opus/aac/flac，wav 由网关本地封装")
    if "speed" in payload:
        speed = payload["speed"]
        if (isinstance(speed, bool) or not isinstance(speed, (int, float))
                or not math.isfinite(speed) or float(speed) != 1.0):
            raise ValueError("speed 仅支持 1")
    if "stream_format" in payload and payload["stream_format"] is not None:
        stream_format = payload["stream_format"]
        if not isinstance(stream_format, str) or stream_format.strip().lower() != "audio":
            raise ValueError("stream_format 仅支持 audio")
    upstream_format = "pcm" if response_format in ("pcm", "wav") else "mp3"
    return {
        "model": model,
        "input": input_text,
        "voice": voice,
        "format": response_format,
        "upstream_format": upstream_format,
    }


def speech_request_body(request: dict) -> dict:
    """Build the upstream `/v2/audio/speech` JSON body."""
    return {
        "model": request["model"],
        "stream": True,
        "speech": {
            "input": request["input"],
            "voice": request["voice"],
            "response_format": request["upstream_format"],
            "sample_rate": TTS_SAMPLE_RATE,
        },
    }


def _speech_event_data(lines: list, chunks: list, state: dict) -> None:
    if not lines:
        return
    data = "\n".join(lines)
    if data.strip() == "[DONE]":
        state["done_marker"] = True
        return
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("语音响应事件不是有效的 JSON") from None
    if not isinstance(payload, dict):
        raise ValueError("语音响应事件必须是 JSON 对象")
    kind = payload.get("type")
    if kind == "speech.audio.delta":
        audio = payload.get("audio")
        if not isinstance(audio, dict):
            raise ValueError("语音响应缺少 audio 对象")
        encoded = audio.get("data")
        if not isinstance(encoded, str) or not encoded:
            raise ValueError("语音音频分片为空")
        try:
            chunk = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("语音音频分片不是有效的 base64") from None
        if not chunk:
            raise ValueError("语音音频分片为空")
        chunks.append(chunk)
    elif kind == "speech.audio.done":
        state["done_event"] = True
    elif kind == "error":
        error = payload.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("msg") or "上游语音合成失败"
        else:
            message = str(error or "上游语音合成失败")
        raise ValueError(f"上游语音合成失败：{message}")


def parse_speech_sse(raw: bytes) -> bytes:
    """Decode one upstream speech SSE stream, requiring deltas, done event and [DONE]."""
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise ValueError("语音响应不是有效的 UTF-8") from None
    chunks = []
    state = {"done_event": False, "done_marker": False}
    lines = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r")
        if not line:
            _speech_event_data(lines, chunks, state)
            lines = []
            continue
        if line.startswith("data:"):
            value = line[5:]
            if value.startswith(" "):
                value = value[1:]
            lines.append(value)
    _speech_event_data(lines, chunks, state)
    if not chunks:
        raise ValueError("语音响应未返回音频分片")
    if not state["done_event"]:
        raise ValueError("语音响应未收到 speech.audio.done 事件")
    if not state["done_marker"]:
        raise ValueError("语音响应未收到 [DONE] 标记")
    return b"".join(chunks)


def wrap_wav(pcm: bytes, *, sample_rate: int = TTS_SAMPLE_RATE,
             channels: int = 1, bits: int = 16) -> bytes:
    """Wrap raw PCM16 mono audio in a RIFF/WAVE header."""
    if not isinstance(pcm, (bytes, bytearray)):
        raise ValueError("WAV 音频数据必须是字节")
    data = bytes(pcm)
    block_align = channels * (bits // 8)
    byte_rate = sample_rate * block_align
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(data), b"WAVE", b"fmt ", 16, 1, channels,
        sample_rate, byte_rate, block_align, bits, b"data", len(data),
    )
    return header + data


def speech_media_type(response_format: str) -> str:
    return {"mp3": "audio/mpeg", "wav": "audio/wav", "pcm": "audio/pcm"}[response_format]


def _bounded_audio_filename(stem: str, extension: str) -> str:
    suffix = f".{extension}"
    return stem[:200 - len(suffix)] + suffix


def parse_audio_upload(filename, content_type) -> tuple[str, str, str]:
    """Derive an allowed audio extension, MIME type and safe multipart filename."""
    raw_name = filename if isinstance(filename, str) else ""
    base = raw_name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if _has_any_control(base):
        raise ValueError("音频文件名包含无效字符")
    stem, dot, suffix = base.rpartition(".")
    extension = suffix.lower() if dot and stem and suffix else ""
    if extension:
        if extension not in AUDIO_MIME_BY_EXT:
            raise ValueError(
                "不支持的音频文件格式；支持 wav、mp3、m4a、flv、mp4、wma、3gp、amr、aac、opus、ogg、flac")
        return extension, AUDIO_MIME_BY_EXT[extension], _bounded_audio_filename(stem, extension)
    mime = str(content_type or "").split(";", 1)[0].strip().lower()
    derived = _AUDIO_EXT_BY_MIME.get(mime)
    if derived:
        return derived, AUDIO_MIME_BY_EXT[derived], _bounded_audio_filename(base or "audio", derived)
    raise ValueError(
        "无法从文件名或 Content-Type 判断音频格式；支持 wav、mp3、m4a、flv、mp4、wma、3gp、amr、aac、opus、ogg、flac")


def parse_asr_reply(payload) -> str:
    """Return the transcript text from one synchronous ASR reply."""
    if not isinstance(payload, dict):
        raise ValueError("ASR 响应必须是 JSON 对象")
    media_generation.check_envelope(payload)
    for source in (payload, payload.get("data")):
        if isinstance(source, dict) and isinstance(source.get("text"), str):
            return source["text"]
    raise ValueError("ASR 响应缺少 text 字段")


def strip_asr_timestamps(text: str) -> str:
    """Remove leading `[start,end(,speaker)?]` prefixes line by line, preserving the rest."""
    if not isinstance(text, str):
        raise ValueError("ASR 文本必须是字符串")
    return "".join(_TIMESTAMP_PREFIX.sub("", line) for line in text.splitlines(keepends=True))


def parse_presigned_reply(payload) -> tuple[str, str]:
    """Return `(upload_url, download_url)` from a presigned URL reply."""
    if not isinstance(payload, dict):
        raise ValueError("预签名响应必须是 JSON 对象")
    media_generation.check_envelope(payload)
    sources = []
    if isinstance(payload.get("data"), dict):
        sources.append(payload["data"])
    sources.append(payload)
    for source in sources:
        items = source.get("items")
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            continue
        upload_url = items[0].get("upload_url")
        download_url = items[0].get("download_url")
        if (isinstance(upload_url, str) and upload_url.strip()
                and isinstance(download_url, str) and download_url.strip()):
            return upload_url.strip(), download_url.strip()
    raise ValueError("预签名响应缺少 upload_url 或 download_url")


def parse_async_task_create(payload) -> str:
    """Return the task id from one async ASR task creation reply."""
    if not isinstance(payload, dict):
        raise ValueError("异步语音任务响应必须是 JSON 对象")
    media_generation.check_envelope(payload)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    for source in (data, payload):
        task_id = source.get("task_id")
        if isinstance(task_id, str) and task_id.strip():
            return task_id.strip()
    raise ValueError("异步语音任务响应缺少 task_id")


def _async_task_error(sources) -> tuple[str, object]:
    message, code = "", None
    for source in sources:
        if not isinstance(source, dict):
            continue
        value = source.get("error")
        if isinstance(value, dict):
            if code in (None, ""):
                code = value.get("code") if value.get("code") not in (None, "") else value.get("error_code")
            if not message:
                raw_message = value.get("message") or value.get("msg")
                if isinstance(raw_message, str) and raw_message.strip():
                    message = raw_message.strip()
        elif isinstance(value, str) and value.strip() and not message:
            message = value.strip()
        if code in (None, "") and source.get("error_code") not in (None, ""):
            code = source.get("error_code")
        if not message:
            for key in ("message", "msg"):
                raw_message = source.get(key)
                if isinstance(raw_message, str) and raw_message.strip() and raw_message.strip().lower() != "ok":
                    message = raw_message.strip()
                    break
    return message[:500], code


def parse_async_task_query(payload) -> dict:
    """Normalize one async ASR task query reply."""
    if not isinstance(payload, dict):
        raise ValueError("异步语音任务查询响应必须是 JSON 对象")
    media_generation.check_envelope(payload)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    nested = data.get("data") if isinstance(data.get("data"), dict) else None
    raw_status = data.get("status")
    if raw_status is None and nested is not None:
        raw_status = nested.get("status")
    if raw_status is None:
        raw_status = payload.get("status")
    status = raw_status.strip().lower() if isinstance(raw_status, str) else ""
    text = None
    for source in (data, nested, payload):
        if not isinstance(source, dict):
            continue
        transcription = source.get("audio_transcription")
        if isinstance(transcription, dict) and isinstance(transcription.get("text"), str):
            text = transcription["text"]
            break
    task_id = data.get("task_id") or payload.get("task_id")
    error, code = _async_task_error((data, nested, payload))
    if code in (None, ""):
        inner_code = data.get("code")
        if inner_code not in (None, 0, "0", ""):
            code = inner_code
    if text is None and status in ("completed", "succeeded"):
        raise ValueError("异步语音任务已完成但缺少识别文本")
    return {
        "task_id": task_id.strip() if isinstance(task_id, str) and task_id.strip() else None,
        "status": status,
        "text": text,
        "error": error,
        "upstream_code": code,
    }
