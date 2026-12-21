# Client configuration

[Home](../README.md) · [简体中文](clients.zh-CN.md)

Add an account in the [WebUI](webui.md) and create a client key in **Keys**. Replace `YOUR_GATEWAY_API_KEY` with that inference key and `MODEL_ID` with a public model ID. Adjust addresses and ports for your deployment.

## Common settings

| Protocol | Base URL |
|----------|----------|
| OpenAI Chat / Responses | `http://127.0.0.1:8787/v1` |
| Anthropic Messages | `http://127.0.0.1:8787` |

Domestic/international and CLI/WorkBuddy accounts use the same URLs. Backend routing is automatic; no `/cn` or `/intl` prefix is needed. Clients use an inference key from **Keys** or the external admin key, never the WebUI management Cookie.
List available models:

```bash
curl http://127.0.0.1:8787/v1/models \
  -H 'Authorization: Bearer YOUR_GATEWAY_API_KEY'
```

Use an ID from this response or the WebUI; accounts do not necessarily support the same models. Public aliases can be configured in the UI. Anthropic model names are not automatically guessed or mapped.

## API keys and authorization

Standard keys can be named, revealed, copied, rotated, enabled or disabled, and restricted by expiry, IP/CIDR allowlist, per-minute requests and source model IDs. Admin keys are unrestricted and shown only at creation or rotation; only their hashes are stored. An externally configured admin key is read-only in the UI. Every key is valid only for `/v1/*`, never `/admin/*`; standard keys cannot read `/v1/dashboard/billing/*`, while admin keys and explicitly anonymous deployments can.

| Status / code | Meaning |
|---------------|---------|
| 401 `api_key_required` / `invalid_api_key` | No key was supplied, the key is unknown, or a database admin key is overridden by the external key |
| 401 `api_key_disabled` / `api_key_expired` | The key is disabled or expired |
| 403 `ip_not_allowed` / `model_not_allowed` | The client IP or resolved source model is outside the key's allowlist |
| 403 `admin_key_required` | A standard key attempted to read account-pool billing |
| 429 `rpm_exceeded` | The key exceeded its 60-second sliding-window limit; honor `Retry-After` |

OpenAI responses use `error.type` and `error.code`; Anthropic uses `authentication_error`, `permission_error` or `rate_limit_error`. With no keys at all, `OPEN_NOAUTH=false` returns `api_key_required`; explicitly enabled anonymous mode accepts missing or placeholder tokens and also exposes billing.

## Client versions

Identity headers use the tracked `client_versions.json` at the repository root. It contains four independent profiles: `cn-cli` and `intl-cli` use `cli_version`; `cn-work` and `intl-work` use `client_version` plus `cli_version`. Version values must be pure numeric dotted strings such as `2.191.1`; prerelease or non-numeric segments are rejected. A local override in the data directory (`auth/client_versions.local.json`, or `/data/auth/client_versions.local.json` in Docker) may contain a subset of clients or fields, is written atomically under a cross-process lock (`.client-version-override.lock`), survives releases and restarts, and is reloaded from disk on reads and writes so a repaired or deleted bad file recovers without a restart; manual saves and syncing never modify the tracked file.

The WebUI **System settings → Client versions** tab and `GET /admin/client-versions` compare each profile with `https://raw.githubusercontent.com/maiphucgiang/codebuddy2api/main/client_versions.json`, fetched at startup, every 6 hours and on demand. When `update_mirror` is configured (including a selected custom mirror), checks request the mirror prefix first and fall back to direct on failure. Version fields are compared numerically. A newer remote field sets `update_available` (used for badges and notifications); an older or changed remote value is reported as `different`. **Sync** fetches the latest main configuration and applies only that profile to the local override, marks matching pool accounts dirty and queues catalog refresh, and takes effect immediately for request headers, User-Agent and catalog cache keys without a restart. Each profile can also be saved manually from the same tab or with `POST /admin/client-versions/update` (`{"client": "cn-cli", "values": {"cli_version": "2.192.0"}}`): every field for that profile is required and validated as the same numeric dotted version, only that profile is written to the local override, matching pool accounts refresh catalogs, and the values apply immediately without fetching GitHub or clearing the last remote snapshot; an invalid override file rejects manual saves with a 422 error until fixed or deleted. Standalone `converter.py login` loads the local override from the data directory before starting OAuth so its CLI User-Agent follows synced versions. API: `GET /admin/client-versions`, `POST /admin/client-versions/check`, `POST /admin/client-versions/sync` (`{"client": "cn-cli"}`), `POST /admin/client-versions/update` (`{"client": "cn-cli", "values": {"cli_version": "2.192.0"}}`).

## Codex CLI

Merge this into `~/.codex/config.toml`; do not overwrite existing configuration. A ready-to-copy variant is kept at [`examples/codex-codebuddy.example.toml`](../examples/codex-codebuddy.example.toml):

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

Codex uses `/v1/responses`. Runtime context is processed separately from real instructions; oversized requests return HTTP 413 rather than silently truncating the latest user request.

## Responses projection

Responses projection is a server setting; client addresses do not change. Balanced mode is the default, while `passthrough` disables Responses projection completely. To change generated assistant/tool truncation limits, see [Responses projection](advanced.md#responses-projection).

## Claude Code / CC Switch

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
export ANTHROPIC_AUTH_TOKEN='YOUR_GATEWAY_API_KEY'
export ANTHROPIC_MODEL='MODEL_ID'
claude
```

- Claude Code, Anthropic SDKs and CC Switch's Anthropic provider use a Base URL without `/v1/messages`; SDKs append the path themselves. Only clients explicitly asking for a complete endpoint should include `/v1/messages`.
- `POST /v1/messages` is converted to upstream Chat Completions, retaining native tool calls and reasoning content.
- `--desensitize` controls WorkBuddy's fixed CLI-template adaptation. It is off by default and enabled in the published image. See the [advanced reference](advanced.md) for options such as retaining fuller instructions.

## Other OpenAI-compatible clients

Use the common Base URL, API key and model ID with Cherry Studio, ZCode, LobeChat, NextChat, Open WebUI or your own SDK client.

The generation endpoints are `POST /v1/chat/completions`, `POST /v1/responses` and `POST /v1/messages`. Set `stream: false` explicitly for JSON responses or `stream: true` for SSE.

Streaming policy is a server setting, not a client request field. The default `compatible` mode aggregates Responses and tool-bearing Chat/Messages as before; `realtime` sends all three protocols incrementally. Non-streaming requests remain validated JSON in either mode. See [Streaming modes](advanced.md#streaming-modes) for configuration, partial-output errors and the loss of automatic tool-argument regeneration.


## Embeddings

`POST /v1/embeddings` exposes `baai/bge-m3` and `Qwen/Qwen3-Embedding-0.6B` through `/codebase/openai/v1/embeddings`. It accepts text, text arrays and token-ID arrays, and returns 1024-dimensional `float` or `base64` vectors. `baai/bge-m3` maps to upstream `model2`; only a missing codebase route or connection failure falls back to `/v2/embeddings` as `bge-m3`. Qwen has no paid fallback.

Codebase usage has been observed as zero, but that is not a billing guarantee. Routing uses enabled domestic accounts with positive balances, shared alias/binding rules and 16 in-flight requests per account; timeouts and 5xx responses do not switch endpoints.

```bash
curl http://127.0.0.1:8787/v1/embeddings \
  -H "Authorization: Bearer YOUR_GATEWAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"baai/bge-m3","input":["first document","second document"],"encoding_format":"float"}'
```

## Reranking

`POST /v1/rerank` exposes the fixed codebase reranker as `reranker`. Send `query`, 1–100 string `documents`, optional `top_n` and `return_documents`; results contain ordered indices and optional source documents, never relevance scores. The service truncates each document at roughly 600 characters. Its weights are not exposed: `bge-reranker-v2-m3` and `Qwen3-Reranker` are unverified candidates, not confirmed identities.

```bash
curl http://127.0.0.1:8787/v1/rerank \
  -H "Authorization: Bearer YOUR_GATEWAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"reranker","query":"capital of France","documents":["Berlin","Paris"],"top_n":1}'
```
## Web search and fetch

Search and fetch endpoints backed by the upstream agenttool `/v1/search` and `/v1/webfetch`; no model is called and no tokens are billed.

| Client | Setup |
|--------|-------|
| MCP clients (Claude Code, Codex CLI, …) | Streamable-HTTP server at `http://127.0.0.1:8787/v1/mcp` exposing `web_search` and `web_fetch` tools |
| REST clients | `POST /v1/search` with `{"query": "...", "max_results": 5}`, `POST /v1/fetch` with `{"url": "...", "prompt": "...", "max_length": 20000}` |

```bash
claude mcp add --transport http web-search http://127.0.0.1:8787/v1/mcp \
  --header "Authorization: Bearer YOUR_API_KEY"
codex mcp add web-search --url http://127.0.0.1:8787/v1/mcp --bearer-token-env-var CODEBUDDY2API_KEY

curl http://127.0.0.1:8787/v1/search -H "Authorization: Bearer YOUR_API_KEY" \
  -d '{"query": "rust edition guide", "max_results": 5}'

curl http://127.0.0.1:8787/v1/fetch -H "Authorization: Bearer YOUR_API_KEY" \
  -d '{"url": "https://example.com/guide", "prompt": "summarize"}'
```

- Requests use the same API key as the other `/v1` endpoints.
- `POST /v1/search` validates `query` and `max_results` (1–10) and returns the upstream result items unchanged: `{"object": "search.results", "query", "total_results", "results": [{title, url, snippet, ...}]}`.
- The gateway picks an account per request and fails over once per gateway failover settings; deterministic upstream rejections are returned as-is.
- `POST /v1/fetch` validates `url` (http/https), optional `prompt` and `max_length` (1–100000); the upstream fetches the page and summarizes it to markdown: `{"object": "fetch.result", "url", "title", "content", ...}`. URLs that target the internal network (`localhost`, private, link-local or other non-public IP addresses, `.local` / `.internal` hostnames) are rejected before any upstream request, on the REST endpoint (400), the MCP `web_fetch` tool and gateway-executed `web_fetch` server tools alike. The check is lexical: hostnames that only resolve to internal addresses (for example via DNS) are not detected.
- Declaring server-side web tools — Anthropic `web_search_*` / `web_fetch_*` types or OpenAI `web_search` / `web_search_options` — makes the gateway execute them on the agenttool endpoints and return protocol-native blocks (`server_tool_use` + `web_search_tool_result` / `web_fetch_tool_result`, or `web_search_call`). Each executed tool adds one billed model round-trip; `max_uses`, domain filters and `search_context_size` are honored, `user_location` is ignored.
- Search results are not lost between turns. The model sees each result's title, link and snippet; emitted `web_search_result` blocks carry the snippet in a gateway-owned `encrypted_content` value (`cb2api:` prefix) and `web_search_call` items list `action.sources`. Clients that echo these items back (`server_tool_use`, `web_search_tool_result`, `web_fetch_tool_result`, `web_search_call`) get them replayed to the model as plain text context, not as tool calls. Other `encrypted_content` values, such as real Anthropic blobs, are ignored. Dated OpenAI types such as `web_search_preview_2025_03_11` and `web_search_2025_08_26` are accepted like their undated forms.
- Gateway-executed tools do not create audit records of their own: each shows up as one `server_tool` attempt (`model` `web-search` or `web-fetch`, outcome, error code, profile, credential, tries, duration) inside the request that triggered it, which keeps its own model, profile and outcome. Its usage is the sum over every upstream round.

## Media generation

Image requests route by model: capability models use the Miora capability task API (`/miora/v1/*`), legacy models keep `/v2/images/*`; videos use `/v2/videos/*` for legacy models and the Miora capability task API for models advertised by its capability list. Each request is billed with upstream credits.

Miora upload and cancellation requests use separate timeouts for images (60 s and 10 s) and videos (120 s and 30 s). Both use a 60 s submission timeout.

- Capability discovery is cached per account/profile for 60 seconds on success; capability video discovery negative-caches failures for 20 seconds, while image capability transient failures back off for 15 seconds. 401/403 and account-restriction failures are not cached, and cached backoff replies do not record account health again. Capability video models are discovered from upstream `GET /miora/v1/capabilities` concurrently across accounts and appear in `/v1/models` and WebUI **Model routing** even when `/v3/config` catalogs omit them. Model listing and legacy static-model requests use shorter bounded waits so capability outages do not block them. Legacy static models such as `minimax-video-h3` keep `/v2/videos/*` unless capabilities advertise them; if capability discovery fails for a legacy static model, that path still works.
- `POST /v1/images/generations` — `{"prompt", "model?", "size?", "resolution?", "aspect_ratio?", "background?", "n?" (≤4), "quality?", "output_format?", "footnote?", "response_format?"}` → `{"created", "data": [{url | b64_json, revised_prompt?}], "usage"?}`. Prompts are passed through verbatim, newlines included (≤32000 characters); legacy gemini-family models ignore `n` and `quality`, matching the official CLI. Legacy models keep `/v2/images/*` shaping and the `1024x1024` default. Capability models normalize `size` (trimmed, with `x`/`X`/`×`/`*` separators), `resolution` (case-insensitive and rank-equivalent matches such as `2k` to `2K`), and `aspect_ratio` (common separators such as `16/9`, `16：9`, `16x9`, `16×9`, `16*9`, reduced against capabilities) against capability metadata, return 400 for unsupported values, and omit omitted sizing fields so the model default applies (CN `hy-image-3.5` defaults to `2K` 2048x2048). `size` cannot be combined with `resolution` or `aspect_ratio` (400); `quality` is passed through; `background` only accepts `transparent`; `output_format` accepts `png`, `jpeg`, `jpg` or `webp`; `footnote` accepts a string of at most 32 characters or a boolean normalized to `"true"`/`"false"`, and requires the model capability `supportsWatermark` (otherwise 400 `模型 X 不支持水印控制参数 footnote`). Capability tasks cap `n` at the model's declared `maxN` (1 when undeclared) and forward `n>1` in task `params`; `input_fidelity` and unknown fields return 400.
- `POST /v1/images/edits` — OpenAI-style JSON: `{"prompt", "images": [{"image_url": "https://… | data:…"}], "model?", "size?", "resolution?", "aspect_ratio?", "background?", "input_fidelity?"}`; multipart is not supported. Legacy models keep the 4-reference limit and `input_fidelity`. For capability models, reference URL downloads resolve DNS fail-closed, reject non-public, multicast and reserved addresses, pin every redirect hop to its resolved IP, and share one download timeout across redirects. Capability models upload each reference (`PNG`/`JPEG`/`WebP`, model size limit with a 20 MiB default), submit `references` as `[{"file_key": "…"}]` objects, and enforce the model's reference range (for example 5 for `hy-image-3.5`, 10 for `hy-image-3.5-preview`, 20 for `hy-image-3.5-f`). Image references (including video `image_url`) accept up to 20 MiB of text, so `data:` URIs fit.
- `POST /v1/images/merge-layers` — `{"width", "height", "background?", "layers": [{"image", "bbox", "z_index?", "rotation?", "flip_h?", "flip_v?", "opacity?"}], "response_format?"}` → `{"created", "data": [...], "usage"?}`. `width` and `height` are integers 1–8192, `background` is up to 64 characters, and `layers` holds 1–32 items with a 4-integer `bbox`; unknown or ill-typed fields return 400. Each layer image URL or `data:` URI is downloaded or decoded through the pinned SSRF-safe reference loader and uploaded to `/miora/v1/uploads`; the gateway submits one `image.merge_layers` task with an `Idempotency-Key` (free; `usage.credit` appears only when finite and non-negative) and polls it like capability image tasks. `response_format=url` persists the result like images, `b64_json` skips persistence, and a missing `media_public_base_url` returns `b64_json`.
- Capability image models come from `GET /miora/v1/capabilities` with static fallback metadata: `hy-image-3.5`, `hy-image-3.5-preview`, `hy-image-3.5-f`, `hy-image-3.5-official`, `minimax-image-h3`, `minimax-image-h3-highspeed`, `kling-image-v4`, `seedream-image-v5.5`, `seedream-5.0-pro`, `nano-banana-3`, `nano-banana-2.1`, `midjourney-v7`, `midjourney-v8.1`, `midjourney-v8.2`. Static legacy image models keep direct `/v2/images/*` behavior; `hy-image-3.5` and dynamic catalog models try capability discovery first and fall back to `/v2/images/*` when discovery fails or does not list them; explicit `resolution`, `aspect_ratio` or `background` on that fallback returns 400. Capability-only models (`hy-image-3.5-preview`, `hy-image-3.5-f`, `hy-image-3.5-official`, and the other non-legacy capability models) return a clear upstream/service error in those cases.
- `POST /v1/videos` — `{"prompt?", "image_url?", "first_frame?", "last_frame?", "reference_images?", "reference_videos?", "reference_audios?", "audio?", "enable_audio?", "seconds?" (int or numeric string), "resolution?", "aspect_ratio?", "model?"}` → `{"id", "object": "video", "status": "queued", …}`; poll with `GET /v1/videos/{id}` and fetch finished videos via `GET /v1/videos/{id}/content`.
- For capability video models, `image_url` maps to `first_frame`. `first_frame` and `last_frame` select frame mode, `reference_images`/`reference_videos`/`reference_audios` select reference mode, and the two modes cannot be combined; `last_frame` requires a first frame. References accept `http(s)` URLs or base64 `data:` URIs for images (`png`/`jpg`/`jpeg`/`webp`), video (`mp4`/`mov`) and audio (`mp3`/`wav`); remote downloads resolve once, fail closed on DNS errors, reject non-public addresses and pin the verified IP for each redirect hop, and are bounded by capabilities. `prompt`, `seconds`, `resolution`, `aspect_ratio`, `audio` (or `enable_audio`), counts, formats and byte limits are validated against the model's declared capabilities; omitted fields use the upstream server default. References upload through `/miora/v1/uploads` (including the signed PUT when not reused), then one task is submitted to `/miora/v1/tasks` with an `Idempotency-Key`. A submit that may have been accepted (timeout, 5xx or malformed reply) is never replayed; only definite pre-submit failures and explicit 401/403/429 refusals follow failover.
- Capability image tasks submit with an `Idempotency-Key`, poll `next_poll_after_ms` bounded to 0.5–10 seconds with a 600-second timeout (cancelling the task on timeout or abort), retry transient 429/5xx poll failures a bounded number of times before cancelling, treat `failed`, `cancelled` and expired artifacts as errors without regenerating, bound artifact downloads to 32 MiB, and report `usage.credit` from finite non-negative `billing.actual_credit`.
- Images are stored locally by default. Without the asset base URL (`media_public_base_url`, WebUI **Media**) they return `b64_json` without a public link; an explicit `response_format=b64_json` skips image persistence. Videos are always stored locally. Setting the base URL enables `url` responses and video links; assets are served at `/v1/media/{images|videos}/{id}` with immutable caching.
- Defaults are fixed per family: `hy-image-3.5` (text to image and edit), `minimax-video-h3` (video). Capability models share `/v1/models` and WebUI **Model routing** with aliases, enable switches and binding rules; chat endpoints reject media models with a pointer here.
- Standard keys can poll and fetch only video tasks they created; other keys' task IDs return the same 404 as missing tasks. Public `/v1/media/...` URLs rely on unguessable IDs and remain valid until media TTL expiry, even after the creating key is disabled or deleted.
- Accounts are picked per request from all verified account products (`cn-cli`, `cn-work`, `intl-cli`, `intl-work`), each using its own fixed site endpoint, and require a positive balance. Static media models defer authorization to upstream even when absent from an account catalog; dynamic models require exact media catalog tags; capability video models are accepted when advertised by that account's capability list even when absent from `/v3/config` catalogs, and are checked against the requested mode and inputs. For capability image models, discovery also requires the model to advertise the requested tool (`text_to_image` or `edit_image`). Audio and merge-layers use the same health, credit and route policy without a model catalog membership check. A refused request (401/403/429) may be retried once on another allowed account per the failover setting, but capability task submissions are never replayed after they may have been accepted (transport error, timeout, 5xx or invalid reply); only pre-submit connection failures and explicit 401/403/429 refusals can fail over, with a new idempotency key. Upstream restriction codes are never replayed and account restrictions disable the account (matching chat behavior). Video task polling stays bound to the submitting account; capability video tasks poll `/miora/v1/tasks/batch-get`, where `succeeded` maps to `completed`, `failed` and `cancelled` map to `failed`, and finite non-negative `billing.actual_credit` becomes `usage.credit`.
- Multi-image legacy requests download concurrently and return the surviving items when some fail; only a total failure answers 502 and leaves no stored files. Capability task models return up to the model's `maxN` images per task. Video downloads fail permanently only when the signature is gone (403/404/410), the type is refused or the file is over quota; repeated queries then return the same error. Any other failure (network, timeout, 408/429/5xx, local storage errors) keeps the task active, shows a `message` retry hint on the in-progress task, and the next query retries. Capability video artifacts are capped at 512 MiB; active capability video tasks time out after `media_video_timeout_s` (default 1200 seconds, 60–86400, env `CODEBUDDY2API_MEDIA_VIDEO_TIMEOUT_S`) and are cancelled on their bound account (one retry on transient failures, with the cancellation outcome recorded in the task error and log).

### Audio

- `POST /v1/audio/speech` — OpenAI-style JSON: `{"model?", "input", "voice?", "response_format?", "speed?", "stream_format?"}` → raw audio bytes. `input` is a non-empty string of at most 4096 characters without disallowed C0 controls; supported models map to `hunyuan-tts-2.5`; built-in OpenAI voice names map to the default voice, while other safe non-empty voice strings up to 64 characters pass through; `speed` only accepts `1` and `stream_format` only `audio`; `response_format` accepts `mp3` (default), `pcm` and `wav` (wrapping the raw 24 kHz mono PCM in a RIFF/WAVE header); `opus`, `aac`, `flac` and unknown fields return 400. The gateway requests `pcm` upstream for `pcm`/`wav` and `mp3` for `mp3`, requires audio deltas plus `speech.audio.done` and `[DONE]` in the SSE stream, and returns 502 on parse failures; upstream reads are capped at 32 MiB (JSON replies at 1 MiB) and oversized responses return 502 `audio_response_too_large`. Only pre-audio 401/403/429 refusals, route refusals or connect errors fail over to another account; a started audio response is never replayed.
- `POST /v1/audio/transcriptions` — `multipart/form-data` with one `file`, optional `model` and `response_format` (`json` default or `text`) → `{"text"}` or `text/plain`. Accepted extensions are `wav`, `mp3`, `m4a`, `flv`, `mp4`, `wma`, `3gp`, `amr`, `aac`, `opus`, `ogg` and `flac` (from filename or Content-Type), with a 64 MiB upload cap (the inbound request limit reserves 1 MiB of multipart form overhead and multipart filenames are truncated to 200 characters while keeping the audio extension); unsupported fields (`language`, `prompt`, `temperature`, `timestamp_granularities[]`, `stream`, etc.) and non-`json`/`text` formats such as `verbose_json`, `srt` or `vtt` return 400. Files up to 24 MiB try sync `/agenttool/v1/asr` with cross-account failover on auth, transport, 5xx and `15053` failures, then fall back to async `wb-asr`; larger files go straight to async. Async presigns and uploads through validated URLs, creates one task (never replayed after it may have been accepted), polls on the submitting account every 4 seconds for up to 900 seconds while the status is `pending`, `queued`, `processing`, `running` or `in_progress` (6-second backoff on HTTP 429 or business code `14003`), fails immediately with 502 on `failed`/`cancelled`/`canceled` or any empty or unknown status (including `error`, `expired`, `timeout`), and strips leading `[m:ss.mmm,m:ss.mmm(,speaker)?]` prefixes per line from the returned text.

## Protocol behavior worth knowing

- `developer` messages become `system`; the first system message is placed first before matching tool results, without mutating the original payload.
- Chat accepts mixed Anthropic `tool_use` / `tool_result` history, preserving call IDs, arguments, result images and error markers; ordinary `thinking` becomes `reasoning_content`, not visible text. Native Chat fields stay unchanged.
- Conflicting fields, unmatched tool results, unsupported mixed blocks and `redacted_thinking` return HTTP 400 before routing. Split user messages accept only `role` and `content`, with all `tool_result` blocks before ordinary text/images; Anthropic thinking signatures are not forwarded.
- Messages `thinking` blocks and Responses readable `reasoning` items are retained as assistant `reasoning_content`, including full-history tool continuations; encrypted-only history returns HTTP 400.
- Chat leaves an omitted `reasoning_effort` unset by default. The optional `chat_use_catalog_default_effort` setting uses the routed model's declared default; explicit values, including `none` and `null`, are preserved.
- Messages `thinking` / `output_config.effort` and Responses `reasoning.effort` map to upstream reasoning controls. See [reasoning compatibility](advanced.md#reasoning-compatibility) for defaults and budget limits.
- Named function choices are sent upstream as `required` with only that function available. Responses matches the exact `(namespace, name)`; unknown or historical-only choices return HTTP 400.
- Responses keeps current and historical tool identities distinct. Schema cleanup removes only boolean `encrypted` markers in schema positions, preserving property names, definitions and literal data.
- Namespaced tools use Chat-safe aliases of at most 64 characters, including nested and long identities; Responses output and history retain the original namespace and name. Plain tool names stay unchanged.
- Errors follow the client protocol's own shape (OpenAI `error` object vs Anthropic `{"type":"error"}`), and status codes are preserved. Realtime mode can deliver useful deltas before a later invalid terminal, disconnect or size error; valid truncation/filter distinctions remain native. Clients must not treat an opened SSE connection as proof of successful completion.
- Chat `prompt_tokens`, Responses `input_tokens`, and audit input counts include cache reads and writes. Responses includes `cached_tokens` and `cache_write_tokens` in `input_tokens_details` only when reported. Messages `input_tokens` excludes both cache categories; unreported cache counts are `null`.
- Hosted tool requests sum input, output, and cache counts across upstream rounds. Within a Messages stream, each usage update replaces only the counts it reports.
- `POST /v1/messages/count_tokens` returns a character-based heuristic estimate for budgeting, not an exact count.

See the [advanced reference](advanced.md#request-boundaries) for the full request-processing rules.
