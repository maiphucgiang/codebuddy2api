"""A simulated CodeBuddy / WorkBuddy upstream that answers the gateway's real HTTP requests.

Every httpx request the preview gateway makes lands in :meth:`Upstream.handle`, so the
gateway's own request building, parsing, failover and accounting run unchanged. Requests
for endpoints that are not simulated get an explicit 501 instead of reaching the network.
Upstream state (balances, check-ins, trips, tasks) lives in memory and resets on restart.
"""

import asyncio
import base64
import gzip
import hashlib
from dataclasses import dataclass, field
import itertools
import json
import re
import sys
import threading
import time
import uuid
import zlib

import httpx

from app import (audio, client_versions, embeddings as embedding_contract, media_generation,
                 miora_media, rerank as rerank_contract)
from app.site_routing import DOMAIN_PROFILES, PROFILE_DOMAINS
from preview.miora_video import MIORA_CAPABILITIES
from preview.seed import (ACCOUNTS, CN_MODELS, COS_HOST, DAY, INTL_MODELS, MP4_BYTES, PNG_BYTES,
                          SEED_VIDEO_TASK_ID, Account)
DIRECTIVE = re.compile(r"\[preview:(\w+)(?:=([\w.-]+))?\]")
TOKEN = re.compile(r"preview-([a-z0-9]+)-(\d+|refresh)")
TRAVEL_SECONDS = 180
ARCHIVE_CHUNK = 64 * 1024
DAILY_TRIPS = 3
LOGIN_SECONDS = 4
VIDEO_SECONDS = 6  # Preview video tasks complete fast enough to demo end to end.
# Rates are per-model multipliers in the catalog's own "x1.00" format.
MODELS = {
    "glm-5.1": {"name": "GLM-5.1", "vendor": "Zhipu", "credits": "x0.30", "maxInputTokens": 200000,
                "maxOutputTokens": 32768, "supportsReasoning": True},
    "deepseek-v3.2": {"name": "DeepSeek-V3.2", "vendor": "DeepSeek", "credits": "x0.20",
                      "maxInputTokens": 128000, "maxOutputTokens": 16384, "supportsReasoning": True},
    "kimi-k2": {"name": "Kimi K2", "vendor": "Moonshot", "credits": "x0.00", "maxInputTokens": 128000,
                "maxOutputTokens": 16384},
    "claude-sonnet-4.6": {"name": "Claude Sonnet 4.6", "vendor": "Anthropic", "credits": "x1.20",
                          "maxInputTokens": 200000, "maxOutputTokens": 64000, "supportsReasoning": True,
                          "supportsImages": True},
    "gpt-5.1": {"name": "GPT-5.1", "vendor": "OpenAI", "credits": "x1.00", "maxInputTokens": 272000,
                "maxOutputTokens": 128000, "supportsReasoning": True, "supportsImages": True,
                "supportedEfforts": ["low", "medium", "high"]},
    "gemini-2.5-pro": {"name": "Gemini 2.5 Pro", "vendor": "Google", "credits": "x0.80",
                       "maxInputTokens": 1000000, "maxOutputTokens": 65536, "supportsReasoning": True,
                       "supportsImages": True},
}
LOCATIONS = ({"id": 1, "name": "杭州西湖"}, {"id": 2, "name": "厦门鼓浪屿"}, {"id": 3, "name": "大理洱海"},
             {"id": 4, "name": "成都宽窄巷子"}, {"id": 5, "name": "青岛栈桥"})
# (code, title, reward credit, target, platform, initial status, progress); the mini-program
# list is a superset of the web one.
TASKS = (
    ("chat_5", "完成 5 次对话", 10, 5, "web", "accepted", 3),
    ("Buddy_App", "在 Buddy 应用中聊一次", 5, 1, "web", "not_accepted", 0),
    ("automation_1", "创建 1 个自动化任务", 8, 1, "web", "not_accepted", 0),
    ("template_5", "使用 5 次模板", 6, 5, "web", "accepted", 5),
    ("skill_1", "使用 1 次技能", 5, 1, "web", "locked", 0),
    ("Sequential_Tasks_1", "完成 1 次小程序对话", 20, 1, "miniprogram", "not_accepted", 0),
)


@dataclass
class Package:
    name: str
    code: str
    remaining: float
    total: float
    expires: float


@dataclass
class State:
    account: Account
    packages: list
    used: float = 0.0
    generation: int = 0
    checked_in: str = ""
    trial_claimed: bool = False
    trip: dict = field(default_factory=dict)
    departures: dict = field(default_factory=dict)  # day -> count
    tasks: dict = field(default_factory=dict)

    def credit(self, name: str, code: str, amount: float, days: int = 30):
        package = next((p for p in self.packages if p.code == code), None)
        if package is None:
            package = Package(name, code, 0.0, 0.0, time.time() + days * DAY)
            self.packages.append(package)
        package.remaining += amount
        package.total += amount


@dataclass
class Reply:
    status: int = 200
    payload: object = None
    chunks: list = field(default_factory=list)
    delay: float = 0.0
    media: str = "text/event-stream"

    def _headers(self):
        return {"content-type": self.media if self.chunks else "application/json"}

    def _body(self):
        return b"".join(self.chunks) if self.chunks else json.dumps(self.payload, ensure_ascii=False).encode()

    def response(self) -> httpx.Response:
        if not self.chunks or not self.delay:
            return httpx.Response(self.status, headers=self._headers(), content=self._body())

        def stream():
            for chunk in self.chunks:
                time.sleep(self.delay)
                yield chunk
        return httpx.Response(self.status, headers=self._headers(), content=stream())

    def async_response(self) -> httpx.Response:
        if not self.chunks or not self.delay:
            return self.response()

        async def stream():
            for chunk in self.chunks:
                await asyncio.sleep(self.delay)
                yield chunk
        return httpx.Response(self.status, headers=self._headers(), content=stream())


def ok(data=None, **extra) -> Reply:
    return Reply(payload={"code": 0, "msg": "ok", "data": data, **extra})


def fail(status: int, message: str, code=None) -> Reply:
    return Reply(status, {"code": status if code is None else code, "msg": message})


class Upstream:
    def __init__(self, accounts=ACCOUNTS):
        self._lock = threading.Lock()
        self._missing: set = set()
        self._guests = itertools.count(1)
        self._logins: dict = {}
        # One in-progress task seeded on disk that this simulation can finish on demand.
        self._video_tasks = {SEED_VIDEO_TASK_ID: {
            "owner": "aurora", "model": "hunyuan-video-art",
            "at": time.time() - VIDEO_SECONDS - 1, "charged": False, "url": None}}
        self._miora_uploads = {}
        self._miora_upload_tokens = {}
        self._miora_tasks = {}
        self._miora_idempotency = {}
        self._audio_uploads = {}
        self._async_asr_tasks = {}
        self.states = {account.key: self._state_for(account) for account in accounts}
        self.routes = {
            "/v2/plugin/auth/token/refresh": self.refresh,
            "/v2/plugin/auth/state": self.login_state,
            "/v2/plugin/auth/token": self.login_token,
            "/v2/plugin/login/account": self.login_account,
            "/v3/config": self.catalog,
            "/v2/enterprises/personal/models": self.personal_models,
            "/console/accounts": self.console_accounts,
            "/v2/billing/meter/get-user-resource": self.resources,
            "/v2/billing/meter/get-enterprise-user-usage": self.enterprise_usage,
            "/billing/meter/get-user-request-usage": self.request_usage,
            "/v2/billing/meter/checkin-activity-status": self.checkin_status,
            "/v2/billing/meter/daily-checkin": self.checkin,
            "/billing/ide/trial": self.trial,
            "/v2/chat/completions": self.chat,
            "/v2/embeddings": self.embeddings,
            "/codebase/openai/v1/models": self.codebase_models,
            "/codebase/openai/v1/embeddings": self.codebase_embeddings,
            "/codebase/openai/v1/rerank": self.codebase_rerank,
            "/console/chat/completions": self.chat,
            "/agenttool/v1/search": self.search,
            "/agenttool/v1/webfetch": self.webfetch,
            "/v2/images/generations": self.images,
            "/v2/images/edits": self.images,
            "/v2/videos/generations": self.video_submit,
            "/v2/videos/tasks": self.video_tasks,
            "/v2/audio/speech": self.audio_speech,
            "/agenttool/v1/asr": self.asr,
            "/v2/as/support/presigned_url": self.asr_presigned_url,
            "/v2/async/tasks/create": self.async_task_create,
            "/v2/async/tasks/query": self.async_task_query,
            "/miora/v1/capabilities": self.miora_capabilities,
            "/miora/v1/uploads": self.miora_upload_create,
            "/miora/v1/tasks": self.miora_task_create,
            "/miora/v1/tasks/batch-get": self.miora_task_batch_get,
            "/activity/growth/buddy/info": self.buddy_info,
            "/activity/growth/buddy/travel/status": self.travel_status,
            "/activity/growth/buddy/travel/config": self.travel_config,
            "/activity/growth/buddy/travel/claim": self.travel_claim,
            "/activity/growth/buddy/travel/depart": self.travel_depart,
            "/v2/activity/growth/tasks": self.growth_tasks,
            "/v2/activity/growth/tasks/accept": self.growth_accept,
            "/v2/report": self.growth_progress,
            "/v2/user-asset/appearance/set": self.growth_progress,
            "/portal/operation-platform/market/expert/list": self.experts,
            "/console/as/conversations/": self.conversation_create,
        }
        self.patterns = (
            (re.compile(r"/activity/growth/tasks/([\w.-]+)/claim"), self.growth_claim),
            (re.compile(r"/console/as/conversations/([\w-]+)/session"), self.conversation_session),
            (re.compile(r"/console/as/conversations/([\w-]+)"), self.conversation_status),
            (re.compile(r"/miora/v1/tasks/([^/]+)/cancel"), self.miora_task_cancel),
        )

    def _state_for(self, account: Account) -> State:
        now = time.time()
        state = State(account, [Package(name, code, float(remaining), float(total), now + days * DAY)
                                for name, code, remaining, total, days in account.packages],
                      used=float(account.allowance[1]))
        trips = ({"state": "idle"},
                 {"state": "traveling", "location": LOCATIONS[1], "arrive_at": now + 40 * 60, "reward": 8},
                 {"state": "arrived", "location": LOCATIONS[2], "arrive_at": now - 600, "reward": 6})
        # Spread the trips so the panel shows every travel state at once.
        state.trip = dict(trips[int(account.uid) % 3])
        for code, title, reward, target, platform, status, current in TASKS:
            state.tasks[code] = {"task_code": code, "title": title, "description": f"{title}即可领取奖励",
                                 "reward_credit": reward, "reward_energy": reward * 2, "locked": status == "locked",
                                 "accept_status": "not_accepted" if status == "locked" else status,
                                 "current": current, "target": target, "platform": platform}
        state.tasks["first_buddy"] = {"task_code": "first_buddy", "title": "领取首只 Buddy", "reward_credit": 0,
                                      "locked": False, "accept_status": "claimed", "current": 1, "target": 1,
                                      "reward_buddy": True, "platform": "web"}
        return state

    # -- transport entry points -------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        return self.dispatch(request, request.read()).response()

    async def handle_async(self, request: httpx.Request) -> httpx.Response:
        return self.dispatch(request, await request.aread()).async_response()

    def dispatch(self, request: httpx.Request, raw: bytes) -> Reply:
        path = request.url.path
        if request.headers.get("content-encoding", "").lower() == "gzip":
            try:
                raw = gzip.decompress(raw)
            except (OSError, EOFError):
                return fail(400, "gzip 请求体无法解压")
        if request.url.host == "api.github.com":
            return self.releases()
        if (request.url.host == "raw.githubusercontent.com"
                and path == "/maiphucgiang/codebuddy2api/main/client_versions.json"):
            return Reply(200, client_versions.load_defaults())
        if path.endswith(".tar.gz"):
            return self.archive(request.url.host)
        if request.url.host == COS_HOST:
            if path.startswith("/audio-uploads/"):
                return self.audio_upload_file(request, raw, path)
            return self.media_file(request)
        # Presigned upload URLs do not carry the account Authorization header.
        if request.method == "PUT" and path.startswith("/miora/v1/uploads/"):
            return self.miora_upload_put(request, raw)
        handler, arguments = self.routes.get(path), ()
        if handler is None:
            handler, arguments = next(((h, m.groups()) for pattern, h in self.patterns
                                       if (m := pattern.fullmatch(path))), (None, ()))
        if handler is None:
            label = f"{request.method} {request.url.host}{path}"
            if label not in self._missing:
                self._missing.add(label)
                sys.stderr.write(f"[preview] 未模拟的上游接口：{label}\n")
            return fail(501, f"预览环境未模拟该接口：{path}")
        request.extensions["preview_raw"] = raw
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {}
        with self._lock:
            if handler in (self.refresh, self.login_state, self.login_token, self.login_account):
                return handler(request, body, *arguments)
            state = self._state(request)
            if state is None or state.account.revoked:
                return fail(401, "登录已过期")
            return handler(request, body, state, *arguments)

    def _state(self, request: httpx.Request) -> State | None:
        value = request.headers.get("x-refresh-token") or request.headers.get("authorization", "")
        match = TOKEN.search(value)
        return self.states.get(match.group(1)) if match else None

    # -- sign-in and tokens -------------------------------------------------------------

    def refresh(self, request, body):
        state = self._state(request)
        if state is None or state.account.revoked:
            return ok(None, code=11001, msg="refresh token 已失效，请重新登录")
        return ok(self._tokens(state))

    def _tokens(self, state: State) -> dict:
        state.generation += 1
        account = state.account
        return {"accessToken": f"preview-{account.key}-{state.generation}",
                "refreshToken": f"preview-{account.key}-refresh", "expiresIn": 6 * 3600,
                "refreshExpiresIn": 30 * DAY, "domain": PROFILE_DOMAINS[account.profile]}

    def login_state(self, request, body):
        now = time.time()
        # The gateway abandons a login after ten minutes; forget it here too.
        self._logins = {key: value for key, value in self._logins.items() if now - value["started"] < 600}
        state = uuid.uuid4().hex
        self._logins[state] = {"host": request.url.host, "started": now}
        # The gateway only accepts official login pages; the preview signs in by itself after
        # LOGIN_SECONDS, so the link never has to be opened.
        return ok({"state": state, "authUrl": f"https://{request.url.host}/login?state={state}"})

    def login_token(self, request, body):
        login = self._logins.get(request.url.params.get("state", ""))
        if login is None or time.time() - login["started"] < LOGIN_SECONDS:
            return ok({})
        if "key" not in login:
            number = next(self._guests)
            profile = DOMAIN_PROFILES.get(login["host"], "cn-cli")
            account = Account(f"guest{number}", profile, str(900000 + number), f"Guest {number}",
                              models=INTL_MODELS if profile.startswith("intl") else CN_MODELS,
                              packages=(("新人权益包", "welcome", 500, 500, 30),))
            self.states[account.key] = self._state_for(account)
            login["key"] = account.key
        return ok(self._tokens(self.states[login["key"]]))

    def login_account(self, request, body):
        login = self._logins.get(request.url.params.get("state", ""))
        if login is None or "key" not in login:
            return fail(401, "登录尚未完成")
        account = self.states[login["key"]].account
        return ok({"uid": account.uid, "nickname": account.nickname})

    # -- catalog and billing ------------------------------------------------------------

    def catalog(self, request, body, state):
        models = [{"id": key, **MODELS[key], "supportsToolCall": True,
                   "descriptionZh": f"{MODELS[key]['name']}（预览数据）",
                   "descriptionEn": f"{MODELS[key]['name']} (preview data)"}
                  for key in state.account.models]
        # Media models live in the root table only (the account/serves scope) with the
        # real upstream tags; the cli selector never lists them, so chat is unaffected.
        kind_tags = {"image": "text-to-image", "edit": "image-to-image", "video": "text-to-video"}
        models.extend({"id": name, "name": name, "supportsToolCall": False,
                       "tags": [kind_tags[kind] for kind in media_generation.model_kinds(name)],
                       "credits": "x1.00"}
                      for name in state.account.media)
        agents = [{"name": "cli", "tags": ["default"],
                   "models": list(state.account.models)}]
        models[0]["isDefault"] = True
        return ok({"models": models, "agents": agents})

    def personal_models(self, request, body, state):
        if state.account.enterprise:
            return fail(403, "enterprise account has no personal model table")
        reply = self.catalog(request, body, state)
        data = reply.payload["data"]
        data.update(endpoint=f"https://{request.url.host}", mergeStrategy="merge",
                    defaultVideoModel=next((name for name in state.account.media
                                            if "video" in media_generation.model_kinds(name)), None))
        return reply

    def console_accounts(self, request, body, state):
        account = state.account
        item = {"uid": account.uid, "nickname": account.nickname}
        if account.enterprise:
            item.update(enterpriseId=account.enterprise, type="ultimate")
        return ok({"accounts": [item]})

    def resources(self, request, body, state):
        fmt = "%Y-%m-%d %H:%M:%S"
        rows = [{"PackageName": p.name, "PackageCode": p.code, "CycleCapacityRemainPrecise": f"{p.remaining:.2f}",
                 "CycleCapacitySizePrecise": f"{p.total:.2f}",
                 "DeductionEndTime": time.strftime(fmt, time.localtime(p.expires))}
                for p in state.packages if p.remaining > 0]
        # Every row fits on the first page; later pages are empty.
        first = all(int(body.get(key) or 1) == 1 for key in ("PageNumber", "pageNum", "page"))
        return ok({"Response": {"Data": {"Accounts": rows if first else []}}})

    def enterprise_usage(self, request, body, state):
        reset = time.time() + 12 * DAY
        return ok({"limitNum": state.account.allowance[0], "credit": round(state.used, 2),
                   "cycleResetTime": int(reset * 1000)})

    def request_usage(self, request, body, state):
        rows = self._usage_rows(state.account)
        page, size = int(body.get("pageNum") or 1), int(body.get("pageSize") or 200)
        return ok({"data": rows[(page - 1) * size:page * size], "total": len(rows)})

    @staticmethod
    def _usage_rows(account: Account):
        # Deterministic per account so repeated syncs agree with each other.
        rows, now = [], time.time()
        for day in range(29, -1, -1):
            for index in range(account.daily_requests):
                model = account.models[(day + index) % len(account.models)]
                rate = float(MODELS[model]["credits"][1:])
                when = time.localtime(now - day * DAY - index * 1800)
                rows.append({"requestTime": time.strftime("%Y-%m-%d %H:%M:%S", when), "model": model,
                             "credit": round(rate * (2 + (day * 7 + index * 3) % 9), 2)})
        return rows

    def checkin_status(self, request, body, state):
        return ok({"active": True, "today_checked_in": state.checked_in == time.strftime("%Y-%m-%d")})

    def checkin(self, request, body, state):
        today = time.strftime("%Y-%m-%d")
        if state.checked_in == today:
            return Reply(payload={"code": 1001, "msg": "今日已签到"})
        state.checked_in = today
        if not state.account.enterprise:
            state.credit("签到奖励", "checkin", 5, days=7)
        return ok({"credit": 5})

    def trial(self, request, body, state):
        if state.trial_claimed:
            return fail(400, "trial already claimed", code=14051)
        state.trial_claimed = True
        state.credit("Trial credits", "trial", 300, days=14)
        return ok({"success": True})

    # -- inference and search -----------------------------------------------------------

    def chat(self, request, body, state):
        messages = body.get("messages") if isinstance(body.get("messages"), list) else []
        model = str(body.get("model") or "")
        protocol_error = _history_protocol_error(messages, model)
        if protocol_error is not None:
            return protocol_error
        prompt = _last_text(messages, "user")
        directive = dict(DIRECTIVE.findall(prompt))
        if "429" in directive:
            reset = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 120))
            return fail(429, f"请求过于频繁，额度将于 {reset} UTC+0 恢复")
        if "500" in directive:
            return fail(500, "预览环境模拟的上游错误")
        spec = MODELS.get(model, {})
        tools = body.get("tools") if isinstance(body.get("tools"), list) else []
        call = _tool_call(tools, directive) if messages and messages[-1].get("role") == "user" else None
        text = "" if call else _answer(prompt, messages, model, "long" in directive)
        reasoning = "先确认请求内容，再组织一段简短的模拟回复。" if spec.get("supportsReasoning") else ""
        prompt_tokens = _prompt_tokens(messages)
        completion_tokens = max(1, len(text or call["arguments"]) // 2 + len(reasoning) // 2)
        credit = round((prompt_tokens + completion_tokens) / 1000 * float(spec.get("credits", "x0")[1:]), 4)
        self._charge(state, credit)
        self._advance_tasks(state)
        deltas: list[dict] = [{"reasoning_content": reasoning}] if reasoning else []
        if call:
            deltas.append({"tool_calls": [{"index": 0, "id": call["id"], "type": "function",
                                           "function": {"name": call["name"], "arguments": ""}}]})
            deltas.append({"tool_calls": [{"index": 0, "function": {"arguments": call["arguments"]}}]})
        else:
            deltas.extend({"content": text[i:i + 12]} for i in range(0, len(text), 12))
        # A 32-hex id matches what the official servers return, which the growth chains read.
        identity = uuid.uuid4().hex
        events = [{"id": identity, "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
                  for delta in deltas]
        events.append({"id": identity, "model": model,
                       "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if call else "stop"}],
                       "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                                 "total_tokens": prompt_tokens + completion_tokens, "credit": credit}})
        data = [f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode() for event in events]
        return Reply(chunks=data + [b"data: [DONE]\n\n"], delay=0.4 if "slow" in directive else 0.03)

    @staticmethod
    def _charge(state: State, credit: float):
        if state.account.enterprise:
            state.used += credit
            return
        for package in sorted(state.packages, key=lambda p: p.expires):
            spent = min(package.remaining, credit)
            package.remaining -= spent
            credit -= spent
            if credit <= 0:
                return

    def search(self, request, body, state):
        query = str(body.get("query") or "")[:80]
        count = max(1, min(int(body.get("max_results") or 5), 10))
        # example.com is reserved for documentation, so a demo link never leads anywhere real.
        return Reply(payload={"code": 0, "results": [
            {"title": f"{query} · 模拟结果 {index}", "url": f"https://example.com/preview/{index}",
             "snippet": f"预览环境为“{query}”生成的第 {index} 条搜索结果。"} for index in range(1, count + 1)]})

    def webfetch(self, request, body, state):
        url = str(body.get("url") or "")[:200]
        return Reply(payload={"url": url, "title": "预览抓取",
                              "content": f"# 预览环境为 {url} 生成的抓取内容。\n\n正文摘要。",
                              "content_type": "text/markdown", "content_length": 64,
                              "truncated": False, "status_code": 200})

    def codebase_models(self, request, body, state):
        return Reply(payload={"object": "list", "data": [
            {"id": name, "object": "model"} for name in (
                "model1", "model2", embedding_contract.QWEN_MODEL_ID)]})

    def codebase_embeddings(self, request, body, state):
        if body.get("model") not in ("model1", "model2", embedding_contract.QWEN_MODEL_ID):
            return fail(400, "route config not found")
        raw = body.get("input")
        items = [raw] if isinstance(raw, str) or (isinstance(raw, list) and all(type(v) is int for v in raw)) else raw
        if not isinstance(items, list) or not items:
            return fail(400, "invalid embedding input")
        data = []
        for index, item in enumerate(items):
            vector = [0.0] * embedding_contract.DIMENSIONS
            vector[0], vector[1] = float(index), float(len(item) % 997) / 997
            data.append({"object": "embedding", "index": index, "embedding": vector})
        return Reply(payload={"object": "list", "data": data, "model": body["model"],
                              "usage": {"prompt_tokens": 0, "total_tokens": 0, "credit": 0}})

    def codebase_rerank(self, request, body, state):
        query = body.get("query")
        documents = body.get("documents")
        if not isinstance(query, str) or not query.strip():
            return fail(400, "invalid query", code=10001)
        if (not isinstance(documents, list) or not 1 <= len(documents) <= rerank_contract.MAX_DOCUMENTS
                or any(not isinstance(document, str) for document in documents)):
            return fail(400, "documents exceeds maximum allowed (100)", code=10001)
        top_n = body.get("top_n", len(documents))
        if type(top_n) is not int or not 1 <= top_n <= len(documents):
            return fail(400, "invalid top_n", code=10001)
        terms = set(query.lower().split())
        ranked = sorted(range(len(documents)),
                        key=lambda index: (-len(terms.intersection(documents[index].lower().split())), index))
        return Reply(payload={"output": {"results": [{"index": index} for index in ranked[:top_n]]},
                              "request_id": "0" * 32, "usage": {"total_tokens": 0}})

    def embeddings(self, request, body, state):
        if body.get("model") != embedding_contract.MODEL_ID:
            return fail(400, "route config not found")
        raw = body.get("input")
        items = [raw] if isinstance(raw, str) or (isinstance(raw, list) and all(type(v) is int for v in raw)) else raw
        if not isinstance(items, list) or not items:
            return fail(400, "invalid embedding input")
        tokens = sum(max(1, len(item) // 4) if isinstance(item, str) else len(item) for item in items)
        credit = round(tokens / 1000 * 0.01, 6)
        self._charge(state, credit)
        data = []
        for index, item in enumerate(items):
            vector = [0.0] * embedding_contract.DIMENSIONS
            vector[0], vector[1] = float(index), float(len(item) % 997) / 997
            data.append({"object": "embedding", "index": index, "embedding": vector})
        return Reply(payload={"object": "list", "data": data, "model": embedding_contract.MODEL_ID,
                              "usage": {"prompt_tokens": tokens, "total_tokens": tokens, "credit": credit}})

    # -- media generation ----------------------------------------------------------------

    def media_file(self, request):
        """Serve the simulated COS bucket the media endpoints hand signed URLs for."""
        if request.url.path.endswith(".mp4"):
            return Reply(chunks=[MP4_BYTES], media="video/mp4")
        return Reply(chunks=[PNG_BYTES], media="image/png")

    def audio_upload_file(self, request, raw, path):
        token = path[len("/audio-uploads/"):].strip("/")
        with self._lock:
            record = self._audio_uploads.get(token)
            if record is None:
                return fail(404, "上传地址无效")
            if request.method == "PUT":
                if not raw:
                    return fail(400, "上传内容为空")
                record["data"] = raw
                record["uploaded"] = True
                return Reply(200, {})
            if request.method == "GET":
                if not record.get("uploaded"):
                    return fail(404, "资源不存在")
                return Reply(chunks=[record["data"]], media=record["mime"])
            return fail(405, "method not allowed")

    def audio_speech(self, request, body, state):
        if body.get("model") != audio.TTS_MODEL:
            return fail(400, "unsupported model", code=10001)
        if body.get("stream") is not True:
            return fail(400, "stream must be true", code=10001)
        speech = body.get("speech")
        if not isinstance(speech, dict):
            return fail(400, "speech is required", code=10001)
        text = speech.get("input")
        if not isinstance(text, str) or not text.strip():
            return fail(400, "speech.input is required", code=10001)
        if len(text) > audio.TTS_MAX_INPUT_CHARS:
            return fail(400, "speech.input is too long", code=10001)
        if not isinstance(speech.get("voice"), str) or not speech["voice"].strip():
            return fail(400, "speech.voice is required", code=10001)
        response_format = speech.get("response_format")
        if response_format not in ("pcm", "mp3"):
            return fail(500, "response format is invalid", code=-100201)
        if speech.get("sample_rate") != audio.TTS_SAMPLE_RATE:
            return fail(400, "speech.sample_rate is invalid", code=10001)
        if response_format == "pcm":
            payload = bytes([0, 0, 128, 0, 255, 0, 128, 0]) * 240
        else:
            payload = b"ID3\x04\x00\x00\x00\x00\x00\x00\xff\xfb\x90\x00" + b"\x00" * 128
        middle = max(1, len(payload) // 2)
        pieces = [part for part in (payload[:middle], payload[middle:]) if part]
        chunks = []
        for piece in pieces:
            encoded = base64.b64encode(piece).decode("ascii")
            event = {"type": "speech.audio.delta", "audio": {"data": encoded}}
            chunks.append(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode())
        chunks.append(f"data: {json.dumps({'type': 'speech.audio.done'})}\n\n".encode())
        chunks.append(b"data: [DONE]\n\n")
        return Reply(chunks=chunks, delay=0.01, media="text/event-stream")

    @staticmethod
    def _multipart_audio(raw, content_type):
        match = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', str(content_type))
        if match is None:
            return None
        boundary = match.group(1) or match.group(2)
        marker = b"--" + boundary.encode()
        for part in raw.split(marker)[1:]:
            if part.startswith(b"--"):
                break
            if part.startswith(b"\r\n"):
                part = part[2:]
            headers, separator, content = part.partition(b"\r\n\r\n")
            if not separator:
                continue
            if b'name="audio"' in headers:
                if content.endswith(b"\r\n"):
                    content = content[:-2]
                return content
        return None

    def asr(self, request, body, state):
        raw = request.extensions.get("preview_raw")
        if raw is None:
            raw = request.content
        audio_bytes = self._multipart_audio(raw, request.headers.get("content-type", ""))
        if audio_bytes is None:
            return fail(400, "audio file is required", code=10001)
        if not audio_bytes:
            return fail(400, "audio file is empty", code=10001)
        return Reply(payload={
            "text": "你好，这是一次语音接口连接测试。",
            "audio_duration_ms": 2960,
            "voice_format": "wav",
            "response_time_ms": 120,
        })

    def asr_presigned_url(self, request, body, state):
        keys = body.get("object_keys")
        if (not isinstance(keys, list) or len(keys) != 1
                or not isinstance(keys[0], str) or not keys[0].strip()):
            return fail(400, "object_keys is invalid", code=10001)
        key = keys[0].strip()
        extension = key.rsplit(".", 1)[-1].lower() if "." in key else ""
        mime = audio.AUDIO_MIME_BY_EXT.get(extension, "audio/wav")
        token = uuid.uuid4().hex
        self._audio_uploads[token] = {
            "owner": state.account.key, "object_key": key, "ext": extension,
            "mime": mime, "data": None, "uploaded": False,
        }
        return ok({"items": [{
            "upload_url": f"https://{COS_HOST}/audio-uploads/{token}?upload=1",
            "download_url": f"https://{COS_HOST}/audio-uploads/{token}",
        }]})

    def async_task_create(self, request, body, state):
        if body.get("model") != audio.ASR_MODEL:
            return fail(400, "unsupported model", code=10001)
        transcription = body.get("audio_transcription")
        if not isinstance(transcription, dict):
            return fail(400, "audio_transcription is required", code=10001)
        audio_url = transcription.get("audio_url")
        if not isinstance(audio_url, str) or not audio_url.strip():
            return fail(400, "audio_url is required", code=10001)
        if transcription.get("channel_num") != 1:
            return fail(400, "channel_num must be 1", code=10001)
        speaker = transcription.get("speaker_diarization", 0)
        if speaker not in (0, 1):
            return fail(400, "speaker_diarization is invalid", code=10001)
        token = audio_url.split("?", 1)[0].rsplit("/", 1)[-1]
        record = self._audio_uploads.get(token)
        if record is None or record["owner"] != state.account.key or not record["uploaded"]:
            return fail(400, "audio was not uploaded", code=10001)
        task_id = "asr-" + uuid.uuid4().hex
        self._async_asr_tasks[task_id] = {
            "owner": state.account.key, "at": time.time(), "status": "processing",
            "speaker_diarization": speaker, "charged": False,
        }
        return ok({"task_id": task_id, "status": "processing"})

    def async_task_query(self, request, body, state):
        task_id = body.get("task_id")
        task = self._async_asr_tasks.get(str(task_id or ""))
        if task is None or task["owner"] != state.account.key:
            return fail(404, "task not found")
        if task["status"] == "processing":
            task["status"] = "completed"
            if not task["charged"]:
                task["charged"] = True
                self._charge(state, 0.04)
        text = "你好，这是一次语音接口连接测试。\n"
        if task.get("speaker_diarization"):
            text = f"[0:0.000,0:2.960,0]  {text}"
        else:
            text = f"[0:0.000,0:2.960]  {text}"
        return ok({"task_id": task_id, "status": "completed",
                   "audio_transcription": {"text": text},
                   "usage": {"credit": 0.04}})

    def images(self, request, body, state):
        model = str(body.get("model") or "")
        if model in media_generation.VIDEO_MODELS:
            return fail(500, "model family not served on this endpoint")
        if model not in media_generation.IMAGE_TEXT_MODELS and model not in media_generation.IMAGE_EDIT_MODELS:
            return fail(400, "route config not found")
        count = max(1, min(int(body.get("n") or 1), 4))
        prompt = str(body.get("prompt") or "")[:60]
        items = [{"url": f"https://{COS_HOST}/images/{uuid.uuid4().hex}.png",
                  "revised_prompt": f"预览图像：{prompt}"} for _ in range(count)]
        return ok({"data": items, "usage": {"credit": None}})

    def video_submit(self, request, body, state):
        model = str(body.get("model") or "")
        if model not in media_generation.VIDEO_MODELS:
            return fail(400, "route config not found")
        task_id = uuid.uuid4().hex
        self._video_tasks[task_id] = {"owner": state.account.key, "model": model,
                                      "at": time.time(), "charged": False, "url": None}
        return ok({"id": task_id})

    def video_tasks(self, request, body, state):
        task_id = str(body.get("task_id") or "")
        task = self._video_tasks.get(task_id)
        if task is None or task["owner"] != state.account.key:
            return fail(404, "task not found")
        if time.time() - task["at"] < VIDEO_SECONDS:
            return ok({"status": "processing"})
        if not task["charged"]:
            task["charged"] = True
            task["url"] = f"https://{COS_HOST}/videos/{task_id}.mp4"
            self._charge(state, 5.0)
        return ok({"status": "completed", "data": [{"url": task["url"]}], "usage": {"credit": 5.0}})

    @staticmethod
    def _miora_region(state) -> str:
        return "intl" if str(getattr(state.account, "profile", "")).startswith("intl") else "cn"

    def miora_capabilities(self, request, body, state):
        if request.method != "GET":
            return fail(405, "method not allowed")
        return ok({"capabilities": [
            miora_media.static_image_capability_payload(self._miora_region(state)),
            MIORA_CAPABILITIES]})

    def miora_upload_create(self, request, body, state):
        mime_type = body.get("mime_type")
        size = body.get("bytes")
        digest = body.get("sha256")
        if (not isinstance(mime_type, str) or not mime_type.strip()
                or isinstance(size, bool) or not isinstance(size, int) or size <= 0
                or not isinstance(digest, str) or not digest.strip()):
            return fail(400, "上传参数无效")
        for record in self._miora_uploads.values():
            if (record["uploaded"] and record["owner"] == state.account.key
                    and record["mime_type"] == mime_type and record["sha256"] == digest
                    and record["bytes"] == size):
                return ok({"file_key": record["file_key"], "reused": True})
        file_key = f"fk_{uuid.uuid4().hex}"
        token = uuid.uuid4().hex
        self._miora_uploads[file_key] = {
            "file_key": file_key, "owner": state.account.key, "mime_type": mime_type,
            "bytes": size, "sha256": digest, "uploaded": False, "raw": None,
        }
        self._miora_upload_tokens[token] = file_key
        return ok({"file_key": file_key, "reused": False, "upload": {
            "url": f"https://{request.url.host}/miora/v1/uploads/{token}",
            "method": "PUT", "headers": {"Content-Type": mime_type}}})

    def miora_upload_put(self, request, raw):
        token = request.url.path.rsplit("/", 1)[-1]
        with self._lock:
            file_key = self._miora_upload_tokens.get(token)
            record = self._miora_uploads.get(file_key)
            if record is None:
                return fail(404, "上传地址无效")
            if len(raw) != record["bytes"]:
                return fail(400, "上传大小与声明不一致")
            if hashlib.sha256(raw).hexdigest() != record["sha256"]:
                return fail(400, "上传内容校验失败")
            record["uploaded"] = True
            record["raw"] = raw
        return Reply(200, {})

    def _miora_task_view(self, task, state):
        if (task.get("kind") or "video") == "image":
            return self._miora_image_task_view(task, state)
        if task["status"] == "processing" and time.time() - task["at"] >= VIDEO_SECONDS:
            task["status"] = "succeeded"
        view = {"task_id": task["task_id"], "status": task["status"],
                "next_poll_after_ms": 500}
        if task["status"] == "succeeded":
            if not task["charged"]:
                task["charged"] = True
                task["url"] = f"https://{COS_HOST}/videos/{task['task_id']}.mp4"
                self._charge(state, 5.0)
            view.update(artifacts=[{"kind": "video", "url": task["url"],
                                    "mime_type": "video/mp4", "expired": False}],
                        billing={"actual_credit": 5.0})
        elif task["status"] == "failed":
            view["error"] = task.get("error") or "预览视频生成失败"
        return view

    def _miora_image_task_view(self, task, state):
        if task["status"] == "processing":
            if task.get("preview_fail"):
                task["status"] = "failed"
                task["error"] = "预览环境模拟的图像生成失败"
            else:
                if not task["charged"]:
                    task["charged"] = True
                    credit = task.get("credit")
                    if credit is None:
                        credit = 1.5
                    task["credit"] = credit
                    if credit:
                        self._charge(state, credit)
                task["status"] = "succeeded"
        view = {"task_id": task["task_id"], "status": task["status"],
                "next_poll_after_ms": 0}
        if task["status"] == "succeeded":
            artifacts = []
            for index in range(task.get("count") or 1):
                suffix = "" if index == 0 else f"-{index + 1}"
                artifact = {
                    "kind": "image",
                    "url": f"https://{COS_HOST}/images/{task['task_id']}{suffix}.png",
                    "mime_type": "image/png",
                }
                if task.get("preview_expired"):
                    artifact["expired"] = True
                artifacts.append(artifact)
            view["artifacts"] = artifacts
            if task.get("credit") is not None:
                view["billing"] = {"actual_credit": task["credit"]}
        elif task["status"] == "failed":
            view["error"] = {"message": task.get("error") or "预览环境模拟的图像生成失败"}
        return view

    def _miora_merge_layers_problem(self, params, state):
        if not isinstance(params, dict):
            return "params 无效"
        width, height = params.get("width"), params.get("height")
        if type(width) is not int or not 1 <= width <= 8192:
            return "width 无效"
        if type(height) is not int or not 1 <= height <= 8192:
            return "height 无效"
        background = params.get("background")
        if background is not None and (not isinstance(background, str) or len(background) > 64):
            return "background 无效"
        layers = params.get("layers")
        if not isinstance(layers, list) or not 1 <= len(layers) <= 32:
            return "layers 无效"
        allowed = {"media", "bbox", "z_index", "rotation", "flip_h", "flip_v", "opacity"}
        for layer in layers:
            if not isinstance(layer, dict) or any(key not in allowed for key in layer):
                return "layer 无效"
            media = layer.get("media")
            if not isinstance(media, dict) or not isinstance(media.get("file_key"), str):
                return "layer media 无效"
            record = self._miora_uploads.get(media["file_key"])
            if record is None or record["owner"] != state.account.key or not record["uploaded"]:
                return "layer 素材不存在"
            bbox = layer.get("bbox")
            if (not isinstance(bbox, list) or len(bbox) != 4
                    or any(type(value) is not int for value in bbox)):
                return "layer bbox 无效"
            if "z_index" in layer and type(layer["z_index"]) is not int:
                return "layer z_index 无效"
            if "rotation" in layer and (isinstance(layer["rotation"], bool)
                                        or not isinstance(layer["rotation"], (int, float))):
                return "layer rotation 无效"
            for flag in ("flip_h", "flip_v"):
                if flag in layer and type(layer[flag]) is not bool:
                    return f"layer {flag} 无效"
            if "opacity" in layer and (isinstance(layer["opacity"], bool)
                                       or not isinstance(layer["opacity"], (int, float))
                                       or not 0 <= layer["opacity"] <= 1):
                return "layer opacity 无效"
        return None

    def _miora_validate_params(self, params, state):
        if not isinstance(params, dict):
            return "params 无效"
        for media_field in ("first_frame", "last_frame"):
            value = params.get(media_field)
            if value is None:
                continue
            if not isinstance(value, dict) or not isinstance(value.get("file_key"), str):
                return f"{media_field} 无效"
            record = self._miora_uploads.get(value["file_key"])
            if (record is None or record["owner"] != state.account.key or not record["uploaded"]):
                return f"{media_field} 素材不存在"
        for media_field in ("reference_images", "reference_videos", "reference_audios"):
            values = params.get(media_field)
            if values is None:
                continue
            if not isinstance(values, list):
                return f"{media_field} 无效"
            for value in values:
                if not isinstance(value, dict) or not isinstance(value.get("file_key"), str):
                    return f"{media_field} 无效"
                record = self._miora_uploads.get(value["file_key"])
                if (record is None or record["owner"] != state.account.key or not record["uploaded"]):
                    return f"{media_field} 素材不存在"
        return None

    def miora_task_create(self, request, body, state):
        capability = body.get("capability")
        model = str(body.get("model") or "")
        params = body.get("params")
        if capability == miora_media.CAPABILITY_IMAGE:
            image_caps = miora_media.static_image_capability_payload(self._miora_region(state))
            models = {item["model_id"] for item in image_caps["models"]}
            if model not in models:
                return fail(400, "model route not found", code=10001)
            if not isinstance(params, dict):
                params = {}
            prompt = params.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                return fail(400, "prompt is required", code=10001)
            references = params.get("references")
            if references is not None and (
                    not isinstance(references, list)
                    or any(not isinstance(item, dict)
                           or not isinstance(item.get("file_key"), str)
                           or not item["file_key"].strip() for item in references)):
                return fail(400, "references must be an array of {file_key} objects", code=10001)
            model_row = next((item for item in image_caps["models"] if item["model_id"] == model), None)
            supports_watermark = bool((model_row or {}).get("capabilities", {}).get("supportsWatermark"))
            if "output_format" in params:
                output_format = params.get("output_format")
                if (not isinstance(output_format, str)
                        or output_format.strip().lower() not in ("png", "jpeg", "jpg", "webp")):
                    return fail(400, "output_format 无效", code=10001)
                params["output_format"] = output_format.strip().lower()
            if "footnote" in params:
                if not supports_watermark:
                    return fail(400, f"模型 {model} 不支持水印控制参数 footnote", code=10001)
                if not isinstance(params.get("footnote"), str):
                    return fail(400, "footnote 必须是字符串", code=10001)
        elif capability == "video.generate":
            models = {item["model_id"] for item in MIORA_CAPABILITIES["models"]}
            if model not in models:
                return fail(400, "route config not found")
            problem = self._miora_validate_params(params, state)
            if problem:
                return fail(400, problem)
        elif capability == miora_media.CAPABILITY_MERGE_LAYERS:
            problem = self._miora_merge_layers_problem(params, state)
            if problem:
                return fail(400, problem, code=10001)
        else:
            return fail(400, "unsupported capability")
        idem = request.headers.get("idempotency-key")
        idempotent_key = (state.account.key, idem) if idem else None
        if idempotent_key is not None:
            existing = self._miora_idempotency.get(idempotent_key)
            task = self._miora_tasks.get(existing)
            if task is not None:
                delay = 0 if task.get("kind") == "image" else 500
                return ok({"task_id": task["task_id"], "status": task["status"],
                           "next_poll_after_ms": delay})
        if capability in (miora_media.CAPABILITY_IMAGE, miora_media.CAPABILITY_MERGE_LAYERS):
            task_id = "miora-" + uuid.uuid4().hex[:24]
            if capability == miora_media.CAPABILITY_MERGE_LAYERS:
                prompt = ""
                directives = {}
                count = 1
                credit = 0.0
                task_model = model or miora_media.CAPABILITY_MERGE_LAYERS
            else:
                directives = dict(DIRECTIVE.findall(prompt))
                raw_n = params.get("n")
                count = (raw_n if type(raw_n) is int
                         and 1 <= raw_n <= media_generation.MAX_IMAGE_ITEMS else 1)
                credit = None
                task_model = model
            self._miora_tasks[task_id] = {
                "task_id": task_id, "kind": "image", "owner": state.account.key, "model": task_model,
                "prompt": prompt, "preview_fail": "fail" in directives,
                "preview_expired": "expired" in directives,
                "at": time.time(), "charged": False, "status": "processing", "count": count,
                "credit": credit}
            if idempotent_key is not None:
                self._miora_idempotency[idempotent_key] = task_id
            return ok({"task_id": task_id, "status": "processing", "next_poll_after_ms": 0})
        task_id = f"miora-{uuid.uuid4().hex}"
        self._miora_tasks[task_id] = {
            "task_id": task_id, "kind": "video", "owner": state.account.key, "model": model,
            "params": params, "at": time.time(), "status": "processing",
            "charged": False, "url": None}
        if idempotent_key is not None:
            self._miora_idempotency[idempotent_key] = task_id
        return ok({"task_id": task_id, "status": "processing", "next_poll_after_ms": 500})

    def miora_task_batch_get(self, request, body, state):
        task_ids = body.get("task_ids")
        if not isinstance(task_ids, list):
            return fail(400, "task_ids 无效")
        tasks = []
        for task_id in task_ids:
            task = self._miora_tasks.get(str(task_id))
            if task is not None and task["owner"] == state.account.key:
                tasks.append(self._miora_task_view(task, state))
        return ok({"tasks": tasks})

    def miora_task_cancel(self, request, body, state, task_id):
        task = self._miora_tasks.get(task_id)
        if task is None or task["owner"] != state.account.key:
            return fail(404, "task not found")
        if task["status"] not in ("succeeded", "failed", "cancelled"):
            task["status"] = "cancelled"
        return ok({"task_id": task_id, "status": task["status"]})

    # -- growth center ------------------------------------------------------------------

    def buddy_info(self, request, body, state):
        return ok({"buddy": {"instance_id": 1000 + int(state.account.uid) % 1000, "name": "小橘"}})

    def _trip(self, state: State) -> dict:
        trip = state.trip
        if trip["state"] == "traveling" and time.time() >= trip["arrive_at"]:
            trip["state"] = "arrived"
        return trip

    def travel_status(self, request, body, state):
        trip = self._trip(state)
        data = {"state": trip["state"], "daily_limit_reached": _departed_today(state) >= DAILY_TRIPS,
                "server_now": time.time()}
        if trip["state"] != "idle":
            data.update(location=trip["location"], arrive_at=trip["arrive_at"], reward_credit=trip["reward"])
        return ok(data)

    def travel_config(self, request, body, state):
        return ok({"locations": list(LOCATIONS)})

    def travel_claim(self, request, body, state):
        trip = self._trip(state)
        if trip["state"] != "arrived":
            return Reply(payload={"code": 400, "msg": "buddy has not arrived"})
        state.credit("旅行奖励", "travel", trip["reward"])
        state.trip = {"state": "idle"}
        return ok({"reward_credit": trip["reward"]})

    def travel_depart(self, request, body, state):
        if self._trip(state)["state"] != "idle":
            return Reply(payload={"code": 400, "msg": "already traveling"})
        if _departed_today(state) >= DAILY_TRIPS:
            return Reply(payload={"code": 400, "msg": "daily limit reached"})
        location = next((item for item in LOCATIONS if item["id"] == body.get("location_id")), LOCATIONS[0])
        today = time.strftime("%Y-%m-%d")
        state.departures = {today: _departed_today(state) + 1}
        state.trip = {"state": "traveling", "location": location, "arrive_at": time.time() + TRAVEL_SECONDS,
                      "reward": 5 + location["id"]}
        return ok({"arrive_at": state.trip["arrive_at"]})

    def growth_tasks(self, request, body, state):
        mini = request.headers.get("x-client-platform") == "miniprogram"
        return ok({"tasks": [{key: value for key, value in task.items() if key != "platform"}
                             for task in state.tasks.values() if mini or task["platform"] == "web"]})

    def growth_accept(self, request, body, state):
        for code in body.get("task_codes") or []:
            task = state.tasks.get(code)
            if task is None or task["locked"]:
                return Reply(payload={"code": 404, "msg": "task not found"})
            if task["accept_status"] == "not_accepted":
                task["accept_status"] = "accepted"
        return ok({})

    def growth_claim(self, request, body, state, code):
        task = state.tasks.get(code)
        if task is None:
            return Reply(payload={"code": 404, "msg": "task not found"})
        if task["accept_status"] == "claimed":
            return ok({"already_claimed": True, "credit": 0, "energy": 0})
        if task["current"] < task["target"]:
            return Reply(payload={"code": 400, "msg": "task not completed"})
        task["accept_status"] = "claimed"
        state.credit("活动奖励", "activity", task["reward_credit"])
        return ok({"credit": task["reward_credit"], "energy": task.get("reward_energy", 0)})

    def growth_progress(self, request, body, state):
        self._advance_tasks(state)
        return ok({})

    @staticmethod
    def _advance_tasks(state: State):
        # Upstream scoring is opaque; here any reported activity completes the accepted tasks.
        for task in state.tasks.values():
            if task["accept_status"] in ("accepted", "in_progress"):
                task["current"] = task["target"]

    def experts(self, request, body, state):
        return ok({"experts": [{"expert_id": "ex_preview", "display_name_zh": "预览专家", "version": "1.0.0",
                                "categories": ["expert-all"]}]})

    # -- active check-in (international WorkBuddy) --------------------------------------

    def conversation_create(self, request, body, state):
        return ok({"id": f"conv-{uuid.uuid4().hex[:12]}"})

    def conversation_session(self, request, body, state, conversation):
        return ok({"link": "https://sandbox.preview.invalid/acp", "token": "preview-sandbox",
                   "sessionId": conversation, "cwd": "/workspace"})

    def conversation_status(self, request, body, state, conversation):
        self._charge(state, 0.5)
        return ok({"status": "completed"})

    # -- releases -----------------------------------------------------------------------

    @staticmethod
    def releases():
        gateway = sys.modules.get("converter")
        version = getattr(gateway, "APP_VERSION", "0.0.0")
        return Reply(payload=[{
            "tag_name": f"v{version}", "name": f"v{version}", "draft": False, "prerelease": False,
            "published_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3 * DAY)),
            "html_url": f"https://github.com/maiphucgiang/codebuddy2api/releases/tag/v{version}",
            "body": "## 预览环境\n\n- 发布列表为模拟数据，安装已停用。",
            "assets": [{"name": f"codebuddy2api-{version}.tar.gz", "digest": "sha256:" + "0" * 64},
                       {"name": "SHA256SUMS"}]}])

    @staticmethod
    def archive(host):
        """Serve gzip-looking bytes at a steady per-host pace, so the mirror speed test ranks sources."""
        chunks = [b"\x1f\x8b" + bytes(ARCHIVE_CHUNK - 2)] + [bytes(ARCHIVE_CHUNK)] * 7
        return Reply(chunks=chunks, delay=0.004 + zlib.crc32(host.encode()) % 30 / 1000, media="application/gzip")


def _departed_today(state: State) -> int:
    return state.departures.get(time.strftime("%Y-%m-%d"), 0)


class _Channel:
    """A finished ACP turn: one cost update, then silence."""

    def __init__(self):
        self._updates = [{"cost": {"amount": 0.5}}]

    def drain(self, timeout):
        updates, self._updates = self._updates, []
        return updates

    def close(self):
        pass


def acp_turn(link, token, session_id, cwd, prompt, *, on_prompt=None):
    """Stand in for ``acp_client.run_turn``, whose raw http.client channel bypasses httpx."""
    if on_prompt is not None:
        on_prompt()
    return _Channel()


def _last_text(messages, role):
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == role:
            content = message.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


def _empty_message_content(content) -> bool:
    if content is None or content == "" or content == []:
        return True
    return isinstance(content, list) and all(
        isinstance(part, dict) and part.get("type") == "text" and part.get("text") == ""
        for part in content)


def _history_protocol_error(messages, model: str):
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        reasoning = message.get("reasoning")
        if reasoning is not None and not isinstance(reasoning, str):
            return fail(400, "Unmarshal chat params failed with error: json: cannot unmarshal into Go string field",
                        code=11101)
        has_calls = bool(message.get("tool_calls") or message.get("function_call"))
        if (model.startswith("kimi-k3.2-flash") and not has_calls
                and _empty_message_content(message.get("content")) and not reasoning):
            return fail(400, "a message has empty content, please check the conversation history and retry",
                        code=11151)
    return None


def _prompt_tokens(messages) -> int:
    # Upstream ingests assistant history thinking from "reasoning" and ignores "reasoning_content".
    counted = [
        {key: value for key, value in message.items()
         if not (message.get("role") == "assistant" and key == "reasoning_content")}
        if isinstance(message, dict) else message
        for message in messages
    ]
    return max(1, len(json.dumps(counted, ensure_ascii=False)) // 3)


def _answer(prompt: str, messages, model: str, long: bool) -> str:
    if messages and messages[-1].get("role") == "tool":
        result = str(messages[-1].get("content") or "")[:120]
        return f"工具已返回结果：{result}\n\n这是预览环境的模拟回复，没有调用真实模型。"
    quoted = DIRECTIVE.sub("", prompt).strip()[:160] or "（空消息）"
    english = not re.search(r"[一-鿿]", quoted)
    text = (f"This is a simulated reply from {model} in the codebuddy2api preview. You said: {quoted}"
            if english else f"这是 codebuddy2api 预览环境中 {model} 的模拟回复。你刚才说：{quoted}")
    return text + ("\n\n" + "\n".join(f"{i}. 模拟的长输出第 {i} 行。" for i in range(1, 41)) if long else "")


def _tool_call(tools, directive):
    """Call a tool only on request: a client may execute whatever it is told to run."""
    if "tool" not in directive or not tools:
        return None
    functions = [t.get("function") or t for t in tools if isinstance(t, dict)]
    function = next((f for f in functions if f.get("name") == directive["tool"]), functions[0])
    schema = function.get("parameters") or function.get("input_schema") or {}
    arguments = {name: _placeholder(spec) for name, spec in (schema.get("properties") or {}).items()
                 if name in (schema.get("required") or [])}
    return {"id": "call_preview", "name": function.get("name") or "tool",
            "arguments": json.dumps(arguments, ensure_ascii=False)}


def _placeholder(spec):
    if not isinstance(spec, dict):
        return "preview"
    if spec.get("enum"):
        return spec["enum"][0]
    defaults = {"integer": 1, "number": 1, "boolean": False, "array": [], "object": {}}
    return defaults.get(str(spec.get("type")), "preview")
