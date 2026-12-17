"""Video capability contracts for the Miora `/miora/v1` media task API."""
from __future__ import annotations

import math

from . import media_generation, miora

VIDEO_CAPABILITY_KEY = "video.generate"
ARTIFACT_MAX_BYTES = 512 * 1024 * 1024
STATUS_MAP = {
    "succeeded": "completed", "completed": "completed",
    "failed": "failed", "cancelled": "failed", "canceled": "failed",
    "queued": "in_progress", "pending": "in_progress", "processing": "in_progress",
    "running": "in_progress",
}

_FIELD_SPECS = {
    "first_frame": ("image", "首帧图片", ("firstFrameImage",)),
    "last_frame": ("image", "尾帧图片", ("lastFrameImage",)),
    "reference_images": ("image", "参考图片", ("referenceImage", "referenceImages")),
    "reference_videos": ("video", "参考视频", ("referenceVideo", "referenceVideos")),
    "reference_audios": ("audio", "参考音频", ("referenceAudio", "referenceAudios")),
}


def video_capability(capabilities) -> dict | None:
    if not isinstance(capabilities, dict):
        return None
    capability = capabilities.get(VIDEO_CAPABILITY_KEY)
    return capability if isinstance(capability, dict) else None


def video_models(capabilities) -> dict:
    capability = video_capability(capabilities)
    models = capability.get("models") if isinstance(capability, dict) else None
    return models if isinstance(models, dict) else {}


def video_model(capabilities, model_id) -> dict | None:
    model = video_models(capabilities).get(model_id)
    return model if isinstance(model, dict) else None


def default_video_model(capabilities) -> str | None:
    capability = video_capability(capabilities)
    model = capability.get("default_model") if isinstance(capability, dict) else None
    return model if isinstance(model, str) and model.strip() else None


def _clean_prompt(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("prompt 必须是非空字符串")
    if len(value) > media_generation.MAX_PROMPT_CHARS or media_generation.has_control_chars(value):
        raise ValueError("prompt 长度或字符无效")
    return value


def _parse_seconds(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("seconds 必须是整数")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("seconds 必须是整数")
        try:
            seconds = int(text)
        except ValueError:
            raise ValueError("seconds 必须是整数") from None
    elif isinstance(value, float):
        if not value.is_integer():
            raise ValueError("seconds 必须是整数")
        seconds = int(value)
    elif isinstance(value, int):
        seconds = value
    else:
        raise ValueError("seconds 必须是整数")
    return seconds


def _clean_optional_text(value, field: str, limit: int):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    text = value.strip()
    if not text or len(text) > limit or media_generation.has_control_chars(text):
        raise ValueError(f"{field} 必须是不超过 {limit} 字符的非空字符串")
    return text


def _clean_ref(value, field: str):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须是非空字符串")
    text = value.strip()
    if len(text) > miora.MAX_REFERENCE_CHARS:
        raise ValueError(f"{field} 引用超过长度上限")
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError(f"{field} 包含无效字符")
    return text


def _clean_ref_list(payload: dict, field: str) -> list:
    value = payload.get(field)
    if value is None:
        return []
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field} 必须是非空数组")
    return [_clean_ref(item, field) for item in value]


def parse_video_request(payload: dict, model: str) -> dict:
    """Parse public `/v1/videos` fields for a Miora capability model."""
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    prompt = _clean_prompt(payload.get("prompt"))
    seconds = _parse_seconds(payload.get("seconds"))
    resolution = _clean_optional_text(payload.get("resolution"), "resolution", 16)
    aspect_ratio = _clean_optional_text(payload.get("aspect_ratio"), "aspect_ratio", 32)

    enable_audio, audio = payload.get("enable_audio"), payload.get("audio")
    for field, value in (("enable_audio", enable_audio), ("audio", audio)):
        if value is not None and type(value) is not bool:
            raise ValueError(f"{field} 必须是布尔值")
    if enable_audio is not None and audio is not None and enable_audio != audio:
        raise ValueError("audio 与 enable_audio 不能冲突")
    audio_value = audio if audio is not None else enable_audio

    image_url = _clean_ref(payload.get("image_url"), "image_url")
    first_frame = _clean_ref(payload.get("first_frame"), "first_frame")
    last_frame = _clean_ref(payload.get("last_frame"), "last_frame")
    if image_url is not None and first_frame is not None:
        raise ValueError("image_url 与 first_frame 只能提供一个")
    first_frame = first_frame if first_frame is not None else image_url
    if last_frame is not None and first_frame is None:
        raise ValueError("last_frame 需要同时提供首帧图像（image_url 或 first_frame）")

    reference_images = _clean_ref_list(payload, "reference_images")
    reference_videos = _clean_ref_list(payload, "reference_videos")
    reference_audios = _clean_ref_list(payload, "reference_audios")
    has_references = bool(reference_images or reference_videos or reference_audios)
    has_frames = first_frame is not None or last_frame is not None
    if has_frames and has_references:
        raise ValueError("首帧/尾帧与参考素材不能同时提供")
    mode = "frames" if has_frames else "reference" if has_references else "text"
    if mode == "text" and prompt is None:
        raise ValueError("prompt 与首帧/尾帧或参考素材至少提供一个")
    return {
        "model": model,
        "mode": mode,
        "prompt": prompt,
        "seconds": seconds,
        "resolution": resolution,
        "aspect_ratio": aspect_ratio,
        "audio": audio_value,
        "first_frame": first_frame,
        "last_frame": last_frame,
        "reference_images": reference_images,
        "reference_videos": reference_videos,
        "reference_audios": reference_audios,
    }


def _match_choice(value, allowed):
    if not isinstance(value, str):
        return None
    if value in allowed:
        return value
    folded = value.casefold()
    return next((item for item in allowed if isinstance(item, str) and item.casefold() == folded), None)


def _range_bounds(capabilities: dict, key: str):
    value = capabilities.get(key)
    if not isinstance(value, dict):
        return None, None
    low = value.get("min")
    high = value.get("max")
    low = low if isinstance(low, int) and not isinstance(low, bool) and low >= 0 else None
    high = high if isinstance(high, int) and not isinstance(high, bool) and high >= 0 else None
    return low, high


def _check_count(capabilities: dict, items: list, range_key: str, label: str):
    if not items:
        return
    low, high = _range_bounds(capabilities, range_key)
    minimum = low if low is not None else 1
    maximum = high if high is not None else 100
    if len(items) < minimum or len(items) > maximum:
        raise ValueError(f"{label}数量必须在 {minimum} 到 {maximum} 个之间")


def _check_constraints(capabilities: dict, model_id: str, mode: str, request: dict):
    if mode == "text":
        task_type = "text_to_video"
    elif mode == "frames":
        task_type = "first_last_frame_to_video" if request.get("last_frame") else "image_to_video"
    else:
        task_type = "reference_to_video"
    for constraint in capabilities.get("constraints") or []:
        if not isinstance(constraint, dict):
            continue
        when = constraint.get("when")
        if isinstance(when, dict):
            matched = True
            for key, expected in when.items():
                if key == "taskType":
                    if expected != task_type:
                        matched = False
                        break
                    continue
                param = "aspect_ratio" if key in ("aspectRatio", "aspect_ratio") else key
                value = request.get(param)
                if isinstance(expected, list):
                    if value not in expected:
                        matched = False
                        break
                elif value != expected:
                    matched = False
                    break
            if not matched:
                continue
        then = constraint.get("then")
        if not isinstance(then, dict):
            continue
        for key, allowed in then.items():
            param = "aspect_ratio" if key in ("aspectRatio", "aspect_ratio") else key
            value = request.get(param)
            if value is None or not isinstance(allowed, list):
                continue
            if value not in allowed:
                choices = " / ".join(str(item) for item in allowed)
                raise ValueError(f"模型 {model_id} 在当前模式下不支持 {param}={value}，可选：{choices}")


def _positive_int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _preprocess_max(capabilities: dict, key: str):
    preprocess = capabilities.get(key)
    if isinstance(preprocess, dict):
        return _positive_int(preprocess.get("maxSizeBytes"))
    return None


def _field_max_bytes(capabilities: dict, field: str, kind: str) -> int:
    if field in ("first_frame", "last_frame"):
        values = [_positive_int(capabilities.get("inputImageMaxSizeBytes")),
                  _preprocess_max(capabilities, "inputImagePreprocess")]
    elif field == "reference_images":
        values = [_preprocess_max(capabilities, "referenceImagePreprocess"),
                  _preprocess_max(capabilities, "inputImagePreprocess"),
                  _positive_int(capabilities.get("inputImageMaxSizeBytes"))]
    elif field == "reference_videos":
        values = [_preprocess_max(capabilities, "referenceVideoPreprocess")]
    else:
        values = [_preprocess_max(capabilities, "referenceAudioPreprocess")]
    known = [value for value in values if value is not None]
    return min(known) if known else miora.MAX_INPUT_BYTES[kind]


def _allowed_formats(capabilities: dict, kind: str, keys: tuple) -> set:
    base = set(miora.ALLOWED_FORMATS[kind])
    formats = capabilities.get("inputFileFormats")
    if isinstance(formats, dict):
        for key in keys:
            declared = formats.get(key)
            if isinstance(declared, list) and declared:
                allowed = {miora.normalize_format(item) for item in declared if isinstance(item, str)}
                return allowed & base
    return base


def validate_video_request(model_entry: dict, request: dict,
                           media_inputs: dict | None = None) -> dict:
    """Validate one capability request against one model's declared capability fields."""
    capabilities = model_entry.get("capabilities") if isinstance(model_entry, dict) else {}
    capabilities = capabilities if isinstance(capabilities, dict) else {}
    model_id = str(model_entry.get("model_id") or request.get("model") or "")
    resolved = dict(request)
    mode = resolved["mode"]
    prompt = resolved.get("prompt")

    if prompt is not None:
        limit = _positive_int(capabilities.get("promptLengthLimit"))
        if limit is not None and len(prompt) > limit:
            raise ValueError(f"prompt 超过模型 {model_id} 的长度上限 {limit}")

    if mode == "text":
        if capabilities.get("supportsTextToVideo") is False:
            raise ValueError(f"模型 {model_id} 不支持文生视频")
    elif mode == "frames":
        if capabilities.get("supportsImageUrl") is False:
            raise ValueError(f"模型 {model_id} 不支持首帧图片输入")
        if resolved.get("last_frame") is not None and capabilities.get("supportsLastImageUrl") is False:
            raise ValueError(f"模型 {model_id} 不支持尾帧图片输入")
    else:
        if resolved.get("reference_images"):
            if capabilities.get("supportsReferenceImages") is False:
                raise ValueError(f"模型 {model_id} 不支持参考图片")
            _check_count(capabilities, resolved["reference_images"],
                         "referenceImagesRange", "参考图片")
        if resolved.get("reference_videos"):
            if capabilities.get("supportsReferenceVideos") is False:
                raise ValueError(f"模型 {model_id} 不支持参考视频")
            _check_count(capabilities, resolved["reference_videos"],
                         "referenceVideosRange", "参考视频")
        if resolved.get("reference_audios"):
            if capabilities.get("supportsReferenceAudios") is False:
                raise ValueError(f"模型 {model_id} 不支持参考音频")
            _check_count(capabilities, resolved["reference_audios"],
                         "referenceAudiosRange", "参考音频")

    if resolved.get("seconds") is not None:
        seconds = resolved["seconds"]
        low, high = _range_bounds(capabilities, "secondsRange")
        low = low if low is not None else 1
        high = high if high is not None else media_generation.MAX_VIDEO_SECONDS
        if seconds < low or seconds > high:
            raise ValueError(f"seconds 必须在 {low} 到 {high} 之间")
        allowed = capabilities.get("allowedSeconds")
        if isinstance(allowed, list) and allowed:
            choices = sorted({int(item) for item in allowed
                              if isinstance(item, (int, float)) and not isinstance(item, bool)
                              and float(item).is_integer()})
            if choices and seconds not in choices:
                raise ValueError(f"seconds 仅支持 {'、'.join(str(item) for item in choices)}")
        by_resolution = capabilities.get("allowedSecondsByResolution")
        if isinstance(by_resolution, dict):
            effective = resolved.get("resolution") or capabilities.get("defaultResolution")
            values = by_resolution.get(effective) if isinstance(effective, str) else None
            if isinstance(values, list) and values:
                choices = sorted({int(item) for item in values
                                  if isinstance(item, (int, float)) and not isinstance(item, bool)
                                  and float(item).is_integer()})
                if choices and seconds not in choices:
                    raise ValueError(
                        f"resolution={effective} 时 seconds 仅支持 {'、'.join(str(item) for item in choices)}")

    if resolved.get("resolution") is not None:
        allowed = capabilities.get("resolutions") or capabilities.get("allowedResolutions")
        if isinstance(allowed, list) and allowed:
            canonical = _match_choice(resolved["resolution"], allowed)
            if canonical is None:
                choices = " / ".join(str(item) for item in allowed)
                raise ValueError(f"resolution 必须是 {choices} 之一")
            resolved["resolution"] = canonical

    if resolved.get("aspect_ratio") is not None:
        if capabilities.get("supportsAspectRatioParam") is False:
            raise ValueError(f"模型 {model_id} 不支持 aspect_ratio 参数")
        if mode == "frames" and capabilities.get("supportsAspectRatioWithFrames") is False:
            raise ValueError(f"模型 {model_id} 在首尾帧模式下不支持 aspect_ratio 参数")
        allowed = capabilities.get("aspectRatios")
        if isinstance(allowed, list) and allowed:
            canonical = _match_choice(resolved["aspect_ratio"], allowed)
            if canonical is None:
                choices = " / ".join(str(item) for item in allowed)
                raise ValueError(f"aspect_ratio 必须是 {choices} 之一")
            resolved["aspect_ratio"] = canonical
        _check_constraints(capabilities, model_id, mode, resolved)

    if resolved.get("audio") is not None:
        if capabilities.get("supportsAudioControl") is not True:
            raise ValueError(f"模型 {model_id} 不支持音频控制参数 audio")

    if media_inputs:
        for field, (kind, label, format_keys) in _FIELD_SPECS.items():
            inputs = media_inputs.get(field) or []
            if not inputs:
                continue
            allowed = _allowed_formats(capabilities, kind, format_keys)
            max_bytes = _field_max_bytes(capabilities, field, kind)
            for item in inputs:
                fmt = item.get("format")
                if fmt not in allowed:
                    choices = " / ".join(sorted(allowed)) if allowed else "无"
                    raise ValueError(f"{label}格式 {fmt} 不受模型 {model_id} 支持，仅支持 {choices}")
                if int(item.get("size") or 0) > max_bytes:
                    raise ValueError(f"{label}超过模型 {model_id} 的大小上限（{max_bytes} 字节）")
    return resolved


def build_video_params(request: dict, media_keys: dict) -> dict:
    """Build the `params` object for one `video.generate` capability task."""
    mode = request["mode"]
    params = {"type": mode}
    for field in ("prompt", "seconds", "resolution", "aspect_ratio", "audio"):
        value = request.get(field)
        if value is not None:
            params[field] = value
    if mode == "frames":
        params["first_frame"] = {"file_key": media_keys["first_frame"]}
        if request.get("last_frame") is not None:
            params["last_frame"] = {"file_key": media_keys["last_frame"]}
    elif mode == "reference":
        for field in ("reference_images", "reference_videos", "reference_audios"):
            keys = media_keys.get(field) or []
            if keys:
                params[field] = [{"file_key": key} for key in keys]
    return params


def _actual_credit(task: dict):
    billing = task.get("billing")
    if not isinstance(billing, dict):
        return None
    value = billing.get("actual_credit")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    credit = float(value)
    if not math.isfinite(credit) or credit < 0:
        return None
    return credit


def task_failure_message(task: dict, status: str) -> str:
    for key in ("error", "message", "fail_reason"):
        value = task.get(key)
        if isinstance(value, dict):
            value = value.get("message")
        if isinstance(value, str) and value.strip():
            return value.strip()[:500]
    return "视频任务已取消" if status in ("cancelled", "canceled") else ""


def parse_capability_task(payload, task_id: str):
    """Return (public status, artifact urls, actual credit, failure message)."""
    tasks = miora.parse_batch_get(payload)
    task = next((row for row in tasks
                 if row.get("task_id") == task_id or row.get("id") == task_id), None)
    if task is None:
        raise ValueError("视频任务响应缺少目标任务")
    raw_status = task.get("status")
    status = raw_status.strip().lower() if isinstance(raw_status, str) else ""
    public = STATUS_MAP.get(status, "in_progress")
    urls = []
    artifacts = task.get("artifacts")
    if isinstance(artifacts, list):
        for item in artifacts:
            if not isinstance(item, dict) or item.get("expired") is True:
                continue
            url = item.get("url")
            kind = item.get("kind")
            if isinstance(url, str) and url and kind in (None, "video"):
                urls.append(url)
    return public, urls, _actual_credit(task), task_failure_message(task, status)
