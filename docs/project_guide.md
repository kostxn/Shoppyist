# Shoppyist Project Guide

Created: 2026-06-04

This document explains how the Shoppyist project works from end to end. It is
written to be understandable first and technically exact second. When the code
uses names like "joined inputs", "candidate issue scores", or "PAC spending",
this guide explains what those mean and how they connect.

## 1. What This Project Does

Shoppyist is a political scoring data pipeline for companies.

The project starts with public political data, mostly Federal Election
Commission (FEC) donation records, and tries to answer questions like:

- Which companies' employees donate to which federal candidates?
- Which company-connected PACs give money to which federal candidates?
- What issue positions are associated with those candidates?
- Based on the candidates receiving money, what issue alignment score should a
  company receive?

The final product is a set of company-level scores such as:

- Pro-Union Score
- Pro-Env Score
- Pro-Choice Score
- Pro-Gun Control Score
- Political Axis Score
- Political Axis Label

The key idea is simple:

> If a company's employees or candidate-linked PACs give money to candidates,
> and those candidates have known issue scores, then the company can be scored
> by taking a dollar-weighted average of the candidates' issue scores.

Important: this project does not prove that a company officially supports a
candidate or issue. Employee donations are individual political activity. PAC
giving is closer to company-linked political activity, but the current score
only includes candidate-linked PAC dollars, not all lobbying or political
activity.

## 2. The Project In One Sentence

Raw FEC files and advocacy scorecards go into `data/raw/`, Python and SQL clean
and join them into `data/clean/`, and scoring scripts turn those joined rows
into company score CSVs.

## 3. The Main Flow

The pipeline has five big stages:

1. Build a company universe.
2. Load political money data.
3. Match money to companies and candidates.
4. Attach issue scores to candidates.
5. Aggregate candidate-level rows into company-level scores.

Here is the same flow as a diagram:

```text
data/companies.txt
        |
        v
company matching rules
        |
        v
raw FEC donations + raw FEC PAC files + raw scorecards
        |
        v
clean contribution, candidate, committee, PAC, and issue-score tables
        |
        v
joined_donation_inputs.csv + joined_pac_inputs.csv
        |
        v
company_scores.csv and company_scores_by_year/*.csv
```

## 4. Important Folders

### `data/raw/`

This folder contains source data before the project cleans it.

Important raw sources include:

- `data/raw/fec/<cycle>/`: local FEC bulk files by election cycle.
- `data/raw/scorecards/`: raw advocacy scorecards, including labor,
  environment, abortion, and gun-control sources.
- `data/raw/candidate_issue_scores.csv`: manually curated candidate issue data,
  if present.
- `data/raw/external_issue_scores.csv`: external Voteview-derived issue scores.
- `data/raw/planned_parenthood_scores.csv`: abortion/reproductive-freedom
  score source.
- `data/raw/goa_scores.csv`: gun-control/gun-rights score source.
- `data/raw/fortune1000.csv`: source list for large-company universes.

Raw files are not meant to be the final outputs. They are the evidence the
pipeline starts from.

### `data/clean/`

This folder contains generated or cleaned outputs.

Important clean files include:

- `fec_contributions.csv`: matched individual donation rows.
- `candidates.csv`: cleaned FEC candidate master records.
- `candidate_committee_linkages.csv`: FEC candidate-to-committee links.
- `committees.csv`: cleaned committee master records.
- `company_pac_committees.csv`: company-to-PAC committee lookup.
- `pac_spending.csv`: company PAC rows from FEC PAS2 data.
- `candidate_issue_scores.csv`: issue scores by candidate ID.
- `joined_donation_inputs.csv`: individual donation rows joined to candidates
  and issue scores.
- `joined_pac_inputs.csv`: company PAC rows joined to candidates and issue
  scores.
- `company_scores.csv`: multi-cycle company score output.
- `company_score_drivers.csv`: top candidate drivers behind each company score.
- `company_scores_by_year/`: per-cycle company score outputs.
- `scorecards/`: normalized issue scorecard files.

Most files in `data/clean/` are derived. If the raw inputs or matching logic
change, these files can change.

### `scripts/`

This folder contains the Python pipeline.

The most important scripts are:

- `fetch_fec_candidates.py`
- `fetch_fec_contributions.py`
- `derive_company_pac_committees.py`
- `fetch_pac_spending.py`
- `fetch_issue_scores.py`
- `join_tables.py`
- `build_company_scores.py`
- `build_company_scores_by_year.py`
- `build_joint_issue_scorecard.py`
- `import_fec_to_postgres.py`
- `load_postgres_scoring_refs.py`

### `sql/postgres/`

This folder contains the SQL/Postgres version of the large-data pipeline.

Important SQL files:

- `001_fec_raw_schema.sql`: creates raw FEC tables.
- `002_fec_clean_tables.sql`: creates typed clean FEC tables.
- `003_export_pipeline_csvs.sql`: exports clean SQL tables to CSVs.
- `004_scoring_input_tables.sql`: builds Postgres-backed joined scoring inputs.
- `004_scorecards.sql`: scorecard-related SQL layer.

### `docs/`

This folder contains explanatory documentation. Existing docs include:

- `methodology.md`: scoring methodology.
- `postgres_fec_import.md`: how to import FEC bulk files into Postgres.
- `attribution_validation_2024.md`: planned attribution validation.
- `joined_donation_inputs_pg_requirements.txt`: requirements for one Postgres
  joined-input table.

This file is the broader project guide.

### `tests/`

This folder contains unit tests. Current tests focus on:

- Making sure joint scorecards preserve missing values as nulls.
- Making sure company PAC matching avoids known false positives.

### `visualizations/`

This folder contains plotting scripts and generated PNGs for analysis, such as:

- party breakdown charts
- issue polarity charts
- donation distribution charts
- PAC/lobbying or company exposure charts

These visualizations are secondary outputs. They depend on the cleaned and
joined data.

## 5. Company Universe

The company universe is the list of companies the project tries to score.

The main file is:

```text
data/companies.txt
```

There are also other company-list files:

```text
data/companies_fortune1000.txt
data/companies_60.txt
```

The scoring scripts generally read `data/companies.txt`. That means the exact
companies in that file define which companies appear in final score outputs.

If a company is not in the company universe, the scoring scripts usually ignore
it even if the raw data contains donations related to it.

## 6. Company Name Matching

FEC donation data has employer names entered by donors. Those names are messy.
For example, the same company might appear as:

```text
GOOGLE
GOOGLE LLC
ALPHABET INC
YOUTUBE
SELF
RETIRED
```

The project must decide which employer strings belong to which canonical
company.

The matching logic lives mostly in:

```text
scripts/clean_utils.py
scripts/fetch_fec_contributions.py
data/company_aliases.csv
data/company_match_overrides.csv
```

The matching system uses several layers:

1. Normalize the employer name.
2. Apply manual overrides.
3. Apply exact matches.
4. Apply known aliases.
5. Use fuzzy matching only when the string has enough signal.

The project is intentionally conservative with short names. Short company names
and acronyms are risky because they can match unrelated text. For example:

- `Apple` could mean Apple Inc. or an unrelated "Big Apple" phrase.
- `Gap` can appear as a normal word.
- `CBS`, `UPS`, `3M`, and similar short names are high-risk.

The code blocks fuzzy matching for very short names unless there is an exact
match or a curated alias/override.

The project records matching metadata:

- `matched_company`
- `normalized_employer`
- `company_match_method`
- `company_match_score`

That metadata is important because the final scores depend heavily on whether
company attribution is correct.

## 7. Individual Donation Data

Individual donation data comes from FEC Schedule A bulk files, usually named
`itcont.txt` or packaged as `indivYY.zip`.

The main script is:

```text
scripts/fetch_fec_contributions.py
```

This script reads large FEC individual contribution files and keeps rows that
look like real itemized individual contributions.

The current important filters are:

- Keep only rows where `ENTITY_TP == "IND"`.
- Keep only individual receipt transaction types: `15`, `15E`, and `15J`.
- Drop memo rows where `MEMO_CD == "X"`.
- Keep only contribution amounts of at least 200 dollars.
- Separate refund rows and try to net them against original donations.
- Drop duplicate donations based on donor, employer, amount, recipient
  committee, and date.

The output is:

```text
data/clean/fec_contributions.csv
```

This file contains donation rows with company matching already attached.

Common important columns:

- `donor`
- `employer`
- `normalized_employer`
- `matched_company`
- `company_match_method`
- `company_match_score`
- `occupation`
- `amount`
- `recipient_cmte_id`
- `date`
- `cycle`
- `is_csuite`

The `is_csuite` flag is based on occupation text. It looks for executive-like
titles such as CEO, CFO, president, founder, partner, owner, and similar terms.
This is useful for analysis, but the core scoring scripts do not treat all
executive donations as official company positions.

## 8. Candidate And Committee Data

Donations usually go to committees, not directly to candidate IDs. The project
therefore needs FEC candidate and committee metadata to connect donation rows to
candidates.

The main script is:

```text
scripts/fetch_fec_candidates.py
```

It reads local FEC files such as:

- `cnYY.zip` or `cn.txt`: candidate master
- `cclYY.zip` or `ccl.txt`: candidate-committee linkage
- `cmYY.zip` or `cm.txt`: committee master

It writes:

```text
data/clean/candidates.csv
data/clean/candidate_committee_linkages.csv
data/clean/committees.csv
```

These files let the pipeline answer:

- Which candidate is connected to this committee?
- Which party is the candidate in?
- Which office is the candidate running for?
- What is the candidate's principal campaign committee?

When multiple candidates can be linked to one committee, the project chooses
one best candidate per contribution row. The ranking prefers:

1. A non-null candidate match.
2. Candidate election year matching the contribution cycle.
3. Closest candidate election year.
4. Official candidate-committee linkage before principal-campaign-committee
   fallback.

This avoids double-counting the same donation across multiple candidate rows.

## 9. Company PAC Data

The project also includes candidate-linked company PAC spending.

There are two steps:

1. Derive which FEC committees are company-connected PACs.
2. Pull spending rows from those PAC committees.

The scripts are:

```text
scripts/derive_company_pac_committees.py
scripts/fetch_pac_spending.py
```

### PAC committee derivation

`derive_company_pac_committees.py` reads `data/clean/committees.csv` and tries
to match committee names and connected organization names to companies.

It writes:

```text
data/clean/company_pac_committees.csv
data/clean/company_pac_committees_review.csv
```

The accepted lookup file is `company_pac_committees.csv`. The review file
contains accepted matches and near matches for manual checking.

The tests show that this part of the project intentionally avoids risky false
positive matches. For example, it should not match unrelated political
committees just because their names contain generic words like "apple",
"alliance", or "progressive".

### PAC spending extraction

`fetch_pac_spending.py` reads FEC PAS2 files, usually `itpas2.txt` or
`pas2YY.zip`.

It keeps rows where the source committee is a company PAC committee from
`company_pac_committees.csv`.

It writes:

```text
data/clean/pac_spending.csv
```

Important columns include:

- `matched_company`
- `committee_id`
- `source_committee_id`
- `recipient_name`
- `recipient_cmte_id`
- `candidate_id`
- `amount`
- `date`
- `cycle`
- `transaction_tp`
- `is_pac_contribution`
- `contribution_source`

Later, `join_tables.py` links these PAC rows to candidates and issue scores.

## 10. Issue Scores

Issue scores describe candidate positions by issue.

The main issue-score script is:

```text
scripts/fetch_issue_scores.py
```

The output is:

```text
data/clean/candidate_issue_scores.csv
```

The important issue columns are:

- `abortion`
- `environment`
- `gun_control`
- `labor`
- `palestine`
- `imputed`

Scores are stored internally on a 0 to 1 scale.

For example:

- `1.0` means strongly aligned with the pro side of that issue.
- `0.0` means strongly opposed.
- `0.5` means middle or mixed.
- blank/null means the candidate is not scored for that issue.

The project later multiplies issue scores by 100 when producing company scores.

### Where issue scores come from

The issue-score system combines multiple sources:

- Manually curated candidate scores.
- Planned Parenthood score data for abortion/reproductive freedom.
- Gun Owners of America score data for gun-control/gun-rights conversion.
- External Voteview DW-NOMINATE-derived scores for candidates without
  hand-researched scores.
- Source-specific parsed scorecards for yearly issue scoring.

The script marks Voteview-derived rows as `imputed = True`. Hand-researched and
source-scorecard rows are treated as non-imputed.

### Normalized scorecards

Several parser scripts turn raw advocacy scorecards into normalized long CSVs:

```text
scripts/parse_abortion_scorecards.py
scripts/parse_environment_scorecards.py
scripts/parse_labor_scorecards.py
scripts/convert_nra_grades.py
```

These write files under:

```text
data/clean/scorecards/
```

Examples:

```text
data/clean/scorecards/abortion_scores_long.csv
data/clean/scorecards/environment_scores_long.csv
data/clean/scorecards/labor_scores_long.csv
data/clean/scorecards/nra_grades_scored.csv
```

`build_joint_issue_scorecard.py` combines these per-issue files into:

```text
data/clean/scorecards/joint_issue_scorecard.csv
```

That joint scorecard is keyed by:

- `year`
- `cand_id`

It preserves missing issue scores as nulls. This matters because a missing score
should not be treated as zero.

## 11. Joining Donations, PACs, Candidates, And Scores

The main join script is:

```text
scripts/join_tables.py
```

It creates the wide scoring input tables:

```text
data/clean/joined_donation_inputs.csv
data/clean/joined_pac_inputs.csv
data/clean/joined_lobbying_inputs.csv
```

### `joined_donation_inputs.csv`

This file contains individual donation rows after they have been joined to:

- company attribution
- recipient committee details
- candidate details
- candidate issue scores

Important columns include:

- `donor`
- `employer`
- `matched_company`
- `amount`
- `cycle`
- `contribution_source`
- `cand_id`
- `cand_name`
- `cand_party`
- `committee_name`
- `abortion`
- `environment`
- `gun_control`
- `labor`
- `imputed`

The current local file is very large, with more than 20 million rows.

### `joined_pac_inputs.csv`

This file contains company PAC rows after they have been joined to:

- company attribution
- recipient candidate details
- candidate issue scores

The current local file has hundreds of thousands of rows.

### `joined_lobbying_inputs.csv`

This is a joined lobbying table. It is useful for analysis but is not the core
input to the current company issue score formula.

## 12. Company Scoring

There are two important scoring scripts:

```text
scripts/build_company_scores.py
scripts/build_company_scores_by_year.py
```

### Multi-cycle scoring

`build_company_scores.py` builds a multi-cycle company score.

It reads:

```text
data/clean/joined_donation_inputs.csv
data/clean/joined_pac_inputs.csv
data/clean/candidate_issue_scores.csv
data/companies.txt
data/company_entity_flags.csv
```

It writes:

```text
data/clean/company_scores.csv
data/clean/company_score_drivers.csv
```

The current included cycles are:

```text
2010, 2012, 2014, 2016, 2018, 2020, 2022, 2024
```

The script applies time decay. Newer cycles matter more than older cycles.

The current decay logic is:

- 2024: `1.0`
- 2022: `0.5`
- 2020: `0.25`
- older cycles: keeps halving every two-year cycle back from 2024

The weighted amount is:

```text
weighted_amount = amount * cycle_decay * candidate_power
```

In practice, `candidate_power` defaults to `1.0` if it is not present.

### Per-year scoring

`build_company_scores_by_year.py` builds one score file per election cycle.

It writes files such as:

```text
data/clean/company_scores_by_year/company_scores_2024.csv
data/clean/company_scores_by_year/company_scores_2022.csv
data/clean/company_scores_by_year/coverage_summary.csv
```

Per-year scoring does not apply cycle decay because each output is for one
cycle only.

The weighted amount for per-year scoring is:

```text
weighted_amount = amount * candidate_power
```

Again, `candidate_power` defaults to `1.0` if missing.

The per-year script can read from CSVs or Postgres:

```text
--source csv
--source postgres
```

The default is currently Postgres.

## 13. The Scoring Formula

For each company and each issue, the script finds rows where:

- the row belongs to that company
- the donation amount is positive
- the candidate has a non-null score for that issue

Then it calculates a weighted average:

```text
issue_score = sum(weighted_amount * candidate_issue_score) / sum(weighted_amount)
```

Candidate issue scores are on a 0 to 1 scale. Final company issue scores are
reported on a 0 to 100 scale.

So if a company gave only to candidates with a `labor` score of `0.80`, the
company's Pro-Union Score would be about `80`.

The project also creates inverse scores:

```text
Pro-Life Score = 100 - Pro-Choice Score
Pro-Gun Score = 100 - Pro-Gun Control Score
```

## 14. Political Axis Score

The Political Axis Score is a combined score across the four main issues:

- labor
- environment
- abortion
- gun control

It is not always emitted.

The code only emits a composite score when at least two issues have enough
coverage. This prevents a company from getting a misleading overall political
score based on only one thinly covered issue.

The composite is weighted by scored dollars for each issue.

Political labels use placeholder thresholds:

```text
score < 35       -> Right
score < 45       -> Center-right
score <= 55      -> Center
score <= 65      -> Center-left
score > 65       -> Left
```

The methodology doc notes that these thresholds are placeholders and should be
tuned against the actual score distribution.

## 15. Confidence And Reliability

The score output includes confidence fields.

Important fields include:

- `scored_dollar_coverage`
- `score_confidence`
- `score_is_reliable`
- issue-specific scored row counts
- issue-specific scored dollar coverage
- issue-specific imputed rates

The confidence levels are:

```text
high   -> scored_dollar_coverage >= 50% and rows >= 20
medium -> scored_dollar_coverage >= 20% and rows >= 10
low    -> anything below medium
```

For the multi-cycle score, `score_is_reliable` is stricter than just
`score_confidence == high`. It looks at median issue coverage and a minimum
scored-dollar floor.

Low-confidence scores should be treated as preliminary.

## 16. Company Entity Flags

The file:

```text
data/company_entity_flags.csv
```

adds company-level status metadata.

`build_company_scores.py` reads this file and adds fields like:

- `entity_status`
- `entity_successor`
- `scoring_note`
- `score_suppressed`

Companies marked as `defunct` or `gse` are suppressed in the score output.

This is useful for companies that are no longer active, have successors, or
should not be treated like normal public/private companies.

## 17. Postgres Path

The project has a CSV/Python path and a Postgres path.

The Postgres path exists because the FEC bulk files are very large. Postgres is
better for importing, indexing, joining, and filtering tens of millions of rows.

The guide for this path is:

```text
docs/postgres_fec_import.md
```

The basic process is:

```bash
createdb shoppyist
python3 scripts/import_fec_to_postgres.py --dbname shoppyist --cycles 2018 2020 2022 2024
psql -d shoppyist -v ON_ERROR_STOP=1 -f sql/postgres/002_fec_clean_tables.sql
psql -d shoppyist -f sql/postgres/003_export_pipeline_csvs.sql
```

The raw schema file creates text-based raw tables:

```text
sql/postgres/001_fec_raw_schema.sql
```

Text columns are used first so weird historical FEC formatting does not break
the import. The clean SQL then casts amounts and dates after filtering.

The clean SQL creates tables like:

- `shoppyist.fec_individual_contributions_clean`
- `shoppyist.fec_refunds_clean`
- `shoppyist.fec_pas2_clean`
- `shoppyist.fec_candidates_clean`
- `shoppyist.fec_candidate_committee_linkages_clean`
- `shoppyist.fec_committees_clean`

The scoring input SQL is:

```text
sql/postgres/004_scoring_input_tables.sql
```

It builds Postgres tables shaped like the CSV scoring inputs:

- `shoppyist.joined_donation_inputs_pg`
- `shoppyist.joined_pac_inputs_pg`

`build_company_scores_by_year.py` can read these Postgres tables directly.

## 18. Full Pipeline Script

The repository includes:

```text
run_pipeline.sh
```

This script is an end-to-end CSV-oriented pipeline. It runs:

1. `fetch_fec_candidates.py`
2. `fetch_fec_contributions.py`
3. `derive_company_pac_committees.py`
4. `fetch_pac_spending.py`
5. `fetch_sopr_lobbying.py`
6. `fetch_les_scores.py`
7. `fetch_planned_parenthood_scores.py`
8. `fetch_goa_scores.py`
9. `fetch_issue_scores.py`
10. `fetch_committee_assignments.py`
11. `join_tables.py`
12. `build_company_scores.py`

It also tries to install Python dependencies if `rapidfuzz` is missing.

The script expects:

```bash
export FEC_API_KEY=your_key_here
./run_pipeline.sh
```

However, parts of the current project now use local FEC bulk files and
Postgres-backed processing. For very large runs, the Postgres route may be more
practical than relying only on the shell pipeline.

## 19. Generated Output Files You Will Usually Look At

For a project owner, these are the most important output files:

### Multi-cycle score

```text
data/clean/company_scores.csv
```

This is the main multi-cycle company score file.

### Year-by-year scores

```text
data/clean/company_scores_by_year/company_scores_2010.csv
data/clean/company_scores_by_year/company_scores_2012.csv
data/clean/company_scores_by_year/company_scores_2014.csv
data/clean/company_scores_by_year/company_scores_2016.csv
data/clean/company_scores_by_year/company_scores_2018.csv
data/clean/company_scores_by_year/company_scores_2020.csv
data/clean/company_scores_by_year/company_scores_2022.csv
data/clean/company_scores_by_year/company_scores_2024.csv
```

These let you compare company scores over time.

### Coverage summary

```text
data/clean/company_scores_by_year/coverage_summary.csv
```

This tells you how many companies had any issue score, how many had a composite
score, and how many landed in high/medium/low confidence for each cycle.

### Score drivers

```text
data/clean/company_score_drivers.csv
```

This file shows the top candidate-level contributors to each company's score.
It helps explain why a company got the score it got.

### Joint issue scorecard

```text
data/clean/scorecards/joint_issue_scorecard.csv
```

This is the normalized candidate-year issue score table built from scorecards.

## 20. How To Rerun Common Tasks

### Install dependencies

```bash
pip3 install -r requirements.txt
```

Main dependencies include:

- pandas
- numpy
- requests
- rapidfuzz
- pyarrow
- openpyxl
- psycopg2
- beautifulsoup4
- tqdm

### Rebuild candidate metadata

```bash
python3 scripts/fetch_fec_candidates.py
```

For specific local FEC cycle folders:

```bash
python3 scripts/fetch_fec_candidates.py --cycles 2010 2012 2014 2016 2018 2020 2022 2024
```

### Rebuild individual contribution matches

```bash
python3 scripts/fetch_fec_contributions.py --companies data/companies.txt
```

For specific cycles:

```bash
python3 scripts/fetch_fec_contributions.py --companies data/companies.txt --cycles 2020 2022 2024
```

### Rebuild company PAC lookup

```bash
python3 scripts/derive_company_pac_committees.py
```

### Rebuild PAC spending

```bash
python3 scripts/fetch_pac_spending.py --cycles 2020 2022 2024
```

### Rebuild candidate issue scores

```bash
python3 scripts/fetch_issue_scores.py
```

### Rebuild joined scoring inputs

```bash
python3 scripts/join_tables.py
```

### Rebuild multi-cycle company scores

```bash
python3 scripts/build_company_scores.py
```

For a custom cycle list:

```bash
python3 scripts/build_company_scores.py --cycles 2020 2022 2024
```

To read scoring inputs from Postgres instead of CSVs:

```bash
python3 scripts/build_company_scores.py --source postgres
```

### Rebuild yearly company scores from CSVs

```bash
python3 scripts/build_company_scores_by_year.py --source csv --years 2010 2012 2014 2016 2018 2020 2022 2024
```

### Rebuild yearly company scores from Postgres

```bash
python3 scripts/build_company_scores_by_year.py --source postgres --years 2010 2012 2014 2016 2018 2020 2022 2024
```

### Run tests

```bash
./venv/bin/pytest
```

If the virtual environment is not available, use your active Python environment
with pytest installed.

## 21. What The Scores Mean

A company's issue score is best read as:

> Among scored candidate-linked dollars attributed to this company, how aligned
> were those dollars with this issue?

Examples:

- A Pro-Union Score of 80 means the company's scored donation dollars mostly
  went to candidates with pro-union records.
- A Pro-Env Score of 20 means the company's scored donation dollars mostly went
  to candidates with anti-environment or low-environment scores.
- A missing score means the company did not have enough scored candidate-linked
  rows for that issue.

The score is not:

- a complete measure of corporate politics
- a measure of all lobbying
- a measure of company policy
- a claim that employees speak for the company
- reliable when coverage is low

## 22. Known Limitations

### Employer attribution can be wrong

The pipeline does a lot to prevent bad company matches, but employer strings
are messy. The alias and override files matter a lot.

When a company's score looks surprising, first inspect:

```text
company_match_method
company_match_score
company_score_drivers.csv
```

### Missing issue scores are real missing values

If a candidate is not scored for an issue, that row is excluded from that
issue's weighted average. It is not counted as zero.

This is the right behavior, but it means coverage matters.

### PAC spending is partial

The current PAC contribution score includes candidate-linked company PAC rows.
It does not include all PAC operating expenses, all independent expenditures,
all party committee support, all leadership PAC behavior, or all lobbying.

### Lobbying is not part of the main score

The project has lobbying fetch/join scripts and lobbying visualizations, but
the current main company issue score is based on candidate-linked donation
inputs.

### The Political Axis thresholds are placeholders

The labels Right, Center-right, Center, Center-left, and Left are based on
thresholds in the code. The methodology doc says these should be tuned against
the actual score distribution.

### `plan.md` is historical

The file `plan.md` describes an implementation plan for an earlier phase. It
says some things were out of scope at that time, such as PAC spending,
multi-cycle scoring, and Postgres. The current codebase now includes those
features, so this guide reflects the current code rather than treating
`plan.md` as authoritative.

## 23. How To Debug A Weird Company Score

If a company score looks wrong, use this checklist:

1. Confirm the company is in `data/companies.txt`.
2. Check whether the company has aliases in `data/company_aliases.csv`.
3. Check whether overrides exist in `data/company_match_overrides.csv`.
4. Inspect rows for that company in `data/clean/joined_donation_inputs.csv`.
5. Inspect rows for that company in `data/clean/joined_pac_inputs.csv`.
6. Check the top drivers in `data/clean/company_score_drivers.csv`.
7. Check candidate issue scores in `data/clean/candidate_issue_scores.csv`.
8. Check score coverage columns in the final score file.

Useful questions to ask:

- Are most dollars unmatched to candidates?
- Are most dollars going to candidates without issue scores?
- Are fuzzy matches driving the company attribution?
- Is one PAC committee responsible for most of the score?
- Are the top candidate drivers plausible?
- Is the score low confidence?

## 24. How The Tests Protect The Project

Current tests cover two important risks:

### Joint issue scorecard integrity

`tests/test_joint_issue_scorecard.py` verifies that the joint scorecard:

- uses `year` and `cand_id` as a unique key
- preserves missing issue scores as nulls
- does not accidentally turn missing scores into zero

### Company PAC matching safety

`tests/test_company_pac_derivation.py` verifies that the PAC matcher:

- recovers obvious company PACs
- normalizes corporate names correctly
- requires explicit aliases for risky cases like Disney/TWDC
- rejects known false positives

These tests do not cover the whole pipeline, but they protect two high-risk
areas: scorecard null handling and PAC false-positive matching.

## 25. Practical Mental Model

Think of the project as three layers:

### Layer 1: Evidence

Raw public data:

- FEC donations
- FEC candidates
- FEC committees
- FEC PAC spending
- advocacy scorecards
- manual issue-score inputs

### Layer 2: Matching and joining

The project turns raw evidence into rows like:

```text
Company X -> donation amount -> Candidate Y -> Candidate Y issue scores
```

This is where most complexity lives.

### Layer 3: Aggregation

The project turns many candidate-level rows into one company row:

```text
Company X -> Pro-Union Score, Pro-Env Score, Pro-Choice Score, Pro-Gun Control Score
```

The aggregation math is simple. The hard part is making sure the rows being
aggregated are correct.

## 26. The Most Important Rule

The score is only as good as three things:

1. Company attribution accuracy.
2. Candidate matching accuracy.
3. Issue score coverage.

When those are strong, the company score is meaningful. When those are weak,
the score should be treated as a signal to investigate, not a final judgment.
