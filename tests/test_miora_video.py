#!/usr/bin/env python3
"""Miora capability video models: listing, uploads, submit/poll bindings and preview."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Allow direct execution.

import asyncio
import base64
import copy
import hashlib
import ipaddress
import json
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch
import zlib

import httpx

import converter
from app import media_generation, miora, miora_video
from app.control_store import ControlStore
from app.media_store import MediaStore
from tests import test_region_routing as fixtures


def _png(rgb=(0x7C, 0x66, 0xDC)):
    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))
    header = struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(rgb) * 8 for _ in range(8))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


PNG_BYTES = _png()
MP4_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 512
WAV_BYTES = b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt " + b"\x00" * 24
MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 32
MEDIA_BASE = "https://media.example.com"


def data_uri(mime: str, data: bytes) -> str:
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def capabilities_payload():
    happywan_caps = {
        "aspectRatios": ["adaptive", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"],
        "defaultAspectRatio": "adaptive",
        "defaultResolution": "720P",
        "defaultSeconds": 5,
        "inputFileFormats": {
            "firstFrameImage": ["jpg", "jpeg", "png", "webp"],
            "lastFrameImage": ["jpg", "jpeg", "png", "webp"],
        },
        "inputImageMaxSizeBytes": 31457280,
        "promptLengthLimit": 25000,
        "referenceAudioSingleDurationRange": {"min": 2, "max": 45},
        "referenceAudiosRange": {"min": 1, "max": 10},
        "referenceImagesRange": {"min": 1, "max": 50},
        "referenceVideosRange": {"min": 1, "max": 10},
        "referenceImagePreprocess": {"maxSizeBytes": 20971520},
        "resolutions": ["480P", "720P", "1080P"],
        "secondsRange": {"min": 2, "max": 45},
        "supportsAspectRatioParam": True,
        "supportsAspectRatioWithFrames": True,
        "supportsAudioControl": True,
        "supportsImageUrl": True,
        "supportsLastImageUrl": True,
        "supportsReferenceAudios": True,
        "supportsReferenceImages": True,
        "supportsReferenceVideos": True,
        "supportsTextToVideo": True,
        "supportsWatermark": False,
    }
    kling_caps = {
        "aspectRatios": ["21:9", "16:9", "4:3", "1:1", "3:4", "9:16"],
        "constraints": [{
            "id": "kling-t2v-no-adaptive", "when": {"taskType": "text_to_video"},
            "then": {"aspectRatio": ["21:9", "16:9", "9:16", "1:1"]},
            "message": "no adaptive for text to video",
        }],
        "defaultAspectRatio": "16:9",
        "defaultResolution": "1080P",
        "defaultSeconds": 10,
        "inputFileFormats": {"firstFrameImage": ["jpg", "jpeg", "png"]},
        "inputImagePreprocess": {"maxSizeBytes": 31457280},
        "promptLengthLimit": 22000,
        "resolutions": ["480P", "1080P"],
        "secondsRange": {"min": 3, "max": 45},
        "supportsAspectRatioParam": True,
        "supportsAspectRatioWithFrames": False,
        "supportsAudioControl": False,
        "supportsImageUrl": True,
        "supportsLastImageUrl": True,
        "supportsReferenceAudios": False,
        "supportsReferenceImages": False,
        "supportsReferenceVideos": False,
        "supportsTextToVideo": True,
        "supportsWatermark": False,
    }
    return {
        "key": "video.generate",
        "title": "生视频",
        "content_type": "video",
        "requires_model": True,
        "billing": "modelhub",
        "params_schema": {"type": "object", "properties": {}},
        "default_model": "custom-model-happywan",
        "models": [
            {"model_id": "custom-model-happywan", "label": "HappyWan",
             "description": "test", "content_type": "video",
             "capability_keys": ["video.generate"], "capabilities": happywan_caps},
            {"model_id": "kling-video-v4.5-preview", "label": "Kling 4.5 Preview",
             "description": "test", "content_type": "video",
             "capability_keys": ["video.generate"], "capabilities": kling_caps},
        ],
    }


class ContractTests(unittest.TestCase):
    def test_public_ip_rejects_multicast_and_reserved(self):
        for raw in ("224.0.0.1", "ff02::1", "64:ff9b::127.0.0.1"):
            with self.assertRaisesRegex(ValueError, "媒体引用地址不能指向内网"):
                miora._public_ip(ipaddress.ip_address(raw))
        for raw in ("224.0.0.1", "ff02::1"):
            with patch.object(miora.socket, "getaddrinfo", return_value=[
                    (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (raw, 443, 0, 0))]):
                with self.assertRaisesRegex(ValueError, "媒体引用地址不能指向内网"):
                    asyncio.run(miora._check_resolved_host("https://media.example.com/a.png"))

    def test_download_shared_deadline_reduces_each_hop_budget(self):
        clock = {"now": 100.0}
        captured_dns, captured_http = [], []

        class FakeResponse:
            status_code = 200
            headers = {"content-length": str(len(PNG_BYTES))}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_bytes(self, size):
                yield PNG_BYTES

        replies = [
            (301, {"location": "https://second.example.com/b.png"}),
            (200, {"content-length": str(len(PNG_BYTES))}),
        ]

        class FakeClient:
            def __init__(self, **kwargs):
                captured_http.append(kwargs.get("timeout"))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, **kwargs):
                status, headers = replies.pop(0)
                if status == 301:
                    clock["now"] += 2.5  # Consume part of the shared deadline on hop 1.
                response = FakeResponse()
                response.status_code = status
                response.headers = headers
                return response

        async def fake_check(url, *, timeout=None):
            captured_dns.append(timeout)
            return "93.184.216.34"

        with patch.object(miora.time, "monotonic", side_effect=lambda: clock["now"]), \
                patch.object(miora, "_check_resolved_host", side_effect=fake_check), \
                patch.object(miora.httpx, "AsyncClient", FakeClient):
            parsed = asyncio.run(miora.download_media_url(
                "https://first.example.com/a.png", "image", max_bytes=1024, timeout=4.0))
        self.assertEqual(parsed["format"], "png")
        self.assertEqual(captured_dns, [2.5, 1.5])
        self.assertEqual(captured_http, [4.0, 1.5])

    def test_download_shared_deadline_expires_between_hops_and_while_reading(self):
        clock = {"now": 10.0}
        calls = []

        class FakeResponse:
            status_code = 200
            headers = {"content-length": str(len(PNG_BYTES))}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_bytes(self, size):
                clock["now"] += 6.0  # Exceed the shared deadline while producing a chunk.
                yield PNG_BYTES

        class FakeClient:
            def __init__(self, **kwargs):
                calls.append(("client", kwargs.get("timeout")))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, **kwargs):
                response = FakeResponse()
                if "first" in url:
                    response.status_code = 301
                    response.headers = {"location": "https://second.example.com/b.png"}
                    clock["now"] += 4.0  # Consume the entire timeout on hop 1.
                return response

        async def fake_check(url, *, timeout=None):
            calls.append(("dns", timeout))
            return "93.184.216.34"

        with patch.object(miora.time, "monotonic", side_effect=lambda: clock["now"]), \
                patch.object(miora, "_check_resolved_host", side_effect=fake_check), \
                patch.object(miora.httpx, "AsyncClient", FakeClient):
            with self.assertRaisesRegex(ValueError, "媒体引用下载超时"):
                asyncio.run(miora.download_media_url(
                    "https://first.example.com/a.png", "image", max_bytes=1024, timeout=3.0))
        self.assertEqual([kind for kind, _ in calls], ["dns", "client"])
        self.assertEqual(calls[0][1], 2.5)  # min(remaining, DNS_TIMEOUT)

        clock["now"] = 20.0
        calls.clear()
        with patch.object(miora.time, "monotonic", side_effect=lambda: clock["now"]), \
                patch.object(miora, "_check_resolved_host", side_effect=fake_check), \
                patch.object(miora.httpx, "AsyncClient", FakeClient):
            with self.assertRaisesRegex(ValueError, "媒体引用下载超时"):
                asyncio.run(miora.download_media_url(
                    "https://chunk.example.com/a.png", "image", max_bytes=1024, timeout=5.0))

    def test_download_redirect_resolves_and_pins_each_hop(self):
        resolved = []
        requested = []
        clients = []
        replies = [
            (301, {"location": "https://second.example.com/b.png"}),
            (200, {"content-length": str(len(PNG_BYTES))}),
        ]

        class FakeResponse:
            status_code = 200
            headers = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_bytes(self, size):
                yield PNG_BYTES

        class FakeClient:
            def __init__(self, **kwargs):
                clients.append(kwargs)
                self._reply = replies.pop(0)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, **kwargs):
                requested.append(url)
                status, headers = self._reply
                response = FakeResponse()
                response.status_code = status
                response.headers = headers
                return response

        def fake_getaddrinfo(host, port, *args, **kwargs):
            resolved.append(host)
            ip = "93.184.216.34" if host == "first.example.com" else "93.184.216.35"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

        with patch.object(miora.socket, "getaddrinfo", side_effect=fake_getaddrinfo), \
                patch.object(miora.httpx, "AsyncClient", FakeClient):
            parsed = asyncio.run(miora.download_media_url(
                "https://first.example.com/a.png", "image", max_bytes=1024))
        self.assertEqual(parsed["format"], "png")
        self.assertEqual(resolved, ["first.example.com", "second.example.com"])
        self.assertEqual(requested, ["https://first.example.com/a.png",
                                     "https://second.example.com/b.png"])
        self.assertEqual(len(clients), 2)
        first_backend = clients[0]["transport"]._pool._network_backend
        second_backend = clients[1]["transport"]._pool._network_backend
        self.assertEqual(first_backend._addresses, {"first.example.com": "93.184.216.34"})
        self.assertEqual(second_backend._addresses, {"second.example.com": "93.184.216.35"})

    def test_capability_parse_and_cache(self):
        payload = {"code": 0, "msg": "ok", "requestId": "r1",
                   "data": {"capabilities": [capabilities_payload()]}}
        parsed = miora.parse_capabilities(payload)
        self.assertEqual(miora_video.default_video_model(parsed), "custom-model-happywan")
        models = miora_video.video_models(parsed)
        self.assertEqual(set(models), {"custom-model-happywan", "kling-video-v4.5-preview"})
        self.assertTrue(miora_video.video_model(parsed, "kling-video-v4.5-preview")["capabilities"][
            "supportsAspectRatioWithFrames"] is False)
        cache = {}
        miora.store_capabilities(cache, "cn-cli:acct", parsed, now=100.0, ttl=60)
        self.assertIs(miora.cached_capabilities(cache, "cn-cli:acct", now=159.0), parsed)
        self.assertIsNone(miora.cached_capabilities(cache, "cn-cli:acct", now=161.0))
        self.assertIsNone(miora.cached_capabilities(cache, "missing"))
        miora.store_capability_failure(cache, "cn-cli:bad", "HTTP 500：busy",
                                       now=100.0, ttl=20)
        self.assertIsNone(miora.cached_capabilities(cache, "cn-cli:bad", now=110.0))
        self.assertEqual(miora.cached_capability_failure(cache, "cn-cli:bad", now=110.0),
                         "HTTP 500：busy")
        self.assertIsNone(miora.cached_capability_failure(cache, "cn-cli:bad", now=121.0))
        self.assertIsNone(miora.cached_capability_failure(cache, "cn-cli:acct", now=110.0))
        with self.assertRaises(media_generation.MediaUpstreamError) as caught:
            miora.parse_capabilities({"code": 10001, "msg": "无权限", "error_code": "forbidden",
                                      "retryable": True, "retry_after_seconds": 3})
        self.assertEqual(caught.exception.upstream_code, 10001)
        self.assertEqual(caught.exception.error_code, "forbidden")
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(caught.exception.retry_after_seconds, 3)
        with self.assertRaises(ValueError):
            miora.parse_capabilities({"code": 0, "data": {}})
        # Legacy video catalogs and the default video model stay unchanged.
        self.assertEqual(media_generation.DEFAULT_VIDEO_MODEL, "minimax-video-h3")
        self.assertIn("minimax-video-h3", media_generation.VIDEO_MODELS)

    def test_request_parsing_and_capability_validation(self):
        parsed = miora.parse_capabilities({"data": {"capabilities": [capabilities_payload()]}})
        happy = miora_video.video_model(parsed, "custom-model-happywan")
        kling = miora_video.video_model(parsed, "kling-video-v4.5-preview")
        request = miora_video.parse_video_request(
            {"prompt": " a cat ", "image_url": data_uri("image/png", PNG_BYTES),
             "seconds": "5", "resolution": "720p", "aspect_ratio": "16:9",
             "enable_audio": True}, "custom-model-happywan")
        self.assertEqual(request["mode"], "frames")
        self.assertEqual(request["first_frame"], data_uri("image/png", PNG_BYTES))
        self.assertTrue(request["audio"])
        resolved = miora_video.validate_video_request(happy, request)
        self.assertEqual(resolved["resolution"], "720P")
        self.assertEqual(miora_video.build_video_params(resolved, {"first_frame": "fk1"}), {
            "type": "frames", "prompt": " a cat ", "seconds": 5, "resolution": "720P",
            "aspect_ratio": "16:9", "audio": True, "first_frame": {"file_key": "fk1"}})
        # Server defaults stay absent when the client omitted them.
        bare = miora_video.validate_video_request(
            happy, miora_video.parse_video_request({"prompt": "x"}, "custom-model-happywan"))
        self.assertEqual(miora_video.build_video_params(bare, {}), {"type": "text", "prompt": "x"})
        # Frames and references are mutually exclusive, last_frame needs a first frame.
        for payload, text in (
                ({"prompt": "x", "first_frame": "https://x/a.png", "reference_images": ["https://x/b.png"]},
                 "不能同时"),
                ({"last_frame": "https://x/b.png"}, "首帧"),
                ({"image_url": "https://x/a.png", "first_frame": "https://x/b.png"}, "只能提供一个"),
                ({"prompt": "x", "audio": True, "enable_audio": False}, "冲突"),
                ({"prompt": "   "}, "prompt"),
                ({}, "至少提供")):
            with self.assertRaisesRegex(ValueError, text):
                miora_video.parse_video_request(payload, "custom-model-happywan")
        # Capability limits and mode support return clear validation errors.
        cases = [
            (happy, {"prompt": "x", "seconds": 1}, "seconds"),
            (happy, {"prompt": "x", "seconds": 46}, "seconds"),
            (happy, {"prompt": "x", "resolution": "4K"}, "resolution"),
            (happy, {"prompt": "x", "aspect_ratio": "2:1"}, "aspect_ratio"),
            (kling, {"prompt": "x", "aspect_ratio": "adaptive"}, "aspect_ratio"),
            (kling, {"prompt": "x", "image_url": "https://x/a.png", "aspect_ratio": "16:9"}, "首尾帧"),
            (kling, {"prompt": "x", "audio": True}, "audio"),
            (kling, {"prompt": "x", "reference_images": ["https://x/b.png"]}, "参考图片"),
            (happy, {"prompt": "x" * 25001}, "长度上限"),
        ]
        for model, payload, text in cases:
            req = miora_video.parse_video_request(payload, model["model_id"])
            with self.assertRaisesRegex(ValueError, text):
                miora_video.validate_video_request(model, req)
        too_many = dict(happy, capabilities={**happy["capabilities"], "referenceImagesRange": {"min": 1, "max": 1}})
        req = miora_video.parse_video_request(
            {"reference_images": ["https://x/a.png", "https://x/b.png"]}, "custom-model-happywan")
        with self.assertRaisesRegex(ValueError, "数量"):
            miora_video.validate_video_request(too_many, req)
        # Media format and size limits are enforced per capability field.
        req = miora_video.parse_video_request(
            {"prompt": "x", "first_frame": "https://x/a.png"}, "kling-video-v4.5-preview")
        media_input = {"first_frame": [{"format": "webp", "size": 10}]}
        with self.assertRaisesRegex(ValueError, "格式"):
            miora_video.validate_video_request(kling, req, media_input)
        small = dict(kling, capabilities={**kling["capabilities"],
                                          "inputImagePreprocess": {"maxSizeBytes": 5}})
        with self.assertRaisesRegex(ValueError, "大小上限"):
            miora_video.validate_video_request(
                small, req, {"first_frame": [{"format": "png", "size": 10}]})

    def test_resolution_is_normalized_before_allowed_seconds_check(self):
        parsed = miora.parse_capabilities({"data": {"capabilities": [capabilities_payload()]}})
        happy = miora_video.video_model(parsed, "custom-model-happywan")
        capabilities = copy.deepcopy(happy["capabilities"])
        capabilities["allowedSecondsByResolution"] = {"720P": [5, 10]}
        model = dict(happy, capabilities=capabilities)
        request = miora_video.parse_video_request(
            {"prompt": "x", "resolution": "720p", "seconds": 5}, "custom-model-happywan")
        resolved = miora_video.validate_video_request(model, request)
        self.assertEqual((resolved["resolution"], resolved["seconds"]), ("720P", 5))
        request = miora_video.parse_video_request(
            {"prompt": "x", "resolution": "720p", "seconds": 7}, "custom-model-happywan")
        with self.assertRaisesRegex(ValueError, "resolution=720P 时 seconds"):
            miora_video.validate_video_request(model, request)
        # The canonical default resolution is also checked for omitted resolutions.
        request = miora_video.parse_video_request(
            {"prompt": "x", "seconds": 7}, "custom-model-happywan")
        with self.assertRaisesRegex(ValueError, "resolution=720P 时 seconds"):
            miora_video.validate_video_request(model, request)

    def test_task_parsing_status_mapping_and_credit(self):
        task_id = "t1"
        payload = {"code": 0, "data": {"tasks": [{
            "task_id": task_id, "status": "succeeded",
            "artifacts": [{"kind": "image", "url": "https://x/a.png"},
                          {"kind": "video", "url": "https://x/v.mp4", "mime_type": "video/mp4"},
                          {"kind": "video", "url": "https://x/old.mp4", "expired": True}],
            "billing": {"actual_credit": 7.5}}]}}
        self.assertEqual(miora_video.parse_capability_task(payload, task_id),
                         ("completed", ["https://x/v.mp4"], 7.5, ""))
        for raw, expected in (("failed", "failed"), ("cancelled", "failed"),
                              ("processing", "in_progress"), ("weird", "in_progress")):
            row = {"code": 0, "data": {"tasks": [{
                "task_id": task_id, "status": raw,
                "error": {"message": "blocked"} if raw == "failed" else None,
                "billing": {"actual_credit": -1}}]}}
            status, urls, credit, message = miora_video.parse_capability_task(row, task_id)
            self.assertEqual((status, urls, credit), (expected, [], None))
            self.assertEqual(message, "blocked" if raw == "failed" else
                             "视频任务已取消" if raw == "cancelled" else "")
        for bad_credit in (float("nan"), float("inf"), -2):
            row = {"data": {"tasks": [{"task_id": task_id, "status": "succeeded",
                                       "artifacts": [], "billing": {"actual_credit": bad_credit}}]}}
            self.assertIsNone(miora_video.parse_capability_task(row, task_id)[2])
        with self.assertRaises(ValueError):
            miora_video.parse_capability_task({"data": {"tasks": []}}, task_id)
        self.assertEqual(miora.parse_task_submit({"code": 0, "data": {"task_id": " t1 "}}), "t1")
        upload = miora.parse_upload_reply({"code": 0, "data": {
            "file_key": "fk", "reused": False,
            "upload": {"url": "https://u/p", "method": "put", "headers": {"X-A": "1"}}}})
        self.assertEqual(upload["file_key"], "fk")
        self.assertEqual(upload["upload"]["method"], "PUT")
        with self.assertRaises(ValueError):
            miora.parse_upload_reply({"code": 0, "data": {"file_key": "fk", "reused": False}})

    def test_media_input_validation_and_ssrf(self):
        parsed = miora.parse_data_uri(data_uri("image/png", PNG_BYTES), "image", max_bytes=1024)
        self.assertEqual((parsed["format"], parsed["mime"]), ("png", "image/png"))
        self.assertEqual(parsed["sha256"], hashlib.sha256(PNG_BYTES).hexdigest())
        with self.assertRaisesRegex(ValueError, "不一致"):
            miora.parse_data_uri(data_uri("image/jpeg", PNG_BYTES), "image", max_bytes=1024)
        with self.assertRaisesRegex(ValueError, "上[限]?"):
            miora.parse_data_uri(data_uri("image/png", PNG_BYTES), "image", max_bytes=4)
        with self.assertRaisesRegex(ValueError, "不受支持"):
            miora.parse_data_uri(data_uri("image/gif", b"GIF89a" + b"\x00" * 8), "image", max_bytes=1024)
        self.assertEqual(miora.sniff_media(MP4_BYTES)[0], "mp4")
        self.assertEqual(miora.sniff_media(b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 8)[0], "mov")
        self.assertEqual(miora.sniff_media(MP3_BYTES)[0], "mp3")
        self.assertEqual(miora.sniff_media(WAV_BYTES)[0], "wav")
        for bad in ("http://127.0.0.1/a.png", "http://localhost/a.png",
                    "http://192.168.1.2/a.png", "ftp://example.com/a.png"):
            with self.assertRaisesRegex(ValueError, "内网|http"):
                asyncio.run(miora.prepare_media_input(bad, "image", max_bytes=1024))
        with patch.object(miora.socket, "getaddrinfo", return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))]):
            with self.assertRaisesRegex(ValueError, "内网"):
                asyncio.run(miora._check_resolved_host("https://example.com/a.png"))


    def test_mp3_frame_header_validation(self):
        for version_byte in (0xFB, 0xF3, 0xE3):  # MPEG1, MPEG2, MPEG2.5
            for bitrate in (1, 9, 14):
                for sample_rate in (0, 1, 2):
                    frame = bytes((0xFF, version_byte, (bitrate << 4) | (sample_rate << 2), 0x64))
                    self.assertEqual(miora.sniff_media(frame), ("mp3", "audio/mpeg"),
                                     (hex(version_byte), bitrate, sample_rate))
        self.assertEqual(miora.sniff_media(b"ID3\x04\x00\x00\x00\x00\x00\x00"),
                         ("mp3", "audio/mpeg"))
        rejected = [
            b"\xff\xf1\x90\x64", b"\xff\xf9\x90\x64",  # AAC ADTS: layer bits 00.
            b"\xff\xeb\x90\x64",                          # Reserved MPEG version 01.
            b"\xff\xfd\x90\x64", b"\xff\xff\x90\x64",  # Layer II and Layer I.
            b"\xff\xfb\x00\x64", b"\xff\xfb\xf0\x64",  # Invalid bitrate index 0 and 15.
            b"\xff\xfb\x9c\x64", b"\xff\xf3\x9c\x64", b"\xff\xe3\x9c\x64",  # Sample rate 3.
            b"\xff\xfb\x90", b"\xff\xfb", b"\xff",   # Too short for a frame header.
        ]
        for data in rejected:
            self.assertIsNone(miora.sniff_media(data), data.hex())

    def test_download_fail_closed_on_dns_and_invalid_ports(self):
        for kwargs in ({"side_effect": socket.gaierror("dns failed")},
                       {"side_effect": TimeoutError("dns timeout")},
                       {"return_value": []}):
            with patch.object(miora.socket, "getaddrinfo", **kwargs):
                with self.assertRaisesRegex(ValueError, "媒体引用域名解析失败"):
                    asyncio.run(miora.prepare_media_input(
                        "https://media.example.com/a.png", "image", max_bytes=1024))
        # Every resolved address must be public; IPv4-mapped IPv6 is unwrapped first.
        with patch.object(miora.socket, "getaddrinfo", return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", 443, 0, 0))]):
            with self.assertRaisesRegex(ValueError, "内网"):
                asyncio.run(miora._check_resolved_host("https://media.example.com/a.png"))
        with patch.object(miora.socket, "getaddrinfo", return_value=[
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", 443, 0, 0))]):
            with self.assertRaisesRegex(ValueError, "内网"):
                asyncio.run(miora._check_resolved_host("https://media.example.com/a.png"))
        with patch.object(miora.socket, "getaddrinfo", return_value=[
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:93.184.216.34", 443, 0, 0))]):
            self.assertEqual(asyncio.run(miora._check_resolved_host(
                "https://media.example.com/a.png")), "93.184.216.34")
        for bad in ("https://media.example.com:99999/a.png",
                    "https://media.example.com:abc/a.png",
                    "https://media.example.com:0/a.png"):
            with self.assertRaisesRegex(ValueError, "端口"):
                miora._validated_reference_url(bad)

    def test_download_resolves_once_and_pins_connection_to_verified_ip(self):
        captured = {}

        class FakeResponse:
            status_code = 200
            headers = {"content-length": str(len(PNG_BYTES))}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_bytes(self, size):
                yield PNG_BYTES

        class FakeClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, **kwargs):
                captured["stream"] = (method, url)
                return FakeResponse()

        resolved = []

        def fake_getaddrinfo(host, port, *args, **kwargs):
            resolved.append((host, port))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        with patch.object(miora.socket, "getaddrinfo", side_effect=fake_getaddrinfo), \
                patch.object(miora.httpx, "AsyncClient", FakeClient):
            parsed = asyncio.run(miora.download_media_url(
                "https://media.example.com:8443/a.png", "image", max_bytes=1024))
        self.assertEqual(parsed["format"], "png")
        self.assertEqual(resolved, [("media.example.com", 8443)])
        self.assertEqual(captured["stream"], ("GET", "https://media.example.com:8443/a.png"))
        self.assertFalse(captured["trust_env"])
        transport = captured["transport"]
        self.assertIsInstance(transport, miora._PinnedAsyncTransport)
        backend = transport._pool._network_backend
        self.assertIsInstance(backend, miora.PinnedNetworkBackend)
        with patch.object(miora.httpcore.AnyIOBackend, "connect_tcp",
                          new=AsyncMock(return_value="stream")) as connect:
            self.assertEqual(asyncio.run(backend.connect_tcp("media.example.com", 443)), "stream")
        self.assertEqual(connect.await_args.args[0], "93.184.216.34")
        self.assertEqual(connect.await_args.args[1], 443)
        self.assertNotIn("media.example.com", connect.await_args.args)
        with self.assertRaises(miora.httpcore.ConnectError):
            asyncio.run(backend.connect_tcp("other.example.com", 443))


class MioraVideoRoutingTests(fixtures.RegionRoutingTests):
    def setUp(self):
        super().setUp()
        self.allowed_profiles = {"cn-cli"}
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = MediaStore(root)
        self.addCleanup(self.store.close)
        self.enterContext(patch.dict(converter.CONFIG, {
            "media_store": self.store, "media_public_base_url": MEDIA_BASE,
            "media_max_total_mb": 1024, "media_ttl_hours": 72}))
        self.enterContext(patch.object(converter, "_log", side_effect=lambda *a, **k: None))

        def fake_getaddrinfo(host, port, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        self.enterContext(patch.object(miora.socket, "getaddrinfo", side_effect=fake_getaddrinfo))
        self.capability_status = 200
        self.capability_payload = capabilities_payload()
        self.capabilities_calls = 0
        self.miora_requests = []
        self.upload_requests = []
        self.put_requests = []
        self.task_submits = []
        self.batch_gets = []
        self.cancels = []
        self.submit_replies = []
        self.cancel_replies = []
        self.upload_replies = []
        self.batch_replies = []
        self.uploaded = {}
        self.upload_reuse = False
        self.tasks = {}
        self.cos_status = 200
        self.cos_payload = MP4_BYTES
        self.legacy_submits = 0
        self.legacy_queries = 0
        self.task_counter = 0

    def configure_media(self, **kwargs):
        self.configure(**kwargs)

    def handle_upstream(self, request):
        path = request.url.path
        if path.startswith("/miora/v1/"):
            return self.handle_miora(request)
        if request.url.host == "cos.example":
            if self.cos_status != 200:
                return httpx.Response(self.cos_status, json={"error": {"message": "cos refused"}})
            if path.endswith(".png"):
                return httpx.Response(200, content=PNG_BYTES)
            return httpx.Response(200, content=self.cos_payload)
        if path == "/v2/videos/generations":
            self.miora_requests.append(request)
            self.legacy_submits += 1
            body = json.loads(request.read())
            self.assertNotIn("image_url", body if not body.get("image_url") else {})
            return httpx.Response(200, json={"data": {"id": f"legacy-{self.legacy_submits}"}})
        if path == "/v2/videos/tasks":
            self.miora_requests.append(request)
            self.legacy_queries += 1
            return httpx.Response(200, json={"data": {
                "status": "completed", "data": [{"url": "https://cos.example/legacy.mp4"}],
                "usage": {"credit": 3.25}}})
        return super().handle_upstream(request)

    def _assert_miora_auth(self, request):
        uid = request.headers.get("x-user-id")
        self.assertIn(uid, self.account_profiles)
        self.assertEqual(request.headers["authorization"], "Bearer synthetic-access-" + uid)
        self.assertEqual(request.headers["x-domain"], self.credentials[uid]["auth"]["domain"])
        for name in ("x-request-id", "x-conversation-id", "traceparent"):
            self.assertTrue(request.headers.get(name), name)

    def handle_miora(self, request):
        path = request.url.path
        if path.startswith("/miora/v1/uploads/signed/"):
            token = path.rsplit("/", 1)[-1]
            self.put_requests.append((request, request.read()))
            self.assertNotIn("authorization", request.headers)
            if token not in self.uploaded:
                return httpx.Response(404, json={"code": 404, "msg": "upload not found"})
            self.uploaded[token] = True
            return httpx.Response(200, json={})
        self._assert_miora_auth(request)
        if path == "/miora/v1/capabilities":
            self.capabilities_calls += 1
            if self.capability_status != 200:
                return httpx.Response(self.capability_status,
                                      json={"code": self.capability_status, "msg": "capability failure"})
            return httpx.Response(200, json={"code": 0, "msg": "ok", "requestId": "r1",
                                             "data": {"capabilities": [self.capability_payload]}})
        if path == "/miora/v1/uploads":
            raw = request.read()
            body = json.loads(raw)
            self.upload_requests.append({"headers": dict(request.headers), "body": body,
                                         "timeout": request.extensions["timeout"]["read"]})
            if self.upload_replies:
                reply = self.upload_replies.pop(0)
                if isinstance(reply, Exception):
                    raise reply
                status, payload = reply
                return httpx.Response(status, json=payload)
            mime, digest = body["mime_type"], body["sha256"]
            key = (request.headers.get("x-user-id"), mime, digest)
            if self.upload_reuse and key in self._upload_keys:
                return httpx.Response(200, json={"code": 0, "data": {
                    "file_key": self._upload_keys[key], "reused": True}})
            file_key = f"fk_{len(self._upload_keys) + 1}"
            token = f"tok_{file_key}"
            self._upload_keys[key] = file_key
            self.uploaded[token] = False
            return httpx.Response(200, json={"code": 0, "data": {
                "file_key": file_key, "reused": False,
                "upload": {"url": f"https://upload.example/miora/v1/uploads/signed/{token}",
                           "method": "PUT", "headers": {"X-Upload-Token": token}}}})
        if path == "/miora/v1/tasks":
            body = json.loads(request.read())
            entry = {"headers": dict(request.headers), "body": body}
            self.task_submits.append(entry)
            if self.submit_replies:
                reply = self.submit_replies.pop(0)
                if isinstance(reply, Exception):
                    raise reply
                status, payload = reply
                if isinstance(payload, bytes):
                    return httpx.Response(status, content=payload)
                return httpx.Response(status, json=payload)
            self.task_counter += 1
            task_id = f"miora-task-{self.task_counter}"
            self.tasks[task_id] = {"task_id": task_id, "status": "processing",
                                   "next_poll_after_ms": 500}
            return httpx.Response(200, json={"code": 0, "data": {
                "task_id": task_id, "status": "processing", "next_poll_after_ms": 500}})
        if path == "/miora/v1/tasks/batch-get":
            body = json.loads(request.read())
            self.batch_gets.append({"headers": dict(request.headers), "body": body})
            if self.batch_replies:
                reply = self.batch_replies.pop(0)
                if isinstance(reply, Exception):
                    raise reply
                status, payload = reply
                return httpx.Response(status, json=payload)
            rows = [self.tasks[tid] for tid in body.get("task_ids", []) if tid in self.tasks]
            return httpx.Response(200, json={"code": 0, "data": {"tasks": rows}})
        if path.startswith("/miora/v1/tasks/") and path.endswith("/cancel"):
            body = json.loads(request.read())
            self.cancels.append({"path": path, "headers": dict(request.headers), "body": body,
                                 "timeout": request.extensions["timeout"]["read"]})
            task_id = path.split("/")[-2]
            if self.cancel_replies:
                reply = self.cancel_replies.pop(0)
                if isinstance(reply, Exception):
                    raise reply
                status, payload = reply
                if isinstance(payload, bytes):
                    return httpx.Response(status, content=payload)
                return httpx.Response(status, json=payload)
            if task_id in self.tasks:
                self.tasks[task_id]["status"] = "cancelled"
            return httpx.Response(200, json={"code": 0, "data": {"task_id": task_id, "status": "cancelled"}})
        self.fail(f"unexpected miora path {path}")

    def setUpUploadKeys(self):
        self._upload_keys = {}

    def _setup_capability_accounts(self, *profiles):
        profiles = profiles or ("cn-cli",)
        self.allowed_profiles = set(profiles)
        self.configure_media(profiles=profiles)
        accounts = {profile: [] for profile in profiles}
        self.account_catalogs(accounts, serves=accounts)
        self._upload_keys = {}

    def test_model_listing_cache_and_legacy_fallback(self):
        self._setup_capability_accounts("cn-cli")
        models = {entry["id"]: entry for entry in self.client.get("/v1/models").json()["data"]}
        for model_id in ("custom-model-happywan", "kling-video-v4.5-preview"):
            self.assertEqual(models[model_id]["media_kinds"], ["video"])
            self.assertEqual(models[model_id]["media_sources"], ["capability"])
        self.assertEqual(models["minimax-video-h3"]["media_kinds"], ["video"])
        self.assertEqual(models["minimax-video-h3"]["media_sources"], ["static"])
        self.assertEqual(self.capabilities_calls, 1)
        self.client.get("/v1/models")
        self.assertEqual(self.capabilities_calls, 1)  # Cached per account/profile.
        # Capability fetch failures use a short negative cache; legacy static models still work.
        self.capability_status = 500
        miora.clear_capabilities(converter._cm_capability_cache(self.entries["cn-cli"]["cm"]))
        legacy = self.client.post("/v1/videos", json={"prompt": "dance", "model": "minimax-video-h3"})
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(self.legacy_submits, 1)
        self.assertEqual(self.capabilities_calls, 2)
        refused = self.client.post("/v1/videos", json={"prompt": "x", "model": "custom-model-happywan"})
        self.assertGreaterEqual(refused.status_code, 500)
        self.assertEqual(refused.json()["error"]["code"], "miora_capabilities_unavailable")
        self.assertEqual(self.capabilities_calls, 2)  # Negative cache avoids another upstream call.
        # Recovering capabilities routes capability models through /miora/v1/tasks.
        self.capability_status = 200
        for entry in converter._cm_capability_cache(self.entries["cn-cli"]["cm"]).values():
            entry["expires"] = 0
        submitted = self.client.post("/v1/videos", json={"prompt": "a cat", "model": "custom-model-happywan"})
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(submitted.json()["model"], "custom-model-happywan")
        self.assertEqual(self.legacy_submits, 1)
        self.assertEqual(self.task_submits[-1]["body"], {
            "capability": "video.generate", "model": "custom-model-happywan",
            "params": {"type": "text", "prompt": "a cat"}})
        self.assertTrue(self.task_submits[-1]["headers"].get("idempotency-key"))
        task = self.store.get_task(submitted.json()["id"])
        self.assertEqual(task["backend"], "miora")
        self.assertEqual(task["account_key"], self.entries["cn-cli"]["account_key"])

    def test_capability_model_alias_disable_and_chat_guard(self):
        self._setup_capability_accounts("cn-cli")
        initial = self.client.post("/v1/videos", json={
            "model": "custom-model-happywan", "prompt": "x"})
        self.assertEqual(initial.status_code, 200, initial.text)
        chat = self.client.post("/v1/chat/completions", json={
            "model": "custom-model-happywan", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(chat.status_code, 400)
        self.assertEqual(chat.json()["error"]["code"], "media_model_not_chat")
        store = ControlStore(self.root / f"miora-policy-{self.fixture_sequence}.sqlite3")
        self.addCleanup(store.close)
        self.enterContext(patch.dict(converter.CONFIG, {"control_store": store}))
        converter.invalidate_model_table()
        source = "custom-model-happywan"
        rule = {**converter.model_policy.default_rule(source), "public_id": "cap-alias"}
        store.update_model(source, rule, 0, known_models=[source])
        submitted = self.client.post("/v1/videos", json={"model": "cap-alias", "prompt": "x"})
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(submitted.json()["model"], "cap-alias")
        task = self.store.get_task(submitted.json()["id"])
        self.assertEqual((task["model"], task["public_model"]), (source, "cap-alias"))
        self.assertEqual(self.task_submits[-1]["body"]["model"], source)
        public_ids = {item["id"] for item in self.client.get("/v1/models").json()["data"]}
        self.assertIn("cap-alias", public_ids)
        self.assertNotIn(source, public_ids)
        store.update_model(source, {**rule, "enabled": False}, 1, known_models=[source])
        before = len(self.task_submits)
        disabled = self.client.post("/v1/videos", json={"model": "cap-alias", "prompt": "x"})
        self.assertEqual(disabled.status_code, 404)
        self.assertEqual(len(self.task_submits), before)

    def test_capability_failure_negative_cache_and_recovery(self):
        self._setup_capability_accounts("cn-cli")
        self.capability_status = 500
        for _ in range(2):
            failed = self.client.post("/v1/videos", json={
                "model": "custom-model-happywan", "prompt": "x"})
            self.assertEqual(failed.status_code, 502, failed.text)
            self.assertEqual(self.capabilities_calls, 1)  # Failure is negative-cached.
        listing = self.client.get("/v1/models")
        ids = {item["id"] for item in listing.json()["data"]}
        self.assertNotIn("custom-model-happywan", ids)
        self.assertIn("minimax-video-h3", ids)
        self.assertEqual(self.capabilities_calls, 1)
        # Legacy static models still work while capability discovery is in backoff.
        legacy = self.client.post("/v1/videos", json={
            "model": "minimax-video-h3", "prompt": "dance"})
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(self.capabilities_calls, 1)
        # Once the negative-cache entry expires, discovery retries and recovers.
        cache = converter._cm_capability_cache(self.entries["cn-cli"]["cm"])
        for entry in cache.values():
            entry["expires"] = 0
        self.capability_status = 200
        submitted = self.client.post("/v1/videos", json={
            "model": "custom-model-happywan", "prompt": "cat"})
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(self.capabilities_calls, 2)
        self.assertEqual(self.store.get_task(submitted.json()["id"])["backend"], "miora")

    def test_sync_capability_discovery_is_concurrent_and_bounded(self):
        self.add_account("cn2", "cn-cli")
        self._setup_capability_accounts("cn-cli", "cn2")
        for profile in ("cn-cli", "cn2"):
            miora.clear_capabilities(
                converter._cm_capability_cache(self.entries[profile]["cm"]))
        barrier = threading.Barrier(2)
        seen = []
        lock = threading.Lock()

        def concurrent_fetch(headers, *, timeout=0):
            with lock:
                seen.append(headers.get("X-User-Id"))
            barrier.wait(timeout=2)
            return miora.parse_capabilities({"data": {
                "capabilities": [self.capability_payload]}})

        with patch.object(miora, "fetch_capabilities_sync", side_effect=concurrent_fetch):
            started = time.monotonic()
            listing = self.client.get("/v1/models")
            elapsed = time.monotonic() - started
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(set(seen), {"cn-cli", "cn2"})
        self.assertLess(elapsed, 1.5)
        ids = {item["id"] for item in listing.json()["data"]}
        self.assertIn("custom-model-happywan", ids)

    def test_async_capability_discovery_is_concurrent(self):
        self.add_account("cn2", "cn-cli")
        self._setup_capability_accounts("cn-cli", "cn2")
        active = {"now": 0, "peak": 0, "calls": 0}

        async def concurrent_fetch(headers, *, timeout=None):
            active["calls"] += 1
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
            try:
                await asyncio.sleep(0.15)
            finally:
                active["now"] -= 1
            return miora.parse_capabilities({"data": {
                "capabilities": [self.capability_payload]}})

        with patch.object(miora, "fetch_capabilities_async", side_effect=concurrent_fetch):
            started = time.monotonic()
            submitted = self.client.post("/v1/videos", json={
                "model": "custom-model-happywan", "prompt": "cat"})
            elapsed = time.monotonic() - started
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual((active["calls"], active["peak"]), (2, 2))
        self.assertLess(elapsed, 0.3)

    def test_listing_and_legacy_capability_timeouts_are_bounded(self):
        self._setup_capability_accounts("cn-cli")
        sync_calls = []

        def timed_sync(headers, *, timeout=0):
            sync_calls.append(timeout)
            raise miora.MioraHTTPError(0, message="网络错误：ReadTimeout")

        with patch.object(miora, "fetch_capabilities_sync", side_effect=timed_sync), \
                patch.object(miora, "CAPABILITIES_LISTING_TIMEOUT", 0.05):
            started = time.monotonic()
            listing = self.client.get("/v1/models")
            elapsed = time.monotonic() - started
            repeat_listing = self.client.get("/v1/models")
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(repeat_listing.status_code, 200, repeat_listing.text)
        self.assertLess(elapsed, 0.25)
        self.assertEqual(sync_calls, [0.05])  # Timeout passed; failure negative-cached.
        ids = {item["id"] for item in listing.json()["data"]}
        self.assertNotIn("custom-model-happywan", ids)
        self.assertIn("minimax-video-h3", ids)

        cm = self.entries["cn-cli"]["cm"]
        cache = converter._cm_capability_cache(cm)
        cache_key = miora.cache_key("cn-cli", self.entries["cn-cli"]["account_key"])
        miora.clear_capabilities(cache)
        headers, _, _ = converter._miora_entry_headers(self.entries["cn-cli"])
        sync_calls.clear()
        with patch.object(miora, "fetch_capabilities_sync", side_effect=timed_sync), \
                patch.object(converter, "ThreadPoolExecutor",
                             side_effect=AssertionError("per-call executor")):
            with self.assertRaises(miora.MioraHTTPError):
                converter._miora_capabilities_for_headers_sync(headers, cm, timeout=0.07)
            self.assertEqual(sync_calls, [0.07])
            self.assertTrue(cache[cache_key].get("failed"))
            with self.assertRaises(miora.MioraHTTPError):
                converter._miora_capabilities_for_headers_sync(headers, cm, timeout=0.07)
            self.assertEqual(sync_calls, [0.07])
        miora.clear_capabilities(cache)

        calls = {"count": 0}

        async def hanging_async(headers, *, timeout=None):
            calls["count"] += 1
            await asyncio.sleep(1.0)
            return {}

        with patch.object(miora, "fetch_capabilities_async", side_effect=hanging_async), \
                patch.object(miora, "CAPABILITIES_LEGACY_TIMEOUT", 0.05):
            started = time.monotonic()
            legacy = self.client.post("/v1/videos", json={
                "model": "minimax-video-h3", "prompt": "dance"})
            elapsed = time.monotonic() - started
            self.assertEqual(legacy.status_code, 200, legacy.text)
            self.assertLess(elapsed, 0.5)
            self.assertEqual(calls["count"], 1)
            # The timeout failure is negative-cached for the short legacy path as well.
            repeat = self.client.post("/v1/videos", json={
                "model": "minimax-video-h3", "prompt": "dance"})
            self.assertEqual(repeat.status_code, 200, repeat.text)
            self.assertEqual(calls["count"], 1)

    def test_configured_video_timeout_and_cancel_retry_bookkeeping(self):
        self._setup_capability_accounts("cn-cli")
        self.enterContext(patch.dict(converter.CONFIG, {"media_video_timeout_s": 60}))

        def expired_task():
            submit = self.client.post("/v1/videos", json={
                "model": "custom-model-happywan", "prompt": "x"})
            self.assertEqual(submit.status_code, 200, submit.text)
            task_id = submit.json()["id"]
            self.store._db.execute("UPDATE tasks SET created=? WHERE task_id=?",
                                   (time.time() - 61, task_id))
            self.store._db.commit()
            return task_id

        # First cancel failure is temporary; one retry succeeds.
        task_id = expired_task()
        self.cancels.clear()
        self.cancel_replies = [(500, {"code": 500, "msg": "cancel busy"})]
        logs, sleeps = [], []

        async def fake_sleep(delay):
            sleeps.append(delay)

        with patch.object(converter, "_log",
                          side_effect=lambda *a, **k: logs.append(" ".join(map(str, a)))), \
                patch.object(converter.asyncio, "sleep", side_effect=fake_sleep):
            result = self.client.get(f"/v1/videos/{task_id}")
        self.assertEqual(result.status_code, 200, result.text)
        body = result.json()
        self.assertEqual(body["status"], "failed")
        self.assertIn("超过 60 秒", body["error"]["message"])
        self.assertIn("取消成功", body["error"]["message"])
        self.assertEqual([c["path"] for c in self.cancels],
                         [f"/miora/v1/tasks/{task_id}/cancel"] * 2)
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(0.2 <= sleeps[0] <= 0.5)
        self.assertTrue(any("cancelled=ok" in line for line in logs), logs)
        self.assertFalse(any("cancelled=failed" in line for line in logs), logs)

        # Two temporary failures return false and record the cancellation failure.
        task_id = expired_task()
        self.cancels.clear()
        self.cancel_replies = [(500, {"code": 500, "msg": "cancel busy"}),
                               httpx.ReadTimeout("cancel timeout")]
        logs, sleeps = [], []
        with patch.object(converter, "_log",
                          side_effect=lambda *a, **k: logs.append(" ".join(map(str, a)))), \
                patch.object(converter.asyncio, "sleep", side_effect=fake_sleep):
            result = self.client.get(f"/v1/videos/{task_id}")
        body = result.json()
        self.assertEqual(body["status"], "failed")
        self.assertIn("超过 60 秒", body["error"]["message"])
        self.assertIn("取消失败", body["error"]["message"])
        self.assertEqual(len(self.cancels), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(any("cancelled=failed" in line for line in logs), logs)
        self.assertFalse(any("cancelled=ok" in line for line in logs), logs)

        # Deterministic 4xx/business refusal is not retried.
        task_id = expired_task()
        self.cancels.clear()
        self.cancel_replies = [(400, {"code": 400, "msg": "cancel refused"})]
        logs, sleeps = [], []
        with patch.object(converter, "_log",
                          side_effect=lambda *a, **k: logs.append(" ".join(map(str, a)))), \
                patch.object(converter.asyncio, "sleep", side_effect=fake_sleep):
            result = self.client.get(f"/v1/videos/{task_id}")
        body = result.json()
        self.assertEqual(body["status"], "failed")
        self.assertIn("取消失败", body["error"]["message"])
        self.assertEqual(len(self.cancels), 1)
        self.assertEqual(sleeps, [])
        self.assertTrue(any("cancelled=failed" in line for line in logs), logs)

    def test_legacy_backend_tasks_poll_the_v2_endpoint(self):
        self._setup_capability_accounts("cn-cli")
        account_key = self.entries["cn-cli"]["account_key"]
        for index, backend in enumerate(("legacy", None, "")):
            task_id = f"legacy-task-{index}"
            self.store._db.execute(
                "INSERT INTO tasks(task_id,account_key,profile,model,created,updated,status,"
                "media_id,error,credit,public_model,api_key,backend) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, account_key, "cn-cli", "minimax-video-h3",
                 time.time(), time.time(), "queued", None, None, None,
                 "minimax-video-h3", None, backend))
            self.store._db.commit()
            self.legacy_queries = 0
            batch_before = len(self.batch_gets)
            result = self.client.get(f"/v1/videos/{task_id}")
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["status"], "completed")
            self.assertEqual(self.legacy_queries, 1)
            self.assertEqual(len(self.batch_gets), batch_before)
            self.assertEqual(self.store.get_task(task_id)["backend"], "legacy")

    def test_single_credential_mode_lists_capability_models_and_guards_chat(self):
        self._setup_capability_accounts("cn-cli")
        cm = self.entries["cn-cli"]["cm"]
        with patch.dict(converter.CONFIG, {"cred_pool": None, "cred": cm}):
            entries = converter._miora_source_entries()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["profile"], "cn-cli")
            self.assertEqual(entries[0]["account_key"],
                             self.entries["cn-cli"]["account_key"])
            listing = self.client.get("/v1/models")
            self.assertEqual(listing.status_code, 200, listing.text)
            ids = {item["id"] for item in listing.json()["data"]}
            self.assertIn("custom-model-happywan", ids)
            chat = self.client.post("/v1/chat/completions", json={
                "model": "custom-model-happywan",
                "messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(chat.status_code, 400)
            self.assertEqual(chat.json()["error"]["code"], "media_model_not_chat")

    def test_uploads_frames_references_and_public_validation(self):
        self._setup_capability_accounts("cn-cli")
        uri = data_uri("image/png", PNG_BYTES)
        submitted = self.client.post("/v1/videos", json={
            "model": "custom-model-happywan", "prompt": "cat", "image_url": uri,
            "seconds": "5", "resolution": "720p", "aspect_ratio": "16:9",
            "enable_audio": True})
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(self.upload_requests[-1]["timeout"], 120)
        upload = self.upload_requests[-1]["body"]
        self.assertEqual(upload, {"mime_type": "image/png", "bytes": len(PNG_BYTES),
                                  "sha256": hashlib.sha256(PNG_BYTES).hexdigest()})
        put_request, put_body = self.put_requests[-1]
        self.assertEqual(put_body, PNG_BYTES)
        self.assertEqual(put_request.extensions["timeout"]["write"], 120)
        self.assertEqual(put_request.headers["x-upload-token"], put_request.url.path.rsplit("/", 1)[-1])
        params = self.task_submits[-1]["body"]["params"]
        self.assertEqual(params["type"], "frames")
        self.assertEqual(params["first_frame"], {"file_key": "fk_1"})
        self.assertEqual(params["resolution"], "720P")
        self.assertEqual(params["seconds"], 5)
        self.assertTrue(params["audio"])
        # First/last frames through remote URLs plus reused uploads.
        self.upload_reuse = True
        downloaded = self.client.post("/v1/videos", json={
            "model": "custom-model-happywan", "prompt": "cat",
            "first_frame": "https://cos.example/first.png",
            "last_frame": "https://cos.example/last.png"})
        self.assertEqual(downloaded.status_code, 200, downloaded.text)
        last_params = self.task_submits[-1]["body"]["params"]
        self.assertEqual(last_params["type"], "frames")
        self.assertIn("first_frame", last_params)
        self.assertIn("last_frame", last_params)
        # Reference images, videos and audio accept URLs/data URIs and stay per-field.
        references = self.client.post("/v1/videos", json={
            "model": "custom-model-happywan",
            "reference_images": [data_uri("image/png", PNG_BYTES),
                                 "https://cos.example/ref.png"],
            "reference_videos": [data_uri("video/mp4", MP4_BYTES)],
            "reference_audios": [data_uri("audio/wav", WAV_BYTES)]})
        self.assertEqual(references.status_code, 200, references.text)
        params = self.task_submits[-1]["body"]["params"]
        self.assertEqual(params["type"], "reference")
        self.assertEqual(len(params["reference_images"]), 2)
        self.assertEqual(len(params["reference_videos"]), 1)
        self.assertEqual(len(params["reference_audios"]), 1)
        self.assertNotIn("prompt", params)
        # Reused uploads skip the signed PUT and only keep one file key.
        before_puts = len(self.put_requests)
        reused = self.client.post("/v1/videos", json={
            "model": "custom-model-happywan", "reference_images": [uri]})
        self.assertEqual(reused.status_code, 200, reused.text)
        self.assertEqual(len(self.put_requests), before_puts)

        # Unsupported/invalid requests return 400 before any upload or submit.
        before_uploads, before_submits = len(self.upload_requests), len(self.task_submits)
        invalid = [
            ({"model": "custom-model-happywan", "prompt": "x", "seconds": 1}, "seconds"),
            ({"model": "custom-model-happywan", "prompt": "x", "resolution": "4K"}, "resolution"),
            ({"model": "custom-model-happywan", "prompt": "x",
              "first_frame": uri, "reference_images": [uri]}, "不能同时"),
            ({"model": "custom-model-happywan", "last_frame": uri}, "首帧"),
            ({"model": "kling-video-v4.5-preview", "prompt": "x", "aspect_ratio": "adaptive"}, "aspect_ratio"),
            ({"model": "kling-video-v4.5-preview", "prompt": "x",
              "first_frame": uri, "aspect_ratio": "16:9"}, "首尾帧"),
            ({"model": "kling-video-v4.5-preview", "prompt": "x", "audio": True}, "audio"),
            ({"model": "kling-video-v4.5-preview", "reference_images": [uri]}, "参考图片"),
            ({"model": "custom-model-happywan", "reference_images": ["http://127.0.0.1/a.png"]}, "内网"),
            ({"model": "custom-model-happywan", "prompt": "x", "reference_images": []}, "非空数组"),
            ({"model": "custom-model-happywan", "prompt": "x",
              "reference_images": [data_uri("image/png", b"not an image")]}, "不一致|不受支持"),
        ]
        for payload, text in invalid:
            result = self.client.post("/v1/videos", json=payload)
            self.assertEqual(result.status_code, 400, (payload, result.text))
            self.assertRegex(result.json()["error"]["message"], text)
        self.assertEqual(len(self.upload_requests), before_uploads)
        self.assertEqual(len(self.task_submits), before_submits)
        # Per-capability size limit is enforced after decoding.
        self.capability_payload["models"][0]["capabilities"]["inputImageMaxSizeBytes"] = 10
        miora.clear_capabilities(converter._cm_capability_cache(self.entries["cn-cli"]["cm"]))
        oversized = self.client.post("/v1/videos", json={
            "model": "custom-model-happywan", "prompt": "x", "first_frame": uri})
        self.assertEqual(oversized.status_code, 400)
        self.assertIn("大小上限", oversized.json()["error"]["message"])

    def test_task_polling_status_credit_artifact_and_timeout(self):
        self.add_account("cn2", "cn-cli")
        self._setup_capability_accounts("cn-cli", "cn2")
        submitted = self.client.post("/v1/videos", json={"prompt": "dance", "model": "custom-model-happywan"})
        self.assertEqual(submitted.status_code, 200, submitted.text)
        task_id = submitted.json()["id"]
        bound_uid = self.task_submits[-1]["headers"]["x-user-id"]
        # Polling stays bound to the submit account, even after a cooldown.
        self.pool.cooldown(self.entries[bound_uid]["cm"], reason="synthetic breaker")
        first = self.client.get(f"/v1/videos/{task_id}")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["status"], "in_progress")
        self.assertEqual(self.batch_gets[-1]["headers"]["x-user-id"], bound_uid)
        self.assertEqual(self.batch_gets[-1]["body"], {"task_ids": [task_id]})
        # Succeeded maps to completed and persists the artifact with billing credit.
        self.tasks[task_id] = {
            "task_id": task_id, "status": "succeeded",
            "artifacts": [{"kind": "video", "url": "https://cos.example/video.mp4",
                           "mime_type": "video/mp4", "expired": False}],
            "billing": {"actual_credit": 7.5}}
        completed = self.client.get(f"/v1/videos/{task_id}")
        self.assertEqual(completed.status_code, 200, completed.text)
        body = completed.json()
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["usage"], {"credit": 7.5})
        self.assertTrue(body["video"]["url"].startswith(f"{MEDIA_BASE}/v1/media/videos/vid_"))
        self.assertEqual(self.store.usage(ttl_hours=72)["videos"]["count"], 1)
        # Terminal tasks never poll upstream again.
        before = len(self.batch_gets)
        self.client.get(f"/v1/videos/{task_id}")
        self.assertEqual(len(self.batch_gets), before)
        # Cancelled and failed states map to failed with task messages.
        for status, message in (("cancelled", "取消"), ("failed", "blocked")):
            task_id = None
            submit = self.client.post("/v1/videos", json={"prompt": "x", "model": "custom-model-happywan"})
            task_id = submit.json()["id"]
            self.tasks[task_id] = {"task_id": task_id, "status": status,
                                   **({"error": {"message": message}} if status == "failed" else {})}
            result = self.client.get(f"/v1/videos/{task_id}").json()
            self.assertEqual(result["status"], "failed")
            self.assertIn(message, result["error"]["message"])
        # Transient artifact download failures stay in progress and retry on the next query.
        submit = self.client.post("/v1/videos", json={"prompt": "x", "model": "custom-model-happywan"})
        task_id = submit.json()["id"]
        self.tasks[task_id] = {
            "task_id": task_id, "status": "succeeded",
            "artifacts": [{"kind": "video", "url": "https://cos.example/retry.mp4"}],
            "billing": {"actual_credit": 1}}
        self.cos_status = 503
        held = self.client.get(f"/v1/videos/{task_id}").json()
        self.assertNotIn(held["status"], ("completed", "failed"))
        self.assertIn("重试", held["message"])
        self.cos_status = 200
        done = self.client.get(f"/v1/videos/{task_id}").json()
        self.assertEqual(done["status"], "completed")
        # A task still active past the video timeout is cancelled on the bound account.
        submit = self.client.post("/v1/videos", json={"prompt": "x", "model": "custom-model-happywan"})
        task_id = submit.json()["id"]
        timeout_uid = self.task_submits[-1]["headers"]["x-user-id"]
        self.store._db.execute("UPDATE tasks SET created=? WHERE task_id=?",
                               (time.time() - converter.MEDIA_MIORA_VIDEO_TIMEOUT_S - 5, task_id))
        self.store._db.commit()
        expired = self.client.get(f"/v1/videos/{task_id}")
        self.assertEqual(expired.status_code, 200, expired.text)
        self.assertEqual(expired.json()["status"], "failed")
        self.assertIn("超时", expired.json()["error"]["message"])
        self.assertTrue(any(cancel["path"].endswith(f"/{task_id}/cancel") for cancel in self.cancels))
        self.assertEqual(self.cancels[-1]["headers"]["x-user-id"], timeout_uid)
        self.assertEqual(self.cancels[-1]["timeout"], 30)

    def test_submit_no_replay_failover_and_error_envelopes(self):
        self.add_account("cn2", "cn-cli")
        self._setup_capability_accounts("cn-cli", "cn2")
        self.enterContext(patch.dict(converter.CONFIG, {"failover_max": 2}))
        # 5xx, timeout and malformed replies after a sent submit are never replayed.
        scenarios = [
            ((500, {"code": 500, "msg": "boom"}), 500),
            (httpx.ReadTimeout("submit timeout"), 502),
            ((200, b"not json"), 502),
            ((200, {"code": 10001, "msg": "余额不足"}), 502),
        ]
        for reply, expected_status in scenarios:
            self.task_submits.clear()
            self.submit_replies = [reply]
            result = self.client.post("/v1/videos", json={"prompt": "x", "model": "custom-model-happywan"})
            self.assertEqual(result.status_code, expected_status, (reply, result.text))
            self.assertEqual(len(self.task_submits), 1, reply)
        self.submit_replies = [(200, {"code": 10001, "msg": "余额不足"})]
        self.task_submits.clear()
        result = self.client.post("/v1/videos", json={"prompt": "x", "model": "custom-model-happywan"})
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json()["error"]["upstream_code"], 10001)
        # Explicit 429 refusals may fail over to another account with a fresh idempotency key.
        self.task_submits.clear()
        self.submit_replies = [(429, {"code": 429, "msg": "busy"})]
        retried = self.client.post("/v1/videos", json={"prompt": "x", "model": "custom-model-happywan"})
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(len(self.task_submits), 2)
        self.assertTrue(self.task_submits[0]["headers"].get("idempotency-key"))
        self.assertTrue(self.task_submits[1]["headers"].get("idempotency-key"))
        self.assertNotEqual(self.task_submits[0]["headers"]["x-user-id"],
                            self.task_submits[1]["headers"]["x-user-id"])
        # Pre-submit upload refusals also fail over and re-upload for the new account.
        self.upload_requests.clear()
        self.task_submits.clear()
        self.upload_replies = [(429, {"code": 429, "msg": "upload busy"})]
        uploaded = self.client.post("/v1/videos", json={
            "model": "custom-model-happywan", "prompt": "x",
            "image_url": data_uri("image/png", PNG_BYTES)})
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        self.assertEqual(len(self.task_submits), 1)
        self.assertEqual(len(self.upload_requests), 2)
        self.assertNotEqual(self.upload_requests[0]["headers"]["x-user-id"],
                            self.upload_requests[1]["headers"]["x-user-id"])
        # A polling business error terminates the task and later polls are local.
        self.task_submits.clear()
        self.submit_replies = []
        submit = self.client.post("/v1/videos", json={"prompt": "x", "model": "custom-model-happywan"})
        task_id = submit.json()["id"]
        self.batch_replies = [(200, {"code": 10005, "msg": "task query refused"})]
        failed = self.client.get(f"/v1/videos/{task_id}")
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(failed.json()["error"]["upstream_code"], 10005)
        self.assertEqual(self.store.get_task(task_id)["status"], "failed")
        before = len(self.batch_gets)
        self.assertEqual(self.client.get(f"/v1/videos/{task_id}").json()["status"], "failed")
        self.assertEqual(len(self.batch_gets), before)


class PreviewMioraTests(unittest.TestCase):
    def setUp(self):
        from preview import sandbox
        from preview.upstream import Upstream
        self.upstream = Upstream()
        self.addCleanup(sandbox.install(self.upstream))
        self.headers = {"Authorization": "Bearer preview-aurora-0"}

    def test_preview_capabilities_and_task_lifecycle(self):
        base = "https://copilot.tencent.com/miora/v1"
        caps = httpx.get(base + "/capabilities", headers=self.headers)
        self.assertEqual(caps.status_code, 200, caps.text)
        capability = next(item for item in caps.json()["data"]["capabilities"]
                          if item.get("key") == "video.generate")
        self.assertEqual(capability["default_model"], "custom-model-happywan")
        self.assertEqual(len(capability["models"]), 8)
        upload = httpx.post(base + "/uploads", headers=self.headers, json={
            "mime_type": "image/png", "bytes": len(PNG_BYTES),
            "sha256": hashlib.sha256(PNG_BYTES).hexdigest()})
        self.assertEqual(upload.status_code, 200, upload.text)
        data = upload.json()["data"]
        self.assertFalse(data["reused"])
        signed = httpx.put(data["upload"]["url"], headers=data["upload"]["headers"],
                           content=PNG_BYTES)
        self.assertEqual(signed.status_code, 200, signed.text)
        again = httpx.post(base + "/uploads", headers=self.headers, json={
            "mime_type": "image/png", "bytes": len(PNG_BYTES),
            "sha256": hashlib.sha256(PNG_BYTES).hexdigest()})
        self.assertTrue(again.json()["data"]["reused"])
        submit = httpx.post(base + "/tasks", headers={**self.headers, "Idempotency-Key": "idem-1"},
                            json={"capability": "video.generate", "model": "custom-model-happywan",
                                  "params": {"type": "frames", "prompt": "cat",
                                             "first_frame": {"file_key": data["file_key"]},
                                             "seconds": 5, "resolution": "720P"}})
        self.assertEqual(submit.status_code, 200, submit.text)
        task_id = submit.json()["data"]["task_id"]
        processing = httpx.post(base + "/tasks/batch-get", headers=self.headers,
                                json={"task_ids": [task_id]}).json()["data"]["tasks"][0]
        self.assertEqual(processing["status"], "processing")
        with patch("preview.upstream.VIDEO_SECONDS", 0):
            done = httpx.post(base + "/tasks/batch-get", headers=self.headers,
                              json={"task_ids": [task_id]}).json()["data"]["tasks"][0]
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(done["billing"]["actual_credit"], 5.0)
        artifact = done["artifacts"][0]
        self.assertEqual(artifact["kind"], "video")
        media = httpx.get(artifact["url"])
        self.assertEqual(media.status_code, 200)
        self.assertEqual(media.headers["content-type"], "video/mp4")
        cancel_submit = httpx.post(base + "/tasks", headers={**self.headers, "Idempotency-Key": "idem-2"},
                                   json={"capability": "video.generate", "model": "kling-video-v4.5-preview",
                                         "params": {"type": "text", "prompt": "cat"}})
        cancel_id = cancel_submit.json()["data"]["task_id"]
        cancelled = httpx.post(base + f"/tasks/{cancel_id}/cancel", headers=self.headers, json={})
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        row = httpx.post(base + "/tasks/batch-get", headers=self.headers,
                         json={"task_ids": [cancel_id]}).json()["data"]["tasks"][0]
        self.assertEqual(row["status"], "cancelled")


if __name__ == "__main__":
    unittest.main(verbosity=2)
