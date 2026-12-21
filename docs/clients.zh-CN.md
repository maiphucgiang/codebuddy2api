# 客户端配置

[首页](../README.zh-CN.md) · [English](clients.md)

请先在 [WebUI](webui.zh-CN.md) 添加账号，并在「密钥管理」创建客户端密钥。下文将 `YOUR_GATEWAY_API_KEY` 替换为该推理密钥，`MODEL_ID` 替换为对外模型 ID，并按部署调整地址与端口。

## 通用设置

| 协议 | Base URL |
|------|----------|
| OpenAI Chat / Responses | `http://127.0.0.1:8787/v1` |
| Anthropic Messages | `http://127.0.0.1:8787` |

国内/国际、CLI/WorkBuddy 账号共用这些地址；后端自动选路，无需 `/cn` 或 `/intl` 前缀。客户端使用「密钥管理」创建的推理密钥或外部管理密钥，不能使用 WebUI 管理 Cookie。

列出可用模型：

```bash
curl http://127.0.0.1:8787/v1/models \
  -H 'Authorization: Bearer YOUR_GATEWAY_API_KEY'
```

使用响应中或 WebUI 里的 ID；各账号支持的模型不一定相同。可在界面中配置对外别名。Anthropic 模型名不会被自动猜测或映射。

## API key 与授权

普通密钥支持命名、再次查看、复制、轮换、启停，以及有效期、IP/CIDR 白名单、每分钟请求数和上游模型 ID 限制。管理密钥不受限制，只在创建或轮换时显示一次，库中仅保存哈希。外部管理密钥在界面中只读。所有密钥都只能调用 `/v1/*`，不能访问 `/admin/*`；普通密钥不能读取 `/v1/dashboard/billing/*`，管理密钥和显式匿名部署可以。

| 状态 / 错误码 | 含义 |
|---------------|------|
| 401 `api_key_required` / `invalid_api_key` | 未提供密钥、密钥未知，或数据库管理密钥已被外部密钥覆盖 |
| 401 `api_key_disabled` / `api_key_expired` | 密钥已停用或过期 |
| 403 `ip_not_allowed` / `model_not_allowed` | 客户端 IP 或解析后的上游模型不在密钥允许范围内 |
| 403 `admin_key_required` | 普通密钥尝试读取账号池 billing |
| 429 `rpm_exceeded` | 超过密钥的 60 秒滑动窗口限制；按 `Retry-After` 等待 |

OpenAI 响应使用 `error.type` 和 `error.code`；Anthropic 使用 `authentication_error`、`permission_error` 或 `rate_limit_error`。没有任何密钥且 `OPEN_NOAUTH=false` 时返回 `api_key_required`；显式开启匿名模式后，缺失或占位 token 都会放行，同时开放 billing。

## 客户端版本

身份头使用仓库根目录跟踪的 `client_versions.json`。其中包含四个独立画像：`cn-cli` 与 `intl-cli` 使用 `cli_version`，`cn-work` 与 `intl-work` 使用 `client_version` 和 `cli_version`。版本号必须是纯数字点分字符串（如 `2.191.1`），预发布或非数字段会被拒绝。数据目录中的本地覆盖文件（`auth/client_versions.local.json`，Docker 中为 `/data/auth/client_versions.local.json`）可以只包含部分客户端或字段，在跨进程锁（`.client-version-override.lock`）下原子写入，并在版本更新与重启后保留；读取和写入时会检测磁盘变化，修复或删除坏文件后无需重启即可恢复；手动保存与同步都不会修改仓库内的跟踪文件。

WebUI「系统设置 → 客户端版本」标签页与 `GET /admin/client-versions` 会把每个画像与 `https://raw.githubusercontent.com/maiphucgiang/codebuddy2api/main/client_versions.json` 比较，来源在启动后、每 6 小时及手动检查时获取。配置了 `update_mirror`（包括选中的自定义镜像）时，检查优先请求镜像前缀，失败再回退直连。版本字段按数字比较：远端字段更新时设置 `update_available`（用于徽标和提醒），远端较旧或发生变化时标记为 `different`。点击「同步」会重新获取最新 main 配置，只把该画像写入本地覆盖，把匹配账号标记为目录待刷新并重新排队，请求头、User-Agent 与目录缓存键立即生效，无需重启。每个画像也可以在同一标签页或通过 `POST /admin/client-versions/update`（`{"client": "cn-cli", "values": {"cli_version": "2.192.0"}}`）手动保存：须填写该画像的全部字段并沿用纯数字点分版本校验，只把该画像写入本地覆盖，匹配账号刷新目录，保存值立即生效，不请求 GitHub，也不清空上次远端快照；坏覆盖文件会以 422 错误拒绝手动保存，修复或删除后恢复。独立运行 `converter.py login` 时会先加载数据目录中的本地覆盖，使 OAuth 的 CLI User-Agent 跟随已同步版本。接口：`GET /admin/client-versions`、`POST /admin/client-versions/check`、`POST /admin/client-versions/sync`（`{"client": "cn-cli"}`）、`POST /admin/client-versions/update`（`{"client": "cn-cli", "values": {"cli_version": "2.192.0"}}`）。

## Codex CLI

将以下内容合并进 `~/.codex/config.toml`，不要覆盖已有配置。可直接复制的版本见 [`examples/codex-codebuddy.example.toml`](../examples/codex-codebuddy.example.toml)：

```toml
[model_providers.workbuddy]
name = "WorkBuddy (via local converter)"
base_url = "http://127.0.0.1:8787/v1"
wire_api = "responses"
env_key = "CODEBUDDY2API_KEY"

[profiles.workbuddy]
model = "MODEL_ID"
model_provider = "workbuddy"
```

```bash
export CODEBUDDY2API_KEY='YOUR_GATEWAY_API_KEY'
codex --profile workbuddy "your task"
```

Codex 使用 `/v1/responses`。运行时上下文与真实指令分开处理；请求超限返回 HTTP 413，而不会静默截断最新的用户请求。

## Responses 投影

Responses 投影是服务端设置，客户端地址保持不变。默认使用 balanced；如需完全关闭 Responses 投影可设 passthrough。生成内容与工具内容的裁剪上限见 [Responses 投影](advanced.zh-CN.md#responses-投影)。

## Claude Code / CC Switch

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
export ANTHROPIC_AUTH_TOKEN='YOUR_GATEWAY_API_KEY'
export ANTHROPIC_MODEL='MODEL_ID'
claude
```

- Claude Code、Anthropic SDK 与 CC Switch 的 Anthropic 提供方使用不含 `/v1/messages` 的 Base URL；SDK 会自行追加路径。只有明确要求完整端点的客户端才应包含 `/v1/messages`。
- `POST /v1/messages` 会转换为上游 Chat Completions，保留原生工具调用与推理内容。
- `--desensitize` 控制 WorkBuddy 固定 CLI 模板的适配，默认关闭，已发布镜像中启用。保留更完整指令等选项见[进阶参考](advanced.zh-CN.md)。

## 其他 OpenAI 兼容客户端

Cherry Studio、ZCode、LobeChat、NextChat、Open WebUI 或自研 SDK 客户端，统一使用上面的 Base URL、API key 与模型 ID。

生成端点为 `POST /v1/chat/completions`、`POST /v1/responses` 与 `POST /v1/messages`。需要完整 JSON 时显式设 `stream: false`，需要 SSE 时设 `stream: true`。

流式策略是服务端设置，不是客户端请求字段。默认 `compatible` 保持 Responses 及带工具 Chat/Messages 的聚合行为；`realtime` 让三个协议都增量发送。两种模式的非流式请求均为经过校验的 JSON。配置、部分输出错误及不再自动重生成工具参数等限制见[流式模式](advanced.zh-CN.md#流式模式)。

## 向量嵌入

`POST /v1/embeddings` 通过 `/codebase/openai/v1/embeddings` 提供 `baai/bge-m3` 和 `Qwen/Qwen3-Embedding-0.6B`。支持文本、文本数组和 token ID 数组，返回 1024 维 `float` 或 `base64` 向量。`baai/bge-m3` 对应上游 `model2`；仅在 codebase 路由不存在或连接失败时回退 `/v2/embeddings` 的 `bge-m3`，Qwen 无付费回退。

codebase 的 usage 实测可能恒为 0，但这不构成免费保证。仅选择已启用且有余额的国内账号，共用别名、启停和绑定规则；每账号允许 16 路并发，超时与 5xx 不切换端点。

```bash
curl http://127.0.0.1:8787/v1/embeddings \
  -H "Authorization: Bearer YOUR_GATEWAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"baai/bge-m3","input":["第一段文本","第二段文本"],"encoding_format":"float"}'
```

## 重排序

`POST /v1/rerank` 将固定的 codebase 重排序服务暴露为 `reranker`。请求包含 `query`、1–100 个字符串 `documents`，可选 `top_n` 和 `return_documents`；结果只含排序后的索引及可选原文，不含相关度分数。上游会把每篇文档截断到约 600 字符。真实权重未公开，`bge-reranker-v2-m3` 和 `Qwen3-Reranker` 仅为未证实候选。

```bash
curl http://127.0.0.1:8787/v1/rerank \
  -H "Authorization: Bearer YOUR_GATEWAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"reranker","query":"法国首都","documents":["柏林","巴黎"],"top_n":1}'
```

## 联网搜索与抓取

搜索与抓取端点，上游为 agenttool 的 `/v1/search` 与 `/v1/webfetch`：不调用模型，不产生 token 计费。

| 客户端 | 配置 |
|--------|------|
| MCP 客户端（Claude Code、Codex CLI 等） | Streamable-HTTP 服务器 `http://127.0.0.1:8787/v1/mcp`，暴露 `web_search` 与 `web_fetch` 工具 |
| REST 客户端 | `POST /v1/search`，请求体 `{"query": "...", "max_results": 5}`；`POST /v1/fetch`，请求体 `{"url": "...", "prompt": "...", "max_length": 20000}` |

```bash
claude mcp add --transport http web-search http://127.0.0.1:8787/v1/mcp \
  --header "Authorization: Bearer YOUR_API_KEY"
codex mcp add web-search --url http://127.0.0.1:8787/v1/mcp --bearer-token-env-var CODEBUDDY2API_KEY

curl http://127.0.0.1:8787/v1/search -H "Authorization: Bearer YOUR_API_KEY" \
  -d '{"query": "rust edition guide", "max_results": 5}'

curl http://127.0.0.1:8787/v1/fetch -H "Authorization: Bearer YOUR_API_KEY" \
  -d '{"url": "https://example.com/guide", "prompt": "summarize"}'
```

- 与其他 `/v1` 端点使用同一个 API key。
- `POST /v1/search` 校验 `query` 与 `max_results`（1–10），上游结果条目原样返回：`{"object": "search.results", "query", "total_results", "results": [{title, url, snippet, ...}]}`。
- `POST /v1/fetch` 校验 `url`（http/https）及可选的 `prompt`、`max_length`（1–100000）；由上游抓取页面并整理为 markdown：`{"object": "fetch.result", "url", "title", "content", ...}`。指向内网的 URL（`localhost`、私有、链路本地等非公网 IP 地址，以及 `.local`／`.internal` 主机名）会在发起上游请求前被拒绝，REST 端点返回 400，MCP `web_fetch` 工具与网关执行的 `web_fetch` 服务端工具同样适用。该检查只看字面主机名，不检测仅经 DNS 解析到内网地址的域名。
- 在推理请求里声明服务端联网工具——Anthropic 的 `web_search_*`／`web_fetch_*` 类型或 OpenAI 的 `web_search`／`web_search_options`——网关会改为在 agenttool 端点自行执行，并返回协议原生块（`server_tool_use` + `web_search_tool_result`／`web_fetch_tool_result`，或 `web_search_call`）。每次工具执行多产生一轮计费的模型往返；支持 `max_uses`、域名过滤与 `search_context_size`，`user_location` 忽略。
- 搜索结果不会在多轮对话中丢失：模型能看到每条结果的标题、链接与摘要；输出的 `web_search_result` 块把摘要放进网关自有的 `encrypted_content` 值（前缀 `cb2api:`），`web_search_call` 项则带 `action.sources`。客户端把这些项回传（`server_tool_use`、`web_search_tool_result`、`web_fetch_tool_result`、`web_search_call`）时，网关会以普通文本上下文（而非工具调用）还原给模型；其他 `encrypted_content`（例如 Anthropic 的真实密文）会被忽略。带日期的 OpenAI 类型（如 `web_search_preview_2025_03_11`、`web_search_2025_08_26`）与不带日期的写法同样生效。
- 网关执行的工具不会产生独立的审计记录：每次执行在触发它的请求中记为一条 `server_tool` 尝试（`model` 为 `web-search`／`web-fetch`，含结果、错误码、profile、凭证、尝试次数与耗时），该请求仍保留自己的模型、profile 与结果；其用量为所有上游轮次之和。
- 网关按请求选号，并按网关 failover 配置做一次换号重试；上游确定性拒绝原样返回。

## 媒体生成

图片请求按模型选路：能力模型使用 Miora 能力任务接口（`/miora/v1/*`），旧模型沿用 `/v2/images/*`；视频对旧模型使用 `/v2/videos/*`，对能力清单声明的模型使用 Miora 能力任务接口。每次请求按上游积分计费。

Miora 图片上传和取消请求的超时分别为 60 秒和 10 秒，视频分别为 120 秒和 30 秒。两者的任务提交超时均为 60 秒。

- 能力发现成功时按账号/产品缓存 60 秒；能力视频发现的失败结果负缓存 20 秒，图片能力瞬时失败短退避 15 秒；401/403 与账号限制类失败不进入缓存，命中退避时也不重复记录账号健康状态。能力视频模型通过上游 `GET /miora/v1/capabilities` 并发动态发现，即使 `/v3/config` 目录没有列出，也会出现在 `/v1/models` 和 WebUI「模型路由」；模型列表与旧静态模型路径使用更短的有界等待，能力接口不可用时不会长时间阻塞。`minimax-video-h3` 等旧静态模型在能力清单未声明时继续走 `/v2/videos/*`；旧静态模型的能力查询失败不影响旧路径。
- `POST /v1/images/generations`：`{"prompt", "model?", "size?", "resolution?", "aspect_ratio?", "background?", "n?"（≤4）, "quality?", "output_format?", "footnote?", "response_format?"}` → `{"created", "data": [{url | b64_json, revised_prompt?}], "usage"?}`。prompt 原样下发，支持多行（≤32000 字符）；旧 gemini 族忽略 `n` 与 `quality`，与官方 CLI 一致。旧模型沿用 `/v2/images/*` 的请求格式与 `1024x1024` 默认尺寸。能力模型按能力元数据规范化 `size`（去除首尾空白并支持 `x`/`X`/`×`/`*` 分隔）、`resolution`（大小写不敏感及等价档位匹配，如 `2k` 归一为 `2K`）与 `aspect_ratio`（支持 `16/9`、`16：9`、`16x9`、`16×9`、`16*9` 等常见分隔并约分后匹配能力值），不支持的值返回 400；省略全部尺寸字段时使用模型默认值（国内 `hy-image-3.5` 默认 `2K` 2048x2048）。`size` 不能与 `resolution` 或 `aspect_ratio` 同时指定（返回 400）；`quality` 原样透传；`background` 仅接受 `transparent`；`output_format` 支持 `png`、`jpeg`、`jpg`、`webp`；`footnote` 支持不超过 32 字符的字符串或布尔值（布尔值归一为 `"true"`/`"false"`），并要求模型能力声明 `supportsWatermark`（否则返回 400 `模型 X 不支持水印控制参数 footnote`）。能力任务按模型声明的 `maxN` 限制 `n`（未声明时为 1），`n>1` 随任务 `params` 传给上游；`input_fidelity` 及其他未知字段返回 400。
- `POST /v1/images/edits`：OpenAI 风格 JSON：`{"prompt", "images": [{"image_url": "https://… | data:…"}], "model?", "size?", "resolution?", "aspect_ratio?", "background?", "input_fidelity?"}`；不支持 multipart。旧模型保留最多 4 张参考图和 `input_fidelity`。能力模型的参考图 URL 下载先解析域名且解析失败直接拒绝，拒绝非公网、多播与保留地址，每次重定向逐跳固定到已解析 IP，所有跳共享同一个下载超时。能力模型逐张上传参考图（`PNG`/`JPEG`/`WebP`，受模型大小上限约束，默认 20 MiB），提交时以 `[{"file_key": "…"}]` 对象数组传递 `references`，并执行模型参考图数量范围（例如 `hy-image-3.5` 5 张、`hy-image-3.5-preview` 10 张、`hy-image-3.5-f` 20 张）。图片引用（含视频 `image_url`）最长 20 MiB 文本，可直接传 `data:` URI。
- `POST /v1/images/merge-layers`：`{"width", "height", "background?", "layers": [{"image", "bbox", "z_index?", "rotation?", "flip_h?", "flip_v?", "opacity?"}], "response_format?"}` → `{"created", "data": [...], "usage"?}`。`width`、`height` 为 1–8192 的整数，`background` 不超过 64 字符，`layers` 为 1–32 项且每项包含 4 个整数的 `bbox`；未知字段或类型错误返回 400。每层的图片 URL 或 `data:` URI 经固定 IP 的 SSRF 安全参考图下载/解码后上传到 `/miora/v1/uploads`；网关带 `Idempotency-Key` 提交一个 `image.merge_layers` 任务（免费，仅当 `usage.credit` 有限且非负时返回），并按能力图片任务方式轮询。`response_format=url` 像图片一样保存并返回链接，`b64_json` 不落盘；未配置 `media_public_base_url` 时返回 `b64_json`。
- 图片能力模型通过 `GET /miora/v1/capabilities` 发现，并有静态回退元数据：`hy-image-3.5`、`hy-image-3.5-preview`、`hy-image-3.5-f`、`hy-image-3.5-official`、`minimax-image-h3`、`minimax-image-h3-highspeed`、`kling-image-v4`、`seedream-image-v5.5`、`seedream-5.0-pro`、`nano-banana-3`、`nano-banana-2.1`、`midjourney-v7`、`midjourney-v8.1`、`midjourney-v8.2`。静态旧图片模型继续直接使用 `/v2/images/*`；`hy-image-3.5` 与动态目录模型先尝试能力发现，能力获取失败或能力目录未列出时回退 `/v2/images/*`，回退时显式传 `resolution`、`aspect_ratio` 或 `background` 返回 400。仅能通过能力目录提供的新模型（`hy-image-3.5-preview`、`hy-image-3.5-f`、`hy-image-3.5-official` 以及其他非旧静态能力模型）在上述情况返回明确的上游/服务错误。
- `POST /v1/videos`：`{"prompt?", "image_url?", "first_frame?", "last_frame?", "reference_images?", "reference_videos?", "reference_audios?", "audio?", "enable_audio?", "seconds?"（整数或数字字符串）, "resolution?", "aspect_ratio?", "model?"}` → `{"id", "object": "video", "status": "queued", …}`；用 `GET /v1/videos/{id}` 轮询，`GET /v1/videos/{id}/content` 获取完成的视频。
- 能力模型下，`image_url` 映射为首帧。`first_frame`/`last_frame` 走首尾帧模式，`reference_images`/`reference_videos`/`reference_audios` 走参考模式，两者不能混用，`last_frame` 必须同时提供首帧。参考素材接受 `http(s)` 地址或 base64 `data:` URI，图片支持 `png`/`jpg`/`jpeg`/`webp`，视频支持 `mp4`/`mov`，音频支持 `mp3`/`wav`；远程下载会单次解析、DNS 失败关闭拒绝、拒绝非公网地址并按每一跳重定向固定已验证 IP，且受模型能力限制。`prompt`、`seconds`、`resolution`、`aspect_ratio`、`audio`（或 `enable_audio`）、数量、格式与字节上限都按模型声明的能力校验；省略的字段交给上游默认值。参考素材先经 `/miora/v1/uploads` 上传（未复用时会按签名 PUT），再带 `Idempotency-Key` 向 `/miora/v1/tasks` 提交一个任务。可能已被接受的任务提交（超时、5xx 或响应解析失败）绝不重放；只有提交前的确定性失败和明确的 401/403/429 拒绝沿用换号重试规则。
- 能力图片任务提交携带 `Idempotency-Key`，按 `next_poll_after_ms` 轮询（间隔限定在 0.5–10 秒），总超时 600 秒（超时或中止时尽力取消任务）；429/5xx 瞬时轮询失败有界重试后再取消；`failed`、`cancelled` 与过期资源直接报错且不重新生成；资源下载上限 32 MiB；仅当 `billing.actual_credit` 为有限非负数时返回 `usage.credit`。
- 图片默认保存到本地。未配置资源访问地址（`media_public_base_url`，WebUI「媒体生成」页）时返回 `b64_json`，不生成公开链接；显式 `response_format=b64_json` 则不保存图片。视频始终落盘。配置地址后可返回 `url` 和视频链接；资源经 `/v1/media/{images|videos}/{id}` 公开读取，带不可变缓存头。
- 默认模型按族固定：文生图与图生图均为 `hy-image-3.5`，视频为 `minimax-video-h3`。能力模型统一进入 `/v1/models` 和 WebUI「模型路由」，共用别名、启停与绑定规则；媒体模型打到聊天端点会被拒绝并指引到本节。
- 普通密钥只能轮询和获取自己创建的视频任务，其他密钥的任务 ID 与不存在一样返回 404。公开 `/v1/media/...` 地址依赖不可猜测的资源 ID，停用或删除创建密钥不会撤销资源，直到媒体 TTL 到期。
- 按请求选号，覆盖全部已实测验证的账号产品（`cn-cli`、`cn-work`、`intl-cli`、`intl-work`），每个账号使用自身固定站点地址，且余额为正。静态媒体模型即使不在账号目录中也由上游裁决权限；动态模型要求目录带对应媒体标签；能力视频模型由账号能力清单声明即可，不要求出现在 `/v3/config` 目录中，并按模型能力校验请求的模式与输入。能力图片模型还要求能力目录声明支持所请求的工具（`text_to_image` 或 `edit_image`）。语音接口与图层合并沿用同样的账号健康、余额与路由策略，但不要求模型目录归属校验。被明确拒绝（401/403/429）时可按 failover 配置在允许范围内换号重试一次，但能力任务一旦可能已被接受（传输错误、超时、5xx 或响应无法解析）绝不重放；仅提交前建连失败和明确的 401/403/429 拒绝可以换号，并生成新的幂等键。上游限制码不会重放且会禁用对应账号（与聊天接口一致）。视频任务始终绑定提交账号查询；能力视频任务通过 `/miora/v1/tasks/batch-get` 查询，`succeeded` 映射为 `completed`，`failed`/`cancelled` 映射为 `failed`，有限且非负的 `billing.actual_credit` 作为 `usage.credit` 返回。
- 旧接口多张图片并发下载，部分失败时返回成功的条目；全部失败才返回 502 且不残留已落盘文件。能力图片任务模型按模型 `maxN` 上限生成多张图片。视频下载仅在签名失效（403/404/410）、类型被拒或超容量时永久失败，重复查询返回同一错误；其余失败（网络、超时、408/429/5xx、本地存储错误）任务保持进行中，进行中响应带 `message` 重试提示，下次查询重试。能力视频成品还受 512 MiB 上限约束；能力视频任务超过 `media_video_timeout_s`（默认 1200 秒，范围 60–86400，环境变量 `CODEBUDDY2API_MEDIA_VIDEO_TIMEOUT_S`）仍进行中时，会在绑定账号上取消并标记失败（临时失败重试一次，取消结果写入任务错误与日志）。

### 语音

- `POST /v1/audio/speech`：OpenAI 风格 JSON `{"model?", "input", "voice?", "response_format?", "speed?", "stream_format?"}` → 原始音频字节。`input` 为不超过 4096 字符的非空字符串，不允许无效 C0 控制字符；支持的模型都映射到 `hunyuan-tts-2.5`；OpenAI 内置音色名映射为默认音色，其余安全且不超过 64 字符的非空音色原样透传；`speed` 仅接受 `1`，`stream_format` 仅接受 `audio`；`response_format` 支持 `mp3`（默认）、`pcm`、`wav`（把 24 kHz 单声道原始 PCM 本地封装为 RIFF/WAVE），`opus`、`aac`、`flac` 及未知字段返回 400。网关对 `pcm`/`wav` 请求上游 `pcm`，对 `mp3` 请求上游 `mp3`，要求 SSE 流同时包含音频分片、`speech.audio.done` 与 `[DONE]`，解析失败返回 502；上游响应读取上限为语音 32 MiB、JSON 1 MiB，超限返回 502 `audio_response_too_large`。只有收到音频前的 401/403/429、路由拒绝或建连失败会换号重试；已经开始返回音频后绝不重放。
- `POST /v1/audio/transcriptions`：`multipart/form-data`，包含一个 `file`，可选 `model` 与 `response_format`（默认 `json`，或 `text`）→ `{"text"}` 或 `text/plain`。支持扩展名 `wav`、`mp3`、`m4a`、`flv`、`mp4`、`wma`、`3gp`、`amr`、`aac`、`opus`、`ogg`、`flac`（按文件名或 Content-Type 判断），上传上限 64 MiB（入站请求体上限为 multipart 表单额外预留 1 MiB，multipart 文件名截断到 200 字符并保留音频扩展名）；不支持的字段（`language`、`prompt`、`temperature`、`timestamp_granularities[]`、`stream` 等）以及 `verbose_json`、`srt`、`vtt` 等格式返回 400。不超过 24 MiB 的文件先尝试同步 `/agenttool/v1/asr`，鉴权、传输、5xx 与 `15053` 失败可换号重试，全部失败后回退异步 `wb-asr`；更大的文件直接走异步。异步流程通过已校验地址预签名并上传文件，只创建一个任务（可能已被接受后绝不重放），绑定提交账号每 4 秒轮询一次、最长 900 秒，仅在状态为 `pending`、`queued`、`processing`、`running`、`in_progress` 时继续轮询（遇到 HTTP 429 或业务码 `14003` 退避 6 秒），`failed`/`cancelled`/`canceled` 或任何空/未知状态（含 `error`、`expired`、`timeout`）立即返回 502，并在返回文本中逐行去掉行首的 `[m:ss.mmm,m:ss.mmm(,speaker)?]` 时间戳前缀。

## 值得了解的协议行为

- 先将 `developer` 转为 `system` 并置顶首条系统消息，再关联工具结果；不改动调用方原始载荷。
- Chat 兼容混入的 Anthropic `tool_use` / `tool_result` 历史，保留调用 ID、参数、结果图片与错误标记；普通 `thinking` 转为 `reasoning_content`，不混入正文，原生 Chat 字段保持不变。
- 字段冲突、工具结果无法关联、不支持的混合内容块及 `redacted_thinking` 在选路前返回 HTTP 400。需拆分的用户消息只能包含 `role`、`content`，且 `tool_result` 必须在普通文本/图片之前；Anthropic 思考签名不转发。
- Messages 的 `thinking` 块和 Responses 的可读 `reasoning` 项统一保留为 assistant `reasoning_content`，支持完整历史及工具续接；仅含加密状态的历史返回 HTTP 400。
- Chat 默认不补充省略的 `reasoning_effort`。开启 `chat_use_catalog_default_effort` 后，可使用实际路由模型声明的默认档；显式值（包括 `none` 和 `null`）保持不变。
- Messages 的 `thinking` / `output_config.effort` 与 Responses 的 `reasoning.effort` 会映射到上游思考控制；默认值和预算限制见[思考兼容](advanced.zh-CN.md#思考兼容)。
- 指定名称的函数选择会以 `required` 且仅含该函数的形式发往上游。Responses 按 `(namespace, name)` 精确匹配；未知或仅在历史中出现的选择返回 HTTP 400。
- Responses 分别保留当前与历史工具身份。Schema 清理仅移除 schema 位置的布尔 `encrypted` 标记，保留属性名、定义及字面数据。
- 命名空间工具（含嵌套和长名称）使用不超过 64 字符的合法 Chat 别名；Responses 输出与历史保留原命名空间和名称，普通工具名称保持不变。
- 错误按客户端协议各自的形态返回（OpenAI 的 `error` 对象与 Anthropic 的 `{"type":"error"}`），状态码保留。实时模式可能先送出有效增量，随后才遇到非法终端状态、断连或大小错误；合法截断/过滤仍保留协议原生区别。客户端不能仅凭 SSE 已开启就认定最终成功。
- Chat 的 `prompt_tokens`、Responses 的 `input_tokens` 和审计输入总数都包含缓存读写。Responses 只在上游报告时才在 `input_tokens_details` 中返回 `cached_tokens` 或 `cache_write_tokens`。Messages 的 `input_tokens` 不含缓存读写，未报告的缓存计数为 `null`。
- 托管工具请求按上游轮次合计输入、输出和缓存读写。对于同一条 Messages 流，每次用量更新只替换本帧报告的计数。
- `POST /v1/messages/count_tokens` 返回按字符估算的启发式结果，用于预算参考，不是精确计数。

完整的请求处理规则见[进阶参考](advanced.zh-CN.md#请求边界)。
