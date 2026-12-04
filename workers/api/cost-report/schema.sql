CREATE TABLE cost_report_cloudflare_days (
    day TEXT PRIMARY KEY NOT NULL,
    usage_json TEXT NOT NULL CHECK (json_valid(usage_json))
) STRICT;

CREATE TABLE cost_report_cohorts (
    start_day TEXT NOT NULL,
    end_day TEXT NOT NULL,
    cohorts_json TEXT NOT NULL CHECK (json_valid(cohorts_json)),
    PRIMARY KEY (start_day, end_day),
    CHECK (start_day < end_day)
) STRICT;

CREATE TABLE cost_reports (
    week_start TEXT PRIMARY KEY NOT NULL,
    end_day TEXT NOT NULL,
    request_id TEXT NOT NULL,
    summary TEXT NOT NULL,
    report_json TEXT NOT NULL CHECK (json_valid(report_json))
) STRICT;
