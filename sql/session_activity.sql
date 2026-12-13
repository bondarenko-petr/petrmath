-- Apply to the same database as sessions, before publishing the new server code.
CREATE TABLE IF NOT EXISTS session_activity (
    token_hash CHAR(64) PRIMARY KEY,
    created_at BIGINT NOT NULL,
    last_activity_at BIGINT NOT NULL,
    absolute_expires_at BIGINT NOT NULL,
    FOREIGN KEY (token_hash) REFERENCES sessions(token_hash) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
GRANT SELECT, INSERT, UPDATE, DELETE ON krug_pi.session_activity TO 'krug_pi_app'@'127.0.0.1';
GRANT UPDATE ON krug_pi.sessions TO 'krug_pi_app'@'127.0.0.1';
