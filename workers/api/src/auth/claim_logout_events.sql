UPDATE mail_logout_events
SET next_attempt_at = unixepoch() + MIN(3600, 60 * (1 << MIN(attempts, 6))), attempts = attempts + 1
WHERE sid IN (
  SELECT sid FROM mail_logout_events WHERE next_attempt_at <= unixepoch() AND discard_at > unixepoch()
    AND (? OR attempts = 0)
  ORDER BY next_attempt_at, sid LIMIT ?
) RETURNING sid, sub
