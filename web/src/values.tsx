import { metric, type RecordValue } from "./api";
import { t as translate, type MessageKey } from "./i18n";
import s from "./ui.module.scss";

const labels: Record<string, string> = {
  id: "标识",
  name: "名称",
  filename: "文件名",
  uid: "账号 ID",
  nickname: "昵称",
  account_key: "账号指纹",
  public_id: "对外 ID",
  upstream_id: "上游 ID",
  model: "模型",
  public_model: "对外模型",
  upstream_model: "上游模型",
  profile: "产品",
  site: "区域",
  region: "区域",
  credential: "凭证",
  credential_ids: "绑定账号",
  bindings: "绑定模型",
  enabled: "启用状态",
  routing_enabled: "参与模型调度",
  auto_checkin: "自动签到",
  auto_travel: "自动旅行",
  travel_supported: "支持旅行",
  auto_daily_chat: "自动活跃打卡",
  daily_chat_supported: "支持活跃打卡",
  daily_chat: "每日活跃打卡",
  trial_supported: "支持体验积分领取",
  trial: "一次性体验积分",
  can_claim: "可手动申请",
  retry_at: "最早重试时间",
  buddy_consent_accepted: "首领同意已保存",
  buddy_task_chat_sent: "新手对话已尝试",
  buddy_task_completed: "官方新手任务已完成",
  conversation_id: "新手会话 ID",
  buddy_claimed: "猫猫已领取",
  agreement_accepted: "协议已确认",
  consent_source: "授权来源",
  agreement_revision: "协议版本",
  auto_accept_buddy: "首次领猫预授权",
  buddy_blocked: "领猫前置条件阻塞",
  travel: "旅行状态",
  checkin: "签到状态",
  last_success: "上次成功状态",
  state: "阶段",
  phase: "操作阶段",
  error_kind: "失败类型",
  http_status: "上游 HTTP 状态",
  stale: "状态待核验",
  at: "记录时间",
  claimed: "本次已领取",
  departed: "本次已派出",
  departure_pending: "派遣记录待核验",
  claim_pending: "奖励领取待核验",
  claimed_credit: "本次领取积分",
  reward_credit: "旅行奖励积分",
  location_id: "地点编号",
  location_name: "旅行地点",
  arrive_at: "预计到达",
  server_now: "上游时间",
  daily_limit_reached: "今日派遣已达上限",
  available: "可用状态",
  available_credentials: "可用账号数",
  health: "健康状态",
  status: "状态",
  status_code: "HTTP 状态",
  outcome: "结果",
  error: "错误",
  error_code: "错误代码",
  last_error_code: "最近错误",
  last_error: "最近异常",
  reason: "原因",
  code: "代码",
  message: "说明",
  kind: "类型",
  action: "操作",
  level: "级别",
  started_at: "开始时间",
  finished_at: "结束时间",
  fetched_at: "同步时间",
  updated_at: "更新时间",
  created_at: "创建时间",
  mime: "MIME 类型",
  sha256: "SHA-256",
  generated_at: "生成时间",
  last_failure_at: "最近失败",
  token_expires_at: "令牌到期",
  expires_at: "到期时间",
  expiresAt: "到期时间",
  soonest_expiry: "最近到期",
  lastRefreshTime: "最近刷新",
  fail_until: "熔断截止",
  cooldown_until: "冷却截止",
  until: "截止时间",
  token_expired: "令牌已过期",
  cooldowns: "模型冷却",
  cooldown_remaining: "剩余冷却秒数",
  remaining_seconds: "剩余秒数",
  sync_pending: "等待同步",
  catalog_ready: "目录已就绪",
  partial: "数据不完整",
  stale_accounts: "待更新账号",
  candidates: "可用账号",
  excluded: "不可用账号",
  requests: "请求数",
  success: "成功",
  cancelled: "已取消",
  duration_ms: "耗时",
  protocol: "协议",
  request_id: "请求 ID",
  upstream_request_id: "上游请求 ID",
  attempt: "尝试序号",
  max_attempts: "尝试预算",
  retry_after: "重试等待秒数",
  input_tokens: "输入 Token",
  output_tokens: "输出 Token",
  total_tokens: "总 Token",
  reasoning_tokens: "思考 Token",
  cache_read_tokens: "缓存读取 Token",
  cache_creation_tokens: "缓存写入 Token",
  credit: "已知消耗 Credit",
  credits: "官方额度",
  remaining: "剩余额度",
  used: "已用额度",
  segments: "额度分段",
  total: "总额",
  count: "数量",
  credits_by_profile: "产品倍率",
  detail: "详情",
  diagnostics: "诊断",
  request_preview: "请求预览",
  response_preview: "响应预览",
  logical_bytes: "明细占用",
  db_bytes: "数据库大小",
  wal_bytes: "WAL 大小",
  shm_bytes: "SHM 大小",
  max_bytes: "明细容量上限",
  retention_days: "明细保留天数",
  request_count: "请求明细数",
  event_count: "事件明细数",
  ingest_count: "防重记录数",
  pending_cleanup: "等待清理",
  pending_archive: "等待归档",
  file_exists: "归档文件存在",
  preview_limit: "诊断预览上限",
  schema_version: "存储版本",
  epoch: "统计代次",
  degraded: "存储降级",
  client_ip: "客户端 IP",
  user_agent: "客户端 UA",
  failure_count: "失败次数",
  dropped_records: "未写入记录数",
  recent_failures: "近期失败次数",
  transient_contention: "近期锁竞争次数",
  transient_count: "锁竞争累计次数",
  closed: "存储已关闭",
  budget_scope: "容量统计范围",
  fault_counter_scope: "故障计数范围",
  automatic_vacuum: "自动压缩",
  lock_timeout_ms: "SQLite 文件锁等待上限",
  sql_deadline_ms: "SQL 执行上限",
  write_queue_wait_timeout_seconds: "写队列等待预算（秒）",
  dropped: "省略条数",
};
const profiles: Record<string, string> = {
  "cn-cli": "大陆 · CodeBuddy",
  "cn-work": "大陆 · WorkBuddy",
  "intl-cli": "国际 · CodeBuddy",
  "intl-work": "国际 · WorkBuddy",
  cn: "中国大陆",
  intl: "国际",
};
const statuses: Record<string, string> = {
  ready: "就绪",
  disabled: "人工停用",
  auto_disabled: "自动禁用",
  restricted: "被官方限制",
  error: "失败",
  success: "成功",
  cancelled: "已取消",
  warning: "警告",
  circuit_open: "认证熔断",
  expired: "已过期",
  completed: "已完成",
  pending: "等待中",
  details_logical_bytes: "请求与事件明细",
  process_lifetime: "本次运行期间",
  request: "推理请求",
  runtime: "运行事件",
  admin: "管理操作",
};
const travelStates: Record<string, string> = {
  idle: "空闲",
  traveling: "旅行中",
  arrived: "已到达",
  unknown: "未知",
  unavailable: "不可用",
};
const travelPhases: Record<string, string> = {
  status: "状态查询",
  claim: "领取",
  after_claim: "领取后核验",
  config: "地点配置",
  depart: "派遣",
  after_depart: "派遣后核验",
  buddy_consent: "保存首领同意",
  task_accept: "接取官方新手任务",
  task_chat: "执行新手对话",
  task_completed: "官方任务已完成",
  task_failed: "新手任务结果未确认",
  buddy_task_accept: "接取官方新手任务",
  buddy_task_chat: "执行新手对话",
  buddy_task_verify: "核验官方任务完成状态",
  buddy_info: "猫猫状态",
  buddy_list: "已领取猫猫",
  buddy_tasks: "首领资格",
  buddy_agreement: "协议状态",
  buddy_agree: "协议确认",
  buddy_first: "首次领猫",
  buddy_verify: "领猫后核验",
};
const travelErrors: Record<string, string> = {
  http: "上游 HTTP 错误",
  business: "上游业务拒绝",
  protocol: "响应格式异常",
  timeout: "请求超时",
  network: "网络失败",
  storage: "状态记录不可用",
};
const times = new Set([
  "at",
  "arrive_at",
  "server_now",
  "started_at",
  "retry_at",
  "finished_at",
  "fetched_at",
  "updated_at",
  "created_at",
  "generated_at",
  "last_failure_at",
  "token_expires_at",
  "expires_at",
  "expiresAt",
  "soonest_expiry",
  "lastRefreshTime",
  "fail_until",
  "cooldown_until",
  "until",
]);
const ownLabel = <V extends string>(map: Record<string, V>, key: string): V | undefined =>
  Object.hasOwn(map, key) ? map[key] : undefined;
export function profileLabel(value: string) {
  return ownLabel(profiles, value) ?? value;
}
const eventKinds: Record<string, MessageKey> = {
  runtime: "logs.kind.runtime",
  admin: "logs.kind.admin",
  credit: "logs.kind.credit",
};
const eventActions: Record<string, MessageKey> = {
  credits: "logs.action.credits",
  cred: "logs.action.cred",
  models: "logs.action.models",
  usage: "logs.action.usage",
  checkin: "logs.action.checkin",
  dailychat: "logs.action.dailychat",
  buddy: "logs.action.buddy",
  "buddy.attention_required": "logs.action.buddy_attention",
  "buddy.consent": "logs.action.buddy_consent",
  "buddy.agreement": "logs.action.buddy_agreement",
  "buddy.departure": "logs.action.buddy_departure",
  "buddy.departure_requested": "logs.action.buddy_departure_requested",
  "buddy.first": "logs.action.buddy_first",
  "buddy.task_accept": "logs.action.buddy_task_accept",
  "buddy.task_chat": "logs.action.buddy_task_chat",
  "buddy.task_completed": "logs.action.buddy_task_completed",
  "buddy.authorization_used": "logs.action.buddy_authorization_used",
  "credential.sync": "logs.action.credential_sync",
  "credential.travel": "logs.action.credential_travel",
  "credential.travel-status": "logs.action.credential_travel_status",
  "credential.refresh": "logs.action.credential_refresh",
  "credential.checkin": "logs.action.credential_checkin",
  "credential.daily-chat": "logs.action.credential_daily_chat",
  "credential.auto_daily_chat": "logs.action.credential_auto_daily_chat",
  "credential.routing_enabled": "logs.action.credential_routing",
  "credential.auto_checkin": "logs.action.credential_auto_checkin",
  "credential.auto_travel": "logs.action.credential_auto_travel",
  "credential.auto_growth": "logs.action.credential_auto_growth",
  "growth.result": "logs.action.growth_result",
  "credential.growth_auto": "logs.action.credential_growth_auto",
  "credential.growth_batch": "logs.action.credential_growth_batch",
  "credential.growth_auto_all": "logs.action.credential_growth_auto_all",
  "credential.trial": "logs.action.credential_trial",
  "credential.enabled": "logs.action.credential_enabled",
  "credential.reset-cooldown": "logs.action.credential_reset_cooldown",
  "oauth.saved": "logs.action.oauth_saved",
  "settings.updated": "logs.action.settings_updated",
  "model.created": "logs.action.model_created",
  "model.updated": "logs.action.model_updated",
  "model.deleted": "logs.action.model_deleted",
  "model.bulk_enabled": "logs.action.model_bulk_enabled",
  "session.revoke_failed": "logs.action.session_revoke_failed",
  account_changed: "logs.action.account_changed",
  key_created: "logs.action.key_created",
  key_updated: "logs.action.key_updated",
  key_rotated: "logs.action.key_rotated",
  key_revealed: "logs.action.key_revealed",
  key_deleted: "logs.action.key_deleted",
  sessions_revoked: "logs.action.sessions_revoked",
  "credentials.uploaded": "logs.action.credentials_uploaded",
  "credentials.exported": "logs.action.credentials_exported",
  storage_archive: "logs.action.storage_archive",
  "storage.backup_created": "logs.action.storage_backup_created",
  "storage.backup_deleted": "logs.action.storage_backup_deleted",
  "update.started": "logs.action.update_started",
  "update.installed": "logs.action.update_installed",
  "update.failed": "logs.action.update_failed",
  "client_versions.synced": "logs.action.client_versions_synced",
  "client_versions.updated": "logs.action.client_versions_updated",
  "buddy.departure_failed": "logs.action.buddy_departure_failed",
  "buddy.failed": "logs.action.buddy_failed",
  "buddy.reconciled": "logs.action.buddy_reconciled",
  "buddy.task_failed": "logs.action.buddy_task_failed",
  "config.notice_dismissed": "logs.action.config_notice_dismissed",
  "credentials.refresh_imported": "logs.action.credentials_refresh_imported",
  housekeeper: "logs.action.housekeeper",
  "model.rate_probe": "logs.action.model_rate_probe",
  "models.rate_probe": "logs.action.models_rate_probe",
  "models.scan": "logs.action.models_scan",
  trial: "logs.action.trial",
  "media.asset_deleted": "logs.action.media_asset_deleted",
  "media.task_refreshed": "logs.action.media_task_refreshed",
  "credit.income": "logs.action.credit_income",
  "credit.consume": "logs.action.credit_consume",
  "credit.expire": "logs.action.credit_expire",
  "credit.adjust": "logs.action.credit_adjust",
};
export function eventActionLabel(action: unknown) {
  return typeof action === "string" ? ownLabel(eventActions, action) : undefined;
}
export function eventKindLabel(kind: unknown) {
  return typeof kind === "string" ? ownLabel(eventKinds, kind) : undefined;
}
export function bytes(value: number) {
  if (value < 1024) return `${metric(value)} B`;
  if (value < 1048576) return `${(value / 1024).toFixed(1)} KiB`;
  if (value < 1073741824) return `${(value / 1048576).toFixed(1)} MiB`;
  return `${(value / 1073741824).toFixed(2)} GiB`;
}
// Model names the gateway reports for its own web tools, e.g. on /v1/search records.
const webToolKeys: Record<string, MessageKey> = {
  "web-search": "val.tool.web_search",
  "web-fetch": "val.tool.web_fetch",
};
export function webToolLabel(model: unknown) {
  return typeof model === "string" ? ownLabel(webToolKeys, model) : undefined;
}
const valueKeys: Record<string, MessageKey> = {
  ...webToolKeys,
  success: "val.success",
  error: "val.error",
  cancelled: "val.cancelled",
  invalid_request_error: "val.e.invalid_request",
  upstream_error: "val.e.upstream",
  upstream_timeout: "val.e.upstream_timeout",
  incomplete_stream: "val.e.incomplete_stream",
  incomplete_response: "val.e.incomplete_response",
  application_error: "val.e.application",
  content_filter: "val.e.content_filter",
  model_disabled: "val.e.model_disabled",
  sse_error: "val.e.sse",
  compatible: "val.mode.compatible",
  realtime: "val.mode.realtime",
  mixed: "val.usage.mixed",
  wire_sse: "val.usage.wire_sse",
  upstream_hook: "val.usage.upstream_hook",
  shared: "val.catalog.shared",
  direct: "val.catalog.direct",
  cooldown: "val.code.cooldown",
  failure: "val.code.failure",
  updated: "val.code.updated",
  route: "val.stage.route",
  send: "val.stage.send",
  collect: "val.stage.collect",
  refresh: "val.stage.refresh",
  server_tool: "val.stage.server_tool",
  attempts_truncated: "val.stage.attempts_truncated",
  info: "val.level.info",
  rate_probe: "val.protocol.rate_probe",
};

export function DataValue({
  value,
  name = "",
  depth = 0,
}: {
  value: unknown;
  name?: string;
  depth?: number;
}) {
  if (value === null || value === undefined) return <span className={s.valueMuted}>—</span>;
  if (typeof value === "string" && Object.hasOwn(valueKeys, value)) {
    return (
      <span className={s.valueMuted} title={value}>
        {translate(valueKeys[value] as string)}
      </span>
    );
  }
  if (typeof value === "boolean") {
    const warning = ["partial", "degraded", "token_expired", "closed"].includes(name);
    return (
      <span className={`${s.badge} ${value ? (warning ? s.warn : s.good) : s.neutral}`}>
        {name === "enabled" ? (value ? "已启用" : "已停用") : value ? "是" : "否"}
      </span>
    );
  }
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return <span className={s.valueMuted}>—</span>;
    if (times.has(name)) {
      if (value === 0) return <>未设置</>;
      const date = new Date(value > 1e11 ? value : value * 1000);
      return <>{Number.isNaN(date.valueOf()) ? "时间无效" : date.toLocaleString("zh-CN")}</>;
    }
    if (name.endsWith("_bytes")) return <>{bytes(value)}</>;
    if (name.endsWith("_ms")) return <>{metric(value)} ms</>;
    return <>{new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 8 }).format(value)}</>;
  }
  if (typeof value === "string") {
    if (["request_preview", "response_preview", "diagnostic_preview"].includes(name)) {
      let formatted = value;
      if (value.length <= 8192 && ["{", "["].includes(value.trimStart()[0] ?? "")) {
        try {
          formatted = JSON.stringify(JSON.parse(value), null, 2);
        } catch {
          /* Truncated previews remain readable text. */
        }
      }
      return (
        <details className={s.rawData}>
          <summary>查看原始诊断</summary>
          <pre>{formatted}</pre>
        </details>
      );
    }
    const label = ["profile", "site", "region"].includes(name)
      ? ownLabel(profiles, value)
      : ["health", "status", "outcome", "kind", "budget_scope", "fault_counter_scope"].includes(
            name,
          )
        ? ownLabel(statuses, value)
        : name === "phase" || name === "stage"
          ? ownLabel(travelPhases, value)
          : name === "error_kind"
            ? ownLabel(travelErrors, value)
            : name === "state"
              ? ownLabel(travelStates, value)
              : name === "consent_source"
                ? ownLabel({ manual: "手动确认", environment: "环境变量预授权" }, value)
                : undefined;
    return <span className={s.valueText}>{label ?? (value || "—")}</span>;
  }
  if (typeof value !== "object") return <span className={s.valueMuted}>未知</span>;
  if (depth >= 4)
    return (
      <details className={s.rawData}>
        <summary>查看深层诊断</summary>
        <pre>{JSON.stringify(value, null, 2)}</pre>
      </details>
    );
  if (Array.isArray(value)) {
    if (!value.length) return <span className={s.valueMuted}>无</span>;
    const simple = value.every((item) => item === null || typeof item !== "object");
    return (
      <div className={simple ? s.valueChips : s.valueList}>
        {value.map((item, i) => (
          <div className={simple ? s.valueChip : s.valueCard} key={i}>
            <DataValue value={item} depth={depth + 1} />
          </div>
        ))}
      </div>
    );
  }
  return <Fields data={value as RecordValue} depth={depth + 1} />;
}
export function Fields({ data, depth = 0 }: { data: RecordValue; depth?: number }) {
  return (
    <dl className={`${s.details} ${depth ? s.nestedDetails : ""}`}>
      {Object.entries(data).map(([key, value]) => (
        <div key={key}>
          <dt title={key}>{ownLabel(labels, key) ?? key.replaceAll("_", " ")}</dt>
          <dd>
            <DataValue value={value} name={key} depth={depth} />
          </dd>
        </div>
      ))}
    </dl>
  );
}
