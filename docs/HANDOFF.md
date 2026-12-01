# Jobbie agent handoff

> Historical phase handoff: the material below records earlier work and is not the active plan. `SPEC.md` and `AGENTS.md` supersede conflicting phase instructions and gates; inspect the current branch, runtime, and provider state before acting.

## Screening policy checkpoint (2026-12-01)

PR #61 keeps unresolved eligibility in review, treats missing SmartRecruiters qualifications as incomplete, and binds provider validation to the current screening policy. Integration fixtures use synthetic policy attestations; they do not validate a live provider. Verify the final PR head and CI, and independently validate provider quality and budget controls before activation.

## Health snapshot clock check (2026-12-01)

A future `finished_at` now yields an unknown snapshot age and `snapshot_stale: true`, rather than a zero age. This is a reporting guard only: it does not repair clock skew, start scans, or certify scheduler reliability. Inspect the timestamp and clocks before relying on the snapshot.

## Current screening test checkpoint (2026-12-01)

PR #59 adds synthetic coverage of the configured private-profile scanner route: compatible, incompatible and unknown authorization outcomes, encrypted caching, delivery routing and absence of the fixture profile from saved state. Provider responses and the remote database are mocked; this does not verify model accuracy, provision a private profile or activate production screening. Verify the PR head and CI before merge.

Read AGENTS, STATUS, PHASES, exact specs/prompts, DECISIONS/CONTRACTS/SECURITY/OPERATIONS/EVALS and PHASE-2-ACCEPTANCE. Repository/GitHub is sufficient context; no private resume or prior chat is needed for Phase2.

## Active scope

Local fallback proof: stage a new JSON ledger from confirmed SQLite receipts after the declared last JSON-owned run, and feed it to the unchanged legacy scanner. The mocked test sends only B when SQLite retained A's confirmation; a failed SQLite attempt remains retryable. The production switch, receipt durability after cutover, and the scheduled evidence window are separate gates. See [Catalogue](CATALOGUE.md#live-evidence-and-cutover-gate) and `tests/test_catalogue_fallback.py`.

P2-C2 scheduled shadow reliability. The original C2 bootstrap and cache restore have live receipts. Workday HTTP 429 and rows without posting URLs can still leave a scan degraded. Preserve the 13 enabled original sources, two historical disabled entries, legacy ACK history, and encrypted checkpoint lineage. Keep public feeds off and use ordinary scheduled runs for production evidence.

After the reliability PR merges, inspect the first ordinary main run containing the fix. Record source coverage and errors, parity, job ACK counts, legacy state persistence, parent checkpoint restore, fresh exact-key restore, and publication. A partial scan breaks the qualifying 72-hour window. Keep legacy JSON as delivery authority and hold cutover for exact owner approval. [Current release evidence](RELEASE_LOG.md#p2-c2-scheduled-shadow-reliability)

## Historical releases and C2 development

Merged #23/#29/#30/#32/#31/#33/#34/#35. STATUS has full SHAs; C1 #35 merged1614d804001edbf1d1fe10f33d661b6331c8961a after exact0be562f CI/hosted clean; postmerge43148218676 passed. Watches for merged PRs cleared; no local delegates running.

Ordinary43140198821 on f3a61f4 committed state d4724df: Plaid143/Oracle2113complete quiet baselines,0new job ACKs, all257prior seen ACK flags/10URL entries retained.13successful responses/1empty SanDisk,11569fetched/2matched/356review/11211excluded,0job ACKs/failures,600.08s/301.43minute gap. See evidence/P2-R2-R3-LIVE-2026-11-12.*. Baseline gates VERIFIED_LIVE; no seeded state or forced send. Production seen SHA256e1967067a69c86c5e39b8ac49e3c206aeb2193b17387aea4bf1dfa6885c7cdd6, config8afbe552edb59566e6bedf604510337bf5d1e3a6cc02c02f1b8161dd0ece12f0. Never restore the older12bed state. Earlier43100310762 established2individual HTTP204job sends; human receipt/rendering unverified. SanDisk replacement406blocked, no bypass/no-openings claim; cron best effort.

### C2 implementation checkpoints

Native feat-p2-owner-intake-8ecb3af4bff95df4 worktree now owns feat/p2-c-shadow, rebased onto actual C1 main1614d804. Original checkout remains merged C1 feature branch; verify cleanliness/ownership before editing. Use /Users/kanuj/Documents/projects/jobbie/.venv/bin/python with explicit native cwd.

C2 source: catalogue_history.py compact exact memberships/spans/latest pointers; catalogue_shadow.py/ShadowBridge and main pre-filter/replay/candidate/ACK hooks; catalogue_checkpoint.py Fernet bounded transport/lineage/rollback; catalogue_operations.py explicit transport/primary receipt audit; optional requirements-catalogue.txt; job-alerts workflow. Existing JSON is delivery authority. Optional package/state/custody errors cannot skip original sends/ACK commits; no shadow operation constructs a sender. Feed leads remain separate with reviewed-configuration rights claims and exact fresh official confirmation. Source descriptions/keys never public Git or plaintext cache.

Current full1164passed43.12s. Required original13permitted memory dry-run passed11582rows/0mismatches/unchanged hashes; see the committed receipt. Synthetic capacity before/after proves storage behavior only. CATALOGUE.md describes schema2 migration/backup, logical history/derived clock context, limits, workflow, rollback and gate semantics. Key provisioned and C2 #36merged; no real catalogue72h window yet at this snapshot.

C2 proof/review/CI/merge gates are complete; finish documentation follow-up and actual ordinary shadow verification next. Update issue7 and STATUS/HANDOFF/RELEASE_LOG/relevant docs each functional PR. Provision private generated key/repository secret for the authorized shadow without disclosure, observe an ordinary scheduled shadow run without dispatch/test sends, then audit every requirement. Keep shadow safely deployed while real72h accrues, never fake a window. Exact cutover approval is still required; audit is read-only and does not activate authority. Report only genuine external gates once all independent work is merged.

Source/feed onboarding remains COMPANY_INTAKE.md/PUBLIC_FEEDS.md: portable manual requests, disabled proposals, verified ownership/permission, no auto roster expansion/confirmed referral. All3feed candidates OFF/rightsblocked; no datasets fetched. Phase3 exact next major goal is private signed Discord/profile/resume upload/evidence and deterministic matching; no applications.

C2 current live verification: first full original13dry-run passed legacy/no-mutation but shadow stopped after1rejected Micron row; receipt preserved under evidence/P2-C2-LIVE-FAILED-2026-11-12.json. Separate Micron diagnostic2902rows/0rejects did not reproduce the original bad row. Rejection-isolation bug reproduced/fixed with two regressions; full1168passed43.52s. Corrected sweep is running as exec session13344, log /tmp/jobbie-c2-live13-r2.log, receipt /tmp/jobbie-c2-live13-receipt.json after completion; do not overwrite or re-label the failed receipt. No source validation weakened. CATALOGUE_SHADOW_KEY now exists in repository secrets(updated2026-11-12T04:07:35Z); recovery key retained privately outside repo with0600permissions. Do not print/replace it or generate another. No workflow merge/deployment yet; exact cutover still unapproved.

Corrected exec13344 is TERMINAL success:527.29s,11582rows/13sources, parity_ok=true/gates=[],0rejections/conflicts/mismatches/sends/feed reads, all hashes unchanged. Receipt copied to evidence/P2-C2-LIVE-READ-2026-11-12.json; failed predecessor preserved. Tests/fixture migration and capacity tiers are in P2-C2-VERIFICATION.md. Later transport64/96MiB caps + strict redundant-copy retention remain code/local tests, not live72h. No process restart needed. Finish final full/actionlint/docs checks, commit/pin clean head, one Sol review, own PR/current-head gates/merge then observe ordinary shadow.

C2 candidate final local gates full1170passed38.85s/config/diff/docs/actionlint passed; original13no-mutation shadow read successful. Next pinned local Sol review, own PR/exact-head CI/hosted review/authorized merge and ordinary deployment verification. Code/dependency/secret preparation does not start the72hclock; only actual ordinary scheduled shadow evidence does.

C2 local Sol review completed APPROVE at55785e891e6600c726d633865b18b53251bcf111, one round/codex gpt-6.1-sol high/default; independently1170passed41.53s and config/diff/docs/clean checks. No edits/findings. No further local reviewer pending. File own PR and exact-head CI/hosted review/merge, then actual ordinary shadow. Review ledger/status-only commit does not alter tested source logic; hosted review must cover final head.

C2 PR36 hosted H1 fixed directly: bounded audit now starts from recent96h instead of oldest retained history, preserving all1002fixture records while avoiding10-page exhaustion. Reproduction and correction in P2-C2-REVIEW.md. Final-head CI/hosted review must repeat; native PR36 watch already active. Do not duplicate or merge on stale67e metadata. Separate original checkout docs/p2-release-handoff atde83d968 has current-entrypoint/as-built fixes, based on67e; preserve and rebase own doc commit onto actual C2 merge later.

C2 H1 corrected code full1171passed45.02s/config/diff; no ingestion/alert/source changes. Push new head, link immediately, resolve replied finding and request exactly one new hosted review, retaining existing watcher.

### C2 merge-time checkpoint

PR36 is merged830dcd13d05433b286e7b810385807481e9cc744. Exactfe8f7f7 named CI checks/completed hosted review clean, merged tree identical; postmerge43156415856success. No open C2code PR. Local Sol source1170pass/approval and later1171pass audit correction remain separately qualified. Secret prepared, workflow337994764active, no ordinary post-C2run yet at this snapshot. No new SourceActor/link/watch of merged PR36 required; its watch is cleared.

Next inspect first ordinary Job Alerts run containing C2 code without dispatching it. Verify event=schedule/main/head ancestry; optional crypto install/open mode=shadow; all13pre-filter source/parity counts and existing ACKs; legacy ACK commit before optional transport; fresh newly saved cache restore exact hit; publication+custody commit; public checkpoint complete_run/cache_roundtrip_verified/rollback_verified flags and stable UUID on a later restore. Do not claim safe live shadow if helper falls back OFF or checkpoint is missing. Record exact IDs/SHAs/counts and any mismatch, repair independent defects, leave bounded shadow deployed while real>=72h accrues. No data seed/reset, old state restore or test send. Rights/activation/72h/cutover approval gates remain external only after remaining documentation/release work is merged.

## Temporary scheduler timing probe (P2-OPS1)

The separate `Temporary scheduler timing probe` workflow is a time-limited observation, not a scanner or scheduler migration. It is active; as of 2026-12-01 21:07 UTC, its history showed one scheduled start, insufficient to calculate a start-interval p95. Collect a bounded sample with expected UTC slots, actual starts, missed slots, failures and boundary censoring. Keep the legacy scanner and its state unchanged. A run of this probe uses a standard runner, prints UTC time, checks out no code, and has no token permissions, secrets, artifact or cache. Record installation and cleanup evidence before claiming a result. Disable the probe after the observation and remove it through a reviewed follow-up; the planned workflow does not disable itself. Verify a reliable cleanup continuation and remove the probe after its observation.
