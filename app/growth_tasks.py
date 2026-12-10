"""WorkBuddy growth-center tasks: dual-platform listing, acceptance and reward claiming.

Only available, unclaimed tasks with confirmed numeric progress can be claimed.
``accept_status`` briefly flips to ``completed`` upstream and then rolls back, so it
must never trigger a claim. The mini-program (mp) task list is a
superset of the default one; callers merge by task_code and submit accept/claim through
the matching platform header, because mixing them makes mp tasks fail with
``task not found``.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import quote

import httpx

HOST = "https://www.workbuddy.cn"
TASKS_PATH = "/v2/activity/growth/tasks"
ACCEPT_PATH = "/v2/activity/growth/tasks/accept"
TIMEOUT = 12.0
MAX_RESPONSE_BYTES = 1 << 20
MP_PLATFORM = "miniprogram"
WEB_PLATFORM = "web"
MP_ONLY_CODES = frozenset({"wb_wechat_oa_subscribe_task"})
UNACCEPTED = ("", "not_accepted")
OPEN_STATUSES = (*UNACCEPTED, "accepted", "in_progress", "completed")

# 任务分组与中文标签（存储键=上游 task_code；UI 改名只动这里）。
GROUPS = {
    "chat_5": "behavior", "RichMeow_Chat": "behavior", "Buddy_App": "behavior",
    "automation_1": "behavior", "Library_read": "behavior",
    "template_5": "behavior", "playbook_prompt": "behavior",
    "skill_1": "chat", "expert_5": "chat",
    "Expert_team_use_3": "chat", "Expert_lighthouse": "chat",
    "WorkBuddy_Valorant": "chat", "expert_use_bowangwang": "chat",
    "expert_use_douyinyin": "chat", "expert_use_maidehao": "chat",
    "expert_use_shangjia_xuanchuan": "chat",
    "Sequential_Tasks_1": "miniprogram",
}
KNOWN_TASK_CODES = frozenset(GROUPS)
# 上游名单轮换后下线的任务码：旧库里可能残留对应开关，读取时丢弃而不是判定损坏。
RETIRED_TASK_CODES = frozenset({
    "Buddy_App_QQ", "Hp_Appearance", "Model_chat_GLM5.2", "black_cat", "create_canvas",
    "school_season", "Sequential_Tasks_2", "Sequential_Tasks_3", "Sequential_Tasks_4",
    "Sequential_Tasks_5", "Sequential_Tasks_6", "Sequential_Tasks_7",
})
GROUP_LABELS = {"behavior": "行为上报", "chat": "真实对话", "miniprogram": "小程序"}


class Failure(ValueError):
    def __init__(self, kind, status=None, code=None, message=""):
        super().__init__(message or f"growth {kind}")
        self.details = {"error_kind": kind, "http_status": status, "code": code}


class AccessStopped(Failure):
    def __init__(self, reason, attempted=False):
        self.attempted = attempted
        super().__init__(reason, message="账号受限、已停用或凭据已变化")
        self.restricted = reason == "restricted"


_ACCESS = ContextVar("growth_access", default=None)


@contextmanager
def access_scope(check):
    attempted = False

    def guard(write):
        nonlocal attempted
        if check is not None and (reason := check()):
            raise AccessStopped(reason, attempted)
        attempted = attempted or write

    marker = _ACCESS.set(guard)
    try:
        yield
    finally:
        _ACCESS.reset(marker)


def check_access(*, write=False):
    guard = _ACCESS.get()
    if guard is not None:
        guard(write)


def record_result(audit, source, operation, code, result):
    if audit is None:
        return
    kind = "admin" if source.startswith("manual_") else "runtime"
    details = {key: result[key] for key in ("outcome", "credit", "energy", "restricted") if key in result}
    for key in ("before", "after"):
        progress = result.get(key)
        if isinstance(progress, dict):
            details[key] = {"current": progress.get("current"), "target": progress.get("target")}
    try:
        audit.event(kind, "growth.result", {**details, "source": source, "operation": operation, "task_code": code})
    except Exception:
        audit.note_failure()


def supported(profile, enterprise=False):
    """Growth center serves personal CN accounts (cn-cli and cn-work), like travel."""
    from . import travel     # 函数内导入：control_store 经本模块加载，避免环。
    return profile in travel.PERSONAL_PROFILES and not enterprise


def _headers(token, uid="", domain="", *, platform=WEB_PLATFORM, claim=False):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/plain, */*",
               "Content-Type": "application/json", "x-client-platform": platform,
               "X-Product-Code": "workbuddy"}
    if claim and platform == WEB_PLATFORM:
        # Web 成长中心领奖的浏览器形状；缺 Origin/Referer 时实测会被拒。
        headers["Origin"] = HOST
        headers["Referer"] = HOST + "/profile/growth-center"
    if uid:
        headers["X-User-Id"] = uid
    if domain:
        headers["X-Domain"] = domain
    return headers


def _growth_request(client, token, uid, domain, method, path, *, body=None, platform=WEB_PLATFORM,
                    claim=False):
    check_access(write=method != "GET")
    headers = _headers(token, uid, domain, platform=platform, claim=claim)
    try:
        with client.stream(method, HOST + path, headers=headers,
                           json=body if body is not None else None, timeout=TIMEOUT) as response:
            status = response.status_code
            raw = bytearray()
            for chunk in response.iter_bytes():
                if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise Failure("protocol", status)
                raw.extend(chunk)
    except httpx.HTTPError:
        raise Failure("claim_unconfirmed" if claim else "transport") from None
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise Failure("protocol" if status == 200 else "http", status) from None
    code = payload.get("code") if isinstance(payload, dict) else None
    if code == "11140":
        code = 11140
    if status != 200:
        raise Failure("http", status, code if type(code) is int else None)
    if type(code) is not int:
        raise Failure("protocol", status)
    if code != 0:
        raise Failure("business", status, code)
    return payload.get("data")


def _number(value):
    return value if type(value) is int and -(2**31) <= value < 2**31 else 0


def available(task):
    return not task["locked"] and not task["claimed"] and task["accept_status"] in OPEN_STATUSES


def _parse_task(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("task_code"), str):
        return None
    progress = raw.get("progress")
    source = progress if isinstance(progress, dict) else raw
    current, target = source.get("current"), source.get("target")
    if not (type(current) is int and 0 <= current < 2**31 and type(target) is int and 0 < target < 2**31):
        current, target = None, None
    status = raw.get("accept_status")
    task = {"task_code": raw["task_code"], "title": raw.get("title") or "",
            "description": raw.get("description") or raw.get("task_desc") or "",
            "credit": _number(raw.get("reward_credit")), "energy": _number(raw.get("reward_energy")),
            "locked": raw.get("locked") is not False,
            "accept_status": status if isinstance(status, str) else "unknown",
            "target": target, "current": current, "claimed": status == "claimed",
            "group": GROUPS.get(raw["task_code"], "other")}
    task["claimable"] = available(task) and target is not None and current >= target
    return task


def list_tasks(token, uid="", domain="", *, platform=WEB_PLATFORM):
    """Fetch one platform's task list; returns normalized task dicts."""
    with httpx.Client(follow_redirects=False) as client:
        data = _growth_request(client, token, uid, domain, "GET", TASKS_PATH, platform=platform)
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list):
        raise Failure("protocol")
    return [task for task in (_parse_task(item) for item in tasks) if task is not None]


def task_platform(code):
    return MP_PLATFORM if code in MP_ONLY_CODES or GROUPS.get(code) == "miniprogram" else WEB_PLATFORM


def merged_tasks(token, uid="", domain="", *, for_execution=False):
    """Keep one complete row per task: claimed first, then locked, otherwise prefer mp."""
    web = {task["task_code"]: task for task in list_tasks(token, uid, domain)}
    merged = {code: task for code, task in web.items()
              if not for_execution or task_platform(code) == WEB_PLATFORM}
    for task in list_tasks(token, uid, domain, platform=MP_PLATFORM):
        code = task["task_code"]
        web_task = web.get(code)
        if web_task is not None and not task["claimed"]:
            if web_task["claimed"] or (web_task["locked"] and not task["locked"]):
                task = web_task
        merged[code] = task
    return sorted(merged.values(), key=lambda task: task["task_code"])


def accept_tasks(token, codes, uid="", domain="", *, platform=WEB_PLATFORM):
    if not isinstance(codes, list) or not codes or not all(isinstance(code, str) for code in codes):
        raise Failure("protocol")
    with httpx.Client(follow_redirects=False) as client:
        _growth_request(client, token, uid, domain, "POST", ACCEPT_PATH,
                        body={"task_codes": codes}, platform=platform)


def claim_reward(token, code, uid="", domain="", *, platform=WEB_PLATFORM):
    """Claim one reward; returns (credit, energy, already_claimed)."""
    path = "/activity/growth/tasks/" + quote(code, safe="") + "/claim"
    with httpx.Client(follow_redirects=False) as client:
        try:
            data = _growth_request(client, token, uid, domain, "POST", path,
                                   body=None, platform=platform, claim=True)
        except Failure as error:
            if error.details["error_kind"] == "protocol" and error.details["http_status"] == 200:
                raise Failure("claim_unconfirmed") from None
            # mp 口径在部分任务/租户形态 400：降级 Web 域（面板实测可领）。
            if (platform == WEB_PLATFORM or error.details.get("http_status") != 400
                    or error.details.get("code") == 11140):
                raise
            return claim_reward(token, code, uid, domain, platform=WEB_PLATFORM)
    if isinstance(data, dict) and data.get("already_claimed") is True:
        return 0, 0, True
    if not isinstance(data, dict) or data.get("already_claimed", False) is not False:
        raise Failure("claim_unconfirmed")
    amounts = [data[key] for key in ("credit", "energy") if key in data]
    if not amounts or not all(type(value) is int and 0 <= value < 2**31 for value in amounts):
        raise Failure("claim_unconfirmed")
    return data.get("credit", 0), data.get("energy", 0), False


def sweep_account(token, uid="", domain="", *, audit=None):
    """Record each attempted accept or claim, or one empty scan when nothing needs writing."""
    summary = {"ok": True, "accepted": [], "claimed": [], "credit": 0, "energy": 0, "errors": 0, "skip_chains": []}

    def failure(operation, code, error, task=None):
        stopped = isinstance(error, AccessStopped)
        restricted = error.details.get("code") == 11140 or (stopped and error.restricted)
        rejected = error.details.get("http_status") == 401
        if stopped:
            outcome = "skipped"
        else:
            outcome = "pending" if error.details["error_kind"] == "claim_unconfirmed" else "failed"
            summary["errors"] += 1
        record_result(audit, "sweep", operation, code, {"outcome": outcome, "before": task, "restricted": restricted})
        summary["ok"] = False
        account_blocked = stopped or rejected or restricted
        if operation == "list" or account_blocked:
            summary.update(error=error.details, stopped=True, restricted=restricted, account_blocked=account_blocked)

    try:
        tasks = merged_tasks(token, uid, domain, for_execution=True)
    except Failure as error:
        failure("list", None, error)
        return summary
    attempted = False
    for task in tasks:
        if not available(task):
            continue
        code = task["task_code"]
        platform = task_platform(code)
        try:
            if task["claimable"]:
                operation = "claim"
                credit, energy, already = claim_reward(token, code, uid, domain, platform=platform)
                result = {"outcome": "already_claimed" if already else "claimed", "credit": credit, "energy": energy}
                if not already:
                    summary["claimed"].append(code)
                    summary["credit"] += credit
                    summary["energy"] += energy
            elif task["accept_status"] in UNACCEPTED:
                operation = "accept"
                accept_tasks(token, [code], uid, domain, platform=platform)
                summary["accepted"].append(code)
                result = {"outcome": "accepted"}
            else:
                continue
        except Failure as error:
            summary["skip_chains"].append(code)
            failure(operation, code, error, task)
            if summary.get("stopped"):
                return summary
        else:
            if operation == "claim":
                summary["skip_chains"].append(code)
            record_result(audit, "sweep", operation, code, {**result, "before": task})
        attempted = True
    if not attempted:
        record_result(audit, "sweep", "scan", None, {"outcome": "empty"})
    return summary
