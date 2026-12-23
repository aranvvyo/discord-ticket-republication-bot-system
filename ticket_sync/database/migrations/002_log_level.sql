-- Add a level column to synchronization logs for level filtering, version 2.
ALTER TABLE synchronization_logs ADD COLUMN level TEXT NOT NULL DEFAULT 'info';
CREATE INDEX IF NOT EXISTS idx_sync_logs_level ON synchronization_logs(level, id DESC);
