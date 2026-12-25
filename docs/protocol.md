# 引擎协议

网页、常驻服务（oral-hub）和显卡引擎之间怎么说话。分四部分：

1. 浏览器 → 引擎 API（§5，v4.0 范围）；
2. 引擎 → oral-hub 回调（§4：`stage`、`register`、`heartbeat`、`ingest/turn`、`ingest/blob`、`ingest/session`、`context`）；
3. 引擎 SSE 事件（§6）；
4. 会话复盘 JSON（§7）。

浏览器 → oral-hub 的接口和数据库表结构见 `docs/hub-api.md` / `docs/schema.md`。引擎实现：`oral_coach/engine/`、`oral_coach/session_v4.py`、`oral_coach/review_v4.py`、`oral_coach/llm_tasks.py`、`oral_coach/media.py`。**hub 端可直接参照的假 hub**：`tests/test_engine_hub_lifecycle.py::FakeHub`（实现了 §4 全部回调，包括 HMAC 校验、blob 哈希校验、`missing_clips`、幂等）。

## 0. 通用约定

| 项 | 约定 |
| :-- | :-- |
| 编码 | JSON，UTF-8；时间一律 ISO 8601 带时区（`2026-12-11T08:00:00+00:00`）；时长用秒（浮点） |
| ID | `engine_id`（hub 生成）、`session_id`（练习会话，引擎 `session/start` 生成）、`clip_id`（音频片段，引擎生成）**全部是 ULID**（26 位 Crockford base32，例 `01JF8Z6Q3W8K2M5N7P9R1T3V5X`） |
| 错误 | `{"error": {"code": "engine_busy", "message": "中文说明"}}`，HTTP 状态码见各接口 |
| 音频 | 所有**回放**音频都是 AAC 编码的 M4A（`audio/mp4`，单声道，32–48 kbps）。引擎**不返回裸 URL**：短音频直接内联 `data:audio/mp4;base64,...`；要从引擎取文件时，前端用带 Bearer 的 `fetch()` 取回再 `URL.createObjectURL(blob)` |
| SSE | 只有一种帧：`id: <递增整数>` + `event: message` + `data: <JSON>`，JSON 里 `type` 区分事件；每 15 s 一行 `: keepalive`；响应头 `Cache-Control: no-cache, no-transform`、`X-Accel-Buffering: no`。hub 的 SSE 也用同样格式，前端共用一个解析器 |
| 幂等 | 所有回调都可能重发，hub 按 §4 写明的键去重 |

## 1. 时序

```
浏览器(PWA, HUB=https://oral.example.com)   oral-hub                                Colab VM（ENGINE）
 │ POST /api/engine/start ──────────▶ 生成 engine_id + session_token + client_token
 │                                    run_experiment(approved=False, max_wall_hours=2.3) ─▶ 申卡
 │ ◀─ hub SSE: stage=queue/gpu ─────                                   python -m oral_coach.engine
 │                                    ◀── stage gpu ──────────── 引擎读完 env 文件并删除本地副本
 │                                    （hub 立刻 rclone deletefile --drive-use-trash=false 删 Drive 副本）
 │                                    ◀── stage deps / weights（进度）
 │                                    ◀── register(gradio.live) ── Gradio share 已起
 │                                    GET {ENGINE}/avatar/api/health（Bearer client_token，禁止重定向）
 │                                    ◀── stage warmup（进度）/ ready
 │ GET /api/engine/connection ──────▶ {engine_url, client_token, expires_at}
 │ POST {ENGINE}/avatar/api/session/start ─────────────────────────────────▶ 分配 session_id
 │ WebRTC / fetch / SSE（Bearer client_token） ─────────────────────────────▶
 │                                    ◀── ingest/blob + ingest/turn（每轮一次，同时写本地 WAL）
 │                                    ◀── heartbeat（每 20 s）
 │ POST {ENGINE}/avatar/api/session/finish ────────────────────────────────▶ 复盘
 │                                    ◀── ingest/blob（地道说法音频）→ ingest/session
 │ ◀── SSE review_ready ────────────────────────────────────────────────────
 │ （引擎默认保留，可以再开一场；“结束并关闭引擎”= session/finish {shutdown:true}）
 │                                    ◀── stage stopping / stopped ─ 进程 exit 0 → runner 释放 VM
```

## 2. 凭据

| 令牌 | 生成 | 持有 | 用途 | 有效期 |
| :-- | :-- | :-- | :-- | :-- |
| `session_token`（`ORAL_SESSION_TOKEN`） | hub，每次启动随机 256 位 | hub（可只存哈希）、引擎 | 引擎 → hub：`Authorization: Bearer` | 3 h（`ORAL_EXPIRES_AT`） |
| `client_token`（`ORAL_CLIENT_TOKEN`） | hub，独立随机 256 位 | hub、浏览器、引擎 | 浏览器 → 引擎：`Authorization: Bearer`；hub 探活 | 3 h，过期后引擎一律 `401 session_expired` |
| 共享密钥（`ORAL_SHARED_SECRET`） | 使用者 | Colab Secrets、hub EnvironmentFile | **只用于手动开笔记本** | 长期，从不上网络 |
| 登录 ticket | 引擎 / 笔记本 | 浏览器（一次） | 只用于 `/engine/login`（引擎自带的备用页面换 cookie） | 120 s，**一次性**，用途绑定 `login` |

- **手动模式**：
  - 回调签名：`X-OC-Timestamp`（unix 秒）、`X-OC-Nonce`（24 位 hex）、`X-OC-Signature = hex(HMAC-SHA256(secret, ts + "\n" + nonce + "\n" + METHOD + "\n" + path_with_query + "\n" + sha256_hex(body)))`，其中 `path_with_query = path + ("?" + query if query else "")`（query 按原样，不重排）。hub 校验 ±300 s 窗口，nonce 存 SQLite（带过期时间，定期清理）防重放。参考实现：`oral_coach/engine/auth.py::verify_hmac_headers`。
  - 浏览器令牌：`client_token = base64url_nopad(HMAC-SHA256(secret, "oral-coach/client/v1|" + engine_id))`。hub 用共享密钥自己算；“手动连接”只需要使用者贴 `engine_url` + `engine_id`（不贴任何令牌）。
  - 手动模式令牌同样 3 小时过期（从引擎启动算）。
- **env 文件只放本次会话令牌**：`ORAL_SHARED_SECRET`、`HF_TOKEN`、`HUGGING_FACE_HUB_TOKEN` 出现在 env 文件里会被**忽略**并在日志里警告（只打印变量名）。
- 浏览器连引擎一律 Bearer；SSE 用 `fetch()` + `ReadableStream` 读，**令牌不进 URL**。没有 SSE 短令牌。
- 所有令牌 ≥ 24 字符；`session_token` ≠ `client_token`。引擎日志、异常、`repr` 都不含令牌。

## 3. 启动与费用安全

`ExperimentRunner` 来自 `colab-autolab`，一个单独的 Colab 作业启动器，**不在本仓库里**。没有它，hub 只能手动连接引擎（笔记本方式）。

```python
cfg = copy.deepcopy(autolab_config); cfg.max_wall_hours = 2.3        # 只在内存里改，不写盘
runner = ExperimentRunner(cfg)
runner.run_experiment(
    project="oral-coach", task_type="inference",
    command="cd /content/work/code && python -u -m oral_coach.engine",
    local_code_dir=snapshot_dir,       # 只含 oral_coach/、pyproject.toml、oral_engine.env
    preferred_gpu="L4", estimated_hours=2.2, vram_gb_needed=22, ram_gb_needed=40,
    max_cu_budget=15, approved=False,  # 永远 False：低余额 / 超预算由 planner 拦下，把原因给使用者看
    wait=False, requester="oral-hub", notify=False,   # notify 参数关掉逐次通知
)
```

- 浏览器的 `POST /api/engine/start` **一律先返回 `202`**（已有没结束的引擎时幂等返回它，`200`），提交 colab-autolab（查余额、上传代码，可能几十秒）在后台做；GPU 被占和需要审批都不再用 409，而是通过 `GET /api/engine/status` 和 `/api/engine/events` 的 SSE 告知：GPU 被占 → `state=busy`；`run_experiment` 返回 `reason == "approval_required"` → `state=error`、`error.code=approval_required`（`message` 带 planner 原因）。浏览器侧接口见 `docs/hub-api.md`。同一时间只允许一个引擎；hub 启动时和 runner 对账回收孤儿 VM；**禁止** `stop_job(stop_all=True)`。
- `oral_engine.env`（只放会话令牌；值为占位）：

```
ORAL_ENGINE_ID=01JF8Z6Q3W8K2M5N7P9R1T3V5X
ORAL_SESSION_TOKEN=<32 字节随机 base64url>
ORAL_CLIENT_TOKEN=<另一个 32 字节随机 base64url>
ORAL_STARTED_AT=1796976000          # 调 run_experiment 的 unix 时间；2 h 上限从这里算
ORAL_EXPIRES_AT=1796986800          # 可省略，默认 +3 h
ORAL_HUB_URL=https://oral.example.com
```

  引擎读入后立即删除本地文件，然后发 `stage=gpu`；hub 收到 `stage=gpu` 和作业结束时各执行一次 `rclone deletefile --drive-use-trash=false <runs/…/code/oral_engine.env>`。
- **引擎侧看门狗**：bootstrap 一开始就起全局看门狗——到 `ORAL_STARTED_AT + 7200 s` 开始收尾，再过 60 s 还没退出就 `exit 1`；`deps`、`weights` 两个阶段各 25 分钟超时，超时 `stage=error` + `exit 1`。VM 侧 `_launcher.py` 的 2.3 h 是最后一道闸。
- **结束判定**：正常收尾 `exit 0` → runner 标 `succeeded` → 释放 VM；启动失败 / 看门狗 `exit 1`；配置错误 `exit 2`。
- hub 主动停：先 `POST {ENGINE}/avatar/api/engine/shutdown`（Bearer client_token），等 `stopped` 最多 4 分钟；超时 `stop_job(job_id)` → SIGTERM → 引擎 20 s 内收尾（先写 outbox，§8）。浏览器连不上引擎时也可以在心跳响应里回 `{"action": "stop"}`。
- 依赖用 `uv pip install --system` 装（没有 uv 时自动回退 pip）；正式引擎默认 `ORAL_ASSESS=auto`：只有 Drive 上有在完整 test 集上验证通过的评分头、显存也够时才装评测依赖、下 1.3 GB 发音模型；否则不装 transformers、只算流利度客观指标（规则见 docs/scoring.md）。`deps` / `weights` 阶段的 `message` 写明评测开 / 关和原因，`detail.assess` 是结构化结果。

### 引擎环境变量

| 变量 | 默认 | 说明 |
| :-- | :-- | :-- |
| `ORAL_ENGINE_ID` | 手动模式自动生成 ULID | 自动启动必填 |
| `ORAL_SESSION_TOKEN` / `ORAL_CLIENT_TOKEN` | — | 自动启动必填，两者不同 |
| `ORAL_SHARED_SECRET` | 读 Colab Secrets | 手动模式；**不能**写进 env 文件 |
| `ORAL_STARTED_AT` / `ORAL_EXPIRES_AT` | 现在 / +3 h | unix 秒；手动模式也 3 h 过期 |
| `ORAL_HUB_URL` | `https://oral.example.com` | 必须 https；`none` = 不连 hub（只写 outbox） |
| `ORAL_ALLOWED_ORIGINS` | `https://oral.example.com` | 逗号分隔，只能 https |
| `ORAL_ENGINE_DEV` | 0 | 本地开发开关（§9） |
| `ORAL_SHARE` | 1 | Gradio share |
| `ORAL_IDLE_TIMEOUT_S` / `ORAL_HARD_LIMIT_S` | 900 / 7200 | 只能调小（测试用） |
| `ORAL_STAGE_TIMEOUT_S` | 1500 | deps / weights 各自超时 |
| `ORAL_HEARTBEAT_S` | 20 | |
| `ORAL_ASSESS` | **auto** | auto = 有完整验证过的评分头且显存够才开（docs/scoring.md）；1 = 强制开（基准 / 测试）；0 = 强制关 |
| `ORAL_DATA_ROOT` / `ORAL_MODELS_DIR` / `ORAL_OUTBOX_DIR` | 见 §8 | |
| `ORAL_INSTALL_DEPS` / `ORAL_LIVE2D` | 1 / 0 | |
| `ORAL_CHARACTER`、`ORAL_LLM_FAMILY`、`ORAL_DUPLEX_BACKEND`、`ORAL_MOSHI_VOICE`、`ORAL_DUPLEX_PRECISION` | 同笔记本 | |
| `ORAL_ENGINE_ENV_FILE` | `$AUTOLAB_WORK_DIR/code/oral_engine.env` | 也可 `--env-file` |

## 4. 引擎 → hub 回调

公共约定：`Content-Type: application/json`（`ingest/blob` 除外），鉴权见 §2（自动：`Authorization: Bearer <session_token>`；手动：三个 `X-OC-*` 头），`X-Engine-Id: <engine_id>`，`User-Agent: oral-coach-engine/1`。JSON 体都带 `{"protocol": 1, "engine_id": "...", "sent_at": "..."}`，hub 核对体内 `engine_id` 与 `X-Engine-Id` 一致、且是**当前活跃**的引擎（已 `stopped` / 过期 / 未知 → `409 engine_not_active`）。成功返回 `200 {"ok": true, ...}`。引擎对 401/403/409 不重试；对网络错误和 5xx 指数退避重试（次数见各接口）。

### 4.1 `POST /api/engine/stage`

请求：

```json
{"protocol": 1, "engine_id": "01JF8Z6Q3W8K2M5N7P9R1T3V5X", "sent_at": "2026-12-11T08:00:05+00:00",
 "stage": "weights", "progress": 0.42, "message": "下载 Qwen3-14B 权重 3.5 / 8.4 GB", "detail": null}
```

响应：`{"ok": true}`

- `stage` 依次：`gpu`（VM 已就绪、引擎已读完并删除本地 env 文件，`progress: 1`）→ `deps` → `weights` → `warmup` → `ready` → `stopping` → `stopped`；任何时候可能 `error`。`queue` 是 hub 自己的阶段。
- hub 映射到自己 SSE 的 `state`：`gpu/deps/weights`→`starting`，`warmup`→`warming`，`ready`→`ready`，`stopping`→`stopping`，`stopped`→`off`，`error`→`error`。
- `detail`：`ready` 时 `{"llm": "ready"|"error"|"skipped"|"idle"}`；`stopped` 时 `{"reason": "idle", "sessions": [{"session_id": "...", "hub_saved": true}]}`；`error` 时 `{"code": "stage_timeout"|"bootstrap_failed"|"startup_failed"|"watchdog"}`。
- 尽力而为：超时 5 s，不重试。

### 4.2 `POST /api/engine/register`

请求：

```json
{"protocol": 1, "engine_id": "01JF8Z6Q3W8K2M5N7P9R1T3V5X", "sent_at": "…",
 "engine_url": "https://0123abcd4567ef89.gradio.live",
 "auth_mode": "auto",
 "versions": {"oral_coach": "0.4.0", "protocol": 1},
 "gpu": "NVIDIA L4",
 "limits": {"idle_timeout_s": 900, "hard_limit_s": 7200, "started_at": "2026-12-11T08:00:00+00:00",
            "deadline": "2026-12-11T10:00:00+00:00", "extendable": false},
 "capabilities": {"coach": true, "duplex": true, "assess": false, "help": true, "translate": true, "tts": true}}
```

响应：`{"ok": true}`

- `engine_url` 必须匹配 `^https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.gradio\.live/?$`（单个合法 DNS 标签：可以含 `-` 但不能在首尾，不允许点号和多级子域名；引擎只上报这种地址，hub 再按同一正则 + `urlparse` 校验：scheme 为 https、无端口、无用户名、path 为空或 `/`、无 query）。
- hub 用 `client_token` 回探 `GET {engine_url}/avatar/api/health`：**禁止跟随重定向**、超时 5 s、响应体 ≤ 16 KB，返回的 `engine_id` 一致才算登记成功。
- 同一 `engine_id` 重复 register 用最新地址覆盖。引擎重试 4 次（2/4/8 s）。

### 4.3 `POST /api/engine/heartbeat`（每 20 s）

请求：

```json
{"protocol": 1, "engine_id": "01JF…", "sent_at": "…",
 "stage": "ready", "warmup": {"state": "ready", "progress": 1.0},
 "idle_s": 42.0, "idle_timeout_s": 900, "idle_shutdown_in_s": 858.0, "last_activity": "audio",
 "hard_limit_s": 7200, "hard_remaining_s": 5400.0, "deadline": "2026-12-11T10:00:00+00:00", "extendable": false,
 "shutting_down": false, "shutdown_reason": null,
 "conversation_state": "listening", "mode": "coach", "rtf": null,
 "active_session": "01JF9A…", "gpu_mem_used_mb": 14123}
```

响应：`{"ok": true}` 或 `{"ok": true, "action": "stop"}`（引擎走正常收尾）。

- 字段名是 `stage`（不是 `state`），hub 自己映射成前端的 `state`。
- hub 60 s 收不到 → `reconnecting`；3 分钟 → 查 runner，必要时 `stop_job(job_id)`。
- 尽力而为：超时 5 s，不重试。

### 4.4 `POST /api/engine/ingest/turn`（每轮一次，增量防丢）

每完成一轮（用户一句 + AI 回复），引擎先追加写本地 WAL（§8），再在后台线程推送：

```json
{"protocol": 1, "engine_id": "01JF…", "sent_at": "…",
 "session_id": "01JF9A0B1C2D3E4F5G6H7J8K9M",
 "turn_index": 4,
 "user": {"text": "I think it was great.", "t_offset_s": 63.2, "audio_seconds": 2.48, "clip_id": "01JF9A2…",
          "assessment": {"schema": "oral-coach.assessment.v1", "…": "见 docs/scoring.md；评测关闭时只有 fluency"}},
 "ai": {"text": "Oh nice! What was the best part?", "t_offset_s": 66.0, "interrupted": false, "reply_id": 7},
 "silent_note_count": 0}
```

响应：`{"ok": true, "duplicate": false}`

- 幂等键 `(session_id, turn_index)`；hub 收到第一条时建会话，状态 `partial`。
- `turn_index` 从 0 开始，按用户发言计数（开场白不算一轮，在 §7 `transcript` 里）。
- 用户录音片段先走 `ingest/blob`（`kind=user`），`clip_id` 在这里引用。
- 推送失败不影响对话：留在 WAL 里，会话结束时随 `ingest/session` 的 `turns` 整体补齐。重试 3 次（1/2 s 退避，超时 5 s）。
- 这条在 AI 回复说完、录音编码好、评测做完后才发（后台线程，不阻塞对话）；静默笔记在它之后才算出来，所以这里的 `silent_note_count` 通常是 0，准确值以 `ingest/session.turns` 为准。

### 4.5 `POST /api/engine/ingest/blob?session_id=…&clip_id=…&kind=user&turn_index=4&duration_s=2.48`

- 请求体：音频原始字节，`Content-Type: audio/mp4`，头 `X-Content-SHA256: <hex>`；单个 ≤ 2 MB。手动模式签名覆盖 query 和 body 哈希。
- `kind`：`user`（用户这句录音）或 `native`（地道说法 TTS，`turn_index` 为对应句子的 turn）。
- 响应：`{"ok": true, "duplicate": false}`；同一 `clip_id` 再传、哈希相同 → `{"ok": true, "duplicate": true}`；哈希不同 → `409 clip_conflict`。
- 引擎每条重试 3 次（1/2/4 s，超时 15 s），最多并发 2 路。hub 落本地盘，之后对浏览器提供 Range / 206。

### 4.6 `POST /api/engine/ingest/session`（会话收尾）

```json
{"protocol": 1, "engine_id": "01JF…", "sent_at": "…",
 "session_id": "01JF9A0B1C2D3E4F5G6H7J8K9M",
 "status": "finalized",
 "reason": "user",
 "clips": ["01JF9A2…", "01JF9A7…"],
 "turns": [ {"session_id": "01JF9A…", "turn_index": 0, "user": {"…": "同 §4.4"}, "ai": {"…": "…"}, "silent_note_count": 1} ],
 "review": { "…": "见 §7" }}
```

响应：`{"ok": true, "duplicate": false}`；缺音频时 `409 {"error": {"code": "missing_clips", "message": "…"}, "missing": ["01JF9A7…"]}`（引擎补传后重发）。

- `status`：`finalized`（有 LLM 复盘）或 `partial`（SIGTERM / 复盘失败时只有原始转写，`review.summary_zh` 为空、`sentences` 为空，hub 可以下次引擎在线时补生成）。
- `turns`：本场全部轮次（同 §4.4 的结构，`silent_note_count` 是最终值），hub 用它补齐 `ingest/turn` 漏掉的轮次并覆盖。
- `reason`：`user`（session/finish）、`replaced`（开了新会话，旧会话在后台收尾）、`idle` / `max_duration` / `hub` / `signal` / `error`（关机收尾）。
- 幂等：`partial` 可以被 `finalized` 升级；已 `finalized` 的再来 → `{"ok": true, "duplicate": true}`。**会话落库 + 错题进复习队列 + 每日统计在同一个 SQLite 事务里**。
- 引擎重试 3 次（2/4 s，超时 30 s）；SIGTERM 快速收尾时只试 1 次、超时 5 s。都失败 → 写 outbox（§8），`review_ready.hub_saved=false`。

### 4.7 `GET /api/engine/context?session_id=…&limit=3`

开场前引擎拉本场要引导的错题 / 目标表达（`session/start` 没带 `targets` 时才调）：

响应：

```json
{"ok": true, "targets": [
  {"item_id": "01JE…", "expression": "look forward to doing", "natural": "I'm looking forward to seeing you.",
   "prompt_zh": "我很期待见到你。", "category": "collocation"}]}
```

- 手动模式签名覆盖 query；超时 5 s，失败就当没有目标。

## 5. 浏览器 → 引擎 API（v4.0）

鉴权：除 `GET /engine/health` 和 `/engine/login` 外都要 `Authorization: Bearer <client_token>`（引擎自带的备用页面可用登录 cookie）。CORS 见 §9。v4.0 不做：`user_partial`、`help/repeat`、`ielts_timer`（雅思计时由前端本地做）。

### 5.1 状态和生命周期

| 方法 路径 | 请求 → 响应 |
| :-- | :-- |
| `GET /engine/health` | 无鉴权 → `{"ok": true}`（只说明进程活着） |
| `GET /avatar/api/health` | → `{"ok": true, "engine_id": "01JF…", "ready": true, "warmup": {"state": "ready", "progress": 1.0, …}}` |
| `GET /avatar/api/config` | → v3 原有字段（`characters`、`scenarios`、`mode`、`duplex`、`warmup`…）+ `engine_id`、`capabilities`（同 register）、`limits`、`active_session`、`assessment`（评测开没开、为什么：`enabled`、`mode`、`reason`、`message`、`phoneme_model`、`head_version`、`validated`、`loaded`） |
| `GET /avatar/api/engine/status` | → 同心跳字段（§4.3）+ `warmup` + `assessment`（评测服务状态）+ `assess_decision`（同 config 的 `assessment`） |
| `POST /avatar/api/engine/keepalive` | `{}` → `{"ok": true, "idle_shutdown_in_s": 900.0, "hard_remaining_s": 5400.0, "extendable": false}`。页面“继续练习”按钮；只重置空闲计时，**不改 2 小时上限** |
| `POST /avatar/api/engine/shutdown` | `{}` → `202 {"ok": true, "accepted": true, "stage": "stopping"}`，幂等 |
| `POST /avatar/api/engine/login-ticket` | `{}` → `{"ok": true, "ticket": "…", "expires_in": 120, "login_url": "/engine/login?ticket=…&next=%2F"}`：打开引擎自带的经典界面（备用）；ticket 一次性 |

### 5.2 会话

`POST /avatar/api/session/start`

```json
{"character": "maple", "scenario": "free_talk", "level": "B1", "speed": 1.0, "mode": "coach",
 "custom_prompt": null, "auto_translate": true,
 "targets": [{"item_id": "01JE…", "expression": "look forward to doing", "prompt_zh": "我很期待…"}]}
```

响应：

```json
{"ok": true, "session_id": "01JF9A0B1C2D3E4F5G6H7J8K9M", "mode": "coach", "scenario": "free_talk",
 "targets": [{"item_id": "01JE…", "expression": "look forward to doing"}],
 "started_at": "2026-12-11T08:01:02+00:00"}
```

- 如果上一场还没结束，引擎先按 `session/finish {shutdown:false}` 的方式在后台收尾它，再开新的。
- 不带 `targets` 时，引擎调 hub `GET /api/engine/context`（§4.7）；目标表达注入 Coach 的系统提示（引导你自然用上），不在对话中纠错。
- `level`（A2–C1）和 `speed`（0.7–1.2，Kokoro 语速）写进系统提示和 TTS；`custom_prompt` 是自定义场景的一句话说明。
- 没调 `session/start` 就开始说话（旧页面），引擎会自动开一个会话（同样是 ULID）。
- SSE：`session_started {session_id, mode, scenario}`。

`POST /avatar/api/session/finish`

```json
{"session_id": "01JF9A0B1C2D3E4F5G6H7J8K9M", "shutdown": false}
```

响应：`202 {"ok": true, "session_id": "01JF9A…", "review_status": "generating"}`。没有任何用户发言 → `200 {"ok": true, "review_status": "empty"}`；`session_id` 不是当前会话 → `409 session_not_active`。

- 后台：等评测队列 → LLM 复盘 → 生成地道说法音频 → `ingest/blob` × N → `ingest/session` → SSE `review_ready`。`shutdown: true` 时随后走关机收尾（“结束并关闭引擎”）；默认保留引擎。
- 会话标记 `finalized` 并换成新的空会话，之后空闲关机**不会**再次复盘同一场。

`GET /avatar/api/session/{session_id}/review` → `{"ok": true, "status": "ready"|"generating"|"failed", "hub_saved": true, "review": {…§7…}}`（hub 没存上时前端从这里拿）。

`GET /avatar/api/session/{session_id}/clips/{clip_id}` → `audio/mp4` 文件（Bearer，前端 `fetch` 后转 blob 播放；hub 存上之后前端应改从 hub 取）。

### 5.3 对话辅助

`POST /avatar/api/translate` `{"text": "What was the best part?"}` → `{"ok": true, "zh": "最棒的部分是什么？"}`（最多 500 字；LLM 忙时排队，超时 20 s → `503 busy`）。

`POST /avatar/api/tts` `{"text": "What was the best part?", "speed": 0.7, "voice": null}` → `{"ok": true, "audio": "data:audio/mp4;base64,AAAAHGZ0eXBNNEEg…", "duration_s": 2.9}`（慢速重播：Kokoro 按指定语速重新合成；`speed` 0.5–1.2；最多 300 字）。

`POST /avatar/api/help`（仅 Coach 模式；Duplex 时 `409 not_in_duplex`）`{"text_zh": "我想说我上周去爬山了"}`（不给时用最近一句用户发言）→

```json
{"ok": true, "zh": "我想说我上周去爬山了",
 "options": [
   {"level": "simple", "en": "I went hiking last week.", "audio": "data:audio/mp4;base64,…"},
   {"level": "natural", "en": "I actually went on a hike last weekend.", "audio": "data:audio/mp4;base64,…"}],
 "keywords": [{"w": "go on a hike", "zh": "去徒步"}]}
```

### 5.4 评测

`POST /avatar/api/assess`：`multipart/form-data`（`audio` 文件，wav/m4a/webm/ogg 均可；`reference_text`）或 JSON（`audio` 为 data URL）。响应：

```json
{"ok": true, "overall": 82, "accuracy": 85, "fluency": 76, "completeness": 100, "wpm": 118.0,
 "words": [{"w": "think", "score": 38, "phonemes": [{"ipa": "θ", "heard": "s", "score": 12}]}],
 "validated": false, "validated_fluency": false,
 "srs": {"pass_threshold": 80, "passed": null},
 "fluency_metrics": {"wpm": 118.0, "articulation_wpm": 140.2, "pauses": {"count": 1, "…": "…"}, "fillers": {"count": 0}},
 "assessment": {"…": "docs/scoring.md 完整 JSON"}}
```

- `validated=false` 时 `srs.passed` **一定是 `null`**（前端回退四档自评）；只有 `validated=true` 且 `overall ≥ 80` 才是 `true`。
- 评测关闭时（`ORAL_ASSESS=auto` 没有合格的评分头，或 `ORAL_ASSESS=0`）不加载发音模型：`overall/accuracy/words` 为 `null`/空，只有 `wpm` 和 `fluency_metrics`（Whisper 词时间戳），`validated=false`。
- 同步返回（L4 < 200 ms），不再发 `assess_result` SSE。

`GET /avatar/api/assessments` → `{"assessments": [...]}`（当前会话每句的评测 JSON）。

### 5.5 v3 已有、v4 继续用

`GET /avatar/api/rtc-config`、`GET /avatar/api/transcript`、`POST /avatar/api/character|scenario|mode`、`POST /avatar/api/coach/opener|text|reset`、`POST /avatar/api/duplex/reset`、`GET /avatar/api/duplex/perf`、`POST /avatar/{coach,duplex}/webrtc/offer`（FastRTC，`time_limit=7200`）、`GET /avatar/api/events`（SSE，`Last-Event-ID` 头补发）。`/avatar/api/coach/finish`、`/duplex/finish`、`/sessions*` 只留给 Gradio 备用界面，v4 前端用 `session/finish`。

## 6. SSE 事件（`GET /avatar/api/events`）

帧格式见 §0。v3 已有：`state`、`warmup`、`user_text`、`reply_start`、`assistant_sentence`、`emotion`、`reply_end`、`duplex_text`、`duplex_perf`、`character`、`scenario`、`mode`、`session_reset`、`error`。v4.0 新增：

| `type` | 字段 | 何时 |
| :-- | :-- | :-- |
| `engine_stage` | `stage`、`progress`、`message` | 同 §4.1 |
| `session_started` | `session_id`、`mode`、`scenario` | `session/start` 后 |
| `silent_note` | `session_id`、`turn_index`、`count` | 这句后台记了几处（不含内容） |
| `translation` | `reply_id`、`sentence_index`、`zh` | `auto_translate` 打开时，AI 每句的中文（晚到） |
| `assessment` | `session_id`、`turn_index`、`assessment` | 对话中每句后台评测（评测关闭时只有流利度） |
| `idle_warning` | `idle_s`、`shutdown_in_s`（≈120）、`message` | 空闲 13 分钟，一次 |
| `idle_cleared` | — | 警告期间有了活动 |
| `max_duration_warning` | `shutdown_in_s`（≈120）、`deadline`、`extendable: false`、`message` | 1 h 58 min，一次 |
| `shutdown` | `reason`：`idle` / `max_duration` / `user` / `hub` / `signal` / `error`，`stage: "stopping"` | 开始关机收尾 |
| `review_ready` | `session_id`、`session_ids`、`hub_saved`、`status`（`ready`/`failed`） | 复盘做完（`session/finish` 或关机收尾）；收尾时发完会等 1.5 s 再关服 |

## 7. 会话复盘 JSON（`review`）

由 `oral_coach/review_v4.py` 生成。

```jsonc
{
  "schema": "oral-coach.review.v1",
  "session_id": "01JF9A0B1C2D3E4F5G6H7J8K9M",
  "engine_id": "01JF8Z6Q3W8K2M5N7P9R1T3V5X",
  "character": "maple", "scenario": "free_talk", "level": "B1", "mode": "coach",
  "started_at": "2026-12-11T08:01:02+00:00", "ended_at": "2026-12-11T08:15:04+00:00",
  "duration_s": 842, "words": 486, "turns": 18,
  "scores": {"overall": 76, "pron": null, "fluency": null, "grammar": 64, "vocab": 74, "cefr": "B1+"},
  "scores_estimated": {"grammar": true, "vocab": true, "cefr": true},   // LLM 估计值，界面标“估计”
  "pron_validated": false,       // false 时界面不显示 pron 分和逐音素分
  "fluency_validated": false,    // false 时不显示 fluency 分；下面的客观指标照常显示
  "ielts": null,
  "fluency": {"wpm": 108, "articulation_wpm": 131, "pauses_gt1s": 14, "avg_pause_s": 1.6, "longest_run": 18,
              "fillers": [{"w": "um", "n": 9}], "repetitions": 3, "self_corrections": 2},
  "summary_zh": "整体沟通顺畅……",
  "sentences": [{
    "id": "c1", "turn_index": 2,
    "original": "I have a meeting yesterday.", "natural": "I had a meeting yesterday.",
    "prompt_zh": "我昨天开了一个会。",          // 复习卡正面
    "categories": ["tense"], "explanation_zh": "说过去的事用过去式 had。",
    "words": [{"w": "meeting", "start": 1.20, "end": 1.46, "score": 54,
               "phonemes": [{"ipa": "iː", "heard": "ɪ", "score": 31}]}],   // pron_validated=false 时为 []
    "pron_tips": {},
    "user_audio": "01JF9A2…",                     // clip_id（kind=user），可能为 null
    "native_audio": "01JF9A7…"                    // clip_id（kind=native，natural 句的 Kokoro 朗读）
  }],
  "targets": [{"item_id": "01JE…", "expression": "look forward to doing", "used": true, "turn_index": 6}],
  "tips_zh": ["……", "……"],
  "transcript": [
    {"role": "ai", "text": "Hi! How was your day?", "zh": "嗨！今天过得怎么样？", "t": 0.0},
    {"role": "user", "text": "I have a meeting yesterday.", "zh": null, "t": 5.2, "turn_index": 0, "clip_id": "01JF9A1…"}],
  "legacy_markdown": "# 口语复盘 …"
}
```

- 错误类型沿用 9 类：`tense / article / collocation / chinglish / preposition / agreement / word_order / fluency / other`。
- `scores.overall`：`pron_validated` 时 = 0.4 发音 + 0.3 语法 + 0.3 词汇；否则 = 0.5 语法 + 0.5 词汇（流利度只在 `fluency_validated` 时参与）。
- Duplex 会话：`transcript` 来自会后 Whisper 转写，`turn_index` 按转写出来的用户段落编号；`user_audio` 在 v4.0 为 `null`。

## 8. 防丢：WAL + outbox

- 引擎为每个会话维护一个目录包，**它既是 WAL 也是 outbox**：

```
<outbox>/<session_id>/
  turns.jsonl          每轮一行（同 §4.4 的 user/ai 对象 + turn_index），先写这里再推 hub
  clips/<clip_id>.m4a  用户录音 / 地道说法
  session.json         收尾时写（同 §4.6 的请求体，另加 review_error）
  DONE                 session.json 写完后最后写（原子 rename），表示包完整
  HUB_SAVED            hub 确认 ingest/session 后写；hub 跳过带这个文件的包
```

- 位置：`ORAL_OUTBOX_DIR` > 无头模式 `$AUTOLAB_OUT_DIR/oral-coach/outbox`（launcher 每 10 分钟和退出后同步到 Drive `runs/oral-coach_<job>/outputs/oral-coach/outbox/`）> 手动模式存储根目录 `outbox/`（Drive `MyDrive/oral-coach/outbox/`）。
- hub 不全量扫 `runs/*`：只对 `engine_runs` 里“已结束但 `hub_saved` 未确认”的作业，在结束后 90 s 和定时检查它的 `drive_run_path`；手动模式检查 `MyDrive/oral-coach/outbox/`。只导入有 `DONE`、没有 `HUB_SAVED` 的目录，用 `outbox_imports` 表去重。
- **SIGTERM（20 s 内收尾）**：① 立刻把当前会话写成 `session.json`（`status: "partial"`，原始转写 + 静默笔记 + 已完成的评测 + clip 列表）+ `DONE`（< 0.5 s）；② 剩余时间内尝试一次 `ingest/session`（超时 5 s）；③ 成功写 `HUB_SAVED`；④ 退出。快速收尾不跑 LLM 复盘。

## 9. 访问控制与 CORS

- `EngineGuard` 是纯 ASGI 中间件，装在 Gradio 的 FastAPI app **最外层**（Gradio 启动时先通过 `app_kwargs` 装一层保护第一个请求；`launch()` 后把这层移除、装到最外层，只保留一层）。所有路由都要令牌，例外：CORS 预检、`GET /engine/health`、`GET /gradio_api/startup-events`（Gradio 自己从 localhost 调一次，只触发启动事件）、`/engine/login`。
- **CORS**：只有 `ORAL_ALLOWED_ORIGINS`（默认 `https://oral.example.com`）拿到 `Access-Control-Allow-Origin` + `Vary: Origin`；预检由守卫自己回答（`204`，`Allow-Methods: GET, POST, OPTIONS`，`Allow-Headers: authorization, content-type, last-event-id`，`Max-Age: 600`，不发 `Allow-Credentials`），内层 Gradio 加的 `Access-Control-*` 头全部删掉。因此不管代理给的 Host 是 `xxx.gradio.live` 还是 `127.0.0.1`，行为都一样（有测试；经 share 代理的实际行为没有实测过）。
- **同源判断**按完整 `scheme://host[:port]`：引擎自己的源 = 启动后得到的 share URL 和本地 URL；带其他 `Origin`（含 `null`）的请求一律 403（WebSocket 关闭码 4403）。真正的门是令牌，CORS 是第二道。
- `/engine/login`（备用页面换 cookie）：`GET ?ticket=`（一次性、用途 `login`）或表单粘贴 `client_token`；`next` 只接受以单个 `/` 开头、不含 `\` 和控制字符的站内路径；失败只做全局慢速退避（每 2 s 最多一次失败尝试，否则 429），不会把使用者锁在门外；响应带 `Referrer-Policy: no-referrer`。cookie：`oc_engine=<HMAC(client_token, "cookie|v1")>; HttpOnly; Secure; SameSite=Lax; Path=/`，到令牌过期为止。
- 没登录：浏览器请求 HTML → 303 到 `/engine/login`；其他 → `401 {"error": {"code": "unauthorized"|"session_expired"}}`（允许的来源带 CORS 头）。
- **本地开发**：`ORAL_ENGINE_DEV=1`（或 `--dev`）不连 hub，允许 `http://localhost:*`；没有令牌时必须 `ORAL_SHARE=0`，此时鉴权关闭、CORS 仍生效。

## 10. 生命周期

| 规则 | 时间 | 行为 |
| :-- | :-- | :-- |
| 空闲 | 13 min 无活动 | `idle_warning`；任何活动（含 `keepalive`）→ `idle_cleared` 并重新计时 |
| 空闲 | 15 min 无活动（固定，没有设置项） | 收尾：当前会话复盘 → ingest（或 outbox）→ `stopped` → exit 0 |
| 硬上限 | 1 h 58 min（从 `ORAL_STARTED_AT` 算） | `max_duration_warning` |
| 硬上限 | 2 h | 同上收尾；60 s 内没退出看门狗 `exit 1`。续时只重置空闲计时 |
| 启动阶段 | deps、weights 各 25 min | 超时 `stage=error`、`exit 1` |
| 结束并关机 | `engine/shutdown`、`session/finish {shutdown:true}`、心跳 `action: stop` | 同空闲收尾 |
| SIGTERM | runner `stop_job` | §8 快速收尾，20 s 内退出 |

**“活动”是白名单**，只有这些算：用户说话（Coach：VAD 触发一次回复；Duplex：连续 ≥ 0.4 s、RMS ≥ 0.025 的说话段），以及 `POST /avatar/api/coach/*`、`/help`、`/assess`、`/tts`、`/translate`、`/session/start`、`/engine/keepalive`、`/avatar/{coach,duplex}/webrtc/offer`。其他请求（SSE、config、transcript、status、health、静态资源）都不算。

收尾发完 `review_ready` 后等 1.5 s 再关服，让最后一帧 SSE 到达。
