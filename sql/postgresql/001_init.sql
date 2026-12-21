-- Initial PostgreSQL schema for LGAgent.
-- Generated from lgagent/utils/session/postgres.py (SQLAlchemy metadata).

BEGIN;

CREATE TABLE sessions (
    id BIGSERIAL NOT NULL,
    parent_session_pk BIGINT,
    author TEXT,
    user_id TEXT,
    session_id TEXT NOT NULL,
    round_id VARCHAR(32),
    round_status VARCHAR(16),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (parent_session_pk, author),
    FOREIGN KEY(parent_session_pk) REFERENCES sessions (id)
);
CREATE UNIQUE INDEX uq_sessions_anonymous ON sessions (session_id) WHERE user_id IS NULL;
CREATE UNIQUE INDEX uq_sessions_user ON sessions (user_id, session_id) WHERE user_id IS NOT NULL;

CREATE TABLE session_events (
    session_pk BIGINT NOT NULL,
    seq BIGINT NOT NULL,
    author TEXT NOT NULL,
    round_id VARCHAR(32),
    payload JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (session_pk, seq),
    FOREIGN KEY(session_pk) REFERENCES sessions (id)
);

CREATE TABLE session_inbox (
    id BIGSERIAL NOT NULL,
    session_pk BIGINT NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    consumed_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (id),
    FOREIGN KEY(session_pk) REFERENCES sessions (id)
);
CREATE INDEX ix_session_inbox_pending ON session_inbox (session_pk, id) WHERE consumed_at IS NULL;

COMMIT;
