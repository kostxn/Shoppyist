-- Load parsed congressional scorecard CSVs into Postgres.
--
-- Run after generating the scorecard long CSVs:
--   psql -d shoppyist -v ON_ERROR_STOP=1 -f sql/postgres/004_scorecards.sql

CREATE SCHEMA IF NOT EXISTS shoppyist;

CREATE TABLE IF NOT EXISTS shoppyist.scorecard_scores_long (
  cand_id text NOT NULL,
  cand_name text,
  issue text NOT NULL,
  cycle integer NOT NULL,
  raw_score numeric,
  normalized_score numeric,
  match_confidence numeric,
  loaded_at timestamptz NOT NULL DEFAULT now()
);

CREATE TEMP TABLE scorecard_scores_stage (
  cand_id text,
  cand_name text,
  issue text,
  cycle integer,
  raw_score numeric,
  normalized_score numeric,
  match_confidence numeric
);

\copy scorecard_scores_stage (cand_id, cand_name, issue, cycle, raw_score, normalized_score, match_confidence) FROM 'data/clean/scorecards/abortion_scores_long.csv' WITH (FORMAT csv, HEADER true)
\copy scorecard_scores_stage (cand_id, cand_name, issue, cycle, raw_score, normalized_score, match_confidence) FROM 'data/clean/scorecards/environment_scores_long.csv' WITH (FORMAT csv, HEADER true)
\copy scorecard_scores_stage (cand_id, cand_name, issue, cycle, raw_score, normalized_score, match_confidence) FROM 'data/clean/scorecards/labor_scores_long.csv' WITH (FORMAT csv, HEADER true)
\copy scorecard_scores_stage (cand_id, cand_name, issue, cycle, raw_score, normalized_score, match_confidence) FROM 'data/clean/scorecards/nra_grades_scored.csv' WITH (FORMAT csv, HEADER true)

TRUNCATE shoppyist.scorecard_scores_long;

INSERT INTO shoppyist.scorecard_scores_long (
  cand_id,
  cand_name,
  issue,
  cycle,
  raw_score,
  normalized_score,
  match_confidence
)
SELECT
  upper(nullif(trim(cand_id), '')) AS cand_id,
  nullif(trim(cand_name), '') AS cand_name,
  lower(nullif(trim(issue), '')) AS issue,
  cycle,
  raw_score,
  normalized_score,
  match_confidence
FROM scorecard_scores_stage
WHERE nullif(trim(cand_id), '') IS NOT NULL
  AND nullif(trim(issue), '') IS NOT NULL
  AND cycle IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS scorecard_scores_long_unique_idx
  ON shoppyist.scorecard_scores_long (cand_id, issue, cycle);
CREATE INDEX IF NOT EXISTS scorecard_scores_long_candidate_idx
  ON shoppyist.scorecard_scores_long (cand_id);
CREATE INDEX IF NOT EXISTS scorecard_scores_long_issue_cycle_idx
  ON shoppyist.scorecard_scores_long (issue, cycle);

DROP VIEW IF EXISTS shoppyist.scorecard_issue_scores_by_cycle;
CREATE VIEW shoppyist.scorecard_issue_scores_by_cycle AS
SELECT
  cand_id,
  max(cand_name) AS cand_name,
  cycle,
  max(normalized_score) FILTER (WHERE issue = 'abortion') AS abortion,
  max(normalized_score) FILTER (WHERE issue = 'environment') AS environment,
  max(normalized_score) FILTER (WHERE issue = 'gun_control') AS gun_control,
  max(normalized_score) FILTER (WHERE issue = 'labor') AS labor
FROM shoppyist.scorecard_scores_long
GROUP BY cand_id, cycle;

DROP TABLE IF EXISTS shoppyist.scorecard_scores_joined;
CREATE TABLE shoppyist.scorecard_scores_joined AS
SELECT
  cand_id,
  max(cand_name) AS cand_name,
  cycle,
  max(normalized_score) FILTER (WHERE issue = 'abortion') AS abortion_score,
  max(raw_score) FILTER (WHERE issue = 'abortion') AS abortion_raw_score,
  max(match_confidence) FILTER (WHERE issue = 'abortion') AS abortion_match_confidence,
  max(normalized_score) FILTER (WHERE issue = 'environment') AS environment_score,
  max(raw_score) FILTER (WHERE issue = 'environment') AS environment_raw_score,
  max(match_confidence) FILTER (WHERE issue = 'environment') AS environment_match_confidence,
  max(normalized_score) FILTER (WHERE issue = 'gun_control') AS gun_control_score,
  max(raw_score) FILTER (WHERE issue = 'gun_control') AS gun_control_raw_score,
  max(match_confidence) FILTER (WHERE issue = 'gun_control') AS gun_control_match_confidence,
  max(normalized_score) FILTER (WHERE issue = 'labor') AS labor_score,
  max(raw_score) FILTER (WHERE issue = 'labor') AS labor_raw_score,
  max(match_confidence) FILTER (WHERE issue = 'labor') AS labor_match_confidence
FROM shoppyist.scorecard_scores_long
GROUP BY cand_id, cycle;

CREATE UNIQUE INDEX scorecard_scores_joined_unique_idx
  ON shoppyist.scorecard_scores_joined (cand_id, cycle);
CREATE INDEX scorecard_scores_joined_candidate_idx
  ON shoppyist.scorecard_scores_joined (cand_id);

ANALYZE shoppyist.scorecard_scores_long;
ANALYZE shoppyist.scorecard_scores_joined;
