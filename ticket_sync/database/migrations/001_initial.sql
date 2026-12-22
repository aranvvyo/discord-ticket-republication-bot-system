-- Ticket replication schema, version 1.
-- Statements are separated by ';' at the end of a line and run one by one.

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS guild_config (
    id INTEGER PRIMARY KEY CHECK (id IN (1, 2)),
    role TEXT NOT NULL UNIQUE CHECK (role IN ('source', 'destination')),
    guild_id INTEGER NOT NULL,
    guild_name TEXT,
    category_id INTEGER,
    category_name TEXT,
    connected INTEGER NOT NULL DEFAULT 0,
    last_checked_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_mappings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_guild_id INTEGER NOT NULL,
    source_channel_id INTEGER NOT NULL UNIQUE,
    source_channel_name TEXT NOT NULL,
    dest_guild_id INTEGER NOT NULL,
    dest_channel_id INTEGER UNIQUE,
    dest_channel_name TEXT,
    channel_type TEXT NOT NULL DEFAULT 'text',
    is_thread INTEGER NOT NULL DEFAULT 0,
    parent_mapping_id INTEGER REFERENCES channel_mappings(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'paused', 'deleted_source', 'deleted_dest', 'removed', 'failed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_activity_at TEXT,
    deleted_at TEXT,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_channel_mappings_dest ON channel_mappings(dest_channel_id);
CREATE INDEX IF NOT EXISTS idx_channel_mappings_status ON channel_mappings(status);
CREATE INDEX IF NOT EXISTS idx_channel_mappings_name ON channel_mappings(source_channel_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_channel_mappings_parent ON channel_mappings(parent_mapping_id);

CREATE TABLE IF NOT EXISTS message_mappings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_mapping_id INTEGER REFERENCES channel_mappings(id) ON DELETE SET NULL,
    source_message_id INTEGER UNIQUE,
    dest_message_id INTEGER UNIQUE,
    source_channel_id INTEGER NOT NULL,
    dest_channel_id INTEGER,
    direction TEXT NOT NULL CHECK (direction IN ('source_to_dest', 'dest_to_source', 'local')),
    event_type TEXT NOT NULL DEFAULT 'message'
        CHECK (event_type IN ('message', 'initial', 'trigger', 'owner_reply', 'panel_reply')),
    status TEXT NOT NULL DEFAULT 'synced'
        CHECK (status IN ('synced', 'failed', 'deleted', 'prevented')),
    sender_id INTEGER,
    sender_name TEXT,
    content_preview TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_message_mappings_mapping ON message_mappings(channel_mapping_id, id);
CREATE INDEX IF NOT EXISTS idx_message_mappings_status ON message_mappings(status);
CREATE INDEX IF NOT EXISTS idx_message_mappings_created ON message_mappings(created_at);
CREATE INDEX IF NOT EXISTS idx_message_mappings_src_channel ON message_mappings(source_channel_id);
CREATE INDEX IF NOT EXISTS idx_message_mappings_dst_channel ON message_mappings(dest_channel_id);

CREATE TABLE IF NOT EXISTS trigger_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    keyword TEXT NOT NULL,
    match_mode TEXT NOT NULL DEFAULT 'partial'
        CHECK (match_mode IN ('partial', 'exact', 'starts_with', 'regex')),
    case_sensitive INTEGER NOT NULL DEFAULT 0,
    responses TEXT NOT NULL DEFAULT '[]',
    delay_seconds REAL NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 100,
    execution_limit INTEGER NOT NULL DEFAULT 1,
    target TEXT NOT NULL DEFAULT 'both' CHECK (target IN ('source', 'destination', 'both')),
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trigger_rules_order ON trigger_rules(enabled, priority, id);

CREATE TABLE IF NOT EXISTS trigger_executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_id INTEGER NOT NULL REFERENCES trigger_rules(id) ON DELETE CASCADE,
    channel_mapping_id INTEGER,
    source_channel_id INTEGER NOT NULL,
    ticket_name TEXT,
    status TEXT NOT NULL CHECK (status IN ('executed', 'skipped', 'failed')),
    detail TEXT,
    executed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trigger_executions_rule_ticket
    ON trigger_executions(trigger_id, source_channel_id, executed_at);

CREATE TABLE IF NOT EXISTS synchronization_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    channel_mapping_id INTEGER,
    source_channel_id INTEGER,
    dest_channel_id INTEGER,
    message_mapping_id INTEGER,
    message TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_logs_type ON synchronization_logs(event_type, id DESC);
CREATE INDEX IF NOT EXISTS idx_sync_logs_created ON synchronization_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_sync_logs_mapping ON synchronization_logs(channel_mapping_id);

CREATE TABLE IF NOT EXISTS error_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    channel_mapping_id INTEGER,
    message TEXT NOT NULL,
    detail TEXT,
    resolved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_error_logs_created ON error_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_error_logs_resolved ON error_logs(resolved, id DESC);

CREATE TABLE IF NOT EXISTS message_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL DEFAULT 'initial' CHECK (kind IN ('initial')),
    content TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    delay_seconds REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_message_templates_order ON message_templates(kind, position, id);

CREATE TABLE IF NOT EXISTS bot_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_user_id INTEGER,
    bot_username TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'stopped', 'crashed')),
    last_sync_at TEXT,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_bot_sessions_status ON bot_sessions(status, id DESC);

CREATE TABLE IF NOT EXISTS pending_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    channel_mapping_id INTEGER,
    payload TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    next_attempt_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'dead')),
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_events_due ON pending_events(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_pending_events_mapping ON pending_events(channel_mapping_id);
