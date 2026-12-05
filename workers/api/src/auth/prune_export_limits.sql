-- retry_after is the last download start plus the cooldown period.
DELETE FROM suite_export_limits
WHERE retry_after <= unixepoch() - 86400 + ?1;
