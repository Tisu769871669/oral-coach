-- oral-hub business database (oral.db). Source of truth for docs/schema.md.
-- Opened with: journal_mode=WAL, synchronous=NORMAL, foreign_keys=ON, busy_timeout=5000.
-- Timestamps: TEXT ISO-8601 UTC "YYYY-MM-DDTHH:MM:SSZ" (sortable as text) unless the column
-- name ends in _ts (REAL unix seconds, used for engine timers). date_local: "YYYY-MM-DD" in
-- the configured timezone (default Asia/Shanghai).

CREATE TABLE IF NOT EXISTS kv (
  key         TEXT PRIMARY KEY,           -- schema_version, last_backup_at, password_hash, setup_code_hash ...
  value       TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);

-- Login sessions (cookie value is 256-bit random; only its sha256 is stored).
CREATE TABLE IF NOT EXISTS auth_sessions (
  id_hash       TEXT PRIMARY KEY,
  created_at    TEXT NOT NULL,
  expires_at    TEXT NOT NULL,
  last_seen_at  TEXT NOT NULL,
  remember      INTEGER NOT NULL DEFAULT 0,
  ip            TEXT,
  user_agent    TEXT
);
CREATE INDEX IF NOT EXISTS auth_sessions_expires ON auth_sessions(expires_at);

-- One row per setting key; value is JSON. Unknown keys are rejected by the API.
CREATE TABLE IF NOT EXISTS settings (
  key         TEXT PRIMARY KEY,
  value_json  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS custom_scenarios (
  id          TEXT PRIMARY KEY,           -- ULID
  title       TEXT NOT NULL,
  prompt_zh   TEXT NOT NULL,
  level       TEXT,                       -- A2|B1|B2|C1|NULL (= use settings.level)
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  deleted_at  TEXT
);

-- Practice sessions (one call = one session; id is the ULID from engine session/start).
CREATE TABLE IF NOT EXISTS sessions (
  id                 TEXT PRIMARY KEY,
  engine_id          TEXT,
  mode               TEXT,                -- coach|duplex
  character_id       TEXT,
  scenario_key       TEXT,
  custom_scenario_id TEXT,
  level              TEXT,
  started_at         TEXT,
  ended_at           TEXT,
  date_local         TEXT,                -- from started_at in the configured timezone
  duration_s         REAL NOT NULL DEFAULT 0,
  word_count         INTEGER NOT NULL DEFAULT 0,   -- words the user spoke
  turn_count         INTEGER NOT NULL DEFAULT 0,
  status             TEXT NOT NULL DEFAULT 'partial' CHECK (status IN ('draft','partial','finalized')),
  source             TEXT,                -- hub|outbox|partial_close
  scores_json        TEXT,                -- {overall,pron,fluency,grammar,vocab,cefr}
  fluency_json       TEXT,                -- {wpm,pauses_gt1s,avg_pause_s,longest_run,fillers[]}
  ielts_json         TEXT,
  targets_json       TEXT,
  tips_json          TEXT,
  summary_zh         TEXT,
  review_json        TEXT,                -- full structured review (docs/protocol.md §7)
  legacy_markdown    TEXT,
  review_error       TEXT,
  pron_validated     INTEGER NOT NULL DEFAULT 0,
  fluency_validated  INTEGER NOT NULL DEFAULT 0,
  error_count        INTEGER NOT NULL DEFAULT 0,
  error_counts_json  TEXT,                -- {"tense": 2, "article": 1, ...}
  stats_counted_json TEXT,                -- contribution added to daily_stats (to undo on upgrade)
  created_at         TEXT NOT NULL,
  updated_at         TEXT NOT NULL,
  finalized_at       TEXT,
  deleted_at         TEXT
);
CREATE INDEX IF NOT EXISTS sessions_started ON sessions(started_at DESC);
CREATE INDEX IF NOT EXISTS sessions_engine ON sessions(engine_id);

-- One row per user turn (turn_index counts user utterances from 0, docs/protocol.md §4.4).
-- The full transcript incl. the opener and translations lives in sessions.review_json.
CREATE TABLE IF NOT EXISTS turns (
  session_id         TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  turn_index         INTEGER NOT NULL,
  user_text          TEXT NOT NULL DEFAULT '',
  user_t_offset_s    REAL,
  user_audio_seconds REAL,
  user_clip_id       TEXT,
  assessment_json    TEXT,
  ai_text            TEXT,
  ai_t_offset_s      REAL,
  ai_interrupted     INTEGER NOT NULL DEFAULT 0,
  silent_note_count  INTEGER NOT NULL DEFAULT 0,
  source             TEXT NOT NULL DEFAULT 'turn',   -- turn (ingest/turn) | session (from review.transcript)
  created_at         TEXT NOT NULL,
  updated_at         TEXT NOT NULL,
  PRIMARY KEY (session_id, turn_index)
);

-- Audio clips: AAC in M4A (mono, 32-48 kbps). Files live under <data>/audio/<session_id>/.
CREATE TABLE IF NOT EXISTS audio_clips (
  session_id        TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  clip_id           TEXT NOT NULL,
  kind              TEXT NOT NULL CHECK (kind IN ('user','native','shadow')),
  turn_index        INTEGER,
  mime              TEXT NOT NULL DEFAULT 'audio/mp4',
  local_path        TEXT,                -- relative to <data>/audio; NULL once evicted locally
  size_bytes        INTEGER NOT NULL DEFAULT 0,
  duration_s        REAL,
  sha256            TEXT NOT NULL,
  drive_path        TEXT,                -- archive copy on Drive (rclone remote path)
  drive_synced_at   TEXT,
  local_evicted_at  TEXT,                -- removed from local disk after retention (still on Drive)
  deleted_at        TEXT,                -- deleted by the owner ("清理录音")
  created_at        TEXT NOT NULL,
  PRIMARY KEY (session_id, clip_id)
);
CREATE INDEX IF NOT EXISTS audio_clips_sync ON audio_clips(drive_synced_at, deleted_at);

-- Spaced repetition items: errors (from reviews) and vocabulary. FSRS state per item.
CREATE TABLE IF NOT EXISTS srs_items (
  id                 TEXT PRIMARY KEY,   -- ULID
  item_type          TEXT NOT NULL CHECK (item_type IN ('error','vocab')),
  dedupe_key         TEXT NOT NULL UNIQUE,  -- error: "e:" + normalized natural; vocab: "v:" + lower(word)
  source_session_id  TEXT,
  source_sentence_id TEXT,
  source             TEXT,               -- review|help|dict|manual
  original           TEXT,               -- what the user said (error)
  natural            TEXT,               -- the natural version (error) / NULL
  expression         TEXT,               -- key phrase to steer towards in calls (NULL = natural / word)
  prompt_zh          TEXT,               -- card front (Chinese meaning)
  categories_json    TEXT,               -- ["tense","collocation"]
  explanation_zh     TEXT,
  native_clip_id     TEXT,               -- clip of the natural version, in source_session_id
  word               TEXT,               -- vocab
  ipa                TEXT,
  pos                TEXT,
  zh                 TEXT,
  example_en         TEXT,
  example_zh         TEXT,
  state              TEXT NOT NULL DEFAULT 'new' CHECK (state IN ('new','learning','review','mastered')),
  fsrs_state         INTEGER NOT NULL DEFAULT 1,  -- py-fsrs State: 1 learning, 2 review, 3 relearning
  fsrs_step          INTEGER,
  stability          REAL,
  difficulty         REAL,
  due_at             TEXT NOT NULL,
  interval_days      REAL NOT NULL DEFAULT 0,
  reps               INTEGER NOT NULL DEFAULT 0,
  lapses             INTEGER NOT NULL DEFAULT 0,
  last_reviewed_at   TEXT,
  used_in_call_count INTEGER NOT NULL DEFAULT 0,
  last_targeted_at   TEXT,
  created_at         TEXT NOT NULL,
  updated_at         TEXT NOT NULL,
  deleted_at         TEXT
);
CREATE INDEX IF NOT EXISTS srs_items_due ON srs_items(deleted_at, item_type, due_at);

-- Every review ever applied. review_id is generated by the client (ULID) => idempotent
-- offline replay. Shadowing / call-target reviews use deterministic ids from the hub.
CREATE TABLE IF NOT EXISTS srs_review_logs (
  review_id     TEXT PRIMARY KEY,
  item_id       TEXT NOT NULL REFERENCES srs_items(id) ON DELETE CASCADE,
  rating        INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 4),  -- again|hard|good|easy
  spoken_score  REAL,
  source        TEXT NOT NULL CHECK (source IN ('flashcard','shadow','call_target')),
  answered_at   TEXT NOT NULL,
  synced_at     TEXT NOT NULL,
  duration_ms   INTEGER,
  date_local    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS srs_review_logs_item ON srs_review_logs(item_id, answered_at);

-- Which error card each review sentence became (GET /api/sessions/{id} → review.sentences[].item_id).
-- srs_items.source_session_id / source_sentence_id only remember the *latest* session that produced a
-- card (the same mistake in a later call moves them), so the per-session mapping lives here.
-- Written by ingest/session in the same transaction as the card; backfilled by the v2 migration.
CREATE TABLE IF NOT EXISTS session_items (
  session_id   TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  sentence_id  TEXT NOT NULL,            -- review.sentences[].id
  item_id      TEXT NOT NULL REFERENCES srs_items(id) ON DELETE CASCADE,
  created_at   TEXT NOT NULL,
  PRIMARY KEY (session_id, sentence_id)
);
CREATE INDEX IF NOT EXISTS session_items_item ON session_items(item_id);

-- Shadowing attempts from the review page (POST /api/sessions/{id}/shadow); idempotent by review_id.
CREATE TABLE IF NOT EXISTS shadow_attempts (
  review_id    TEXT PRIMARY KEY,         -- client ULID
  session_id   TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  sentence_id  TEXT,
  item_id      TEXT,
  clip_id      TEXT,                     -- audio_clips(kind='shadow'), may be NULL
  scores_json  TEXT,                     -- {overall, validated, srs_passed} from the engine assess API
  srs_json     TEXT,                     -- {applied, rating, item_id, reason}
  answered_at  TEXT NOT NULL,
  created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS shadow_attempts_session ON shadow_attempts(session_id);

-- Daily rollup in the configured timezone (calendar, streak, goal ring).
CREATE TABLE IF NOT EXISTS daily_stats (
  date_local         TEXT PRIMARY KEY,
  duration_s         REAL NOT NULL DEFAULT 0,
  word_count         INTEGER NOT NULL DEFAULT 0,
  session_count      INTEGER NOT NULL DEFAULT 0,
  reviews_done       INTEGER NOT NULL DEFAULT 0,
  error_counts_json  TEXT NOT NULL DEFAULT '{}',
  updated_at         TEXT NOT NULL
);

-- Colab engines (auto = started by the hub through ExperimentRunner; manual = notebook).
CREATE TABLE IF NOT EXISTS engine_runs (
  engine_id           TEXT PRIMARY KEY,
  mode                TEXT NOT NULL CHECK (mode IN ('auto','manual')),
  state               TEXT NOT NULL,     -- starting|warming|ready|reconnecting|busy|error|stopping|off
  stage               TEXT NOT NULL,     -- queue|gpu|deps|weights|warmup|ready|stopping|stopped|error
  progress            REAL,
  message             TEXT,
  error_code          TEXT,
  error_json          TEXT,              -- {code,message,holder,eta,reasons}
  job_id              TEXT,
  session_name        TEXT,
  drive_run_path      TEXT,
  session_token_hash  TEXT,              -- sha256 hex; auto mode only
  client_token        TEXT,              -- given to the browser; valid until expires_ts
  engine_url          TEXT,
  gpu                 TEXT,
  info_json           TEXT,              -- register body: versions, capabilities, limits
  heartbeat_json      TEXT,
  created_at          TEXT NOT NULL,
  started_ts          REAL NOT NULL,     -- ORAL_STARTED_AT
  deadline_ts         REAL NOT NULL,     -- started + 2 h (hard limit)
  expires_ts          REAL NOT NULL,     -- started + 3 h (tokens)
  submitted_ts        REAL,
  registered_ts       REAL,
  ready_ts            REAL,
  last_heartbeat_ts   REAL,
  last_stage_ts       REAL,
  stop_requested_ts   REAL,
  stop_reason         TEXT,
  runner_stop_ts      REAL,              -- when stop_job(job_id) was called
  ended_ts            REAL,
  end_reason          TEXT,
  env_file_deleted    INTEGER NOT NULL DEFAULT 0,
  hub_saved           INTEGER NOT NULL DEFAULT 0,  -- engine reported ingest=hub / nothing to sync
  outbox_checked      INTEGER NOT NULL DEFAULT 0,
  outbox_checks       INTEGER NOT NULL DEFAULT 0,
  outbox_next_ts      REAL
);
CREATE INDEX IF NOT EXISTS engine_runs_open ON engine_runs(ended_ts);

-- Imported Drive outbox bundles (dedupe; FUSE renames are not trusted).
CREATE TABLE IF NOT EXISTS outbox_imports (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  source       TEXT NOT NULL,            -- rclone path of the bundle / file
  session_id   TEXT,
  sha256       TEXT NOT NULL,            -- of session.json
  status       TEXT NOT NULL CHECK (status IN ('imported','duplicate','failed')),
  error        TEXT,
  imported_at  TEXT NOT NULL,
  UNIQUE (source, sha256)
);

-- HMAC replay protection for manual-mode callbacks (purged after expires_ts).
CREATE TABLE IF NOT EXISTS hmac_nonces (
  nonce       TEXT PRIMARY KEY,
  engine_id   TEXT,
  expires_ts  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS hmac_nonces_exp ON hmac_nonces(expires_ts);

-- Drive deletions still to do (e.g. after "清理录音" while rclone was unavailable).
CREATE TABLE IF NOT EXISTS drive_deletions (
  path        TEXT PRIMARY KEY,
  reason      TEXT,
  attempts    INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL,
  last_error  TEXT
);
