# Operations, baseline, migration and incident runbook

**Currently: Phase 1 implemented on the original GitHub Actions + Discord webhook architecture.** See [STATUS.md](STATUS.md) for precise code and live confidence. Phase 2+ private/cloud services are NOT deployed merely because their design is documented.

## Pre-flight each coding session
1. Confirm repo actual identity with `gh repo view` or GitHub API, default branch and HEAD; rename status at `docs/RENAME.md`.
2. Check open PRs and recent workflow runs; state auto-commits can move main during work.
3. Read `AGENTS.md`, `docs/DECISIONS.md`, current phase, tests, `companies.yaml`, workflow, active adapters.
4. Reproduce relevant issue using dry-run fixture, not live outgoing traffic. Record exactly which tools/credentials are available; never guess.
5. Work on branch, use commit SHA lease or rebase before merge if main advanced.

## Current local commands
`python3 -m venv .venv`
`source .venv/bin/activate`
`pip install -r requirements-dev.txt`
`python main.py validate-config`
`python main.py needs-browser`
`python main.py run --dry-run --verbose`
`python main.py run --company Microsoft --dry-run --verbose`
`pytest -q`

Run `python main.py test-discord` ONLY with owner's configured webhook/approved test destination. It posts an actual Discord message. Use real `python main.py run` only after first-run/backfill behavior and state backup are understood. Never paste webhook URL in terminal logs/issues.

## Existing GitHub Actions
Workflow path `.github/workflows/job-alerts.yml`; configured cron `*/15 * * * *`; workflow_dispatch manual; existing group `job-alerts` serializes runs; logs may contain untrusted web content. Check actual run start/finish gaps. The old bot was observed to run hours apart; do not label 15-minute polling guaranteed. Track last success time, adapter duration, missed runs and notification failures.

## Phase 1 deployment protocol
1. Snapshot latest `main` SHA and copy `state/seen_jobs.json` to a private safe backup (do not create public `.bak` copy in repo).
2. Merge P1-A tests, then P1-B embeds, then P1-C state/health. Keep old modes/feature flag for rollback.
3. Produce `--dry-run` output and verify original `state/seen_jobs.json` hash unchanged. Check 13 flags, reason matrix, controlled backfill preview and accurate posted_at vs first_seen.
4. Verify per-company live adapter reads (allowed/no auth bypass) and a single safe webhook smoke, then manually trigger workflow if secrets are configured. Record run URL, screenshot only if contains no private data/URLs.
5. Observe at least one scheduled run's actual timestamp before labeling LIVE_VERIFIED; note remaining gap/uncertainty. Inspect failed adapter vs genuine zero result.
6. Update `docs/phases/PHASE-1.md` with evidence and phase status. If missing live credentials, mark `BLOCKED_LIVE` with exact setup; do not emit imaginary sent message.
7. Rollback via old classifier/notifier flag and restore last known good code; preserve migrated audit/seen state, no full state deletion.

## State and backfill
- Existing public v2 seen state holds historical IDs and alert status. Never reset it to "force" new-grad alerts; this causes spam.
- New-grad policy migration should be additive, idempotent, bounded (default 7-day verified jobs, up to 10 in one summary) and may record a separate policy marker.
- Unknown posted timestamp must be labeled `first observed`, not `posted`.
- Empty state due to corruption should fail safe with logged diagnostic and request manual remediation, not mass send.

## Failures and response
- Adapter 429/timeouts: bounded exponential backoff, record degraded. Other adapters continue.
- One source empty: health observes silence, not automatically "broken" or "hiring freeze".
- GitHub Actions delayed: report observed gap, provide manual run; preserve job history. Never invent scheduler uptime.
- Discord 429: respect Retry-After, bounded retry, do not mark alerted until success; on ambiguous response log unknown instead of blind duplicate.
- State commit conflict: rebase against latest origin, verify state merged correctly and dedup idempotence; don't force push main or overwrite concurrent run.
- Secrets compromised: stop workflow/sending, rotate at provider, update Actions secret, redact reports.
- Unexpected spend: disable provider, inspect quotas, maintain old no-AI scraper.

## Rename migration
GitHub repository is already renamed and verified to `jobbie` (same ID 1339847701). Follow `RENAME.md` for local remotes and leftover historical links; do not create another repository.

## Phase 1 Release Addendum (Jobbie 2.1)
- **Release Status:** Jobbie 2.1 is deployed.
- **Audience & Invariants:**
  - Targeted exclusively at single owner (December 2026 CS graduate seeking full-time US software engineering roles starting January 2027 onward).
  - Internship and co-op postings are 100% excluded.
  - Exactly 13 enabled employer entries in `companies.yaml` carry permanent `network_priority: true`, `cohort: original_2026_11_04`, and `referral_status: unconfirmed`.
  - 2 disabled companies (`Snowflake`, `Applied Digital`) remain unflagged.
  - Zero assumed referrals; unverified salaries remain unmentioned; location priority (`Job.priority`) remains separate from network priority.
- **State Schema & Migration (`2026-11-newgrad-v1`):**
  - Version 2 format is preserved with additive fields: `policy_version`, `migrations`, `alerted_urls`, `review_queue`, and `heartbeat_history`.
  - State corruption detection: `StateCorruptionError` is raised on malformed state files, failing safe to prevent mass re-alert storms.
  - Bounded Backfill: P1-E processes at most 10 *visible* direct links per scan; only jobs in a confirmed-delivered summary are acknowledged. When more remain, migration stays pending for later scans. Never mark 25 jobs alerted after showing 10.
  - Cross-Run URL Deduplication: Normalized URLs (stripped of tracking tokens and fragments) are tracked in `state["alerted_urls"]` to suppress duplicate alerts across multiple sources (e.g. Microsoft and Microsoft Research) and across subsequent runs.
  - Review Queue & Daily Digest: Ambiguous roles requiring review are stored in `state["review_queue"]` and batched into a daily summary digest (capped at 10) instead of being dropped silently.
- **Scheduler Reality & Cron Drift:**
  - GitHub Actions runs the workflow on `cron: '*/15 * * * *'`.
  - Observed schedule intervals stretch from the 15-minute target to multiple hours. The run evidence establishes gaps; it does not establish which part of GitHub scheduling or runner allocation caused them.
  - Run heartbeats record start/finish, elapsed duration, and detect scheduler gaps (>45 minutes), logging clear warnings without promising sub-15-minute real-time latency.
  - Manual Trigger: Trigger an immediate scrape pass using GitHub Actions UI or `gh workflow run job-alerts.yml`.
- **Rollback Protocol:**
  - Set `filters: { mode: "legacy" }` in `companies.yaml`.
  - The system will immediately revert to legacy keyword/internship filtering.
  - State remains backward-compatible: seen jobs and migration metadata are preserved without requiring state deletion or re-alerting.

## Subsequent phase releases
Every new provider/feature behind flag and isolated from legacy polling. P2 catalogue dual-write and 72h shadow; P3 command+upload authorized test; P4 owner-approved sample documents; P5 exact approved outbound test; P6 confirmed application/reminder. Before cutover, validate free quota/pricing and rollback. Update docs from actual deployment, not hypothetical diagrams.
## Post-P1-E operations and evidence
- Merged source change [PR #18](https://github.com/KanujVerma/jobbie/pull/18) `9c9365ae5f3d936b20fc8a90c7ac22a5e0c6ff42`; [CI run #42329594922](https://github.com/KanujVerma/jobbie/actions/runs/42329594922) 716 passing tests on equivalent source, Codex review completed with no findings.
- A source merge and green tests are not evidence of a post-merge live job alert. Observe next scheduled run and compare its job classification + webhook confirmations before updating `STATUS.md` or marking P1E `LIVE_VERIFIED`.
- For safe backfill auditing: never run `--rerun-backfill` on production merely to prove it works; use a private copy of state with synthetic fixtures and explicit dry-run first. The real production state is an append-only operational record; never delete/reinitialize.
- For future changes, update `docs/HANDOFF.md`, `docs/STATUS.md` and `docs/RELEASE_LOG.md` **in every functional PR**. CI enforces these files were touched. After deployment record actual run ID, not only mock test counts.

## Live source and outage distinctions
- Plaid Lever has returned an HTTP 404 (failed source). Label it failed; do not claim the employer has no open jobs.
- A healthy API returning 0 is separate from a failed API.
- The scheduled cron has documented multi-hour gaps even with a 15-minute expression. Observability is not a scheduler fix; if timeliness is a new scope, introduce a measured, free, authorized scheduling alternative in its own reviewed PR, without breaking existing source polling.
## New owner-approved delivery plan (2026-11-10)
Before any new source activation, implement P2-UX1 source-grounded embed layout using ONLY synthetic payload fixtures and current notifier interface. Do not change `state/seen_jobs.json`, force backfill, create inert approval buttons, or claim a delivered job without a webhook result. Then source-verify and get owner approval for new boards in P2-ACT. Future private resume preview and per-job autoapplication executor are NOT deployed; follow `docs/AUTO_APPLY.md` and only permit exact one-job owner-approved submissions when Phase 5 gates pass.

## Phase 2 health and opt-in rollout (2026-11-11)
P2-UX1 #29 is merged; live delivery remains unverified. P2-R1 adds `python main.py health` (JSON) or `python main.py health --format markdown`. This command reads the existing snapshot without network, sender construction or state migration writes. Missing counters stay unknown; snapshot age is visible. A future finish timestamp has unknown age and is treated as stale; inspect clocks and the stored timestamp. Actions appends this report to its summary even after a failed step. Inspect failed/empty sources against official careers pages, not only Actions conclusion. Successful webhook responses log HTTP acknowledgement without payload/URL; failures omit response bodies and secret-bearing exception strings.

Legacy query errors remain visible while partial observations survive. They do not count as healthy scans or recovery. Original adapters can still have bounded searches, missing qualification fields or incomplete provider coverage; health is not recall certification. Filter reasons, candidates, acknowledgements and timings support diagnosis of zero alerts without relaxing eligibility. A dry-run loads old v1 state in memory only. Malformed state fails closed; preserve the original file for repair.

Company intake and optional feeds produce disabled proposals; no mandatory employer count. Activation requires exact owner approval and source permission. Catalogue shadow/cutover is separately gated; no state reset or forced backfill. Follow the current Phase 2 plan instead of historical UX-only/shortlist instructions. Rollback P2-R1 by reverting code/workflow, preserving state/config.

Hosted review H1 (ef4d864) found that an all-failed/partial scan can save successful delivery ACKs locally but return 1, causing Actions to skip Commit state. Reproduced with a synthetic partial scan: one successful fake send, failed run result, ACK saved locally, missing workflow failure override. The regression failed before correction and now passes. Commit state now runs after an executed scan succeeds or fails, excluding cancellation/skipped scans; the workflow still reports the scan failure. No live failure or test send was induced. New exact-head CI/hosted review required before merge.

## P2-ACT onboarding and rollback
Use [COMPANY_INTAKE.md](COMPANY_INTAKE.md) for issue/CLI round trip, manual source evidence, optional fixed-ATS health read and OFF output. A request is not an approved employer. Unknown ownership/rights and source failures remain explicit. Roles/locations/priority guide source review; existing global new-grad eligibility remains in force. A healthy board does not prove a suitable opening or referral.

No source/config/seen state is written and no sender is constructed by intake. Separate exact owner activation must use the merged source-revision guard, inspect requested scope/volume and observe a real schedule. Revert helper/CLI/form for rollback, retaining request documents as inert records and leaving legacy alerts unchanged. Missing new-company approval does not block optional-feed/catalogue implementation.

## P2-R2 original-source migration rollout
Plaid retains its original source name, enabled/network/cohort and unconfirmed referral metadata; only its verified public provider and explicit source revision change. On the first complete ordinary scheduled Ashby scan, inspect source_revision/source_baselines and the count of baseline_suppressed entries. Those rows must retain alerted=false; no historical reset, manual seeding or forced backfill is allowed. Existing bounded health/review summaries remain under normal policy. Later newly observed IDs use the normal new-grad delivery path. Dry-run baselines exist only in memory.

Rollback requires reverting the source config and code together, retaining both providers' seen/URL history. Old Lever IDs/ACKs remain intact; new Ashby IDs belong to a separate namespace and are not returned by the old provider. Reverting only baseline code while retaining a migrated source config can re-admit undelivered baseline rows and is not the rollback procedure. Returning to the known broken Lever board restores that known coverage limit, not healthy Plaid coverage. Other original sources remain unchanged.

## P2-R3 Oracle rollout
Use only the verified public site CX_45001 and official US location ID with documented findReqs. First complete corrected scan silently baselines source IDs; never manually seed or reset production state. Inspect actual fetched/normalized counts, page completion, pending baseline and unknown qualification/date counters. A changing/capped/repeated search stays failed/partial even if some rows are useful. The normal scan adds about 77 seconds in the observed sample, not a scheduler SLA.

Only listing data is fetched; missing full qualifications remain review. No protected detail endpoint or auth/session workaround is authorized. Date-only source values are shown without a guessed clock time. Revert Oracle config and code together for rollback, keeping additive state and restoring the previous known empty-query coverage limit. No current live webhook success is claimed.

## P2-B OFF operational boundary
`python main.py feed-check --manifest public-feeds.yaml` reports current blocked sources without reads; --allow-network does not override OFF/rights/approval gates. Only an explicitly configured defaults.public_feeds_manifest enables optional polling after exact source approvals. It retains feed_health cadence metadata without resetting corrupt optional data; original source fetch/delivery continues on optional errors. Leads are not notifications and no new employer is fetched for them. Rollback removes the optional manifest/hook, preserving legacy state/ACKs. See PUBLIC_FEEDS.md.

P2-C1 local catalogue commands and rollback are documented in CATALOGUE.md. No automatic polling capture yet; local/fixture snapshots are not production shadow evidence. Do not initialize/reset a production catalogue to bypass missing custody. Preserve legacy seen/URL state. Full persistent shadow/parity/rollback is the next scoped release; actual>=72h and exact cutover approval remain external gates.

C2 operational protocol/rollback/bounds/CLI is in CATALOGUE.md. Optional crypto install/transport failure leaves original alerts intact; legacy ACK commit precedes optional cache save/probe. Missing/corrupt custody never bootstraps over an existing checkpoint. CATALOGUE_SHADOW_KEY was privately provisioned2026-11-12T04:07:35Z for authorized shadow; no key in public Git/cache. Actual-receipt audit measures a contiguous healthy72h suffix and never activates cutover. Fixtures/short windows stay blocked. No manual dispatch/test send to manufacture evidence.

Checkpoint caps64MiBcompressed/96MiBcipher support measured source+ledger growth. Four newest history-complete transports plus current/parent are retained only after exact remote publication; redundant task-owned cache copies may expire, all canonical history stays in every latest DB. Retention failure cannot affect original ACK commits, and the8GiBusage guard remains before upload. Never delete/reseed the canonical DB or overwrite recovery keys to bypass a budget/custody gate.

Scheduler assessment2026-11-12: ordinary43140198821 arrived301.43minutes after the previous finish despite a15minute target. GitHub documents queue delays and dropped scheduled events at high load, particularly hour boundaries, and recommends a different minute ([primary schedule reference](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)). The current cron is not an SLA. A minute-offset experiment could be measured later; no such improvement or new scheduler service is claimed from source review alone. Do not force a send/dispatch or buy infrastructure to manufacture latency proof.

### Stage the catalogue with the frozen delivery ledger

Run `python -m scripts.stage_catalogue_migration --output /private/jobbie-cutover.sqlite` with the retained encrypted catalogue at `state/catalogue-shadow/sealed.bin`, its published checkpoint, the matching frozen legacy JSON and the existing catalogue key. The output must be a new path in an owner-controlled folder outside Git. It contains private data. The image preserves all archived tables and adds the runtime ledger with its writer lock held. The command verifies the original archive rows and schema and independently reopens the imported ledger. Use the existing read-only catalogue query on the image to inspect older records. Preserve the inputs until production readback and recovery are verified.

The manual **Verify frozen catalogue migration** workflow runs this check on the retained pair in the existing GitHub environment. It reports counts and digests, removes the temporary image, and has no production database credentials. Before an actual cutover, stop the writers, stage the final matching pair, and verify the exact remote destination before releasing its lock.
