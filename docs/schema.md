# 数据库表结构

oral-hub 用 SQLite。建表语句以 `hub/oral_hub/schema.sql` 为准，这里只解释每张表怎么用。

## 1. 两个库

| 库 | 路径（默认） | 打开方式 | 备份 |
| :-- | :-- | :-- | :-- |
| 业务库 `oral.db` | `/var/lib/oral-hub/oral.db`（**本地盘**，不能放 rclone 挂载的 Drive） | 读写；每个连接执行 `PRAGMA journal_mode=WAL; synchronous=NORMAL; foreign_keys=ON; busy_timeout=5000` | 每晚：`.backup` 一致性快照 → `integrity_check` → gzip → rclone 上传；日备 14 份、周备 4 份 |
| 词典 `ecdict.db` | `/var/lib/oral-hub/ecdict.db` | 只读：`file:…?mode=ro`（URI），`PRAGMA query_only=ON` | 不备份（可以随时用脚本从 ECDICT CSV 重建） |

- 只有一个 uvicorn worker 进程。每个线程一个连接；写事务一律 `BEGIN IMMEDIATE`，失败整体回滚。
- 时间：业务表里是 ISO 8601 UTC 文本 `YYYY-MM-DDTHH:MM:SSZ`（按文本排序就是按时间排序）；以 `_ts` 结尾的列是 unix 秒（REAL，只用于引擎计时）。接口里一律返回带时区的 ISO 8601。
- **切日**：`date_local` 是 `YYYY-MM-DD`，按配置的时区（`ORAL_HUB_TIMEZONE`，默认 `Asia/Shanghai`）从 `started_at` / `answered_at` 算出。北京时间 0 点切日。
- ID：会话、条目、自定义场景、引擎都是 ULID（26 位 Crockford base32）。`clip_id` 由引擎生成（ULID）；hub 自己生成的跟读录音也用 ULID。
- 版本：`kv` 表里 `schema_version`。第 1 版；第 2 版（加 `session_items`）。以后只加列 / 加表（`ALTER TABLE … ADD COLUMN`），hub 启动时（`Database.migrate()`）按版本号顺序迁移：先跑一遍 `schema.sql`（全是 `IF NOT EXISTS`，新表直接建出来），再逐级补数据。迁移在已有库上可重复执行。
  - **1 → 2**：建 `session_items`，并从已存的 `sessions.review_json` 回填：每个有 `id` 的复盘句子，`natural` 和 `original` 不同时，按 `dedupe_key` 找到没删除的错题卡就记下对应关系（和入队规则一致）。同一事务里把 `schema_version` 改成 2。

## 2. 表一览

| 表 | 一行是什么 | 主键 / 去重键 | 谁写 |
| :-- | :-- | :-- | :-- |
| `kv` | 杂项状态（`schema_version`、`last_backup_at`、`last_outbox_scan_at`；口令 `password_hash`（argon2id）、`password_set_at`；首次设置用的 `setup_code_hash`（sha256）、`setup_code_expires_ts`） | `key` | hub |
| `auth_sessions` | 一次登录 | `id_hash` = sha256(cookie 值) | 登录 / 登出 |
| `settings` | 一个设置项（值是 JSON） | `key` | `PUT /api/settings` |
| `custom_scenarios` | 一个自定义场景（只存文字） | `id` | 浏览器 |
| `sessions` | 一场练习（一通电话） | `id` = 引擎 `session/start` 给的 ULID | 引擎回调 / outbox 导入 |
| `turns` | 一轮（用户一句 + AI 回复） | `(session_id, turn_index)` | `ingest/turn`、`ingest/session` |
| `audio_clips` | 一段录音（M4A） | `(session_id, clip_id)` | `ingest/blob`、跟读上传 |
| `srs_items` | 一张复习卡（错题 / 生词） | `id`；`dedupe_key` 唯一 | 复盘入队、加生词 |
| `srs_review_logs` | 一次复习评分 | `review_id`（客户端 ULID） | `POST /api/srs/reviews`、跟读、通话用上目标表达 |
| `session_items` | 某场复盘的一句对应哪张错题卡 | `(session_id, sentence_id)` | `ingest/session`（和建卡同一事务）；v2 迁移回填 |
| `shadow_attempts` | 复盘页一次跟读（分数、录音、是否自动记了复习） | `review_id`（客户端 ULID） | `POST /api/sessions/{id}/shadow` |
| `daily_stats` | 一天的汇总 | `date_local` | 和会话 / 复习在同一事务里累加 |
| `engine_runs` | 一次引擎（自动 / 手动） | `engine_id` | 引擎控制、回调、看门狗 |
| `outbox_imports` | 导入过的一个 outbox 包 | `(source, sha256)` | outbox 导入 |
| `hmac_nonces` | 手动模式回调用过的 nonce | `nonce` | 回调验签 |
| `drive_deletions` | 还没删掉的 Drive 文件 | `path` | 清理录音、env 文件 |

## 3. 会话：状态机和幂等

```
（无） ──ingest/turn 或 ingest/blob──▶ partial ──ingest/session(finalized)──▶ finalized
                                         │  └─ingest/session(partial)──▶ partial（覆盖转写，计入统计）
                                         └─ 引擎结束 10 分钟仍是 partial 且没计入统计 ──▶ partial（source=partial_close，按 turns 计入统计）
```

- `draft` 保留给以后（浏览器在开场前先建会话）；v4.0 不产生。
- `ingest/turn`：`INSERT … ON CONFLICT(session_id, turn_index) DO UPDATE`（同一轮重发只更新文字，不重复计数）；会话不存在就建一个 `partial`。会话已 `finalized` 时忽略（返回 `duplicate: true`）。
- `ingest/session`：
  1. 已 `finalized` → 直接返回 `{"ok": true, "duplicate": true}`，什么都不改。
  2. 否则在**一个** `BEGIN IMMEDIATE` 事务里：写 `sessions`（复盘各字段 + 完整 `review_json`）→ 用请求体的 `turns`（引擎 WAL 里的最终值，覆盖）和 `review.transcript`（只补空缺）补齐 `turns` → 错题入队（`srs_items`，见第 4 节）→ 用上的目标表达记一次复习 → 更新 `daily_stats`。任一步失败整体回滚，引擎会重试或写 outbox。
  3. **统计只算一次**：`sessions.stats_counted_json` 记下这场已经加进 `daily_stats` 的量（`{"date_local", "duration_s", "word_count", "sessions": 1, "errors": {...}}`）。`partial` 升级成 `finalized` 时，先减掉旧贡献再加新贡献，所以重试、outbox 补导、先 partial 后 finalized 都不会让打卡和时长翻倍。
- 删除会话（`DELETE /api/sessions/{id}`）是软删（`deleted_at`），同时删掉它的用户录音文件；`daily_stats` 不回退（练过就是练过）；它产生的错题卡保留。

## 4. 复习（FSRS）

- 调度用 **py-fsrs 6.x**（MIT），`Scheduler(desired_retention=0.9, learning_steps=(1 min, 10 min), relearning_steps=(10 min,), enable_fuzzing=False)`。四档评分：`again`=1（忘了）、`hard`=2（模糊）、`good`=3（记得）、`easy`=4（很熟）。界面上“1 分钟 / 1 天 / 3 天 / 7 天”只是提示，真实间隔看 `GET /api/srs/due` 每张卡带的 `preview`。
- 每张卡的 FSRS 状态存在 `srs_items`：`fsrs_state`（1 learning / 2 review / 3 relearning）、`fsrs_step`、`stability`、`difficulty`、`due_at`、`last_reviewed_at`，另外冗余 `reps`、`lapses`、`interval_days` 方便展示。
- 展示用的 `state`：`new`（没复习过）、`learning`（fsrs 1 或 3）、`review`（fsrs 2 且稳定度 < 21 天）、`mastered`（fsrs 2 且稳定度 ≥ 21 天）。
- **删除后再加生词**：给旧卡的 `dedupe_key` 改用 `deleted:<旧卡 id>`，保留软删标记和历史评分。新卡用新的 id 和原生词去重键，旧离线评分不能影响新卡。
- **离线补传去重**：每次评分带客户端生成的 `review_id`（ULID）。`srs_review_logs.review_id` 是主键，重复提交直接判 `duplicate`。离线评分可能晚到、乱序：如果新来的评分时间早于这张卡的 `last_reviewed_at`，就从这张卡的全部日志按 `answered_at` 顺序**重放**一遍得到状态（关掉了 fuzzing，所以重放结果确定），否则直接在当前状态上评一次。日志写入、卡片状态、`daily_stats.reviews_done +1` 在同一事务里。
- 自动记“记得”的两种情况（`review_id` 由 hub 确定性生成，所以同样幂等）：
  - 跟读：引擎评测 `validated=true` 且 `overall ≥ 80` → `source=shadow`、`rating=good`，`review_id = "shadow:" + 前端给的 review_id`。否则不自动记，前端让使用者自评。
  - 通话里用上了目标表达（复盘 `targets[].used=true`）→ `source=call_target`、`rating=good`，`review_id = "call:" + session_id + ":" + item_id`，同时 `used_in_call_count +1`。
- **错题入队**（复盘 `sentences[]` 每句一张卡）：`dedupe_key = "e:" + 规范化(natural)`（小写、合并空白、去掉首尾标点）。已经有同一句的卡（没删）就不再新建，只把来源指向最新一场、补上缺的 `prompt_zh` / `native_clip_id`；`natural` 为空的句子不入队。生词：`dedupe_key = "v:" + 小写(word)`。
- **句子 → 卡片**：入队的同时在 `session_items` 记下 `(session_id, sentence_id) → item_id`（同一事务；重传覆盖）。因为同一个错误在以后的通话里会复用同一张卡、并把 `srs_items.source_session_id` 指向最新一场，所以每场复盘自己的对应关系单独存一张表。`GET /api/sessions/{id}` 用它给 `review.sentences[].item_id`（卡被删了就给 `null`），跟读接口在前端没传 `item_id` 时也先查这张表。
- 目标表达（`GET /api/srs/targets`、引擎 `GET /api/engine/context`）：从没删除的错题卡里挑，先挑已到期的，再按 `used_in_call_count` 少、`lapses` 多排序；同一错误类型最多 1 条；挑中后写 `last_targeted_at`。

## 5. 每日统计

- `daily_stats` 一天一行：练习时长（秒）、开口词数、场次、复习次数、错误类型计数。打卡日历、连续打卡、今日目标、14 天柱状图直接读它。
- 连续打卡：从今天（今天还没练就从昨天）往前数，`duration_s ≥ 60` 或 `reviews_done ≥ 1` 的连续天数。
- 错误类型趋势（每百词次数）、语速、口头禅这些按周聚合的图，从 `sessions` 现算（单人数据量很小）。

## 6. 引擎记录 `engine_runs`

- 一行一个引擎。同一时间最多一行“未结束”（`ended_ts IS NULL`）；`POST /api/engine/start` 在进程内锁里检查这一点（幂等启动）。
- `state`（给前端）：`starting / warming / ready / reconnecting / busy / error / stopping / off`；`stage`（引擎阶段）：`queue / gpu / deps / weights / warmup / ready / stopping / stopped / error`。映射见 docs/protocol.md §4.1。
- 令牌：`session_token` 只存 sha256（`session_token_hash`）；`client_token` 要交给浏览器，所以存原值，过了 `expires_ts`（启动 + 3 小时）接口就不再给出。手动模式两者都不存（由共享密钥派生）。
- `deadline_ts` = 启动 + 2 小时（硬上限）；hub 在 `deadline_ts + 10 分钟` 还没看到结束就 `stop_job(job_id)`。
- **强停重试**：`kv` 中的 `pending_stop:<job_id>` 包含引擎 id（孤儿可为空）、原因和下次尝试时间。发出定向停机前写入，runner 确认后删除并记录 `runner_stop_ts`。未确认会在 60 秒后重试，重启仍保留。
- `env_file_deleted`：收到 `stage=gpu` 和作业结束时各删一次 Drive 上的 `code/oral_engine.env`（`rclone deletefile --drive-use-trash=false`），删成功置 1。
- `hub_saved`：引擎 `stage=stopped` 的 `detail.sessions` 全部 `hub_saved=true` 时置 1；否则结束后 90 秒起按 `outbox_next_ts` 检查这次作业的 Drive outbox，最多 6 次（`outbox_checks`），之后 `outbox_checked=1`。

## 7. 录音

- 文件：`<data>/audio/<session_id>/<clip_id>.m4a`（跟读录音保留浏览器给的格式，`mime` 记实际类型）。`sha256` 必填，`ingest/blob` 用它判重 / 判冲突。
- 每晚把还没归档的录音 `rclone copy` 到 Drive `oral-coach/hub-audio/<session_id>/`，记 `drive_path`、`drive_synced_at`。
- 本地保留 90 天：已归档且超过 90 天的，删本地文件、记 `local_evicted_at`；之后有人播放时从 Drive 取回本地再给。
- “清理录音”（`DELETE /api/recordings`）：只删 `kind in (user, shadow)`，本地和 Drive 都删（Drive 删不掉的进 `drive_deletions` 以后重试），记 `deleted_at`；`kind=native`（地道说法，错题卡要用）不删。

## 8. ECDICT 词典库 `ecdict.db`

`hub/scripts/import_ecdict.py <ecdict.csv> <ecdict.db>` 生成（ECDICT，MIT 许可）。只有一张表：

```sql
CREATE TABLE stardict (
  word        TEXT NOT NULL PRIMARY KEY COLLATE NOCASE,
  sw          TEXT NOT NULL,      -- 只留字母数字的小写形式，用于模糊匹配
  phonetic    TEXT, definition TEXT, translation TEXT, pos TEXT,
  collins     INTEGER, oxford INTEGER, tag TEXT, bnc INTEGER, frq INTEGER,
  exchange    TEXT,               -- "p:went/d:gone/i:going/3:goes/0:go/1:p"
  detail      TEXT, audio TEXT
);
CREATE INDEX stardict_sw ON stardict(sw);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);   -- source, rows, imported_at
```

查词顺序：原词（不分大小写）→ `sw` → 词形还原（`exchange` 里的 `0:` 原形）。
