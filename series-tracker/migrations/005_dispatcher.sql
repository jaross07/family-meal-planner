-- Session 4: notification dispatcher state.
--   next_attempt_at  retry backoff for failed webhook calls (NULL = due now)
--   last_error       last webhook error, shown in the Notifications panel (never a secret)
--   digest_id        the digest row that delivered a digest-class event
ALTER TABLE notifications_log ADD COLUMN next_attempt_at DATETIME;
ALTER TABLE notifications_log ADD COLUMN last_error TEXT;
ALTER TABLE notifications_log ADD COLUMN digest_id TEXT;
CREATE INDEX idx_notif_due ON notifications_log(delivery_status, next_attempt_at);
