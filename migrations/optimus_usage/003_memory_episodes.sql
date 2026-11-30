-- Plan 12.16 (M6): the plaintext task-history archive of checked episodes. Migrations 001 and 002 are unchanged; changing
-- this file requires a new migration file.

-- One row per (project, session, sequence), in one of two mutually exclusive shapes: live (the checked summary and its
-- digest) or purged (only the key and a minimal purge receipt). The key is a plain, non-partial primary key, so an insert
-- that meets a purged row conflicts with it and can never revive its payload. A logged table: a purge commits durably.
CREATE TABLE optimus_usage.memory_episode (
    project_id TEXT NOT NULL CHECK (project_id ~ '^[A-Za-z0-9._:@/-]{1,128}$'),
    session TEXT NOT NULL CHECK (session ~ '^[A-Za-z0-9._:@/-]{1,128}$'),
    sequence BIGINT NOT NULL CHECK (sequence >= 1),
    episode_id TEXT NOT NULL CHECK (episode_id ~ '^ep-[0-9a-f]{16}$'),
    ledger_instance_id TEXT NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    summary TEXT,
    summary_sha256 TEXT CHECK (summary_sha256 ~ '^[0-9a-f]{64}$'),
    purged_at TIMESTAMPTZ,
    purge_action TEXT CHECK (purge_action ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (project_id, session, sequence),
    UNIQUE (project_id, episode_id),
    CONSTRAINT memory_episode_shape CHECK (
        (summary IS NOT NULL AND summary_sha256 IS NOT NULL AND purged_at IS NULL AND purge_action IS NULL)
        OR (summary IS NULL AND summary_sha256 IS NULL AND purged_at IS NOT NULL AND purge_action IS NOT NULL))
);

-- A row only ever moves once, from live to purged, keeping its key and identity; it is never deleted or truncated.
CREATE FUNCTION optimus_usage.memory_episode_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'UPDATE' THEN
        RAISE EXCEPTION 'memory episodes are purged, never deleted' USING ERRCODE = '55000';
    END IF;
    IF OLD.summary IS NULL OR NEW.summary IS NOT NULL
        OR NEW.project_id IS DISTINCT FROM OLD.project_id OR NEW.session IS DISTINCT FROM OLD.session
        OR NEW.sequence IS DISTINCT FROM OLD.sequence OR NEW.episode_id IS DISTINCT FROM OLD.episode_id
        OR NEW.ledger_instance_id IS DISTINCT FROM OLD.ledger_instance_id OR NEW.recorded_at IS DISTINCT FROM OLD.recorded_at THEN
        RAISE EXCEPTION 'a memory episode only moves from live to purged' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER memory_episode_guard_row BEFORE UPDATE OR DELETE ON optimus_usage.memory_episode
    FOR EACH ROW EXECUTE FUNCTION optimus_usage.memory_episode_guard();
CREATE TRIGGER memory_episode_no_truncate BEFORE TRUNCATE ON optimus_usage.memory_episode
    FOR EACH STATEMENT EXECUTE FUNCTION optimus_usage.memory_episode_guard();

-- Browsing one project's history, newest first.
CREATE INDEX memory_episode_recent ON optimus_usage.memory_episode (project_id, recorded_at DESC, episode_id);
