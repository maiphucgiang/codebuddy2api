"""Explicitly installed v1 management API; importing this module has no side effects."""
from __future__ import annotations

from collections import OrderedDict
import io
import json
import os
import sqlite3
from pathlib import Path
import threading
import time
from urllib.parse import quote, urlsplit
import uuid
import zipfile

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, JSONResponse, Response

from . import auth_oauth
from . import admin_account
from .api_keys import KeyStore
from . import perf_metrics
from . import media_store as media_store_module
from .admin_auth import AdminAuth, AdminMiddleware, COOKIE_NAME, error_response, same_origin
from .control_store import MAX_BULK_BODY_BYTES, ConflictError, validate_model
from .credential_io import CredentialFileError, MAX_CREDENTIAL_BYTES, _valid_name, read_import_file
from .settings import SCHEMA, resolve_settings, validate_settings
from .site_routing import PROFILE_DOMAINS
from .backups import BackupError
from .client_versions import ClientVersionError
from .updates import UpdateError

MAX_UPLOAD_BYTES = 32 * 1024 * 1024
CLEAR_CONFIRMATION = "清空全部日志与统计"


class AdminError(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message
        super().__init__(message)


async def _body(request, maximum=65536, *, allow_empty=False):
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > maximum:
            raise ValueError("请求体超过大小限制")
    if allow_empty and not data:
        return {}
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("请求体必须是有效 JSON 对象") from None
    if not isinstance(value, dict):
        raise ValueError("请求体必须是 JSON 对象")
    return value


def _unbind_requested(query: str) -> bool:
    """Mirror the delete route's Boolean query parsing for the unbind confirmation flag."""
    for pair in (query or "").split("&"):
        key, _, value = pair.partition("=")
        if key == "unbind" and value.lower() in ("1", "true", "on", "yes"):
            return True
    return False


def _public_credential(item):
    # Never pass arbitrary credential manager fields through to the browser.
    fields = {"id", "account_key", "name", "filename", "enabled", "label", "profile", "region", "site",
              "uid", "nickname", "expires_at", "expiresAt", "health", "cooldown", "cooldowns", "credits",
              "credits_by_profile", "catalog", "catalog_sync", "sync", "generation", "auth_broken",
              "models", "remaining", "enterprise_id", "enterprise", "enterpriseName", "product", "status", "sync_pending", "sync_error",
              "fail_until", "cooldown_until", "cooldown_remaining", "last_failure_at", "catalog_ready", "bindings",
              "routing_enabled", "auto_checkin", "auto_travel", "travel_supported", "checkin", "travel",
              "trial_supported", "trial",
              "daily_chat_supported", "auto_daily_chat", "daily_chat",
              "growth_supported", "auto_growth", "growth_auto",
              "token_expired", "token_expires_at", "last_refresh_time", "sessions", "sticky_sessions", "last_error_code", "last_error_body", "auto_disabled", "restricted", "restricted_until", "usage_stats"}
    result = {key: value for key, value in item.items() if key in fields}
    identity = item.get("account_key") or item.get("id")
    if identity and ("/" in str(identity) or "\\" in str(identity)):
        identity = item.get("account_key")
    result["id"] = identity
    for field in ("name", "filename"):
        if field in result:
            result[field] = Path(str(result[field])).name
    return result


def install_admin(app, config, gateway):
    """Install management routes using configured stores, stable inventory IDs and safe filenames."""
    if getattr(app.state, "admin_installed", False):
        return app.state.admin_auth
    control, audit = config["control_store"], config["audit_store"]
    auth = AdminAuth(config)
    # Resolve the key epoch now: a process that only serves inference traffic would
    # otherwise never clear a snapshot belonging to a superseded key.
    auth.reconcile()
    mutation_lock = threading.RLock()
    # The confirmed credential delete shares this lock so rule edits cannot interleave.
    config["admin_mutation_lock"] = mutation_lock
    oauth_lock = threading.RLock()
    oauth_tasks = OrderedDict()

    def event(action, details=None):
        try:
            audit.event("admin", action, details)
        except Exception:
            # AuditStore owns its degraded state; audit failure must not leak secrets.
            pass

    def inventory():
        return gateway.admin_credential_inventory()

    def selected(identity):
        return next((item for item in inventory() if identity == (item.get("account_key") or item.get("id"))), None)

    def updater():
        found = config.get("updater")
        if found is None:
            raise UpdateError("更新服务未启用")
        return found

    def backups():
        found = config.get("backups")
        if found is None:
            raise BackupError("备份服务未启用")
        return found

    def client_versions():
        found = config.get("client_versions")
        if found is None:
            raise ClientVersionError("客户端版本服务未启用")
        return found

    def known_models():
        return [item["id"] if isinstance(item, dict) else item for item in gateway.admin_model_inventory()]

    def settings_result():
        items = resolve_settings(config)
        for name, label in (("CRED_COOLDOWN", "认证熔断冷却秒数"),
                            ("MODEL_COOLDOWN", "模型冷却兜底秒数"),
                            ("MODEL_COOLDOWN_MAX", "模型冷却最大秒数"),
                            ("STICKY_TTL", "黏绑空闲期限秒数")):
            value = getattr(gateway, name, None)
            if type(value) in (int, float):
                items.append({"key": name.lower(), "value": value, "stored": None, "source": "internal",
                              "mode": "readonly", "type": "number", "label": label, "locked": True})
        items.append({"key": "auto_accept_buddy", "value": config.get("auto_accept_buddy") is True,
                      "stored": None, "source": config.get("auto_accept_buddy_source", "default"),
                      "mode": "startup", "type": "boolean", "label": "全部国内账号首次领猫预授权", "locked": True})
        return {"revision": control.snapshot()["revision"], "items": items, "audit": audit.storage(),
                "session": auth.storage()}

    def config_notice():
        """List runtime settings still supplied by the environment, until the user migrates or mutes."""
        if config.get("config_notice_muted"):
            return None
        items = [{"key": key, "label": spec["label"]}
                 for key, spec in SCHEMA.items()
                 if spec.get("env") and spec.get("env_scope") == "runtime"
                 and not spec.get("hidden") and not spec.get("sensitive")
                 and spec["env"] in os.environ]
        if not items:
            return None
        return {"count": len(items), "items": items,
                "command": "python3 converter.py config migrate"}

    def audit_settings(values):
        mapping = {"audit_max_bytes": "max_bytes", "audit_retention_days": "retention_days",
                   "audit_diagnostic_bytes": "preview_limit"}
        return {mapping[key]: value for key, value in values.items() if key in mapping}

    def oauth_dispatch(request):
        identity = request.state.admin_identity
        now = time.monotonic()
        with oauth_lock:
            for task_id, task in list(oauth_tasks.items()):
                if task["expires"] <= now:
                    del oauth_tasks[task_id]
            if request.url.path == "/admin/oauth/start":
                site = request.query_params.get("site", "cn")
                exclude = request.query_params.get("exclude_from_routing", "false")
                if exclude not in ("true", "false"):
                    return error_response(400, "exclude_from_routing 必须为布尔值")
                if site not in auth_oauth.SITE_HOSTS:
                    return error_response(400, f"OAuth 站点必须为 {'、'.join(auth_oauth.SITE_HOSTS)}")
                if len(oauth_tasks) >= 256:
                    return error_response(429, "OAuth 任务过多，请稍后重试")
                try:
                    result = gateway._OAUTH.start(site=site)
                    login_id = result.get("login_id")
                    link = result.get("verification_uri") or result.get("url") or result.get("auth_url") or result.get("login_url")
                    parsed = urlsplit(link or "")
                    if (not login_id or not isinstance(login_id, str) or parsed.scheme != "https"
                            or parsed.username or parsed.password or parsed.port not in (None, 443)
                            or f"https://{parsed.hostname}" not in auth_oauth.ALLOWED_ORIGINS):
                        return error_response(502, "OAuth 返回的授权链接无效")
                    oauth_tasks[login_id] = {"owner": identity, "expires": now + 600, "result": None,
                                             "exclude_from_routing": exclude == "true"}
                    return JSONResponse({"login_id": login_id, "verification_uri": link,
                                         **({"expires_in": result["expires_in"]} if "expires_in" in result else {})})
                except Exception:
                    return error_response(502, "OAuth 发起失败，请稍后重试")
            task_id = request.query_params.get("login_id", "")
            task = oauth_tasks.get(task_id)
            if not task or task["owner"] != identity:
                return error_response(404, "OAuth 任务不存在、已过期或不属于当前会话")
            if task["result"] is not None:
                return JSONResponse(task["result"])
            try:
                result = gateway._OAUTH.poll(task_id)
                if not result.get("done"):
                    return JSONResponse({"done": False})
                if result.get("error") or not result.get("cred"):
                    task["result"] = {"done": True, "error": "OAuth 登录失败，请重新发起"}
                else:
                    # Hold the task lock across save so concurrent polls cannot save twice.
                    options = {"exclude_from_routing": True} if task["exclude_from_routing"] else {}
                    target = gateway._save_oauth_credential(result["cred"], **options)
                    task["result"] = {"done": True, "uid": result.get("uid"),
                                      "nickname": result.get("nickname") or "", "imported": Path(target).name}
                    event("oauth.saved")
                return JSONResponse(task["result"])
            except Exception:
                task["result"] = {"done": True, "error": "OAuth 轮询或凭证保存失败，请重新发起"}
                return JSONResponse(task["result"])

    async def dispatch(request):
        path, method = request.url.path, request.method
        if (path, method) in (("/admin/oauth/start", "POST"), ("/admin/oauth/poll", "GET")):
            return await run_in_threadpool(oauth_dispatch, request)
        if path == "/admin/credentials" and method == "GET":
            def list_credentials():
                items = inventory()
                stats_map = audit.credential_stats() if hasattr(audit, "credential_stats") else None
                if not isinstance(stats_map, dict):
                    stats_map = {}
                out = []
                for item in items:
                    pub = _public_credential(item)
                    if stats_map and "usage_stats" not in pub:
                        stats = stats_map.get(pub.get("id")) or stats_map.get(pub.get("name"))
                        if stats:
                            pub["usage_stats"] = stats
                    out.append(pub)
                return out
            return JSONResponse({"credentials": await run_in_threadpool(list_credentials)})
        if path.startswith("/admin/credentials/") and method == "DELETE":
            name = path.removeprefix("/admin/credentials/")
            if not _valid_name(name):
                return error_response(400, "凭证文件名无效")
            if not _unbind_requested(request.url.query):
                try:
                    await run_in_threadpool(gateway.admin_delete_guard, name)
                except (ValueError, HTTPException):
                    return error_response(409, "凭证仍被模型策略引用，请先移除绑定")
        return None

    # Middleware is deliberately installed only here, never on module import.
    app.add_middleware(AdminMiddleware, auth=auth, dispatch=dispatch)
    app.state.admin_auth = auth
    app.state.admin_installed = True

    def route(method, path):
        def decorate(function):
            async def guarded(request: Request):
                try:
                    result = await function(request)
                    return result
                except AdminError as exc:
                    return error_response(exc.status, exc.message)
                except ConflictError:
                    return error_response(409, "配置已更新，请刷新后重试")
                except (UpdateError, BackupError, ClientVersionError) as exc:
                    # 422, not 409: the WebUI rewrites every 409 into a generic save conflict.
                    return error_response(422, str(exc))
                except HTTPException as exc:
                    return error_response(exc.status_code, "管理操作不符合当前状态，请刷新后重试")
                except ValueError:
                    return error_response(400, "请求参数、配置或策略无效，请检查类型、范围及冲突")
                except Exception:
                    return error_response(500, "管理操作失败，请检查存储状态后重试")
            guarded.__name__ = function.__name__
            app.add_api_route(path, guarded, methods=[method])
            return function
        return decorate

    @route("POST", "/admin/session")
    async def session_login(request):
        if auth.csrf_enabled() and not same_origin(request, auth.allowed_origins()):
            return error_response(403, "登录请求 Origin 校验失败")
        data = await _body(request, 8192)
        username = data.get("username")
        password = data.get("password")
        if (not isinstance(username, str) or not isinstance(password, str)
                or type(data.get("remember", False)) is not bool):
            raise AdminError(400, "用户名、密码或记住我字段无效")
        result, status = await run_in_threadpool(auth.login, request, username, password, data.get("remember", False))
        if not result:
            return error_response(status, "登录尝试过多，请稍后重试" if status == 429 else
                                  "账户正在变更，请稍后重试" if status == 503 else "用户名或密码错误")
        sid, session = result
        account = auth._account()
        response = JSONResponse({"authenticated": True, "csrf_token": session["csrf_token"],
                                 "bootstrap": bool(account and account.bootstrap)})
        response.set_cookie(COOKIE_NAME, sid,
                            max_age=(400 * 86400 if session.get("remember") else None),
                            httponly=True, secure=request.url.scheme == "https", samesite="strict", path="/admin")
        return response

    @route("GET", "/admin/session")
    async def session_get(request):
        _, session = auth.session(request)
        account = auth._account()
        authenticated = bool(session)
        return JSONResponse({"authenticated": authenticated,
                             "csrf_token": session["csrf_token"] if session else None,
                             **({"bootstrap": bool(account and account.bootstrap)} if authenticated and account else {})})

    @route("DELETE", "/admin/session")
    async def session_delete(request):
        if not auth.logout(request):
            # The session is still valid on disk; keep the cookie so the client can retry.
            await run_in_threadpool(event, "session.revoke_failed", {"code": "session_storage_unavailable"})
            return error_response(503, "会话未能持久撤销，请检查管理目录权限后重试")
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(COOKIE_NAME, path="/admin", httponly=True, samesite="strict", secure=request.url.scheme == "https")
        return response

    @route("DELETE", "/admin/sessions")
    async def sessions_delete(request):
        if not auth.revoke_all():
            return error_response(503, "会话未能持久撤销，请检查管理目录权限后重试")
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE_NAME, path="/admin", httponly=True,
                              samesite="strict", secure=request.url.scheme == "https")
        await run_in_threadpool(event, "sessions_revoked", {})
        return response

    @route("GET", "/admin/account")
    async def account_get(request):
        account = admin_account.load(config["control_store"])
        if account is None:
            raise AdminError(503, "管理账户未初始化")
        return JSONResponse({"username": account.username, "password_source": account.password_source,
                             "bootstrap": account.bootstrap, "changed_at": account.changed_at})

    @route("PUT", "/admin/account")
    async def account_put(request):
        body = await _body(request, 8192)
        account = admin_account.load(config["control_store"])
        if account is None or not await run_in_threadpool(auth.check_password, account.username, body.get("current_password")):
            raise AdminError(403, "当前管理密码错误")
        try:
            updated = account
            if not set(body) <= {"current_password", "username", "new_password"} or not any(
                    field in body for field in ("username", "new_password")):
                raise ValueError("至少需要修改用户名或密码")
            if "username" in body:
                updated = admin_account.with_username(updated, body["username"])
            if "new_password" in body:
                updated = await run_in_threadpool(admin_account.with_password, updated, body["new_password"])
        except ValueError as error:
            raise AdminError(400, str(error)) from None
        _, previous_session = auth.session(request)
        remember = bool((previous_session or {}).get("remember"))
        with config["control_store"]._lock:
            config["control_store"]._db.execute("BEGIN IMMEDIATE")
            try:
                current = admin_account.load(config["control_store"])
                if current is None or current.session_epoch != account.session_epoch:
                    config["control_store"]._db.execute("ROLLBACK")
                    raise ConflictError()
                admin_account.save(config["control_store"], updated)
                config["control_store"]._db.execute("COMMIT")
            except BaseException:
                if config["control_store"]._db.in_transaction:
                    config["control_store"]._db.execute("ROLLBACK")
                raise
        auth.revoke_all()
        sid, session = auth.issue_session(request, remember=remember)
        response = JSONResponse({"username": updated.username, "bootstrap": updated.bootstrap,
                                 "csrf_token": session["csrf_token"]})
        response.set_cookie(COOKIE_NAME, sid, max_age=(400 * 86400 if session.get("remember") else None),
                            httponly=True, secure=request.url.scheme == "https", samesite="strict", path="/admin")
        await run_in_threadpool(event, "account_changed", {"id": updated.username})
        return response

    key_store = config.get("key_store")
    if key_store is None and isinstance(getattr(control, "_db", None), sqlite3.Connection):
        key_store = KeyStore(control)
    config["key_store"] = key_store

    def key_public(item, *, secret=None, usage=None):
        result = {key: item[key] for key in ("id", "name", "type", "prefix", "enabled", "expires_at",
                                              "rpm", "models", "created_at", "last_used_at", "version")}
        result["ip_allow"] = item.get("ip_allow")
        if item["type"] == "standard":
            result["masked"] = item["secret"][:6] + "…" + item["secret"][-4:] if item.get("secret") else None
        if secret is not None:
            result["secret"] = secret
        if usage is not None:
            result["usage"] = usage
        return result

    def normalize_key_models(value):
        if value is None:
            return None
        if not isinstance(value, list) or len(value) > 256 or any(not isinstance(item, str) for item in value):
            raise AdminError(400, "模型列表格式无效")
        inventory = gateway.admin_model_inventory()
        known = set()
        owners = {}
        for item in inventory:
            row = item if isinstance(item, dict) else {"id": item}
            source = row.get("id")
            if isinstance(source, str):
                known.add(source)
                owners[row.get("public_id", source)] = source
        known.update(("auto", "default-model"))
        result = []
        for name in value:
            source = "auto" if name == "default-model" else owners.get(name, name)
            if source not in known:
                raise AdminError(400, f"未知模型：{name}")
            if source not in result:
                result.append(source)
        return result

    @route("GET", "/admin/keys")
    async def keys_get(request):
        usage_result = await run_in_threadpool(audit.api_key_stats)
        usage = usage_result.get("items", {}) if isinstance(usage_result, dict) and not usage_result.get("degraded") else {}
        external = None
        if config.get("api_key"):
            source = config.get("settings_sources", {}).get("api_key")
            external = {"type": "admin", "source": "external",
                        "origin": {"cli": "cli", "environment": "environment", "dotenv": "dotenv"}.get(source, source),
                        "occupied": True}
        items = []
        for item in key_store.list():
            row = key_public(item, usage=usage.get(item["id"]))
            if item["type"] == "admin" and config.get("api_key"):
                row["overridden"] = True
            items.append(row)
        return JSONResponse({"external": external, "items": items})

    @route("POST", "/admin/keys")
    async def keys_create(request):
        body = await _body(request, 16384)
        kind = body.get("type")
        if kind == "admin" and (config.get("api_key") or any(item["type"] == "admin" for item in key_store.list())):
            raise AdminError(422, "管理密钥已被外部配置占用或已存在")
        if kind == "admin" and any(field in body for field in ("expires_at", "ip_allow", "rpm", "models")):
            raise AdminError(400, "管理密钥不接受限制字段")
        try:
            item, secret = key_store.create(name=body.get("name"), kind=kind,
                                            expires_at=body.get("expires_at"), ip_allow=body.get("ip_allow"),
                                            rpm=body.get("rpm"), models=normalize_key_models(body.get("models")))
        except ValueError as error:
            raise AdminError(400, str(error)) from None
        await run_in_threadpool(event, "key_created", {"id": item["id"]})
        return JSONResponse(key_public(item, secret=secret))

    def key_item(request):
        item = key_store.get(request.path_params["id"])
        if item is None:
            raise AdminError(404, "密钥不存在")
        if item["type"] == "admin" and config.get("api_key"):
            raise AdminError(403, "密钥已被外部配置覆盖")
        return item

    @route("PATCH", "/admin/keys/{id}")
    async def keys_update(request):
        item = key_item(request)
        body = await _body(request, 16384)
        try:
            updated = key_store.update(item["id"], body.get("version"),
                                       {key: (normalize_key_models(value) if key == "models" else value)
                                        for key, value in body.items() if key != "version"})
        except RuntimeError as error:
            if str(error) == "version_conflict":
                raise ConflictError() from None
            raise
        except ValueError as error:
            raise AdminError(400, str(error)) from None
        await run_in_threadpool(event, "key_updated", {"id": updated["id"]})
        return JSONResponse(key_public(updated))

    @route("POST", "/admin/keys/{id}/rotate")
    async def keys_rotate(request):
        item = key_item(request)
        body = await _body(request, 4096, allow_empty=True)
        try:
            updated, secret = key_store.rotate(item["id"], body.get("version"))
        except RuntimeError as error:
            if str(error) == "version_conflict":
                raise ConflictError() from None
            raise
        await run_in_threadpool(event, "key_rotated", {"id": item["id"]})
        return JSONResponse(key_public(updated, secret=secret))

    @route("POST", "/admin/keys/{id}/reveal")
    async def keys_reveal(request):
        item = key_item(request)
        try:
            secret = key_store.reveal(item["id"])
        except ValueError as error:
            raise AdminError(400, str(error)) from None
        await run_in_threadpool(event, "key_revealed", {"id": item["id"]})
        return JSONResponse({"secret": secret})

    @route("DELETE", "/admin/keys/{id}")
    async def keys_delete(request):
        item = key_store.get(request.path_params["id"])
        if item is None:
            raise AdminError(404, "密钥不存在")
        body = await _body(request, 4096, allow_empty=True)
        try:
            key_store.delete(item["id"], body.get("version"))
        except RuntimeError as error:
            if str(error) == "version_conflict":
                raise ConflictError() from None
            raise
        await run_in_threadpool(event, "key_deleted", {"id": item["id"]})
        return JSONResponse({"ok": True})

    @route("GET", "/admin/settings")
    async def settings_get(request):
        return JSONResponse(await run_in_threadpool(settings_result))

    @route("PATCH", "/admin/settings")
    async def settings_patch(request):
        body = await _body(request)
        values = validate_settings(body.get("values"))
        locked = {item["key"] for item in resolve_settings(config) if item["locked"]}
        if values.keys() & locked:
            raise ValueError("配置由 CLI 或环境变量锁定，请修改启动来源")
        def apply():
            with mutation_lock:
                control.update_settings(values, body.get("revision"))
                hot = {key: value for key, value in values.items() if SCHEMA[key]["mode"] == "hot"}
                if audit_settings(hot):
                    configured = audit.configure(**audit_settings(hot))
                    if isinstance(configured, dict) and configured.get("ok") is False:
                        return error_response(503, "配置已保存，但尚未应用；请检查审计存储后重试或重启")
                gateway.admin_apply_settings(hot)
                config.update(hot)
                config.setdefault("settings_sources", {}).update({key: "management" for key in hot})
            for key in values:
                event("settings.updated", {"code": key})
            return JSONResponse(settings_result())
        return await run_in_threadpool(apply)

    @route("POST", "/admin/config-notice/dismiss")
    async def config_notice_dismiss(request):
        body = await _body(request)

        def apply():
            with mutation_lock:
                revision = body.get("revision")
                if not isinstance(revision, int):
                    revision = control.snapshot()["revision"]
                control.update_settings({"config_notice_muted": True}, revision)
                config["config_notice_muted"] = True
                config.setdefault("settings_sources", {})["config_notice_muted"] = "management"
            event("config.notice_dismissed")
            return JSONResponse({"muted": True, "revision": revision + 1})
        return await run_in_threadpool(apply)

    @route("GET", "/admin/models")
    async def models_get(request):
        def build_models():
            with mutation_lock:
                inventory = gateway.admin_model_inventory()
                snapshot = control.snapshot()  # Read policy after account identity synchronization.
                models = []
                for item in inventory:
                    item = {"id": item} if isinstance(item, str) else dict(item)
                    source = item["id"]
                    rule = snapshot["models"].get(source, {"public_id": source, "enabled": True, "keep_original": False,
                                                           "region": None, "profile": None, "credential_ids": []})
                    models.append({**item, **rule})
                resolved = {item["key"]: item for item in resolve_settings(config)}
                return JSONResponse({
                    "revision": snapshot["revision"], "models": models,
                    "model_guard": config.get("model_guard", True),
                    "model_guard_locked": bool(resolved.get("model_guard", {}).get("locked")),
                    "model_capability_guard": config.get("model_capability_guard", True),
                    "model_capability_guard_locked": bool(resolved.get("model_capability_guard", {}).get("locked")),
                    "catalog": gateway.catalog_status(),
                })
        return await run_in_threadpool(build_models)

    @route("POST", "/admin/models/scan")
    async def models_scan_start(request):
        """Start one user-triggered full catalog scan; it is never a periodic task."""
        result = await run_in_threadpool(gateway.start_catalog_scan)
        await run_in_threadpool(event, "models.scan")
        return JSONResponse(result)

    @route("GET", "/admin/models/scan")
    async def models_scan_state(request):
        return JSONResponse(gateway.catalog_scan_view())

    @route("POST", "/admin/models/rate-probe")
    async def models_rate_probe_start(request):
        """Probe every nominally free model once per product; spends a little credit if charged."""
        result = await run_in_threadpool(gateway.admin_rate_probe_all)
        await run_in_threadpool(event, "models.rate_probe", {"count": result.get("total", 0)})
        return JSONResponse(result)

    @route("GET", "/admin/models/rate-probe")
    async def models_rate_probe_state(request):
        return JSONResponse(gateway.admin_rate_probe_view())

    @route("GET", "/admin/models/output-probes")
    async def models_output_probes(request):
        return JSONResponse(await run_in_threadpool(gateway.admin_output_probes))

    @route("POST", "/admin/models/{id:path}/rate-probe")
    async def models_rate_probe_one(request):
        source = request.path_params["id"]
        result = await run_in_threadpool(gateway.admin_rate_probe_model, source)
        await run_in_threadpool(event, "model.rate_probe", {"model": source, "count": result.get("total", 0)})
        return JSONResponse(result)

    def checked_rule(source, data, *, creating=False):
        if "custom" in data:
            raise ValueError("custom 是只读字段")
        existing = control.snapshot()["models"].get(source, {})
        if creating and (not data.get("public_id") or not data.get("upstream_id")):
            raise ValueError("对外 ID 和上游模型 ID 均不能为空")
        values = {"upstream_id": existing.get("upstream_id", source), **data,
                  "custom": True if creating else existing.get("custom", False)}
        rule = validate_model(source, values, control.snapshot()["models"], known_models())
        for identity in rule["credential_ids"]:
            item = selected(identity)
            if item is None:
                raise ValueError("绑定凭证不存在")
            profile = item.get("profile")
            if profile and ((rule["profile"] and rule["profile"] != profile)
                            or (rule["region"] and not profile.startswith(rule["region"] + "-"))):
                raise ValueError("绑定凭证与区域或产品规则冲突")
        return rule

    @route("POST", "/admin/models")
    async def models_create(request):
        data = await _body(request)
        revision = data.pop("revision", None)
        source = "custom:" + uuid.uuid4().hex
        def apply():
            with mutation_lock:
                rule = checked_rule(source, data, creating=True)
                snapshot = control.update_model(source, rule, revision, known_models())
            event("model.created", {"model": rule["public_id"]})
            return JSONResponse({"revision": snapshot["revision"], "model": {"id": source, **rule}}, status_code=201)
        return await run_in_threadpool(apply)

    @route("POST", "/admin/models/bulk-enabled")
    async def models_bulk_enabled(request):
        data = await _body(request, MAX_BULK_BODY_BYTES)
        if set(data) != {"revision", "ids", "enabled"}:
            raise ValueError("批量启停只接受 revision、ids 和 enabled")
        revision, ids, enabled = data["revision"], data["ids"], data["enabled"]
        def apply():
            with mutation_lock:
                snapshot = control.update_models_enabled(ids, enabled, revision, known_models())
            event("model.bulk_enabled", {"enabled": enabled, "count": len(ids)})
            return JSONResponse({
                "revision": snapshot["revision"], "ok": True,
                "count": len(ids), "enabled": enabled,
            })
        return await run_in_threadpool(apply)

    @route("POST", "/admin/models/preview")
    async def models_create_preview(request):
        data = await _body(request)
        data.pop("revision", None)
        source = "custom:" + uuid.uuid4().hex
        def preview():
            return JSONResponse(gateway.admin_model_preview(source, checked_rule(source, data, creating=True)))
        return await run_in_threadpool(preview)

    @route("DELETE", "/admin/models/{id:path}")
    async def models_delete(request):
        data = await _body(request)
        if set(data) != {"revision"}:
            raise ValueError("删除模型只接受 revision")
        source = request.path_params["id"]
        def remove():
            with mutation_lock:
                snapshot = control.delete_model(source, data["revision"])
            event("model.deleted", {"model": source})
            return JSONResponse({"revision": snapshot["revision"], "ok": True})
        return await run_in_threadpool(remove)


    @route("PUT", "/admin/models/{id:path}")
    async def models_put(request):
        data = await _body(request)
        revision = data.pop("revision", None)
        source = request.path_params["id"]
        def apply():
            with mutation_lock:
                rule = checked_rule(source, data)
                snapshot = control.update_model(source, rule, revision, known_models())
            event("model.updated", {"model": source})
            return JSONResponse({"revision": snapshot["revision"], "model": {"id": source, **rule}})
        return await run_in_threadpool(apply)

    @route("POST", "/admin/models/{id:path}/preview")
    async def models_preview(request):
        data = await _body(request)
        data.pop("revision", None)
        source = request.path_params["id"]
        def preview():
            return JSONResponse(gateway.admin_model_preview(source, checked_rule(source, data)))
        return await run_in_threadpool(preview)

    @route("PATCH", "/admin/credentials/{id}")
    async def credentials_patch(request):
        data = await _body(request)
        if set(data) not in ({"enabled"}, {"routing_enabled"}, {"auto_checkin"}, {"auto_travel"}, {"auto_daily_chat"},
                             {"auto_growth"}, {"growth_auto"}) \
                or any(type(value) is not bool for key, value in data.items() if key != "growth_auto") \
                or ("growth_auto" in data and (not isinstance(data["growth_auto"], dict)
                                               or any(type(value) is not bool for value in data["growth_auto"].values()))):
            raise ValueError("仅接受一个布尔字段：enabled、routing_enabled、auto_checkin、auto_travel、auto_daily_chat 或 auto_growth，"
                             "或 growth_auto 任务开关映射")
        field, value = next(iter(data.items()))
        identity = request.path_params["id"]
        def apply():
            if selected(identity) is None:
                return error_response(404, "凭证不存在")
            with mutation_lock:
                # The gateway persists under the pool lock before publishing routing state.
                if field == "enabled":
                    gateway.admin_set_credential_enabled(identity, value)
                elif field == "routing_enabled":
                    gateway.admin_set_routing_enabled(identity, value)
                elif field == "auto_checkin":
                    gateway.admin_set_auto_checkin(identity, value)
                elif field == "auto_daily_chat":
                    gateway.admin_set_auto_daily_chat(identity, value)
                elif field == "auto_growth":
                    gateway.admin_set_auto_growth(identity, value)
                elif field == "growth_auto":
                    gateway.admin_set_growth_auto(identity, value)
                else:
                    gateway.admin_set_auto_travel(identity, value)
            event("credential." + field, {"credential": identity, field: value})
            return JSONResponse({"id": identity, field: value, "revision": control.snapshot()["revision"]})
        return await run_in_threadpool(apply)

    @route("GET", "/admin/credentials/{id}/growth-tasks")
    async def growth_tasks_get(request):
        identity = request.path_params["id"]
        return JSONResponse(await run_in_threadpool(gateway.admin_growth_tasks, identity))

    @route("POST", "/admin/credentials/{id}/growth-tasks/auto")
    async def growth_task_auto(request):
        identity = request.path_params["id"]
        data = await _body(request)
        task_code = data.get("task_code")
        if not isinstance(task_code, str) or not task_code:
            raise ValueError("task_code 必须为非空字符串")
        job = await run_in_threadpool(gateway.admin_growth_auto, identity, task_code)
        await run_in_threadpool(event, "credential.growth_auto", {"credential": identity, "task_code": task_code})
        return JSONResponse(job)

    @route("POST", "/admin/credentials/{id}/growth-tasks/auto-all")
    async def growth_task_auto_all(request):
        identity = request.path_params["id"]
        job = await run_in_threadpool(gateway.admin_growth_auto_all, identity)
        await run_in_threadpool(event, "credential.growth_auto_all", {"credential": identity, "count": job.get("total", 0)})
        return JSONResponse(job)

    @route("GET", "/admin/growth-jobs")
    async def growth_jobs(request):
        return JSONResponse({"jobs": gateway.admin_growth_jobs()})

    @route("POST", "/admin/credentials/growth-batch")
    async def growth_batch(request):
        data = await _body(request)
        ids, codes = data.get("ids"), data.get("task_codes")
        enabled = data.get("enabled")
        if (not isinstance(ids, list) or not ids or not all(isinstance(item, str) for item in ids)
                or not isinstance(codes, list) or not all(isinstance(code, str) for code in codes)
                or type(enabled) is not bool):
            raise ValueError("ids 与 task_codes 必须为字符串数组，enabled 必须为布尔值")
        def apply():
            for identity in ids:
                if selected(identity) is None:
                    return error_response(404, f"凭证不存在：{identity[:64]}")
            with mutation_lock:
                for identity in ids:
                    if codes:
                        current = (control.snapshot()["credentials"].get(identity, {}) or {}).get("growth_auto") or {}
                        merged = {**current, **{code: enabled for code in codes}}
                        gateway.admin_set_growth_auto(identity, merged)
                    else:
                        gateway.admin_set_auto_growth(identity, enabled)
            event("credential.growth_batch", {"count": len(ids), "task_codes": codes, "enabled": enabled})
            return JSONResponse({"updated": len(ids), "revision": control.snapshot()["revision"]})
        return await run_in_threadpool(apply)

    def import_options(body):
        exclude = body.get("exclude_from_routing", False)
        if type(exclude) is not bool:
            raise ValueError("exclude_from_routing 必须为布尔值")
        return {"exclude_from_routing": True} if exclude else {}

    def upload(body):
        options = import_options(body)
        files = body.get("files")
        if not isinstance(files, list) or not 1 <= len(files) <= 100 or type(body.get("replace", False)) is not bool:
            raise ValueError("files 必须包含 1 至 100 项，replace 必须为布尔值")
        total = 0
        prepared = []
        for item in files:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("content"), str):
                raise ValueError("每个文件必须包含 name 和 UTF-8 content")
            name = item["name"]
            if len(name) > 255 or not _valid_name(name):
                raise ValueError("只允许安全的 .info 文件名")
            content = item["content"].encode("utf-8")
            if len(content) > MAX_CREDENTIAL_BYTES:
                raise ValueError("单文件不能超过 1 MiB")
            total += len(content)
            if total > MAX_UPLOAD_BYTES:
                raise ValueError("批量内容不能超过 32 MiB")
            prepared.append((name, content))
        if len({name for name, _ in prepared}) != len(prepared):
            raise ValueError("批量文件名重复")
        results = []
        with mutation_lock:
            directory = gateway.managed_auth_dir().resolve()
            for name, content in prepared:
                try:
                    data = auth_oauth.loads_strict(content)  # Reject nonstandard JSON constants.
                    uid, invalid = auth_oauth.validate_cred_data(data)
                    if invalid or not isinstance(data.get("account") or {}, dict) or type(data["auth"].get("expiresAt", 0)) not in (int, float):
                        raise CredentialFileError("凭据格式无效")
                    if not body.get("replace", False) and (directory / name).exists():
                        results.append({"name": name, "ok": False, "error": "文件已存在，需明确允许替换"})
                        continue
                    # Persist token aliases using official runtime field names.
                    content = json.dumps(auth_oauth.normalize_cred_data(data),
                                         ensure_ascii=False).encode("utf-8")
                    gateway._store_credential(directory, name, content, uid,
                                              replace_existing=body.get("replace", False), **options)
                    results.append({"name": name, "ok": True})
                except Exception:
                    results.append({"name": name, "ok": False, "error": "凭据格式、账号冲突或保存目标不符合要求"})
        event("credentials.uploaded", {"count": len(results), "succeeded": sum(item["ok"] for item in results)})
        return results

    @route("POST", "/admin/credentials/upload")
    async def credentials_upload(request):
        # JSON escaping may expand a UTF-8 payload; independently enforce decoded totals.
        body = await _body(request, MAX_UPLOAD_BYTES * 6 + 65536)
        return JSONResponse({"results": await run_in_threadpool(upload, body)})

    refresh_lock = threading.Lock()

    def refresh_import(body):
        options = import_options(body)
        profile = body.get("profile")
        if profile not in PROFILE_DOMAINS:
            raise ValueError("端点必须为 cn-cli、cn-work、intl-cli 或 intl-work")
        tokens = body.get("refresh_tokens")
        if not isinstance(tokens, list) or not 1 <= len(tokens) <= 50:
            raise ValueError("refresh_tokens 必须包含 1 至 50 项")
        lines = []
        for item in tokens:
            if not isinstance(item, str):
                raise ValueError("每项必须是一个刷新令牌字符串")
            token = item.strip()
            if not token:
                continue
            if len(token) > 8192:
                raise ValueError("刷新令牌长度超出限制")
            if token not in lines:
                lines.append(token)
        if not lines:
            raise ValueError("至少需要一个刷新令牌")
        results = []
        directory = gateway.managed_auth_dir().resolve()
        # Serialize the whole batch: parallel refreshes would trip upstream risk control.
        with refresh_lock:
            for token in lines:
                uid = auth_oauth.token_uid(token)
                try:
                    if not uid:
                        raise ValueError("刷新令牌缺少账号身份（sub）")
                    payload = auth_oauth.refresh_tokens(token, profile, uid=uid)
                    account = auth_oauth.fetch_account(payload["accessToken"], PROFILE_DOMAINS[profile])
                    if account["uid"] != uid:
                        raise ValueError("账号信息与刷新令牌不一致")
                    cred = auth_oauth.build_auth_file(payload, account)
                    invalid = auth_oauth.validate_cred_data(cred)[1]
                    if invalid:
                        raise ValueError(invalid)
                    content = json.dumps(auth_oauth.normalize_cred_data(cred), ensure_ascii=False).encode("utf-8")
                    # Keep a product-specific name when the same account already exists for another endpoint.
                    name = f"{uid}.info"
                    if (directory / name).exists():
                        name = f"{uid}-{profile}.info"
                    target = gateway._store_credential(directory, name, content, uid, replace_existing=False, **options)
                    results.append({"ok": True, "name": Path(target).name, "uid": uid, "profile": profile})
                except (ValueError, RuntimeError) as error:
                    results.append({"ok": False, "name": uid or "未知账号", "uid": uid or None,
                                    "profile": profile, "error": str(error)})
                except Exception:
                    results.append({"ok": False, "name": uid or "未知账号", "uid": uid or None,
                                    "profile": profile, "error": "刷新或保存失败，请检查网络与存储状态"})
        event("credentials.refresh_imported",
              {"profile": profile, "count": len(results), "succeeded": sum(item["ok"] for item in results)})
        return results

    @route("POST", "/admin/credentials/refresh-import")
    async def credentials_refresh_import(request):
        # 50 tokens of at most 8 KiB each, with JSON escaping, stay under 1 MiB.
        body = await _body(request, 1024 * 1024)
        return JSONResponse({"results": await run_in_threadpool(refresh_import, body)})

    def export(body):
        ids = body.get("ids")
        if body.get("confirm") is not True or not isinstance(ids, list) or not 1 <= len(ids) <= 100 or any(not isinstance(i, str) for i in ids):
            raise ValueError("导出需 confirm:true 及 1 至 100 个账号指纹；文件包含明文认证信息")
        if len(set(ids)) != len(ids):
            raise ValueError("导出账号指纹重复")
        files, total = [], 0
        directory = gateway.managed_auth_dir().resolve()
        for identity in ids:
            item = selected(identity)
            name = (item.get("name") or item.get("filename")) if item else None
            if not isinstance(name, str) or not _valid_name(name):
                raise ValueError("导出凭证不存在或不在受控目录")
            name, content = read_import_file(directory, name)
            # Recheck identity on the actual bytes, not just a potentially stale inventory.
            if gateway._credential_identity(json.loads(content)) != identity:
                raise ValueError("凭证身份已变化，请刷新后重试")
            total += len(content)
            if total > MAX_UPLOAD_BYTES:
                raise ValueError("导出内容不能超过 32 MiB")
            files.append((name, content))
        event("credentials.exported", {"count": len(files)})
        if len(files) == 1:
            name, content = files[0]
            return Response(content, media_type="application/octet-stream", headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe="")})
        target = io.BytesIO()
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, content in files:
                archive.writestr(name, content)
        return Response(target.getvalue(), media_type="application/zip", headers={"Content-Disposition": 'attachment; filename="credentials.zip"'})

    @route("POST", "/admin/credentials/export")
    async def credentials_export(request):
        return await run_in_threadpool(export, await _body(request))

    @route("GET", "/admin/logs")
    async def logs_get(request):
        params = request.query_params
        kind = params.get("kind", "request")
        if kind not in ("request", "runtime", "admin", "credit"):
            raise ValueError("日志 kind 无效")
        try:
            limit = int(params.get("limit", "50"))
        except ValueError:
            raise ValueError("limit 必须为整数") from None
        if not 1 <= limit <= 200:
            raise ValueError("limit 必须为 1 至 200")
        filters = {key: params[key] for key in ("model", "credential", "profile", "status", "search", "client_ip", "type")
                   if key in params}
        if any(len(value) > 256 for value in filters.values()) or len(params.get("cursor", "")) > 2048:
            raise ValueError("日志筛选参数过长")
        result = await run_in_threadpool(audit.list_records, kind, limit, params.get("cursor"), **filters)
        if result.get("degraded"):
            return error_response(503, "日志暂时无法读取，请检查审计存储状态")
        return JSONResponse(result)

    @route("GET", "/admin/logs/{id}")
    async def logs_detail(request):
        result = await run_in_threadpool(audit.get_request, request.path_params["id"])
        if result is None and (await run_in_threadpool(audit.storage)).get("degraded"):
            return error_response(503, "请求明细暂时无法确认，请检查审计存储状态")
        return JSONResponse(result) if result is not None else error_response(404, "请求明细不存在或已清理")

    @route("POST", "/admin/logs/clear")
    async def logs_clear(request):
        body = await _body(request, 8192)
        scope = body.get("scope")
        if scope not in ("details", "all"):
            raise ValueError("清理范围必须为 details 或 all")
        if scope == "all":
            account = auth._account()
            confirmed = (auth.check_password(account.username, body.get("password"))
                         if account is not None else auth.check_key(body.get("api_key")))
            if body.get("confirmation") != CLEAR_CONFIRMATION or not confirmed:
                return error_response(403, "全部清理需要确认文本及当前管理密码")
        result = await run_in_threadpool(audit.clear, scope)
        if isinstance(result, dict) and result.get("ok") is False:
            return error_response(503, "日志清理未完成，请检查审计存储状态")
        return JSONResponse(result)

    def media_store():
        store = config.get("media_store")
        if store is None:
            raise _MediaUnavailable()
        return store

    class _MediaUnavailable(Exception):
        pass

    def media_route(method, path):
        """Register one media handler; a missing store answers 503, never 400 or 500."""
        def decorate(function):
            async def guarded(request: Request):
                try:
                    return await function(request)
                except _MediaUnavailable:
                    return error_response(503, "媒体存储不可用，请检查数据目录权限或重启网关")
                except HTTPException as exc:
                    detail = exc.detail.get("error", {}).get("message") if isinstance(exc.detail, dict) else None
                    return error_response(exc.status_code, detail or "媒体操作不符合当前状态，请刷新后重试")
                except ValueError:
                    return error_response(400, "媒体请求参数无效，请检查 kind/status/limit/cursor")
                except Exception:
                    return error_response(500, "管理操作失败，请检查存储状态后重试")
            guarded.__name__ = function.__name__
            app.add_api_route(path, guarded, methods=[method])
            return function
        return decorate

    def media_page_params(request, *, status=False):
        params = request.query_params
        try:
            limit = int(params.get("limit", "50"))
        except ValueError:
            raise ValueError("limit 必须为整数") from None
        if not 1 <= limit <= 200:
            raise ValueError("limit 必须为 1 至 200")
        cursor = params.get("cursor", "")
        if len(cursor) > 2048:
            raise ValueError("cursor 过长")
        filter_value = params.get("status" if status else "kind", "")
        if status and filter_value not in ("", "active", "completed", "failed"):
            raise ValueError("status 必须是 active、completed 或 failed")
        if not status and filter_value not in ("", "image", "video"):
            raise ValueError("kind 必须是 image 或 video")
        return filter_value or None, cursor or None, limit

    @route("GET", "/admin/media")
    async def media_summary(request):
        def build():
            store = config.get("media_store")
            resolved = {item["key"]: item for item in resolve_settings(config)}
            base = str(config.get("media_public_base_url") or "")
            return JSONResponse({
                "configured": bool(base), "base_url": base,
                "locked": bool(resolved.get("media_public_base_url", {}).get("locked")),
                "usage": store.usage(ttl_hours=gateway._media_ttl_hours()) if store else {
                    "total_bytes": 0, "images": {"count": 0, "bytes": 0},
                    "videos": {"count": 0, "bytes": 0}},
                "limit_bytes": gateway._media_max_bytes(),
                "ttl_hours": gateway._media_ttl_hours(),
                "tasks": store.task_counts() if store else {"active": 0, "failed": 0},
                "available": store is not None,
            })
        return await run_in_threadpool(build)

    def media_asset_row(item, base):
        entry = dict(item)
        entry["created_at"] = item["created"]
        entry["expires_at"] = item["created"] + gateway._media_ttl_hours() * 3600
        if base:
            entry["public_url"] = f"{base}/v1/media/{'videos' if item['kind'] == 'video' else 'images'}/{item['id']}"
        return entry

    def live_asset(asset_id):
        """Return an asset still inside the current TTL; expired ones vanish before the sweep."""
        meta = media_store().get_asset(asset_id)
        if meta is not None and media_store_module.is_expired(meta, gateway._media_ttl_hours()):
            return None
        return meta

    @media_route("GET", "/admin/media/assets")
    async def media_assets(request):
        kind, cursor, limit = media_page_params(request)

        def build():
            page = media_store().list_assets(kind, cursor, limit, ttl_hours=gateway._media_ttl_hours())
            base = str(config.get("media_public_base_url") or "")
            items = [media_asset_row(item, base) for item in page["items"]]
            return JSONResponse({**page, "items": items})
        return await run_in_threadpool(build)

    @media_route("GET", "/admin/media/assets/{asset_id}")
    async def media_asset_meta(request):
        def build():
            meta = live_asset(request.path_params["asset_id"])
            if meta is None:
                return error_response(404, "媒体资源不存在或已清理")
            return JSONResponse(media_asset_row(meta, str(config.get("media_public_base_url") or "")))
        return await run_in_threadpool(build)

    @media_route("GET", "/admin/media/assets/{asset_id}/content")
    async def media_asset_content(request):
        def build():
            meta = live_asset(request.path_params["asset_id"])
            file = media_store().asset_file(meta) if meta else None
            if file is None:
                return error_response(404, "媒体资源不存在或已清理")
            headers = media_store_module.security_headers(meta)
            if request.query_params.get("download") == "1":
                headers["Content-Disposition"] = f'attachment; filename="{file.name}"'
            return FileResponse(file, media_type=meta["mime"], headers=headers)
        return await run_in_threadpool(build)

    @media_route("DELETE", "/admin/media/assets/{asset_id}")
    async def media_asset_delete(request):
        def remove():
            asset_id = request.path_params["asset_id"]
            if not media_store().delete_asset(asset_id):
                return error_response(404, "媒体资源不存在或已清理")
            event("media.asset_deleted", {"asset": asset_id})
            return JSONResponse({"deleted": asset_id})
        return await run_in_threadpool(remove)

    @media_route("GET", "/admin/media/tasks")
    async def media_tasks(request):
        status, cursor, limit = media_page_params(request, status=True)
        key_id = request.query_params.get("api_key") or None

        def build():
            page = media_store().list_tasks(status, cursor, limit, api_key=key_id)
            names = {item["id"]: item["name"] for item in key_store.list()}
            def owner_label(value):
                if value is None:
                    return "—（升级前）"
                if value == "admin-external":
                    return "外部管理密钥"
                if value == "anonymous":
                    return "匿名"
                return names.get(value, f"{value}（已删除）")
            items = [{**item, "created_at": item["created"], "updated_at": item["updated"],
                      "api_key_name": owner_label(item.get("api_key"))}
                     for item in page["items"]]
            return JSONResponse({**page, "items": items})
        return await run_in_threadpool(build)

    @media_route("POST", "/admin/media/tasks/{task_id}/refresh")
    async def media_task_refresh(request):
        task_id = request.path_params["task_id"]
        task = await gateway._media_video_refresh(task_id, gateway._request_id())
        await run_in_threadpool(event, "media.task_refreshed", {"task": task_id})
        meta = None
        if task["status"] == "completed" and task["media_id"]:
            meta = await run_in_threadpool(media_store().get_asset, task["media_id"])
        return JSONResponse(gateway._media_video_response(task, meta))

    @route("GET", "/admin/storage")
    async def storage_get(request):
        # A degraded store still reports its own health; a 503 here would hide
        # the diagnostics this endpoint exists to surface.
        result = await run_in_threadpool(audit.storage)
        archives = []
        path = getattr(audit, "path", None)
        if path:
            try:
                directory = Path(str(path)).parent / "archives"
                archives = sorted((entry.name for entry in directory.glob("audit-*.jsonl")), reverse=True)[:20]
            except OSError as exc:
                audit._fault(exc)
        store = config.get("backups")
        listed = await run_in_threadpool(store.list) if store else []
        schedule = await run_in_threadpool(store.schedule) if store else None
        return JSONResponse({**result, "archives": archives, "backups": listed, "backup_schedule": schedule})

    @route("POST", "/admin/storage/archive")
    async def storage_archive(request):
        body = await _body(request, 8192)
        days = body.get("days")
        if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 3650:
            raise ValueError("归档窗口必须为 1 至 3650 天")
        result = await run_in_threadpool(audit.archive, days)
        if not result.get("ok"):
            return error_response(503, "归档未完成，请检查审计存储状态")
        await run_in_threadpool(event, "storage_archive", {"days": days, "file": result.get("file"),
                                      "requests": result.get("archived_requests"),
                                      "events": result.get("archived_events")})
        return JSONResponse(result)

    @route("POST", "/admin/storage/backups")
    async def storage_backup_create(request):
        name = await run_in_threadpool(backups().create, "manual")
        await run_in_threadpool(event, "storage.backup_created", {"file": name})
        return JSONResponse({"created": name})

    @route("GET", "/admin/storage/backups/{name}")
    async def storage_backup_download(request):
        try:
            path = backups().path(request.path_params["name"])
        except BackupError as exc:
            return error_response(404, str(exc))
        return FileResponse(path, media_type="application/gzip", filename=path.name)

    @route("DELETE", "/admin/storage/backups/{name}")
    async def storage_backup_delete(request):
        name = request.path_params["name"]
        try:
            await run_in_threadpool(backups().delete, name)
        except BackupError as exc:
            return error_response(404, str(exc))
        await run_in_threadpool(event, "storage.backup_deleted", {"file": name})
        return JSONResponse({"deleted": name})

    @route("GET", "/admin/update")
    async def update_get(request):
        return JSONResponse(updater().view())

    @route("POST", "/admin/update/check")
    async def update_check(request):
        return JSONResponse(await run_in_threadpool(updater().check, True))

    @route("POST", "/admin/update/mirror")
    async def update_mirror(request):
        body = await _body(request, 4096)
        # "custom" also refills the WebUI's remembered custom slot.
        # "custom" also refills the WebUI's remembered custom slot.
        requested = {**({"update_mirror": body["mirror"]} if "mirror" in body else {}),
                     **({"update_mirror_custom": body["custom"]} if "custom" in body else {})}
        if "github_token" in body:
            token = body["github_token"]
            if not isinstance(token, str) or len(token) > 255 or any(ord(char) < 32 for char in token):
                raise UpdateError("github_token: 类型或值无效")
            requested["update_github_token"] = token.strip()
        if not requested:
            raise UpdateError("请提供要保存的下载源配置")
        try:
            values = validate_settings(requested)
        except ValueError as exc:
            raise UpdateError(str(exc)) from None

        def apply():
            with mutation_lock:
                if "update_mirror" in values and any(item["key"] == "update_mirror" and item["locked"]
                                                     for item in resolve_settings(config)):
                    raise UpdateError("下载镜像由 CLI 或环境变量锁定，请修改启动配置")
                control.update_settings(values, control.snapshot()["revision"])
                config.update(values)
                config.setdefault("settings_sources", {}).update({key: "management" for key in values})
            event("settings.updated", {"code": "update_mirror"})
            return JSONResponse(updater().view())
        return await run_in_threadpool(apply)

    @route("POST", "/admin/update/mirrors/test")
    async def update_mirrors_test(request):
        body = await _body(request, 4096, allow_empty=True)
        only = None
        if "mirror" in body:
            try:
                only = validate_settings({"update_mirror": body["mirror"]})["update_mirror"]
            except ValueError as exc:
                raise UpdateError(str(exc)) from None
        return JSONResponse({"results": await run_in_threadpool(updater().test_mirrors, only)})

    @route("POST", "/admin/update/install")
    async def update_install(request):
        tag = (await _body(request, 4096)).get("tag")
        if not isinstance(tag, str):
            raise ValueError("tag 必须为字符串")
        result = await run_in_threadpool(updater().install, tag)
        await run_in_threadpool(event, "update.started", {"to": tag})
        return JSONResponse(result, status_code=202)

    @route("GET", "/admin/client-versions")
    async def client_versions_get(request):
        return JSONResponse(client_versions().view())

    @route("POST", "/admin/client-versions/check")
    async def client_versions_check(request):
        return JSONResponse(await run_in_threadpool(client_versions().check, True))

    @route("POST", "/admin/client-versions/sync")
    async def client_versions_sync(request):
        body = await _body(request, 4096)
        client = body.get("client")
        if not isinstance(client, str) or not client:
            raise ValueError("client 必须为字符串")
        result = await run_in_threadpool(client_versions().sync, client)
        return JSONResponse(result)

    @route("POST", "/admin/client-versions/update")
    async def client_versions_update(request):
        body = await _body(request, 4096)
        client = body.get("client")
        values = body.get("values")
        if not isinstance(client, str) or not client:
            raise ValueError("client 必须为字符串")
        if not isinstance(values, dict):
            raise ValueError("values 必须为对象")
        result = await run_in_threadpool(client_versions().update, client, values)
        return JSONResponse(result)

    @route("GET", "/admin/dashboard")
    async def dashboard_get(request):
        try:
            days = int(request.query_params.get("days", "7"))
        except ValueError:
            raise ValueError("days 必须为 1、7、30 或 90") from None
        if days not in (1, 7, 30, 90):
            raise ValueError("days 必须为 1、7、30 或 90")
        granularity = request.query_params.get("granularity", "auto")
        if granularity not in ("auto", "hour", "day"):
            raise ValueError("granularity 必须为 auto、hour 或 day")
        def build_dashboard():
            result = audit.dashboard(days, granularity=granularity)
            if result.get("degraded"):
                return error_response(503, "统计暂时无法读取，不能确认当前数值；请检查审计存储状态")
            rows = [_public_credential(item) for item in inventory()]
            result.setdefault("health", {"credentials": rows})
            result.setdefault("storage", audit.storage())
            result.setdefault("generated_at", time.time())
            result.setdefault("range", {"days": days})
            result["official_credits"] = {row["id"]: {"credits": row.get("credits"), "name": row.get("name"),
                                                        "fetched_at": (row.get("credits") or {}).get("fetched_at")}
                                          for row in rows}
            notice = config_notice()
            if notice:
                result["config_notice"] = notice
            return result
        result = await run_in_threadpool(build_dashboard)
        return result if isinstance(result, Response) else JSONResponse(result)

    @route("GET", "/admin/performance")
    async def performance_get(request):
        """Read-only process counters; no routing state is exposed or mutated."""
        payload = perf_metrics.snapshot()
        pool = config.get("cred_pool")
        scheduler = getattr(pool, "_scheduler", None)
        payload["scheduler"] = {"mode": config.get("routing_scheduler", "indexed"),
                                **(scheduler.report() if scheduler is not None else {"shards": [], "mismatches": []})}
        return JSONResponse(payload)

    return auth
