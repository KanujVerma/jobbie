# Public feeds

Jobbie uses licensed feed records as discovery leads. The active manifest configures three Headcount Labs CSVs for entry-level, new-grad software and AI/ML roles. See [production status](PRODUCTION.md) for the latest read and replay evidence.

Job-backed candidates take priority when choosing a new employer to verify. The scanner consults RocketList and portfolio directories when no licensed feed lead yields an eligible candidate. Configured direct ATS monitors continue to run on the ordinary scan schedule.

## Rights and source evaluation

Headcount Labs licenses the database under ODbL 1.0 and its contents under DbCL 1.0. Employer descriptions retain their own rights. The manifest records the source URL, permission evidence and attribution. [Headcount Labs license](https://github.com/HeadcountLabs/entry-level-jobs#license)

New-Grad-Jobs, Simplify and Jobright remain disabled because their evaluated sources did not establish reusable job-data rights. See the [historical rights record](evidence/P2-B-SOURCE-RIGHTS.json). The feed reader skips disabled sources and sources without permission evidence.

## Inspect without activation

```sh
python main.py feed-check --manifest public-feeds.yaml
python main.py feed-check --manifest public-feeds.yaml --allow-network
```

The first command checks configuration without fetching. The second performs bounded reads of enabled feeds with documented data rights. Manual checks use temporary health state. The scheduled scanner retains feed health with its ordinary ledger save.

The reader accepts JSON or flat CSV from fixed public `raw.githubusercontent.com` paths. The optional field map binds literal names for ID, company, title, location, URL, posting date and official requisition ID. The reader limits each response to 2 MiB and 5,000 rows and refuses redirects.

## Provenance and health

Every lead retains the feed and record IDs, source URL, observation time and raw-response SHA-256. The source's update time and reported posting date are separate from the employer's publication time.

A partial feed can retain usable leads and report invalid rows. Identical source IDs and records collapse once. Conflicting records with the same source ID fail the feed. An optional feed failure leaves configured employer scans independent.

## Confirm before using an employer job

Confirmation reuses normalized jobs already fetched from an enabled employer source. It requires a company or verified alias match, the exact canonical posting URL, a single official identity and no conflicting reported requisition ID. Posting IDs and internal employer job IDs retain their provider-specific meaning.

The lead URL is never fetched for confirmation. A confirmed reference uses the employer job's normal freshness, eligibility, deduplication and delivery path. New board discovery uses the existing verified-source flow, including employer ownership checks, provider holds and a silent complete baseline.

## Rollback and remaining limits

To suspend optional feeds, remove `defaults.public_feeds_manifest` from the scanner configuration. Preserve the authoritative ledger and configured employers. Measure actual employer confirmations and downstream delivery from ordinary hosted runs. Local feed reads and fixture results establish parser behavior and lead coverage only.
