-- Optional exports from Postgres clean tables back into pipeline-shaped CSVs.
--
-- Use psql client-side \copy so files are written by your shell user:
--   psql -d shoppyist -f sql/postgres/003_export_pipeline_csvs.sql

\copy (SELECT donor, employer, normalized_employer, occupation, amount, recipient_cmte_id, tran_id, date, cycle FROM shoppyist.fec_individual_contributions_clean ORDER BY cycle, date NULLS LAST) TO 'data/clean/fec_contributions_from_postgres.csv' WITH (FORMAT csv, HEADER true)

\copy (SELECT cand_id, cand_name, cand_office, cand_party, cand_pcc, cand_election_year, cand_office_state, cand_office_district, cand_ici, cand_status, source_cycle FROM shoppyist.fec_candidates_clean ORDER BY cand_id) TO 'data/clean/candidates_from_postgres.csv' WITH (FORMAT csv, HEADER true)

\copy (SELECT cand_id, cand_election_year, fec_election_year, committee_id, committee_type, committee_designation, linkage_id, source_cycle FROM shoppyist.fec_candidate_committee_linkages_clean ORDER BY committee_id, cand_id) TO 'data/clean/candidate_committee_linkages_from_postgres.csv' WITH (FORMAT csv, HEADER true)

\copy (SELECT committee_id, committee_name, committee_designation, committee_type, committee_party, organization_type, connected_org_name, cand_id, source_cycle FROM shoppyist.fec_committees_clean ORDER BY committee_id) TO 'data/clean/committees_from_postgres.csv' WITH (FORMAT csv, HEADER true)
