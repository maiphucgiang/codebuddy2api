#!/usr/bin/env python3
"""Audio endpoints, merge-layers tasks, image fields and preview simulation."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio
import base64
import json
import math
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

import converter
from app import audio, media_store, miora_media
from app.inference_resources import RequestResources
from tests import test_miora_image as miora_tests
from tests.test_miora_image import DATA_URI, MioraFixture, PNG_BYTES, static_caps

COS = miora_tests.COS
PROFILES = ("cn-cli", "cn-work", "intl-cli", "intl-work")
AUTH_HEADERS = {"Authorization": "Bearer preview-aurora-0"}


def speech_sse_chunks(payload: bytes, *, split=True, done=True, marker=True):
    pieces = [payload]
    if split and len(payload) > 1:
        middle = len(payload) // 2
        pieces = [payload[:middle], payload[middle:]]
    lines = []
    for piece in pieces:
        event = {"type": "speech.audio.delta",
                 "audio": {"data": base64.b64encode(piece).decode("ascii")}}
        lines.append(f"data: {json.dumps(event)}\n\n".encode())
    if done:
        lines.append(b'data: {"type":"speech.audio.done"}\n\n')
    if marker:
        lines.append(b"data: [DONE]\n\n")
    return b"".join(lines)


class OversizeInputStream(httpx.AsyncByteStream):
    """Yield one chunk, then fail if a reader tries to pull more."""

    def __init__(self, chunk: bytes):
        self.chunk = chunk
        self.chunks_read = 0
        self.closed = False

    async def __aiter__(self):
        self.chunks_read += 1
        yield self.chunk
        self.chunks_read += 1
        raise AssertionError("response reader kept reading past the size limit")

    async def aclose(self):
        self.closed = True


class ContractTests(unittest.TestCase):
    """Pure contracts for speech, transcription, merge layers and image controls."""

    def test_speech_request_validation_and_defaults(self):
        parsed = audio.parse_speech_request({"input": "hello", "voice": "alloy", "model": "tts-1"})
        self.assertEqual(parsed["model"], audio.TTS_MODEL)
        self.assertEqual(parsed["voice"], audio.TTS_DEFAULT_VOICE)
        self.assertEqual(parsed["format"], "mp3")
        self.assertEqual(parsed["upstream_format"], "mp3")
        body = audio.speech_request_body(parsed)
        self.assertEqual(body["model"], audio.TTS_MODEL)
        self.assertTrue(body["stream"])
        self.assertEqual(body["speech"]["response_format"], "mp3")
        self.assertEqual(body["speech"]["sample_rate"], 24000)
        custom = audio.parse_speech_request({
            "input": "line1\nline2", "voice": "custom_voice", "response_format": "WAV",
            "speed": 1, "stream_format": "audio",
        })
        self.assertEqual(custom["voice"], "custom_voice")
        self.assertEqual(custom["format"], "wav")
        self.assertEqual(custom["upstream_format"], "pcm")
        self.assertEqual(custom["input"], "line1\nline2")
        self.assertEqual(audio.parse_speech_request({"input": "x", "response_format": "pcm"})["upstream_format"], "pcm")
        for model in ("tts-1-hd", "gpt-4o-mini-tts", "gpt-4o-mini-tts-2025-12-15", audio.TTS_MODEL):
            self.assertEqual(audio.parse_speech_request({"input": "x", "model": model})["model"],
                             audio.TTS_MODEL)

    def test_speech_validation_errors(self):
        bad = [
            {"input": ""}, {"input": "   "}, {"input": "x" * 4097}, {"input": "bad\x01"},
            {"input": "x", "model": "unknown"},
            {"input": "x", "voice": ""}, {"input": "x", "voice": "a" * 65},
            {"input": "x", "voice": "bad\nvoice"},
            {"input": "x", "response_format": "opus"},
            {"input": "x", "response_format": "aac"},
            {"input": "x", "response_format": "flac"},
            {"input": "x", "response_format": "wav2"},
            {"input": "x", "speed": 2}, {"input": "x", "speed": 0.5},
            {"input": "x", "speed": True}, {"input": "x", "speed": float("nan")},
            {"input": "x", "stream_format": "sse"},
            {"input": "x", "unknown": 1},
        ]
        for payload in bad:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    audio.parse_speech_request(payload)

    def test_speech_sse_parsing(self):
        payload = b"pcm-payload"
        self.assertEqual(audio.parse_speech_sse(speech_sse_chunks(payload)), payload)
        self.assertEqual(audio.parse_speech_sse(speech_sse_chunks(payload, split=False)), payload)
        for raw in (
            speech_sse_chunks(payload, done=False),
            speech_sse_chunks(payload, marker=False),
            b"",
            b"data: not-json\n\n",
            b'data: {"type":"speech.audio.delta","audio":{"data":"@@@"}}\n\n',
            b'data: {"type":"speech.audio.delta","audio":{"data":""}}\n\n'
            b'data: {"type":"speech.audio.done"}\n\ndata: [DONE]\n\n',
            b'data: {"type":"error","error":{"message":"bad"}}\n\n',
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    audio.parse_speech_sse(raw)

    def test_wav_wrapper_header(self):
        pcm = b"\x01\x02\x03\x04\x05\x06"
        wav = audio.wrap_wav(pcm)
        self.assertEqual(len(wav), 44 + len(pcm))
        self.assertEqual(wav[:4], b"RIFF")
        self.assertEqual(wav[4:8], (36 + len(pcm)).to_bytes(4, "little"))
        self.assertEqual(wav[8:12], b"WAVE")
        self.assertEqual(wav[12:16], b"fmt ")
        self.assertEqual(int.from_bytes(wav[20:22], "little"), 1)
        self.assertEqual(int.from_bytes(wav[22:24], "little"), 1)
        self.assertEqual(int.from_bytes(wav[24:28], "little"), 24000)
        self.assertEqual(int.from_bytes(wav[34:36], "little"), 16)
        self.assertEqual(wav[36:40], b"data")
        self.assertEqual(int.from_bytes(wav[40:44], "little"), len(pcm))
        self.assertTrue(wav.endswith(pcm))
        self.assertEqual(audio.speech_media_type("mp3"), "audio/mpeg")
        self.assertEqual(audio.speech_media_type("wav"), "audio/wav")
        self.assertEqual(audio.speech_media_type("pcm"), "audio/pcm")

    def test_audio_upload_format_detection(self):
        for extension in audio.SUPPORTED_AUDIO_EXTENSIONS:
            ext, mime, name = audio.parse_audio_upload(f"voice.{extension}", "application/octet-stream")
            self.assertEqual(ext, extension)
            self.assertEqual(mime, audio.AUDIO_MIME_BY_EXT[extension])
            self.assertEqual(name, f"voice.{extension}")
        self.assertEqual(audio.parse_audio_upload("voice", "audio/mpeg")[0:2], ("mp3", "audio/mpeg"))
        self.assertEqual(audio.parse_audio_upload("", "audio/wav")[0:2], ("wav", "audio/wav"))
        self.assertEqual(audio.parse_audio_upload("C:\\path\\voice.OGG", "audio/ogg")[0:2],
                         ("ogg", "audio/ogg"))
        for filename, mime in (("voice.txt", "audio/wav"), ("voice", "text/plain"),
                               ("voice", "application/octet-stream"), ("bad\x01.wav", "audio/wav")):
            with self.subTest(filename=filename, mime=mime):
                with self.assertRaises(ValueError):
                    audio.parse_audio_upload(filename, mime)

    def test_audio_upload_filename_truncation_preserves_extension(self):
        ext, mime, name = audio.parse_audio_upload("a" * 300 + ".mp3", "application/octet-stream")
        self.assertEqual((ext, mime), ("mp3", "audio/mpeg"))
        self.assertEqual(name, "a" * 196 + ".mp3")
        self.assertEqual(len(name), 200)
        self.assertEqual(audio.parse_audio_upload("recording", "audio/mpeg")[2], "recording.mp3")
        self.assertEqual(audio.parse_audio_upload("", "audio/wav")[2], "audio.wav")
        self.assertEqual(audio.parse_audio_upload("C:\\path\\voice.OGG", "audio/ogg")[2],
                         "voice.ogg")
        derived = audio.parse_audio_upload("b" * 300, "audio/wav")[2]
        self.assertEqual(derived, "b" * 196 + ".wav")
        self.assertEqual(len(derived), 200)

    def test_asr_parsers_and_timestamp_stripping(self):
        self.assertEqual(audio.parse_asr_reply({"text": "你好"}), "你好")
        self.assertEqual(audio.parse_asr_reply({"code": 0, "text": "你好"}), "你好")
        self.assertEqual(audio.parse_asr_reply({"code": 0, "data": {"text": "嵌套"}}), "嵌套")
        with self.assertRaises(ValueError):
            audio.parse_asr_reply({"text": 1})
        with self.assertRaises(Exception):
            audio.parse_asr_reply({"code": 15053, "msg": "ASR recognition failed"})
        self.assertEqual(audio.strip_asr_timestamps("[0:0.000,0:2.960]  你好\n"), "你好\n")
        self.assertEqual(audio.strip_asr_timestamps("[0:0.000,0:2.960,0]  hi\nnext\n"), "hi\nnext\n")
        self.assertEqual(audio.strip_asr_timestamps("plain\n[1:02.500,1:03.000]\t中文\n"),
                         "plain\n中文\n")
        self.assertEqual(audio.strip_asr_timestamps("[bad] keep\n"), "[bad] keep\n")

    def test_async_asr_parsers(self):
        self.assertEqual(audio.parse_presigned_reply({
            "code": 0, "data": {"items": [{"upload_url": " https://u ", "download_url": " https://d "}]}}),
            ("https://u", "https://d"))
        self.assertEqual(audio.parse_presigned_reply({
            "items": [{"upload_url": "https://u2", "download_url": "https://d2"}]}),
            ("https://u2", "https://d2"))
        self.assertEqual(audio.parse_async_task_create({"code": 0, "data": {"task_id": " t1 "}}), "t1")
        self.assertEqual(audio.parse_async_task_create({"task_id": "t2"}), "t2")
        parsed = audio.parse_async_task_query({
            "code": 0, "data": {
                "task_id": "t1", "status": "completed",
                "audio_transcription": {"text": "[0:0.000,0:2.960]  你好\n"},
                "usage": {"credit": 0.04}}})
        self.assertEqual(parsed["status"], "completed")
        self.assertEqual(parsed["text"], "[0:0.000,0:2.960]  你好\n")
        failed = audio.parse_async_task_query({
            "code": 0, "data": {"task_id": "t2", "status": "failed",
                                "error": {"code": "E_ASR", "message": "识别失败"}}})
        self.assertEqual(failed["error"], "识别失败")
        self.assertEqual(failed["upstream_code"], "E_ASR")
        with self.assertRaises(Exception):
            audio.parse_async_task_query({"code": 14003, "msg": "busy"})

    def test_merge_layers_validation_and_params(self):
        payload = {
            "width": 1024, "height": 768, "background": "#ffffff",
            "response_format": "b64_json",
            "layers": [
                {"image": "https://cos.example/a.png", "bbox": [0, 0, 100, 100],
                 "z_index": 2, "rotation": 45.5, "flip_h": True, "flip_v": False,
                 "opacity": 0.5},
                {"image": DATA_URI, "bbox": [1, 2, 3, 4]},
            ],
        }
        parsed = miora_media.validate_merge_layers_params(payload)
        self.assertEqual(parsed["width"], 1024)
        self.assertEqual(parsed["background"], "#ffffff")
        self.assertEqual(len(parsed["layers"]), 2)
        self.assertEqual(parsed["layers"][0]["z_index"], 2)
        self.assertEqual(parsed["layers"][0]["rotation"], 45.5)
        self.assertIs(parsed["layers"][0]["flip_h"], True)
        self.assertEqual(parsed["layers"][0]["opacity"], 0.5)
        params = miora_media.merge_layers_task_params(parsed, ["fk_a", "fk_b"])
        self.assertEqual(params["width"], 1024)
        self.assertEqual(params["background"], "#ffffff")
        self.assertEqual(params["layers"][0], {
            "media": {"file_key": "fk_a"}, "bbox": [0, 0, 100, 100],
            "z_index": 2, "rotation": 45.5, "flip_h": True, "flip_v": False, "opacity": 0.5})
        self.assertEqual(params["layers"][1], {
            "media": {"file_key": "fk_b"}, "bbox": [1, 2, 3, 4]})
        base = {"width": 100, "height": 100, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, 1]}]}
        invalid = [
            {**base, "width": 0}, {**base, "width": 8193}, {**base, "width": True},
            {**base, "height": 0}, {**base, "height": 8193}, {**base, "background": ""},
            {**base, "background": "x" * 65}, {**base, "layers": []},
            {**base, "layers": base["layers"] * 33}, {**base, "foo": 1},
            {**base, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1]}]},
            {**base, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, True]}]},
            {**base, "layers": [{"image": "", "bbox": [0, 0, 1, 1]}]},
            {**base, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, 1], "foo": 1}]},
            {**base, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, 1], "z_index": True}]},
            {**base, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, 1], "rotation": True}]},
            {**base, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, 1], "rotation": math.inf}]},
            {**base, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, 1], "flip_h": 1}]},
            {**base, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, 1], "opacity": 1.1}]},
            {**base, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, 1], "opacity": True}]},
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    miora_media.validate_merge_layers_params(payload)

    def test_image_output_format_and_footnote_contract(self):
        info = miora_media.static_image_model_info("hy-image-3.5-preview")
        params = miora_media.validate_image_params(
            info, "x", tool="text_to_image", output_format=" JPEG ", footnote=False)
        self.assertEqual(params["output_format"], "jpeg")
        self.assertEqual(params["footnote"], "false")
        params = miora_media.validate_image_params(
            info, "x", tool="text_to_image", output_format="jpg", footnote="  sample  ")
        self.assertEqual(params["output_format"], "jpg")
        self.assertEqual(params["footnote"], "sample")
        params = miora_media.validate_image_params(info, "x", tool="text_to_image", footnote=True)
        self.assertEqual(params["footnote"], "true")
        for kwargs in ({"output_format": "gif"}, {"output_format": 1},
                       {"footnote": "x" * 33}, {"footnote": "   "}, {"footnote": 1}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    miora_media.validate_image_params(info, "x", tool="text_to_image", **kwargs)
        no_mark = miora_media.static_image_model_info("hy-image-3.5")
        with self.assertRaises(ValueError) as caught:
            miora_media.validate_image_params(no_mark, "x", tool="text_to_image", footnote=False)
        self.assertEqual(str(caught.exception), "模型 hy-image-3.5 不支持水印控制参数 footnote")


class AudioFixture(MioraFixture):
    """Media fixture with routed speech, ASR and merge-layers upstream replies."""

    def setUp(self):
        super().setUp()
        self.allowed_profiles = set(PROFILES)
        self.media_root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = media_store.MediaStore(self.media_root)
        self.addCleanup(self.store.close)
        self.enterContext(patch.dict(converter.CONFIG, {
            "media_store": self.store, "media_public_base_url": "",
            "media_max_total_mb": 1024, "media_ttl_hours": 72,
        }))
        self.sleep = AsyncMock()
        self.enterContext(patch.object(converter, "_audio_sleep", self.sleep))
        self.calls = []
        self.speech_queue = []
        self.asr_queue = []
        self.presign_queue = []
        self.create_queue = []
        self.query_queue = []
        self.upload_queue = []
        self.miora_upload_queue = []
        self.miora_submit_queue = []
        self.miora_batch_queue = []
        self.task_counter = 0
        self.task_capabilities = {}
        self.capability_requests = []
        self.miora_uploads = []
        self.miora_puts = []
        self.miora_submits = []
        self.miora_batches = []
        self.asr_uploads = []
        self.capabilities_payload = static_caps()

    def _action(self, queue, request, default):
        if queue:
            item = queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            if callable(item):
                return item(request)
            if isinstance(item, tuple):
                status, payload, *rest = item
                headers = rest[0] if rest else None
                if isinstance(payload, (bytes, bytearray)):
                    return httpx.Response(status, content=bytes(payload), headers=headers)
                return httpx.Response(status, json=payload, headers=headers)
            return item
        return default()

    def handle_upstream(self, request):
        self.calls.append(request)
        path = request.url.path
        if path == "/miora/v1/capabilities":
            self.capability_requests.append(request)
            return httpx.Response(200, json=self.capabilities_payload)
        if path == "/v2/audio/speech":
            def default_speech():
                return httpx.Response(200, content=speech_sse_chunks(b"pcm-preview"),
                                      headers={"content-type": "text/event-stream"})
            return self._action(self.speech_queue, request, default_speech)
        if path == "/agenttool/v1/asr":
            def default_asr():
                return httpx.Response(200, json={
                    "text": "你好，这是同步识别结果。", "audio_duration_ms": 1200,
                    "voice_format": "wav", "response_time_ms": 50})
            return self._action(self.asr_queue, request, default_asr)
        if path == "/v2/as/support/presigned_url":
            def default_presign():
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"items": [{
                    "upload_url": f"{COS}/audio-uploads/up1?upload=1",
                    "download_url": f"{COS}/audio-uploads/up1"}]}})
            return self._action(self.presign_queue, request, default_presign)
        if path == "/v2/async/tasks/create":
            def default_create():
                self.task_counter += 1
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {
                    "task_id": f"asr-task-{self.task_counter}", "status": "processing"}})
            return self._action(self.create_queue, request, default_create)
        if path == "/v2/async/tasks/query":
            def default_query():
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {
                    "task_id": "asr-task-1", "status": "completed",
                    "audio_transcription": {
                        "text": "[0:0.000,0:2.960]  你好，这是一次语音接口连接测试。\n"},
                    "usage": {"credit": 0.04}}})
            return self._action(self.query_queue, request, default_query)
        if request.url.host == "cos.example" and path.startswith("/audio-uploads/"):
            self.asr_uploads.append((request, request.read()))
            def default_upload():
                return httpx.Response(200, json={"uploaded": True})
            return self._action(self.upload_queue, request, default_upload)
        if request.url.host == "cos.example" and path.endswith(".png"):
            return httpx.Response(200, content=PNG_BYTES)
        if path == "/miora/v1/uploads":
            body = json.loads(request.read() or b"{}")
            self.miora_uploads.append((request, body))
            def default_upload_init():
                key = "fk_" + str(body.get("sha256") or "")[:16]
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {
                    "file_key": key, "reused": False, "upload": {
                        "url": f"https://{request.url.host}/miora/uploads/{key}",
                        "method": "PUT", "headers": {"X-Upload-Token": "synthetic"}}}})
            return self._action(self.miora_upload_queue, request, default_upload_init)
        if path.startswith("/miora/uploads/"):
            self.miora_puts.append((request, request.read()))
            return httpx.Response(200, json={"uploaded": True})
        if path == "/miora/v1/tasks":
            body = json.loads(request.read() or b"{}")
            self.miora_submits.append((request, body))
            def default_submit():
                self.task_counter += 1
                task_id = f"miora-task-{self.task_counter}"
                self.task_capabilities[task_id] = body.get("capability")
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {
                    "task_id": task_id, "status": "processing", "next_poll_after_ms": 0}})
            return self._action(self.miora_submit_queue, request, default_submit)
        if path == "/miora/v1/tasks/batch-get":
            body = json.loads(request.read() or b"{}")
            self.miora_batches.append((request, body))
            def default_batch():
                task_id = (body.get("task_ids") or ["miora-task-1"])[0]
                capability = self.task_capabilities.get(task_id)
                credit = 0.0 if capability == miora_media.CAPABILITY_MERGE_LAYERS else 2.5
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"tasks": [{
                    "task_id": task_id, "status": "succeeded",
                    "artifacts": [{"kind": "image", "url": f"{COS}/images/{task_id}.png",
                                   "mime_type": "image/png"}],
                    "billing": {"actual_credit": credit}}]}})
            return self._action(self.miora_batch_queue, request, default_batch)
        return httpx.Response(501, json={"code": 501, "msg": f"unexpected {path}"})

    def configure_audio(self, profiles=PROFILES, **kwargs):
        self.configure(profiles=profiles, **kwargs)


class AudioEndpointTests(AudioFixture):
    def test_tts_formats_upstream_body_and_headers(self):
        payloads = {"pcm": b"raw-pcm-bytes", "wav": b"raw-pcm-for-wav", "mp3": b"ID3-mp3-bytes"}
        for response_format, data in payloads.items():
            with self.subTest(response_format=response_format):
                self.calls.clear()
                self.speech_queue = [(200, speech_sse_chunks(data), {"content-type": "text/event-stream"})]
                result = self.client.post("/v1/audio/speech", json={
                    "model": "tts-1", "input": "你好", "voice": "alloy",
                    "response_format": response_format})
                self.assertEqual(result.status_code, 200, result.text)
                request = self.calls[-1]
                self.assertEqual(request.url.path, "/v2/audio/speech")
                sent = json.loads(request.read())
                self.assertEqual(sent["model"], audio.TTS_MODEL)
                self.assertTrue(sent["stream"])
                self.assertEqual(sent["speech"]["input"], "你好")
                self.assertEqual(sent["speech"]["voice"], audio.TTS_DEFAULT_VOICE)
                self.assertEqual(sent["speech"]["sample_rate"], 24000)
                self.assertEqual(sent["speech"]["response_format"],
                                 "pcm" if response_format in ("pcm", "wav") else "mp3")
                for name in ("x-request-id", "x-conversation-id",
                             "x-conversation-request-id", "x-conversation-message-id"):
                    self.assertTrue(request.headers.get(name), name)
                if response_format == "wav":
                    self.assertEqual(result.headers["content-type"], "audio/wav")
                    self.assertTrue(result.content.startswith(b"RIFF"))
                    self.assertEqual(result.content[8:12], b"WAVE")
                    self.assertTrue(result.content.endswith(data))
                elif response_format == "pcm":
                    self.assertEqual(result.headers["content-type"], "audio/pcm")
                    self.assertEqual(result.content, data)
                else:
                    self.assertEqual(result.headers["content-type"], "audio/mpeg")
                    self.assertEqual(result.content, data)

    def test_tts_custom_voice_validation_and_upstream_errors(self):
        result = self.client.post("/v1/audio/speech", json={
            "input": "hello", "voice": "my_voice", "response_format": "pcm"})
        self.assertEqual(result.status_code, 200, result.text)
        sent = json.loads(self.calls[-1].read())
        self.assertEqual(sent["speech"]["voice"], "my_voice")
        before = len(self.calls)
        for payload in (
                {"input": ""}, {"input": "x", "model": "bad"}, {"input": "x", "response_format": "opus"},
                {"input": "x", "speed": 2}, {"input": "x", "stream_format": "sse"},
                {"input": "x", "field": 1}):
            result = self.client.post("/v1/audio/speech", json=payload)
            self.assertEqual(result.status_code, 400, (payload, result.text))
        self.assertEqual(len(self.calls), before)
        self.speech_queue = [(200, b'data: {"type":"error","error":{"message":"quota"}}\n\n')]
        failed = self.client.post("/v1/audio/speech", json={"input": "x"})
        self.assertEqual(failed.status_code, 502, failed.text)
        self.assertEqual(failed.json()["error"]["type"], "upstream_error")
        self.speech_queue = [(200, speech_sse_chunks(b"data", done=False))]
        missing = self.client.post("/v1/audio/speech", json={"input": "x"})
        self.assertEqual(missing.status_code, 502, missing.text)

    def test_tts_failover_pre_audio_and_no_replay_after_stream_error(self):
        self.add_account("cn2", "cn-cli")
        self.configure_audio(profiles=("cn2", "cn-cli"))
        self.enterContext(patch.dict(converter.CONFIG, {"failover_max": 2}))
        self.speech_queue = [
            (401, {"error": {"message": "token expired"}}),
            (200, speech_sse_chunks(b"ok-audio"), {"content-type": "text/event-stream"}),
        ]
        result = self.client.post("/v1/audio/speech", json={"input": "x"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.content, b"ok-audio")
        speech_requests = [r for r in self.calls if r.url.path == "/v2/audio/speech"]
        self.assertEqual(len(speech_requests), 2)
        self.assertNotEqual(speech_requests[0].headers["x-user-id"],
                            speech_requests[1].headers["x-user-id"])
        # A stream that opened then broke is not replayed on another account.
        self.calls.clear()
        self.speech_queue = [httpx.ReadError("broken stream")]
        broken = self.client.post("/v1/audio/speech", json={"input": "x"})
        self.assertEqual(broken.status_code, 502, broken.text)
        self.assertEqual(len([r for r in self.calls if r.url.path == "/v2/audio/speech"]), 1)

    def test_asr_sync_multipart_json_and_text(self):
        file_bytes = b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 64
        result = self.client.post("/v1/audio/transcriptions",
                                  files={"file": ("clip.wav", file_bytes, "audio/wav")})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), {"text": "你好，这是同步识别结果。"})
        request = next(r for r in self.calls if r.url.path == "/agenttool/v1/asr")
        self.assertTrue(request.headers["content-type"].startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="audio"', request.read())
        self.assertIn(b'filename="clip.wav"', request.read())
        self.assertIn(b"Content-Type: audio/wav", request.read())
        for name in ("x-request-id", "x-conversation-id",
                     "x-conversation-request-id", "x-conversation-message-id"):
            self.assertTrue(request.headers.get(name), name)
        plain = self.client.post("/v1/audio/transcriptions",
                                 files={"file": ("clip.wav", file_bytes, "audio/wav")},
                                 data={"response_format": "text", "model": "whisper-1"})
        self.assertEqual(plain.status_code, 200, plain.text)
        self.assertEqual(plain.headers["content-type"], "text/plain; charset=utf-8")
        self.assertEqual(plain.text, "你好，这是同步识别结果。")

    def test_asr_sync_failover_15053_and_async_fallback(self):
        self.add_account("cn2", "cn-cli")
        self.configure_audio(profiles=("cn2", "cn-cli"))
        self.enterContext(patch.dict(converter.CONFIG, {"failover_max": 2}))
        self.asr_queue = [
            (502, {"code": 15053, "msg": "ASR recognition failed"}),
            (200, {"text": "第二账号识别成功"}),
        ]
        result = self.client.post("/v1/audio/transcriptions",
                                  files={"file": ("clip.wav", b"RIFF" + b"\x00" * 32, "audio/wav")})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["text"], "第二账号识别成功")
        self.assertEqual(len([r for r in self.calls if r.url.path == "/agenttool/v1/asr"]), 2)
        # If every sync attempt fails, the async flow is still attempted.
        self.calls.clear()
        self.asr_queue = [(502, {"code": 15053, "msg": "ASR recognition failed"})] * 2
        self.presign_queue = [
            (200, {"code": 0, "data": {"items": [{
                "upload_url": f"{COS}/audio-uploads/up1", "download_url": f"{COS}/audio-uploads/up1"}]}}),
            (200, {"code": 0, "data": {"items": [{
                "upload_url": f"{COS}/audio-uploads/up2", "download_url": f"{COS}/audio-uploads/up2"}]}}),
        ]
        self.create_queue = [
            (404, {"code": 404, "msg": "async route missing"}),
            (200, {"code": 0, "data": {"task_id": "async-task-1"}}),
        ]
        result = self.client.post("/v1/audio/transcriptions",
                                  files={"file": ("clip.wav", b"RIFF" + b"\x00" * 32, "audio/wav")})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["text"], "你好，这是一次语音接口连接测试。\n")
        creates = [r for r in self.calls if r.url.path == "/v2/async/tasks/create"]
        self.assertEqual([r.headers["x-user-id"] for r in creates], ["cn2", "cn-cli"])
        for request in creates:
            for name in ("x-request-id", "x-conversation-id",
                         "x-conversation-request-id", "x-conversation-message-id"):
                self.assertTrue(request.headers.get(name), name)

    def test_asr_async_flow_for_large_files_and_text_response(self):
        self.enterContext(patch.object(converter, "AUDIO_ASR_SYNC_MAX_BYTES", 4))
        self.enterContext(patch.dict(converter.CONFIG, {"media_public_base_url": ""}))
        data = b"RIFF-large-audio"
        result = self.client.post("/v1/audio/transcriptions",
                                  files={"file": ("long.wav", data, "audio/wav")},
                                  data={"response_format": "text"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.text, "你好，这是一次语音接口连接测试。\n")
        self.assertFalse([r for r in self.calls if r.url.path == "/agenttool/v1/asr"])
        presign = next(r for r in self.calls if r.url.path == "/v2/as/support/presigned_url")
        sent = json.loads(presign.read())
        self.assertEqual(len(sent["object_keys"]), 1)
        self.assertTrue(sent["object_keys"][0].startswith("uploads/"))
        self.assertTrue(sent["object_keys"][0].endswith(".wav"))
        upload_request, upload_data = self.asr_uploads[-1]
        self.assertEqual(upload_request.method, "PUT")
        self.assertEqual(upload_data, data)
        self.assertEqual(upload_request.headers["content-type"], "audio/wav")
        create_request = next(r for r in self.calls if r.url.path == "/v2/async/tasks/create")
        create_body = json.loads(create_request.read())
        self.assertEqual(create_body["model"], "wb-asr")
        self.assertEqual(create_body["audio_transcription"], {
            "audio_url": f"{COS}/audio-uploads/up1", "channel_num": 1, "speaker_diarization": 0})
        query_request = next(r for r in self.calls if r.url.path == "/v2/async/tasks/query")
        self.assertEqual(json.loads(query_request.read()), {"task_id": "asr-task-1"})

    def test_asr_async_poll_rate_limit_transient_and_failure(self):
        self.enterContext(patch.object(converter, "AUDIO_ASR_SYNC_MAX_BYTES", 0))
        self.query_queue = [
            (429, {"code": 429, "msg": "rate limited"}),
            (200, {"code": 14003, "msg": "busy"}),
            httpx.ReadTimeout("poll timeout"),
            (200, {"code": 0, "data": {"task_id": "asr-task-1", "status": "processing"}}),
            (200, {"code": 0, "data": {
                "task_id": "asr-task-1", "status": "completed",
                "audio_transcription": {"text": "[0:0.000,0:2.960]  你好\n"}}}),
        ]
        result = self.client.post("/v1/audio/transcriptions",
                                  files={"file": ("clip.wav", b"RIFF" + b"\x00" * 16, "audio/wav")})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), {"text": "你好\n"})
        delays = [call.args[0] for call in self.sleep.await_args_list]
        self.assertEqual(delays, [6.0, 6.0, 4.0, 4.0])
        self.query_queue = [(200, {"code": 0, "data": {
            "task_id": "asr-task-1", "status": "failed", "error": {"message": "识别失败"}}})]
        failed = self.client.post("/v1/audio/transcriptions",
                                  files={"file": ("clip.wav", b"RIFF" + b"\x00" * 16, "audio/wav")})
        self.assertEqual(failed.status_code, 502, failed.text)
        self.assertIn("识别失败", failed.json()["error"]["message"])
        self.query_queue = [(200, {"code": 0, "data": {
            "task_id": "asr-task-1", "status": "cancelled"}})]
        cancelled = self.client.post("/v1/audio/transcriptions",
                                     files={"file": ("clip.wav", b"RIFF" + b"\x00" * 16, "audio/wav")})
        self.assertEqual(cancelled.status_code, 502, cancelled.text)

    def test_asr_async_poll_fails_fast_on_empty_or_unknown_status(self):
        self.enterContext(patch.object(converter, "AUDIO_ASR_SYNC_MAX_BYTES", 0))
        for status in (None, "", "error", "expired", "timeout"):
            with self.subTest(status=status):
                self.calls.clear()
                self.sleep.reset_mock()
                task = {"task_id": "asr-task-1"}
                if status is not None:
                    task["status"] = status
                self.query_queue = [(200, {"code": 0, "data": task})]
                result = self.client.post(
                    "/v1/audio/transcriptions",
                    files={"file": ("clip.wav", b"RIFF" + b"\x00" * 16, "audio/wav")})
                self.assertEqual(result.status_code, 502, result.text)
                error = result.json()["error"]
                self.assertEqual(error["type"], "upstream_error")
                self.assertIn(status or "空", error["message"])
                self.assertEqual(self.sleep.await_args_list, [])
                self.assertEqual(
                    len([r for r in self.calls if r.url.path == "/v2/async/tasks/query"]), 1)

    def test_asr_async_poll_continues_on_known_pending_statuses(self):
        self.enterContext(patch.object(converter, "AUDIO_ASR_SYNC_MAX_BYTES", 0))
        statuses = ("pending", "queued", "running", "in_progress", "processing")
        self.query_queue = [
            (200, {"code": 0, "data": {"task_id": "asr-task-1", "status": status}})
            for status in statuses]
        self.query_queue.append((200, {"code": 0, "data": {
            "task_id": "asr-task-1", "status": "completed",
            "audio_transcription": {"text": "队列完成"}}}))
        result = self.client.post(
            "/v1/audio/transcriptions",
            files={"file": ("clip.wav", b"RIFF" + b"\x00" * 16, "audio/wav")})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), {"text": "队列完成"})
        self.assertEqual(len([r for r in self.calls if r.url.path == "/v2/async/tasks/query"]),
                         len(statuses) + 1)
        self.assertEqual(len(self.sleep.await_args_list), len(statuses))

    def test_asr_poll_stops_when_routing_is_disabled_between_queries(self):
        self.enterContext(patch.object(converter, "AUDIO_ASR_SYNC_MAX_BYTES", 0))
        self.query_queue = [(200, {"code": 0, "data": {"task_id": "asr-task-1", "status": "pending"}})]

        def disable(_delay):
            self.enterContext(patch.object(converter.model_policy, "credential_routable", return_value=False))

        self.sleep.side_effect = disable
        result = self.client.post("/v1/audio/transcriptions",
                                  files={"file": ("clip.wav", b"RIFF" + b"\x00" * 16, "audio/wav")})
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(result.json()["error"]["code"], "account_not_routable")
        self.assertEqual(len([r for r in self.calls if r.url.path == "/v2/async/tasks/query"]), 1)

    def test_asr_async_poll_timeout(self):
        self.enterContext(patch.object(converter, "AUDIO_ASR_SYNC_MAX_BYTES", 0))
        self.enterContext(patch.object(converter, "AUDIO_ASR_POLL_TIMEOUT", 1.0))
        clock = [0.0]

        async def advance(delay):
            clock[0] += delay

        self.sleep = AsyncMock(side_effect=advance)
        self.enterContext(patch.object(converter, "_audio_sleep", self.sleep))
        self.query_queue = [(200, {"code": 0, "data": {
            "task_id": "asr-task-1", "status": "processing"}})] * 10
        with patch.object(converter.time, "monotonic", side_effect=lambda: clock[0]):
            result = self.client.post("/v1/audio/transcriptions",
                                      files={"file": ("clip.wav", b"RIFF" + b"\x00" * 16, "audio/wav")})
        self.assertEqual(result.status_code, 504, result.text)
        self.assertEqual(result.json()["error"]["code"], "audio_task_timeout")

    def test_asr_async_create_no_replay_on_uncertain_failure(self):
        self.add_account("cn2", "cn-cli")
        self.configure_audio(profiles=("cn2", "cn-cli"))
        self.enterContext(patch.dict(converter.CONFIG, {"failover_max": 2,
                                                         "max_inbound_bytes": 64 * 1024 * 1024}))
        self.enterContext(patch.object(converter, "AUDIO_ASR_SYNC_MAX_BYTES", 0))
        for error in ((500, {"code": 500, "msg": "server exploded"}),
                      httpx.ReadTimeout("timeout"),
                      (200, {"not": "a task"})):
            with self.subTest(error=error):
                self.calls.clear()
                self.create_queue = [error]
                result = self.client.post("/v1/audio/transcriptions",
                                          files={"file": ("clip.wav", b"RIFF" + b"\x00" * 16, "audio/wav")})
                self.assertGreaterEqual(result.status_code, 500, result.text)
                self.assertEqual(len([r for r in self.calls if r.url.path == "/v2/async/tasks/create"]), 1)

    def test_asr_upload_and_validation_errors(self):
        before = len(self.calls)
        cases = [
            ({"data": {"model": "whisper-1"}}, None),
            ({"files": {"file": ("clip.txt", b"text", "text/plain")}}, None),
            ({"files": {"file": ("clip.wav", b"", "audio/wav")}}, None),
            ({"files": {"file": ("clip.wav", b"RIFF", "audio/wav")}, "data": {"language": "zh"}}, None),
            ({"files": {"file": ("clip.wav", b"RIFF", "audio/wav")}, "data": {"prompt": "x"}}, None),
            ({"files": {"file": ("clip.wav", b"RIFF", "audio/wav")}, "data": {"temperature": "0"}}, None),
            ({"files": {"file": ("clip.wav", b"RIFF", "audio/wav")},
              "data": {"timestamp_granularities[]": "word"}}, None),
            ({"files": {"file": ("clip.wav", b"RIFF", "audio/wav")}, "data": {"stream": "true"}}, None),
            ({"files": {"file": ("clip.wav", b"RIFF", "audio/wav")},
              "data": {"response_format": "verbose_json"}}, None),
            ({"files": {"file": ("clip.wav", b"RIFF", "audio/wav")},
              "data": {"response_format": "srt"}}, None),
            ({"files": {"file": ("clip.wav", b"RIFF", "audio/wav")},
              "data": {"response_format": "vtt"}}, None),
            ({"files": {"file": ("clip.wav", b"RIFF", "audio/wav")}, "data": {"model": ""}}, None),
        ]
        for kwargs, _ in cases:
            with self.subTest(kwargs=kwargs):
                result = self.client.post("/v1/audio/transcriptions", **kwargs)
                self.assertEqual(result.status_code, 400, result.text)
        self.assertEqual(len(self.calls), before)
        # Filename-free uploads derive the extension from Content-Type.
        result = self.client.post("/v1/audio/transcriptions",
                                  files={"file": ("blob", b"RIFF" + b"\x00" * 16, "audio/mpeg")})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertIn(b'name="audio"', self.calls[-1].read())
        self.assertIn(b"audio/mpeg", self.calls[-1].read())
        # Audio above Starlette's 1 MiB default part limit still reaches the endpoint.
        large_audio = b"RIFF" + b"\x00" * (1024 * 1024 + 64)
        large_result = self.client.post(
            "/v1/audio/transcriptions",
            files={"file": ("large.wav", large_audio, "audio/wav")})
        self.assertEqual(large_result.status_code, 200, large_result.text)
        with patch.object(converter, "AUDIO_MAX_UPLOAD_BYTES", 4):
            too_big = self.client.post("/v1/audio/transcriptions",
                                       files={"file": ("clip.wav", b"RIFF" * 2, "audio/wav")})
            self.assertEqual(too_big.status_code, 400)
        # All four profiles can select the transcription endpoint on their own host.
        for profile in PROFILES:
            with self.subTest(profile=profile):
                self.configure_audio(profiles=(profile,))
                ok = self.client.post("/v1/audio/transcriptions",
                                      files={"file": ("clip.wav", b"RIFF" + b"\x00" * 16, "audio/wav")})
                self.assertEqual(ok.status_code, 200, ok.text)
                self.assertEqual(self.calls[-1].headers["x-user-id"], profile)

    def test_audio_upstream_response_size_limits_return_502(self):
        self.enterContext(patch.object(converter, "AUDIO_SPEECH_RESPONSE_LIMIT", 16))
        self.enterContext(patch.object(converter, "AUDIO_JSON_RESPONSE_LIMIT", 16))
        speech_stream = OversizeInputStream(b"x" * 32)
        self.speech_queue = [lambda request: httpx.Response(
            200, stream=speech_stream, headers={"content-type": "text/event-stream"})]
        speech = self.client.post("/v1/audio/speech", json={"input": "x"})
        self.assertEqual(speech.status_code, 502, speech.text)
        error = speech.json()["error"]
        self.assertEqual(error["type"], "upstream_error")
        self.assertEqual(error["code"], "audio_response_too_large")
        self.assertEqual(speech_stream.chunks_read, 1)
        self.assertTrue(speech_stream.closed)
        sync_stream = OversizeInputStream(b"x" * 32)
        self.asr_queue = [lambda request: httpx.Response(200, stream=sync_stream)]
        fallback = AsyncMock(side_effect=converter.HTTPException(
            status_code=503, detail={"error": {"code": "no_media_account"}}))
        with patch.object(converter, "_asr_async_call", fallback):
            sync_result = self.client.post(
                "/v1/audio/transcriptions",
                files={"file": ("clip.wav", b"RIFF" + b"\x00" * 16, "audio/wav")})
        self.assertEqual(sync_result.status_code, 502, sync_result.text)
        self.assertEqual(sync_result.json()["error"]["code"], "audio_response_too_large")
        self.assertEqual(sync_stream.chunks_read, 1)
        self.assertTrue(sync_stream.closed)
        fallback.assert_awaited_once()
        self.calls.clear()
        presign_stream = OversizeInputStream(b"x" * 32)
        self.presign_queue = [lambda request: httpx.Response(200, stream=presign_stream)]
        with patch.object(converter, "AUDIO_ASR_SYNC_MAX_BYTES", 0):
            async_result = self.client.post(
                "/v1/audio/transcriptions",
                files={"file": ("clip.wav", b"RIFF" + b"\x00" * 16, "audio/wav")})
        self.assertEqual(async_result.status_code, 502, async_result.text)
        self.assertEqual(async_result.json()["error"]["code"], "audio_response_too_large")
        self.assertEqual(presign_stream.chunks_read, 1)
        self.assertTrue(presign_stream.closed)
        self.assertEqual([r.url.path for r in self.calls],
                         ["/v2/as/support/presigned_url"])

    def test_audio_json_requests_reuse_keepalive_client_when_enabled(self):
        calls = []
        created = []

        class FakeResponse:
            status_code = 200
            headers = {}

            async def aiter_bytes(self, chunk_size=0):
                yield b'{"code":0,"data":{}}'

        class StreamContext:
            async def __aenter__(self):
                return FakeResponse()

            async def __aexit__(self, *args):
                return False

        class SharedClient:
            def stream(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                return StreamContext()

        class Clients:
            def __init__(self, shared):
                self.shared = shared

            def get(self, url):
                return self.shared

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                created.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                return StreamContext()

        headers = {"Authorization": "Bearer x", "X-Domain": "www.codebuddy.cn"}

        async def run(keepalive, shared):
            token = converter.request_resources.set(RequestResources(clients=Clients(shared)))
            try:
                with patch.dict(converter.CONFIG, {"upstream_keepalive": keepalive}), \
                        patch.object(converter.httpx, "AsyncClient", FakeAsyncClient):
                    json_reply = await converter._audio_json_request(
                        headers, "https://www.codebuddy.cn/v2/async/tasks/query",
                        {"task_id": "t"}, "rid", converter.AUDIO_ASR_MODEL, 30, None)
                    multipart_reply = await converter._audio_multipart_request(
                        headers, "https://www.codebuddy.cn/agenttool/v1/asr", "clip.wav",
                        "audio/wav", b"RIFF", "rid", converter.AUDIO_ASR_MODEL, 30, None)
                return json_reply, multipart_reply
            finally:
                converter.request_resources.reset(token)

        shared = SharedClient()
        expected = (b'{"code":0,"data":{}}',) * 2
        self.assertEqual(asyncio.run(run(True, shared)), expected)
        self.assertEqual([call[0] for call in calls], ["POST", "POST"])
        self.assertEqual(created, [])
        created.clear()
        calls.clear()
        self.assertEqual(asyncio.run(run(False, shared)), expected)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(created), 2)
        self.assertTrue(all(option["follow_redirects"] is False for option in created))

    def test_audio_transcription_body_limit_reserves_multipart_overhead(self):
        from fastapi.testclient import TestClient
        from app import inbound_limits
        from app.inbound_limits import InboundBodyLimitMiddleware

        boundary = "syntheticAudioBoundary"
        file_bytes = b"RIFF\x00\x00\x00\x00WAVE"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="clip.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("ascii") + file_bytes + (
            f"\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="model"\r\n\r\n'
            "whisper-1\r\n"
            f"--{boundary}--\r\n"
        ).encode("ascii")
        overhead = 64
        limit = len(body) - 16
        self.assertGreater(limit, 0)
        self.assertLess(len(file_bytes), converter.AUDIO_MAX_UPLOAD_BYTES)
        middleware = InboundBodyLimitMiddleware(converter.app, {"max_inbound_bytes": limit})
        client = self.enterContext(TestClient(middleware))
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        with patch.object(inbound_limits, "AUDIO_MULTIPART_OVERHEAD", overhead):
            self.assertGreater(len(body), limit)
            self.assertLessEqual(len(body), limit + overhead)
            ok = client.post("/v1/audio/transcriptions", content=body, headers=headers)
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.json(), {"text": "你好，这是同步识别结果。"})
            rejected = client.post("/v1/audio/transcriptions",
                                   content=b"x" * (limit + overhead + 1), headers=headers)
            self.assertEqual(rejected.status_code, 413, rejected.text)
            self.assertEqual(rejected.json()["error"]["code"], "request_too_large")

    def test_merge_layers_upload_task_response_and_validation(self):
        real_sleep = asyncio.sleep
        async def no_wait(_delay):
            await real_sleep(0)
        self.enterContext(patch("asyncio.sleep", new=no_wait))
        payload = {
            "width": 640, "height": 480, "background": "#fff",
            "layers": [
                {"image": DATA_URI, "bbox": [0, 0, 100, 100], "z_index": 1,
                 "rotation": 15, "flip_h": True, "flip_v": False, "opacity": 0.8},
                {"image": f"{COS}/source.png", "bbox": [10, 10, 50, 50]},
            ],
        }
        result = self.client.post("/v1/images/merge-layers", json=payload)
        self.assertEqual(result.status_code, 200, result.text)
        body = result.json()
        self.assertEqual(len(body["data"]), 1)
        self.assertIn("b64_json", body["data"][0])
        self.assertTrue(base64.b64decode(body["data"][0]["b64_json"]).startswith(b"\x89PNG"))
        self.assertEqual(body["usage"], {"credit": 0.0})
        self.assertEqual(len(self.miora_uploads), 2)
        self.assertEqual(len(self.miora_puts), 2)
        submit_request, submit_body = self.miora_submits[-1]
        self.assertEqual(submit_body["capability"], "image.merge_layers")
        self.assertNotIn("model", submit_body)
        params = submit_body["params"]
        self.assertEqual(params["width"], 640)
        self.assertEqual(params["height"], 480)
        self.assertEqual(params["background"], "#fff")
        self.assertEqual(len(params["layers"]), 2)
        self.assertEqual(params["layers"][0]["media"]["file_key"],
                         "fk_" + self.miora_uploads[0][1]["sha256"][:16])
        self.assertEqual(params["layers"][0]["bbox"], [0, 0, 100, 100])
        self.assertEqual(params["layers"][0]["z_index"], 1)
        self.assertEqual(params["layers"][0]["rotation"], 15)
        self.assertIs(params["layers"][0]["flip_h"], True)
        self.assertEqual(params["layers"][0]["opacity"], 0.8)
        self.assertTrue(submit_request.headers.get("idempotency-key"))
        stored = self.store.list_assets(ttl_hours=72)["items"][0]
        self.assertEqual(stored["model"], "image.merge_layers")
        # With a public base URL, default response_format returns the stored URL.
        self.enterContext(patch.dict(converter.CONFIG, {
            "media_public_base_url": "https://media.example.com"}))
        persisted = self.client.post("/v1/images/merge-layers", json=payload)
        self.assertEqual(persisted.status_code, 200, persisted.text)
        self.assertTrue(persisted.json()["data"][0]["url"].startswith(
            "https://media.example.com/v1/media/images/img_"))
        # Explicit b64_json skips persistence and does not need a media store.
        with patch.dict(converter.CONFIG, {"media_store": None}):
            explicit = self.client.post("/v1/images/merge-layers",
                                        json={**payload, "response_format": "b64_json"})
            self.assertEqual(explicit.status_code, 200, explicit.text)
            self.assertIn("b64_json", explicit.json()["data"][0])
            unavailable = self.client.post("/v1/images/merge-layers", json=payload)
            self.assertEqual(unavailable.status_code, 503, unavailable.text)
        # All four profiles can select merge layers on their own fixed host.
        for profile in PROFILES:
            with self.subTest(profile=profile):
                self.configure_audio(profiles=(profile,))
                ok = self.client.post("/v1/images/merge-layers", json=payload)
                self.assertEqual(ok.status_code, 200, ok.text)
                self.assertEqual(self.miora_submits[-1][0].headers["x-user-id"], profile)
        before = len(self.calls)
        invalid = [
            {"width": 1, "height": 1, "layers": []},
            {"width": 1, "height": 1, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, 1]}], "foo": 1},
            {"width": 100, "height": 100, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1]}]},
            {"width": 100, "height": 100, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, 1], "opacity": 2}]},
            {"width": 100, "height": 100, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, 1], "flip_h": "yes"}]},
            {"width": 100, "height": 100, "layers": [{"image": DATA_URI, "bbox": [0, 0, 1, 1]}],
             "response_format": "png"},
        ]
        for bad in invalid:
            result = self.client.post("/v1/images/merge-layers", json=bad)
            self.assertEqual(result.status_code, 400, (bad, result.text))
        self.assertEqual(len(self.calls), before)

    def test_merge_layers_failover_and_no_replay(self):
        real_sleep = asyncio.sleep
        async def no_wait(_delay):
            await real_sleep(0)
        self.enterContext(patch("asyncio.sleep", new=no_wait))
        self.add_account("cn2", "cn-cli")
        self.configure_audio(profiles=("cn2", "cn-cli"))
        self.enterContext(patch.dict(converter.CONFIG, {"failover_max": 2}))
        payload = {"width": 100, "height": 100,
                   "layers": [{"image": DATA_URI, "bbox": [0, 0, 10, 10]}]}
        self.miora_submit_queue = [
            (401, {"code": 401, "msg": "expired"}),
            (200, {"code": 0, "data": {"task_id": "miora-task-2", "status": "processing"}}),
        ]
        self.task_capabilities["miora-task-2"] = miora_media.CAPABILITY_MERGE_LAYERS
        ok = self.client.post("/v1/images/merge-layers", json=payload)
        self.assertEqual(ok.status_code, 200, ok.text)
        submits = [r for r, _ in self.miora_submits]
        self.assertEqual(len(submits), 2)
        self.assertNotEqual(submits[0].headers["x-user-id"], submits[1].headers["x-user-id"])
        self.assertEqual(len({r.headers["idempotency-key"] for r in submits}), 2)
        # A 5xx or timeout after submit is never replayed on the other account.
        self.miora_submits.clear()
        self.miora_submit_queue = [(500, {"code": 500, "msg": "boom"})]
        failed = self.client.post("/v1/images/merge-layers", json=payload)
        self.assertEqual(failed.status_code, 500, failed.text)
        self.assertEqual(len(self.miora_submits), 1)
        self.miora_submits.clear()
        self.miora_submit_queue = [httpx.ReadTimeout("timeout")]
        timed_out = self.client.post("/v1/images/merge-layers", json=payload)
        self.assertEqual(timed_out.status_code, 502, timed_out.text)
        self.assertEqual(len(self.miora_submits), 1)

    def test_image_generate_output_format_and_footnote_fields(self):
        self.configure_audio(profiles=("cn-cli",))
        result = self.client.post("/v1/images/generations", json={
            "model": "hy-image-3.5-preview", "prompt": "cat",
            "output_format": "JPEG", "footnote": False})
        self.assertEqual(result.status_code, 200, result.text)
        body = self.miora_submits[-1][1]
        self.assertEqual(body["capability"], "image.generate")
        self.assertEqual(body["params"]["output_format"], "jpeg")
        self.assertEqual(body["params"]["footnote"], "false")
        str_result = self.client.post("/v1/images/generations", json={
            "model": "hy-image-3.5-preview", "prompt": "cat",
            "output_format": "jpg", "footnote": "  sample  "})
        self.assertEqual(str_result.status_code, 200, str_result.text)
        self.assertEqual(self.miora_submits[-1][1]["params"]["footnote"], "sample")
        before = len(self.miora_submits)
        rejected = self.client.post("/v1/images/generations", json={
            "model": "hy-image-3.5", "prompt": "cat", "footnote": False})
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertEqual(rejected.json()["error"]["message"],
                         "模型 hy-image-3.5 不支持水印控制参数 footnote")
        self.assertEqual(len(self.miora_submits), before)
        for payload in ({"prompt": "x", "output_format": "gif"},
                        {"model": "hy-image-3.5-preview", "prompt": "x", "footnote": "x" * 33}):
            result = self.client.post("/v1/images/generations", json=payload)
            self.assertEqual(result.status_code, 400, (payload, result.text))
        self.assertEqual(len(self.miora_submits), before)


class PreviewAudioTests(unittest.TestCase):
    """Exercise the preview simulation through the sandboxed HTTP client."""

    def setUp(self):
        from preview import sandbox
        from preview.upstream import Upstream
        self.upstream = Upstream()
        self.addCleanup(sandbox.install(self.upstream))

    def test_preview_speech_and_sync_asr(self):
        speech = httpx.post("https://copilot.tencent.com/v2/audio/speech",
                            headers=AUTH_HEADERS, json={
                                "model": audio.TTS_MODEL, "stream": True,
                                "speech": {"input": "你好", "voice": audio.TTS_DEFAULT_VOICE,
                                           "response_format": "pcm", "sample_rate": 24000}})
        self.assertEqual(speech.status_code, 200, speech.text)
        self.assertIn(b"speech.audio.delta", speech.content)
        self.assertIn(b"speech.audio.done", speech.content)
        self.assertIn(b"[DONE]", speech.content)
        asr = httpx.post("https://copilot.tencent.com/agenttool/v1/asr",
                         headers=AUTH_HEADERS,
                         files={"audio": ("clip.wav", b"RIFF\x00\x00\x00\x00WAVE", "audio/wav")})
        self.assertEqual(asr.status_code, 200, asr.text)
        self.assertIn("你好，这是一次语音接口连接测试。", asr.json()["text"])
        mp3 = httpx.post("https://copilot.tencent.com/v2/audio/speech",
                         headers=AUTH_HEADERS, json={
                             "model": audio.TTS_MODEL, "stream": True,
                             "speech": {"input": "你好", "voice": audio.TTS_DEFAULT_VOICE,
                                        "response_format": "mp3", "sample_rate": 24000}})
        self.assertEqual(mp3.status_code, 200, mp3.text)
        bad = httpx.post("https://copilot.tencent.com/v2/audio/speech",
                         headers=AUTH_HEADERS, json={"model": "tts-1", "stream": True,
                                                     "speech": {"input": "x"}})
        self.assertEqual(bad.status_code, 400, bad.text)

    def test_preview_async_asr_upload_create_query(self):
        headers = {**AUTH_HEADERS, "Authorization": "Bearer preview-aurora-0"}
        presign = httpx.post("https://copilot.tencent.com/v2/as/support/presigned_url",
                             headers=headers, json={"object_keys": ["uploads/test.wav"]})
        self.assertEqual(presign.status_code, 200, presign.text)
        item = presign.json()["data"]["items"][0]
        upload = httpx.put(item["upload_url"], content=b"RIFF\x00\x00\x00\x00WAVE")
        self.assertEqual(upload.status_code, 200, upload.text)
        create = httpx.post("https://copilot.tencent.com/v2/async/tasks/create", headers=headers,
                            json={"model": audio.ASR_MODEL, "audio_transcription": {
                                "audio_url": item["download_url"], "channel_num": 1,
                                "speaker_diarization": 0}})
        self.assertEqual(create.status_code, 200, create.text)
        task_id = create.json()["data"]["task_id"]
        before = sum(package.remaining for package in self.upstream.states["aurora"].packages)
        query = httpx.post("https://copilot.tencent.com/v2/async/tasks/query", headers=headers,
                           json={"task_id": task_id})
        self.assertEqual(query.status_code, 200, query.text)
        data = query.json()["data"]
        self.assertEqual(data["status"], "completed")
        self.assertTrue(data["audio_transcription"]["text"].startswith("[0:0.000,0:2.960]"))
        self.assertEqual(data["usage"], {"credit": 0.04})
        after = sum(package.remaining for package in self.upstream.states["aurora"].packages)
        self.assertAlmostEqual(before - after, 0.04)

    def test_preview_merge_layers_task_and_image_fields(self):
        headers = AUTH_HEADERS
        upload = httpx.post("https://copilot.tencent.com/miora/v1/uploads", headers=headers,
                            json={"mime_type": "image/png", "bytes": len(PNG_BYTES),
                                  "sha256": __import__("hashlib").sha256(PNG_BYTES).hexdigest()})
        data = upload.json()["data"]
        put = httpx.put(data["upload"]["url"], headers=data["upload"]["headers"], content=PNG_BYTES)
        self.assertEqual(put.status_code, 200, put.text)
        submitted = httpx.post("https://copilot.tencent.com/miora/v1/tasks", headers={
            **headers, "Idempotency-Key": "preview-merge"}, json={
                "capability": miora_media.CAPABILITY_MERGE_LAYERS,
                "params": {"width": 100, "height": 100, "layers": [{
                    "media": {"file_key": data["file_key"]}, "bbox": [0, 0, 10, 10]}]}})
        self.assertEqual(submitted.status_code, 200, submitted.text)
        task_id = submitted.json()["data"]["task_id"]
        before = sum(package.remaining for package in self.upstream.states["aurora"].packages)
        done = httpx.post("https://copilot.tencent.com/miora/v1/tasks/batch-get", headers=headers,
                          json={"task_ids": [task_id]})
        self.assertEqual(done.status_code, 200, done.text)
        task = done.json()["data"]["tasks"][0]
        self.assertEqual(task["status"], "succeeded")
        self.assertEqual(task["billing"], {"actual_credit": 0.0})
        self.assertEqual(task["artifacts"][0]["kind"], "image")
        after = sum(package.remaining for package in self.upstream.states["aurora"].packages)
        self.assertEqual(after, before)
        footnote = httpx.post("https://copilot.tencent.com/miora/v1/tasks", headers={
            **headers, "Idempotency-Key": "preview-footnote"}, json={
                "capability": "image.generate", "model": "hy-image-3.5-preview",
                "params": {"prompt": "cat", "output_format": "jpeg", "footnote": "false"}})
        self.assertEqual(footnote.status_code, 200, footnote.text)
        rejected = httpx.post("https://copilot.tencent.com/miora/v1/tasks", headers={
            **headers, "Idempotency-Key": "preview-footnote-reject"}, json={
                "capability": "image.generate", "model": "hy-image-3.5",
                "params": {"prompt": "cat", "footnote": "false"}})
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertIn("footnote", rejected.json()["msg"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
