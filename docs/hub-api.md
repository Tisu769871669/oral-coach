# oral-hub 接口

网页调用常驻服务的全部接口，页面和接口同源。下文的 `https://oral.example.com` 是占位域名。引擎回调见 `docs/protocol.md`，表结构见 `docs/schema.md`。

## 0. 通用约定

| 项 | 约定 |
| :-- | :-- |
| 编码 | JSON，UTF-8。时间是带时区的 ISO 8601（服务器给 UTC：`2026-12-11T08:00:00Z`）；`date` / `date_local` 是 `YYYY-MM-DD`，按北京时间（可配置）切日；时长单位秒 |
| ID | ULID（26 位） |
| 错误 | `{"error": {"code": "…", "message": "中文说明", …附加字段}}`。常见：`400 invalid_request`、`401 unauthorized`、`403 csrf_failed`、`404 not_found`、`409 …`、`413 too_large`、`429 rate_limited`、`503 …_unavailable` |
| 分页 | `?cursor=&limit=` → `{"items": [...], "next_cursor": "…" 或 null}` |
| 登录态 | Cookie `__Host-oral_session`（`Secure; HttpOnly; SameSite=Lax; Path=/`），不是 JS 可读的。没登录或过期 → `401 unauthorized`，前端跳 `#/login` 并清掉私有缓存 |
| **改数据的请求**（POST / PUT / PATCH / DELETE） | 必须同时满足三条，否则 `403 csrf_failed`：① `Origin` 等于 `https://oral.example.com`；② `Sec-Fetch-Site: same-origin`（浏览器自动带）；③ 请求头 `X-Requested-With: oral-hub`。另外请求体是 JSON 的接口要求 `Content-Type: application/json`（上传接口用 `multipart/form-data`）。前端用同一个 `fetch` 包装函数统一加 ②③ 以外的头即可（`credentials: "same-origin"`） |
| 缓存 | 所有 `/api/*` JSON 默认 `Cache-Control: no-store`。例外：`/api/dict/*`（`private, max-age=86400`）、形象素材和 vendor（`private, max-age=31536000, immutable` + `Vary: Cookie`）、录音（`private, max-age=31536000, immutable`）。**Service Worker 永远不缓存** `/api/engine/*`、`/api/auth/*`、`/api/me`；登出或任一接口 401 时清空私有缓存 |
| SSE | 和引擎同一种帧：`id: <递增整数>`、`event: message`、`data: <JSON>`，JSON 里 `type` 区分；每 15 s 一行 `: keepalive`；响应头 `Cache-Control: no-cache, no-transform`、`X-Accel-Buffering: no`。用 `fetch()` + `ReadableStream` 读（同源，cookie 自动带） |
| 安全头 | 所有响应：`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`X-Frame-Options: DENY`；HTML 另有 CSP（第 12 节） |

前端 fetch 包装示例：

```js
async function hub(path, {method = "GET", json, body, headers = {}} = {}) {
  const h = {...headers};
  if (method !== "GET") h["X-Requested-With"] = "oral-hub";
  if (json !== undefined) { h["Content-Type"] = "application/json"; body = JSON.stringify(json); }
  const r = await fetch(path, {method, body, headers: h, credentials: "same-origin"});
  if (r.status === 401) { /* 清私有缓存 → #/login */ }
  if (!r.ok) throw Object.assign(new Error("hub"), {status: r.status, ...(await r.json().catch(() => ({})))});
  return r.status === 204 ? null : r.json();
}
```

## 1. 登录

### `POST /api/auth/login`

```json
{"password": "<使用者的口令>", "remember": true}
```

- `200 {"ok": true, "expires_at": "2027-01-10T08:00:00Z"}`，同时 `Set-Cookie`。`remember=true` → 30 天；`false` → 12 小时（浏览器关掉也会失效）。
- 口令错：`401 {"error": {"code": "bad_password", "message": "口令不对", "remaining": 3}}`（`remaining` = 这个 IP 被限速前还能试几次）。
- 限速：同一 IP（按 Cloudflare 给的 `CF-Connecting-IP`）5 分钟内错 5 次 → 锁 5 分钟；全站 10 分钟内错 50 次 → 全站锁 5 分钟。`429 {"error": {"code": "rate_limited", "message": "尝试太频繁，请 5 分钟后再试", "retry_after": 287}}` + `Retry-After` 头。
- 口令只以 argon2id 哈希保存：使用者在 `/setup` 设的存在数据库 `kv.password_hash`；服务器 EnvironmentFile 里的 `ORAL_HUB_PASSWORD_HASH` 如果有，优先用它。

### 首次设置口令（“待设置”状态）

服务器上既没有 env 里的口令哈希、数据库里也没有口令时，hub 处于“待设置”状态。这时能访问的只有：

- `GET /setup`：**前端的 `index.html`**（`Cache-Control: no-store`），前端看到路径是 `/setup` 就显示自己的设置页（按设计稿做的那一版）。`/setup#code=<设置码>` 会自动填好设置码，并立刻从地址栏和历史记录里去掉。
- 前端外壳：`GET /`、`/index.html`（同样是 `index.html`，前端调 `/api/me` 拿到 `503 setup_required` 后切到设置页），以及构建产物里真实存在的静态文件（`sw.js`、`js/`、`css/`、字体、图标、`vendor/`）。外壳本来就是公开的、不含私有内容，放行不会多暴露什么；形象素材和 Cubism Core 在 `/api/*` 下，照样拦着。
- `GET /api/setup/status`、`POST /api/setup`、`GET /healthz`；`GET /setup/account.js`（兜底页面的脚本）。

其他 `/api/*` 一律 `503 {"error": {"code": "setup_required", "message": "…"}}`；其他页面和不存在的文件 `303` 跳到 `/setup`。前端收到 `setup_required` 时切到自己的 `#/setup`。

**hub 自带的简易设置页只作兜底**：`ORAL_HUB_WEBAPP_DIR` 下没有 `index.html`（前端没构建或目录配错）时，`/setup` 返回 hub 自带的那一页，功能相同。理由：两套页面调的是同一组接口、同样的安全校验，保留它几乎没有成本；删掉的话，前端产物一旦缺失，使用者就没法完成首次设置，只能上服务器用命令行生成哈希。正常部署时使用者看到的一定是前端那一版。

- `GET /api/setup/status` → `{"setup_required": true, "code_expires_at": "2026-12-12T08:00:00Z", "min_length": 12}`（不需要登录）。
- `POST /api/setup`（CSRF 三项校验照常；按 IP 限速，5 分钟错 5 次锁 5 分钟）：

```json
{"code": "<一次性设置码>", "password": "<新口令>", "password2": "<再输一遍>"}
```

  - 成功：`200 {"ok": true, "expires_at": "…"}` + `Set-Cookie`（直接登录，30 天）。设置码作废。
  - `401 bad_code`（带 `remaining`）、`401 code_expired`、`400 invalid_password`（少于 12 个字符或两遍不一致）、`409 already_set`、`429 rate_limited`。

### `POST /api/auth/password`（修改口令，要登录）

```json
{"current": "<当前口令>", "password": "<新口令>", "password2": "<再输一遍>"}
```

- 成功：`200 {"ok": true, "signed_out_sessions": 2}`，当前设备保持登录，其他设备全部退出。
- `401 bad_password`（带 `remaining`，和登录共用限速）、`400 invalid_password`、`429 rate_limited`。
- 口令写在服务器配置文件里（`GET /api/me` 的 `features.password_change=false`）时 → `409 password_managed_by_env`，设置页应把“修改口令”置灰并说明。
- hub 也自带一个备用页面 `GET /password`。

### `POST /api/auth/logout`

`{}` → `200 {"ok": true}`，服务端作废这次登录并清 Cookie。前端随后清空 Cache Storage 里的私有缓存（形象素材、学习数据）。

### `GET /api/me`

前端启动先调。

```json
{"ok": true, "user": {"name": "使用者"}, "timezone": "Asia/Shanghai", "today": "2026-12-11",
 "server_time": "2026-12-11T08:00:00Z", "session_expires_at": "2027-01-10T08:00:00Z",
 "features": {"engine_auto": true, "engine_manual": true, "dict": true, "password_change": true}}
```

`features.password_change`：口令存在数据库里（网页可改）时为 true，写在服务器配置文件里时为 false。`features.engine_auto=false` 表示服务器上没配 colab-autolab（只能手动连接）；`engine_manual=false` 表示没配共享密钥；`dict=false` 表示还没导入 ECDICT。

## 2. 目录和设置

### `GET /api/catalog`

```json
{"characters": [
   {"id": "maple", "display_name": "小枫", "name_en": "Maple", "nickname": "…", "tagline_zh": "…", "emoji": "✨",
    "theme": {"primary": "#C4633F", "secondary": "#…", "text": "#…", "stage_gradient": ["#…", "#…", "#…"]},
    "renderer": "sprite2d", "renderer_config": {"…": "角色 JSON 里 sprite2d / live2d 的公开字段"},
    "avatar": {"available": true, "version": "3f9a1c2b7d4e", "manifest_url": "/api/avatars/maple/manifest.json",
               "thumb_url": "/api/avatars/maple/3f9a1c2b7d4e/_thumb_128.webp"}},
   {"id": "tide", "display_name": "小汐", "renderer": "live2d", "…": "…",
    "avatar": {"available": true, "version": "8c1d…", "manifest_url": "/api/avatars/tide/manifest.json",
               "thumb_url": null}}],
 "scenarios": [
   {"key": "free_talk", "title": "日常闲聊", "en": "Free Talk", "sub": "爱好、日常、周末计划", "icon": "coffee", "timed": false, "is_new": false},
   {"key": "ielts", "title": "雅思口语模考", "en": "IELTS Speaking", "sub": "Part 1 / 2 / 3 · 计时 · band 估分", "icon": "exam", "timed": true, "is_new": true},
   {"key": "custom", "title": "自定义场景", "en": "Custom", "sub": "一句话描述你想练的", "icon": "wand", "timed": false, "is_new": true}],
 "levels": [{"key": "A2", "hint": "简单句、慢一点、多给提示"}, {"key": "B1", "hint": "…"}, {"key": "B2", "hint": "…"}, {"key": "C1", "hint": "…"}],
 "modes": [{"key": "coach", "title": "Coach 分段"}, {"key": "duplex", "title": "Duplex 全双工"}],
 "vendor": {"cubism_core_url": "/api/vendor/5d2e…/live2dcubismcore.min.js"},
 "limits": {"engine_hard_limit_s": 7200, "engine_idle_timeout_s": 900, "recording_local_days": 90}}
```

场景 key 一共 9 个：`free_talk`、`ielts`、`tech_interview`、`academic_defense`、`conference`、`work_standup`、`travel_daily`、`small_talk`、`custom`。素材不可用时 `avatar.available=false`、`version=null`，前端用“纯语音模式”角色卡。

`avatar.thumb_url`：128×128 的 WebP 缩略图（几 KB，列表和角色卡用），`assets sync` 时预生成：素材目录里有 `thumb.webp` / `thumb.png` 就用它（居中裁成正方形），否则立绘按 manifest 的 `face_box` 裁脸部。没有可用来源时为 `null`（Live2D 没放 `thumb.png` 就是这样），前端显示主题色图标。和其他素材文件一样在登录门禁后面，URL 带内容版本号（`private, immutable`）。

### `GET /api/settings`

```json
{"settings": {
   "character": "maple", "scenario": "free_talk", "mode": "coach", "level": "B1", "speed": 1.0,
   "view": "bubbles", "auto_translate": true, "zh_triggers_help": true, "guide_targets": true,
   "daily_goal_min": 20, "reminder_time": null, "theme": "system", "reduce_motion": false,
   "ready_notify": true, "custom_scenario_id": null},
 "updated_at": "2026-12-11T08:00:00Z"}
```

### `PUT /api/settings`

只传要改的键（合并），返回完整设置（同 GET）。校验：`mode ∈ coach|duplex`，`level ∈ A2|B1|B2|C1`，`speed` 0.7–1.2，`view ∈ bubbles|subtitles`，`theme ∈ system|light|dark`，`daily_goal_min` 5–180，`reminder_time` 为 `HH:MM` 或 null，`character` / `scenario` 必须在 catalog 里，`custom_scenario_id` 必须存在。未知键或值非法 → `400 {"error": {"code": "invalid_setting", "message": "…", "field": "speed"}}`。**没有“空闲关机分钟数”**（固定 15 分钟）。

```json
{"character": "tide", "level": "B2"}
```

### 自定义场景（只存文字，不做在线预览）

- `GET /api/scenarios/custom` → `{"items": [{"id": "01JF…", "title": "和房东谈退押金", "prompt_zh": "我要搬家了，想和房东礼貌地谈退押金", "level": null, "created_at": "…", "updated_at": "…"}]}`
- `POST /api/scenarios/custom` `{"title": "和房东谈退押金", "prompt_zh": "…", "level": "B1"}` → `201` 单条。`title` ≤ 40 字，`prompt_zh` ≤ 500 字，最多 50 条（`409 too_many`）。
- `PUT /api/scenarios/custom/{id}` 同字段（部分更新）→ 单条。
- `DELETE /api/scenarios/custom/{id}` → `{"ok": true}`。

开聊时前端把 `prompt_zh` 作为 `custom_prompt` 传给引擎 `session/start`（docs/protocol.md §5.2）。

## 3. 首页

### `GET /api/me/home`

一次请求出首页（引擎状态另取 `GET /api/engine/status`）。

```json
{"today": {"date": "2026-12-11", "goal_min": 20, "practice_s": 842, "sessions": 1, "reviews": 13, "goal_met": false},
 "streak": {"current": 5, "longest": 12},
 "week": [{"date": "2026-12-05", "practice_s": 0, "met": false}, "… 共 7 天，最后一天是今天"],
 "srs": {"due_error": 8, "due_vocab": 5,
         "preview": {"id": "01JE…", "item_type": "error", "original": "He very like my idea.", "natural": "He really liked my idea.", "prompt_zh": "他很喜欢我的点子。"}},
 "targets": [{"item_id": "01JE…", "expression": "look forward to doing", "natural": "I'm looking forward to seeing you.", "prompt_zh": "我很期待见到你。", "category": "collocation"}],
 "recent_sessions": [ "… 同 GET /api/sessions 的列表项，最多 3 条" ],
 "pending_sync": {"sessions": 0, "message": null}}
```

`pending_sync.sessions > 0` 时显示“N 次复盘待同步（已写到 Drive outbox，云端会自动补导入）”。

## 4. 会话和复盘

### `GET /api/sessions?cursor=&limit=20`

```json
{"items": [
  {"id": "01JF9A0B1C2D3E4F5G6H7J8K9M", "character": "maple", "scenario": "free_talk", "custom_title": null,
   "mode": "coach", "level": "B1", "started_at": "2026-12-11T11:32:00Z", "date_local": "2026-12-11",
   "duration_s": 842, "words": 486, "turns": 18, "status": "finalized", "error_count": 4,
   "overall": 76, "ielts_band": null, "pron_validated": false, "has_review": true}],
 "next_cursor": "MjAyNi0xMi0xMVQxMTozMjowMFp8MDFKRjlB…"}
```

`status`：`finalized`（有完整复盘）或 `partial`（引擎中途断了，只有转写；界面标“复盘未完成”）。前端按 `date_local` 分“今天 / 昨天 / 更早”。

### `GET /api/sessions/{id}`

返回 docs/protocol.md §7 的复盘 JSON 原样，外加 hub 字段：

```jsonc
{"id": "01JF9A…", "status": "finalized", "source": "hub",        // hub | outbox | partial_close
 "review": { /* docs/protocol.md §7 全部字段；sentences[] 每句多一个 "item_id": "01JE…" | null */ },
 "audio": {                                                       // clip_id → 可直接放进 <audio src>
   "01JF9A2…": {"url": "/api/sessions/01JF9A…/audio/01JF9A2…", "kind": "user", "duration_s": 2.48, "available": true},
   "01JF9A7…": {"url": "/api/sessions/01JF9A…/audio/01JF9A7…", "kind": "native", "duration_s": 1.9, "available": true}},
 "shadows": [{"review_id": "01JFC…", "sentence_id": "c1", "clip_id": "01JFB…", "url": "/api/sessions/01JF9A…/audio/01JFB…", "scores": {"overall": 84, "validated": false}, "created_at": "…"}],
 "review_error": null}
```

- `review.sentences[].item_id`：这一句进了错题本的哪张卡（hub 加的字段，存在 `session_items` 表里，见 docs/schema.md §4）。这句没生成卡（`natural` 和原句一样）或者卡已被删除时为 `null`。跟读不够 80 分（或分数不可信）时前端用它让使用者自评（`POST /api/srs/reviews`）；为 `null` 时不显示自评按钮。
- `status=partial` 时 `review` 可能只有 `transcript`（从已收到的 `ingest/turn` 拼出来），`summary_zh` 为空。
- `pron_validated=false` 时前端不显示发音分和音素明细；`fluency_validated=false` 时不显示流利度分（客观指标照常显示）。
- `audio[clip].available=false`：录音已被“清理录音”删掉。

### `GET /api/sessions/{id}/audio/{clip_id}`

`audio/mp4`（M4A/AAC）。支持 `Range` → `206 Partial Content`（iOS Safari 需要）。`Cache-Control: private, max-age=31536000, immutable`。本地已按 90 天规则清掉、但 Drive 上有归档的，hub 先从 Drive 取回再给（第一次会慢几秒）。已删除 → `404`。

### `POST /api/sessions/{id}/shadow`（跟读结果）

`multipart/form-data`：

| 字段 | 说明 |
| :-- | :-- |
| `meta` | JSON 字符串：`{"review_id": "01JFC…", "sentence_id": "c1", "item_id": "01JE…" 或 null（null 时 hub 按 `session_items` 再按 `natural` 找卡）, "answered_at": "…", "scores": {"overall": 84, "validated": false, "srs_passed": null}}`。`scores` 直接用引擎 `/avatar/api/assess` 的结果（`overall`、`validated`、`srs.passed`） |
| `audio` | 可选，跟读录音（`audio/mp4` 或 `audio/webm`，≤ 2 MB） |

响应：

```json
{"ok": true, "clip_id": "01JFC…", "srs": {"applied": false, "item_id": "01JE…", "rating": null, "reason": "not_validated"}}
```

- 只有 `validated=true` 且 `overall ≥ 80` 时 hub 自动给这张卡记一次“记得”（`srs.applied=true, rating="good"`）；否则 `applied=false`，前端弹四档自评，再走 `POST /api/srs/reviews`。
- 同一个 `review_id` 重发 → 返回第一次的结果（幂等）。
- 引擎没开时前端也可以只传录音（`scores` 为 null），对比播放照常能用。

### `DELETE /api/sessions/{id}`

`{"ok": true}`。从记录里删掉，同时删这场的用户录音；练习时长和错题卡保留。

## 5. 复习（错题本 / 生词本）

卡片对象（`GET /api/srs/due`、`/api/srs/items` 等都用它）：

```jsonc
{"id": "01JE…", "item_type": "error",                 // error | vocab
 "prompt_zh": "他很喜欢我的点子。", "original": "He very like my idea.", "natural": "He really liked my idea.",
 "expression": null, "categories": ["collocation", "tense"], "explanation_zh": "very 不能直接修饰动词……",
 "native_audio_url": "/api/sessions/01JF9A…/audio/01JF9A7…",   // 可能为 null
 "word": null, "ipa": null, "pos": null, "zh": null, "example_en": null, "example_zh": null,
 "source": {"session_id": "01JF9A…", "scenario": "free_talk", "date_local": "2026-12-11"},
 "state": "learning", "due_at": "2026-12-11T09:00:00Z", "reps": 1, "lapses": 0, "interval_days": 0.007,
 "last_reviewed_at": "2026-12-11T08:50:00Z",
 "preview": {"again": 60, "hard": 480, "good": 600, "easy": 1036800}}   // 各档评分后的下一次间隔（秒）
```

### `GET /api/srs/summary`

```json
{"due": {"error": 8, "vocab": 5, "total": 13}, "est_minutes": 4,
 "states": {"new": 3, "learning": 4, "review": 10, "mastered": 6},
 "by_type": {"error": {"new": 2, "learning": 3, "review": 7, "mastered": 4}, "vocab": {"new": 1, "learning": 1, "review": 3, "mastered": 2}},
 "tomorrow_due": 6,
 "recent": ["… 卡片对象，最近收进来的 5 张"]}
```

### `GET /api/srs/due?type=error|vocab|all&limit=50`

`{"items": [卡片…], "total_due": 13, "server_time": "…"}`。按到期时间排序；包含今天（北京时间）结束前到期的卡。前端整批缓存进 IndexedDB 供离线复习。

### `GET /api/srs/items?type=&state=&cursor=&limit=50`

列表（复习页的“最近收进来”“掌握程度”下钻），按创建时间倒序。

### `GET /api/srs/targets?limit=3`

给下一通电话引导用上的表达（同时也是引擎 `GET /api/engine/context` 的数据源）：

```json
{"targets": [{"item_id": "01JE…", "expression": "look forward to doing", "natural": "I'm looking forward to seeing you.", "prompt_zh": "我很期待见到你。", "category": "collocation"}]}
```

开聊时前端把它原样放进引擎 `session/start` 的 `targets`。

### `POST /api/srs/reviews`（批量，支持离线补传）

```json
{"reviews": [
  {"review_id": "01JFD0A…", "item_id": "01JE…", "rating": "good", "answered_at": "2026-12-11T08:51:10+08:00",
   "spoken_score": null, "source": "flashcard", "duration_ms": 5200},
  {"review_id": "01JFD0B…", "item_id": "01JE…", "rating": "again", "answered_at": "2026-12-11T08:51:30+08:00"}]}
```

```json
{"applied": 1, "duplicate": 1, "rejected": 0,
 "results": [
   {"review_id": "01JFD0A…", "status": "applied", "item": {"id": "01JE…", "state": "review", "due_at": "2026-12-14T08:51:10Z"}},
   {"review_id": "01JFD0B…", "status": "duplicate"}]}
```

- `rating`：`again | hard | good | easy`（也接受 1–4）。`review_id` 由前端生成 ULID，评分时就生成、存在 IndexedDB 里；联网后（`online`、`visibilitychange`、启动时）整批补传。一批最多 500 条。
- 已经收到过的 `review_id` → `duplicate`（不再改卡片）；卡片不存在或已删除 → `rejected`（`error: "item_not_found"`，前端丢掉这条）；`answered_at` 晚于服务器时间 10 分钟以上 → 按服务器时间算。
- 乱序到达也没关系：hub 会按 `answered_at` 重放这张卡的全部评分（docs/schema.md §4）。

### `POST /api/vocab`（加入生词本）

```json
{"word": "bottleneck", "zh": "瓶颈", "ipa": "/ˈbɑːtlnek/", "pos": "n.",
 "example_en": "The database is the main bottleneck.", "source_session_id": "01JF9A…", "source": "dict"}
```

只有 `word` 必填，其余缺的从 ECDICT 补。`201` 返回卡片；已经在生词本里 → `200`，卡片加 `"existing": true`。`source`：`dict`（点词释义）/ `help`（帮我说）/ `manual`。

### `DELETE /api/srs/items/{id}`

`{"ok": true}`（软删，复习记录保留）。

## 6. 进度

| 接口 | 响应 |
| :-- | :-- |
| `GET /api/stats/overview?range=7d\|30d\|all` | `{"range": "7d", "practice_s": 5400, "practice_s_prev": 4200, "practice_change_pct": 28.6, "words": 3120, "words_prev": 2800, "sessions": 6, "reviews": 80, "streak": {"current": 5, "longest": 12}, "cefr": {"estimate": "B1+", "estimated": true}}`（`*_prev` 是上一个同长区间；`all` 时为 null） |
| `GET /api/stats/daily?days=14` | `{"goal_min": 20, "days": [{"date": "2026-11-28", "practice_s": 1260, "words": 640, "sessions": 2, "reviews": 10}, …]}`（含今天，最旧在前） |
| `GET /api/stats/calendar?weeks=18` | `{"start": "2026-08-10", "end": "2026-12-11", "goal_min": 20, "days": [{"date": "2026-08-10", "practice_s": 0, "reviews": 0, "level": 0}, …]}`（`start` 是周一；`level` 0–4：0 没练，1 < 目标一半，2 < 目标，3 ≥ 目标，4 ≥ 目标两倍） |
| `GET /api/stats/errors?weeks=8` | `{"categories": ["tense", "article", "collocation", "chinglish", "preposition", "agreement", "word_order", "fluency", "other"], "weeks": [{"week_start": "2026-10-19", "words": 2100, "per100": {"tense": 4.8, "article": 3.6, "…": 0}}, …]}` |
| `GET /api/stats/cefr` | `{"current": "B1+", "estimated": true, "history": [{"month": "2026-09", "cefr": "B1"}, …]}`（复盘里 LLM 估计的 CEFR，按月取众数；界面标“仅供参考”） |
| `GET /api/stats/fluency?weeks=8` | `{"weeks": [{"week_start": "…", "wpm": 108.0, "fillers_per100": 2.1, "pauses_gt1s_per_min": 1.0, "sessions": 3}, …]}` |

没有数据的周 / 天也会返回（值为 0 或 null），方便画图。

## 7. 离线词典

### `GET /api/dict/{word}`

```json
{"word": "bottleneck", "lemma": "bottleneck", "ipa": "/ˈbɒtlnek/", "pos": ["n."],
 "zh": ["n. 瓶颈；障碍物"], "en": ["a narrow junction where traffic is congested"],
 "tags": ["cet6", "ielts"], "collins": 2, "oxford": false, "frq": 12034, "cefr": null,
 "forms": {"plural": "bottlenecks"},
 "examples": [{"en": "The database is the main bottleneck.", "session_id": "01JF9A…"}],
 "in_vocab": false, "vocab_item_id": null}
```

- 查找顺序：原词（不分大小写）→ 去掉标点 → 词形还原（`went` → `go`，`lemma` 字段给出原形）。
- `examples` 来自你自己的对话（最多 3 条），ECDICT 本身没有例句。`cefr` 目前恒为 null（ECDICT 没有 CEFR 分级；`tags` 里有 `cet4/cet6/ielts/toefl/gre` 等考试标签可以代替显示）。
- 查不到 → `404 {"error": {"code": "not_found", "message": "词典里没有这个词"}}`；词典库还没导入 → `503 dict_unavailable`。
- `Cache-Control: private, max-age=86400`：Service Worker 可以缓存常用词供离线查。

## 8. 形象素材和 vendor（都要登录）

素材由 hub 从 Drive 同步到本地盘、离线预处理（`.br` / `.gz` 压缩版、手机用 2048 贴图），URL 带内容哈希版本号。

### `GET /api/avatars/{character}/manifest.json`

`Cache-Control: private, no-cache` + `Vary: Cookie`（很小，每次都问；内容变了版本号就变）。

立绘（sprite2d）：

```json
{"character": "maple", "renderer": "sprite2d", "version": "3f9a1c2b7d4e",
 "base_url": "/api/avatars/maple/3f9a1c2b7d4e/", "total_bytes": 5312000,
 "sprite2d": {"…": "v3 public_manifest 同结构，所有文件都是绝对 URL，例如 \"base\": \"/api/avatars/maple/3f9a1c2b7d4e/base.webp\""},
 "credit": "立绘：… · CC BY-NC-SA 4.0",
 "files": [{"path": "base.webp", "url": "/api/avatars/maple/3f9a1c2b7d4e/base.webp", "bytes": 182300}]}
```

Live2D（小汐）：

```json
{"character": "tide", "renderer": "live2d", "version": "8c1d0e9f2a3b",
 "base_url": "/api/avatars/tide/8c1d0e9f2a3b/",
 "live2d": {"model_url": "/api/avatars/tide/8c1d0e9f2a3b/%E5%A4%A7%E8%82%A5%E9%B1%BC.model3.json",
            "mobile_textures": "_mobile_2048", "core_url": "/api/vendor/5d2e…/live2dcubismcore.min.js",
            "…": "角色 JSON 里 live2d 的公开字段（params、layout、mouth_gain …）"},
 "credit": "",
 "total_bytes": 64800000, "mobile_bytes": 21500000,
 "files": [{"path": "model.moc3", "url": "…", "bytes": 16000000, "encodings": ["br", "gzip"]}]}
```

- 手机默认用 `_mobile_2048/` 下同路径的贴图（和 v3 `stage_live2d.js` 一样：`mobile_textures` 非空就把贴图路径前面加这个目录）。
- 素材不可用 → `404 {"error": {"code": "avatar_unavailable", "message": "…"}}`，前端走纯语音模式。

### `GET /api/avatars/{character}/{version}/{path}`

- 文件本体。`Cache-Control: private, max-age=31536000, immutable`、`Vary: Cookie, Accept-Encoding`。`.json` / `.moc3` / `.js` 有预压缩版：请求带 `Accept-Encoding: br` 或 `gzip` 就直接给压缩版（`Content-Encoding`），服务器不现场压缩。
- 版本号不是当前版或上一版 → `404`（前端重新拉 manifest）。路径只允许素材目录里的文件，后缀白名单：`.json .moc3 .png .webp .js .txt .md`。
- `_thumb_128.webp`：hub 生成的缩略图（见 `GET /api/catalog` 的 `avatar.thumb_url`）。

### `GET /api/vendor/{version}/live2dcubismcore.min.js`

Live2D Cubism Core（专有，不进仓库，不公开）。同上的缓存头。URL 从 `GET /api/catalog` 的 `vendor.cubism_core_url` 拿。

## 9. 录音管理

### `GET /api/recordings/usage`

```json
{"user": {"count": 412, "bytes": 9123000}, "shadow": {"count": 38, "bytes": 812000}, "native": {"count": 120, "bytes": 2400000},
 "local_days": 90, "drive_archived": 520}
```

### `DELETE /api/recordings?before=2026-11-01`

删除**你自己的**录音（`user` 和 `shadow`），本地和 Drive 归档都删；**保留地道说法音频**（错题卡要用）。`before` 可选（`date_local`，不含当天），不给就全删。

```json
{"ok": true, "deleted": {"count": 412, "bytes": 9123000}, "drive_pending": 0}
```

`drive_pending > 0`：Drive 上还有文件没删掉（rclone 暂时不可用），后台会继续重试。

## 10. 导出和同步状态

- `GET /api/export` → `application/json` 附件 `oral-coach-export-20261211.json`：`{"exported_at", "schema_version", "settings", "custom_scenarios", "sessions": [含 review], "srs_items", "srs_review_logs", "daily_stats"}`（不含音频）。
- `GET /api/sync` → `{"outbox": {"last_scan_at": "…", "last_imported_at": "…", "pending_runs": 0}, "partial_sessions": 1, "backup": {"last_ok_at": "…"}}`。
- `POST /api/sync/outbox` `{}` → `202 {"ok": true, "queued": true}`：马上去 Drive outbox 检查一次（设置页“立即同步”）。

## 11. 引擎控制

引擎 `state`（给页面用）：`off / starting / warming / ready / reconnecting / busy / error / stopping`。`stage`：`queue / gpu / deps / weights / warmup / ready / stopping / stopped / error`。

状态快照（`GET /api/engine/status` 的响应，也是 SSE `status` 事件的内容）：

```jsonc
{"engine_id": "01JF8Z6Q3W8K2M5N7P9R1T3V5X", "mode": "auto",       // auto | manual | null（没有引擎）
 "state": "starting", "stage": "weights", "progress": 0.42,
 "message": "下载 Qwen3-14B 权重 3.5 / 8.4 GB",
 "eta_s": 260,                                                    // 预计还要多久就绪（粗估）
 "stages": [{"stage": "queue", "status": "done"}, {"stage": "gpu", "status": "done"}, {"stage": "deps", "status": "done"},
            {"stage": "weights", "status": "active", "progress": 0.42, "eta_s": 140}, {"stage": "warmup", "status": "pending", "eta_s": 90}],
 "gpu": "NVIDIA L4", "engine_url": null,
 "started_at": "2026-12-11T08:00:00Z", "deadline": "2026-12-11T10:00:00Z", "expires_at": "2026-12-11T11:00:00Z",
 "idle_s": null, "idle_shutdown_in_s": null, "hard_remaining_s": 6900,
 "conversation_state": null, "active_session": null, "last_heartbeat_at": null,
 "capabilities": null,
 "error": null,                       // {"code": "approval_required"|"busy"|"start_failed"|"stage_timeout"|"lost"|…, "message": "…", "reasons": [...]}
 "busy": null,                        // {"holder": "other-job", "eta": "2026-12-11T09:10:00Z" 或 null}
 "can_start": false, "can_stop": true,
 "server_time": "2026-12-11T08:04:20Z"}
```

- `state=busy`：GPU 槽位被别的任务占着（`busy.holder` 是占用者的项目名）。前端提示“空出来时通知我”，不抢；使用者可以再点启动重试。
- `state=error` + `error.code=approval_required`：colab-autolab 的审批红线拦下了（例如余额过低、超出单次预算），`error.reasons` 是具体原因，原样展示给使用者。hub 永远不绕过（`approved=False`）。
- `state=reconnecting`：60 秒没收到引擎心跳；3 分钟还没有，hub 会去查 runner，必要时强制停机。
- 就绪后显示的“剩余时长”用 `hard_remaining_s`（2 小时硬上限，**不能续**）；“继续练习”按钮直接调引擎 `POST {ENGINE}/avatar/api/engine/keepalive`（只重置 15 分钟空闲计时），hub 不中转。

### `GET /api/engine/status`

返回上面的快照。没有引擎时 `{"engine_id": null, "state": "off", "stage": null, "can_start": true, …}`。

### `GET /api/engine/events`（SSE）

建连后第一帧立刻推当前快照，之后状态一变就推：

```
id: 1
event: message
data: {"type": "status", "engine_id": "01JF…", "state": "starting", "stage": "queue", "…": "同快照"}

id: 2
event: message
data: {"type": "notice", "level": "info", "code": "ready", "message": "对话引擎已就绪"}

: keepalive
```

`notice.code`：`ready`（可发 PWA 通知）、`idle_warning`、`max_duration_warning`、`stopped`、`busy`、`error`、`outbox_imported`。断线后前端重连即可（会先收到最新快照）。

### `POST /api/engine/start`

`{}` → `202`：

```json
{"ok": true, "engine_id": "01JF8Z6Q3W8K2M5N7P9R1T3V5X", "state": "starting", "stage": "queue", "existing": false}
```

- **幂等**：已经有一个没结束的引擎（启动中 / 就绪 / 重连中）时直接返回它，`existing: true`，`200`。连点两次不会开两台。
- 正在关机 → `409 {"error": {"code": "engine_stopping", "message": "上一台引擎正在关机，请稍等"}}`。
- 服务器没配 colab-autolab → `503 engine_auto_unavailable`（只能手动连接）。
- 提交给 colab-autolab 要查余额、上传代码，可能要几十秒，所以接口**先返回**，结果从状态里看：排上了 → `stage` 往后走；GPU 被占 → `state=busy`；审批红线 → `state=error, error.code=approval_required`。

### `POST /api/engine/stop`

`{"reason": "user"}` → `202 {"ok": true, "state": "stopping"}`。hub 先请引擎正常收尾（复盘 → 回传），最多等 4 分钟，超时强制停机。没有引擎时 `200 {"ok": true, "state": "off"}`。幂等。

通话页“结束并关闭引擎”更推荐直接调引擎 `session/finish {shutdown: true}`（先出这场的复盘再关机），这个接口用于首页 / 设置里的“关机”。

### `GET /api/engine/connection`

就绪（或预热、重连中）时给浏览器连引擎用的地址和令牌：

```json
{"engine_id": "01JF8Z6Q3W8K2M5N7P9R1T3V5X", "engine_url": "https://0123abcd4567ef89.gradio.live",
 "client_token": "<43 字符 base64url>", "expires_at": "2026-12-11T11:00:00Z", "mode": "auto",
 "capabilities": {"coach": true, "duplex": true, "assess": false, "help": true, "translate": true, "tts": true}}
```

- `Cache-Control: no-store`；前端只放内存，不写 localStorage / Cache Storage。
- 还没有地址 → `409 {"error": {"code": "engine_not_ready", "message": "引擎还没就绪"}}`；引擎结束或令牌过期后不再给出。
- `client_token` 只能访问引擎（Bearer），不能写 hub。

### `POST /api/engine/manual`（手动连接）

使用者自己在 Colab 里开笔记本时用。只填地址和 `engine_id`，**不贴任何令牌**（hub 用共享密钥自己派生）：

```json
{"engine_url": "https://0123abcd4567ef89.gradio.live", "engine_id": "01JF8Z6Q3W8K2M5N7P9R1T3V5X"}
```

- hub 校验地址（只接受 `https://<子域名>.gradio.live`，子域名是单个 DNS 标签：小写字母和数字，中间可以有 `-`，不能有点号；正则和引擎 `hub_client.GRADIO_LIVE_RE` 相同，用 fullmatch），用派生出的 `client_token` 探活（不跟随重定向、5 秒超时），`engine_id` 对得上才登记。成功 → `200` 返回状态快照（`mode: "manual"`）。
- `400 invalid_engine_url` / `400 invalid_engine_id`；`502 {"error": {"code": "probe_failed", "message": "连不上这个地址，或者 engine_id 不对"}}`；已有自动引擎在跑 → `409 engine_busy`；服务器没配共享密钥 → `503 engine_manual_unavailable`。限速：同一 IP 每分钟 10 次。
- 通常不需要手动连：笔记本开起来后会自己用 HMAC 签名向 hub 登记，首页会直接变成“就绪”。

## 12. 页面和静态文件

- `GET /`、`/index.html`、其他非 `/api/` 路径：前端构建产物（`cd webapp && npm run dist` 生成的 `webapp/dist/`；目录由 `ORAL_HUB_WEBAPP_DIR` 配置，默认就是仓库里的 `webapp/dist`）。页面外壳**不需要登录**（登录态由 `GET /api/me` 判断），所以壳里不能有任何私有内容。
- **预压缩**：`npm run dist` 给每个文本文件（`.html .js .css .svg .json .webmanifest .txt`）生成 `<文件>.br`（brotli 11）和 `<文件>.gz`（gzip 9）。hub 按请求的 `Accept-Encoding` 直接发预压缩的文件（`br` 优先，其次 `gzip`，`q=0` 视为不接受），带 `Content-Encoding` 和 `Vary: Accept-Encoding`；不在线压缩。压缩版比原文件旧（有人手改了 dist）时不用它。`.br` / `.gz` 本身不能直接访问（`404`）。外壳约 1.6 MB 文本压缩后约 390 KB。
- **缓存（按版本号）**：`npm run dist` 同时写 `release.json`：`{"release": "<sw.js 的 RELEASE>", "files": {"<路径>": {"sha256", "bytes", "br", "gz"}}}`。hub 的 `ETag` 就用文件的内容哈希（压缩版加 `-br` / `-gz` 后缀），外壳文件一律 `Cache-Control: no-cache`：浏览器每次用 `If-None-Match` 问一下，没变就是 `304`，发了新版立刻生效，不会出现新 `index.html` 配旧 `js` 的情况。Service Worker 另外按 `oc-shell-<release>` 整包缓存同一版本（离线可开）。文件名里带内容哈希（`*.<8 位以上 hex>.js|css|…`）的给 `public, max-age=31536000, immutable`。`sw.js` 另带 `Service-Worker-Allowed: /`。
- 找不到的路径：带扩展名 → `404`；不带扩展名 → 回落到 `index.html`（SPA）。
- HTML 的 CSP（可用 `ORAL_HUB_CSP` 覆盖）：`default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob: data:; connect-src 'self' https://*.gradio.live wss://*.gradio.live; worker-src 'self' blob:; font-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`。前端要是需要别的（例如 Cubism Core 需要 `'unsafe-eval'`），告诉 hub 改默认值。
- `GET /healthz` → `{"ok": true}`（不需要登录，只说明进程活着；给 systemd / 运维看）。
