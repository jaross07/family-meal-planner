-- Sign-in (Phase 1.5, December 20, 2026): the tracker's own sessions for people who signed in with
-- their Audiobookshelf username and password (backend/login.py). Only a SHA-256 of the session
-- cookie is stored; ABS passwords and tokens never are.
CREATE TABLE login_sessions (
    token_hash TEXT PRIMARY KEY,
    abs_user_id TEXT NOT NULL,
    username TEXT NOT NULL,
    user_type TEXT NOT NULL,                   -- ABS user type: root | admin | user
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    expires_at DATETIME NOT NULL,
    checked_at DATETIME DEFAULT CURRENT_TIMESTAMP  -- last time ABS confirmed the user is still active
);
CREATE INDEX idx_login_sessions_user ON login_sessions(abs_user_id);
CREATE INDEX idx_login_sessions_expires ON login_sessions(expires_at);
