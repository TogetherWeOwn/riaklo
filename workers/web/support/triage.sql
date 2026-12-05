ALTER TABLE support_cases ADD COLUMN triage_category TEXT;
ALTER TABLE support_cases ADD COLUMN triage_urgency TEXT;
ALTER TABLE support_cases ADD COLUMN triage_app TEXT;
ALTER TABLE support_cases ADD COLUMN triage_source TEXT;

CREATE INDEX support_cases_triage_queue ON support_cases (
    (CASE triage_urgency WHEN 'high' THEN 0 WHEN 'normal' THEN 1 WHEN 'low' THEN 2 ELSE 1 END),
    id
) WHERE closed_at IS NULL;
