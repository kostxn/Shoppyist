# Shoppyist v1 Scoring Methodology

## What the score measures

Each company receives a 0–100 issue alignment score per topic (labor, environment, abortion, gun control), derived from the weighted average issue positions of candidates who received employee donations or candidate-linked company PAC dollars during the included federal election cycles.

## Data sources

FEC Schedule A individual itemized contributions and FEC PAS2 committee-to-candidate / independent-expenditure bulk records for the included scoring cycles. Individual contributions must be filed by individuals (ENTITY_TP == "IND") with transaction type codes 15, 15E, or 15J and amounts ≥ $200. PAC rows must come from a company-matched PAC and resolve to a federal candidate with issue scores. Candidate issue scores are drawn from hand-researched ratings, the Planned Parenthood action fund scorecard (abortion), the Gun Owners of America scorecard (gun control), and Voteview DW-NOMINATE interpolations for candidates without hand-researched scores.

## What is filtered out

Corporate treasury contributions, non-individual Schedule A entity types, earmark-to-conduit transactions (15T), memo-flagged duplicate Schedule A entries (MEMO_CD == "X"), sub-itemization-threshold individual contributions (< $200), refunded individual contributions (net to zero or below after matching refund codes 22Y/24A against originals), and PAC rows that cannot be linked to a scored federal candidate. Non-candidate PAC outflows such as vendors, bank fees, party committees, and leadership PAC recipients are excluded unless they resolve to a scored candidate row. Unmatched refunds are logged to `data/clean/unmatched_refunds.csv`.

## How candidate issue scores are derived

Candidates with hand-researched scores (Scored == "Y" in the raw input) receive those scores directly. Planned Parenthood and GOA scorecards override the abortion and gun_control columns respectively for candidates they cover. Remaining candidates receive Voteview DW-NOMINATE–calibrated scores (imputed == True in `candidate_issue_scores.csv`). No party-average imputation is performed; candidates with no score remain unscored and are excluded from weighted averages.

## How company scores are computed

For each issue i and company c: score_i = Σ(weighted_amount × issue_score_i) / Σ(weighted_amount), summed over positive-dollar individual and PAC rows where issue_score_i is not null. PAC dollars are blended at dollar parity before the existing cycle decay and candidate weighting are applied. Input scores are on a 0–1 scale; output scores are multiplied by 100 to yield a 0–100 scale. The composite (Political Axis Score) is a weighted average of all four issue scores and is only emitted when at least two of the four issues have ≥ 20% coverage and ≥ 10 scored rows.

## Confidence levels and what they mean

| Level  | Criteria                                    |
|--------|---------------------------------------------|
| high   | scored_dollar_coverage ≥ 50% AND rows ≥ 20  |
| medium | scored_dollar_coverage ≥ 20% AND rows ≥ 10  |
| low    | anything below medium                        |

`score_is_reliable` is True only for high-confidence companies. Scores for low-confidence companies should be treated as preliminary.

## Three things the score is NOT

1. **Not a measure of lobbying or all PAC behavior.** This score includes only candidate-linked company PAC disbursements. Lobbying expenditures, operating expenses, vendor payments, party committees, and other non-candidate PAC outflows are not included.

2. **Not a measure of corporate policy.** Employee political donations reflect individual preferences, not the company's official positions. A company with liberal-leaning employees may still lobby for conservative policies.

3. **Not comparable across companies with different confidence levels.** A high-confidence score for a large company with thousands of scored contributions is methodologically much stronger than a low-confidence score for a small company with five contributions.

## Out-of-scope features (planned for v2)

PAC spending integration, lobbying / Influence Index, committee-issue jurisdiction weighting, multi-cycle data with time decay, SEC-EDGAR parent-subsidiary resolution beyond the hand-curated alias file, and Legislative Effectiveness Score weighting.

---

*Thresholds for axis labels (Right / Center-right / Center / Center-left / Left) are placeholder values (35/45/55/65). They will be tuned to the actual 1000-company score distribution in Phase 3 — see `data/clean/score_distribution_report.txt`.*
