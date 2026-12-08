# Screening evaluation and phase verification

See [development checks](MAINTENANCE.md) for CI and [production status](PRODUCTION.md) for hosted evidence.

## December 8 Jev exploratory evaluation

TypeSafe's signed-in Playground ran `jev-latest` with the eight questions from `screening-v4`. Inputs were factual excerpts from public postings and a fictional bachelor-level candidate profile. No production candidate facts or ledger data were sent. The two initial cases with incorrect or missing source locations were rerun against the verified location and excluded from the scored results.

| Posting | Labeled dimensions matched | Displayed latency |
| --- | ---: | ---: |
| [Stripe new-grad software engineer, Taipei](https://stripe.com/careers/listing/software-engineer-new-grad/8202299) | 4/4 | 230 ms |
| [Roblox early-career software engineer](https://careers.roblox.com/jobs/8072244) | 2/2 | 209 ms |
| [Visa new-grad associate product manager](https://visa.wd5.myworkdayjobs.com/en-US/Visa_Early_Careers/job/US---Foster-City-CA/Associate-Product-Manager--APM---New-College-Graduate-Rotational-Program--2027_REF088600W-2) | 2/2 | 171 ms |
| [Roboflow forward deployed engineer](https://www.ycombinator.com/companies/roboflow/jobs/VaMFHs6-forward-deployed-engineer) | 4/5 | 201 ms |
| [Palantir UK government new-grad forward deployed engineer](https://jobs.lever.co/palantir/b4aa51a2-bc43-4d67-bf55-12db7feefb3a) | 2/2 | 155 ms |
| [Databricks data science internship](https://www.databricks.com/company/careers/open-positions) | 2/2 | 207 ms |
| [Microsoft principal Copilot engineer, archived capture](../tests/fixtures/eightfold_pcsx_microsoft.json) | 1/1 | 151 ms |
| [EggNest.ai AI consultant, Colorado](https://www.eggnest.ai/hubfs/Job%20Descriptions/EggNest.ai%20AI%20Consultant%20Job%20Description%2020JAN2026.pdf) | 3/3 | 201 ms |

The model agreed on 20 of 21 hand-labeled dimensions. Median displayed latency was 201 ms, with a range of 151 to 230 ms. The Roboflow model result marked required experience as unknown, while the label treated the unquantified requirements as not stated. Keep this case for calibration because the listing permits new grads and also demands hands-on deployment experience. The sample measures individual dimensions on excerpts. Eligible-job recall, alert relevance, calibration thresholds, the authenticated runtime API path and real alert behavior still need their own verification.

## December 8 complete-posting evaluation

The earlier complete-posting run used six calibration cases and 11 held-out postings, including two positive additions at the same threshold. None of the six candidate thresholds met both targets on calibration. The held-out diagnostic at threshold 0.0 recalled 2 of 3 known-eligible jobs and produced 2 of 2 confirmed-relevant alerts. The missed job was [Scale AI's software engineering new-grad role](https://scale.com/careers/4730836005). Jev classified the fictional candidate's December 2026 graduation as incompatible with a Fall 2026 cohort.

A second held-out batch froze 14 new posting labels before inference. It kept the fictional bachelor's-level profile, `screening-v4`, and diagnostic threshold 0.0. Inputs included complete public posting requirements and location evidence. Jev returned HTTP 200 for all 14 calls and reported `jev-1.14.0`. The run did not exercise publication freshness or delivery. The groups below use the primary role type for each posting.

| Batch or group | Postings | Eligible jobs recalled | Confirmed-relevant would-be alerts |
| --- | ---: | ---: | ---: |
| Forward-deployed engineering | 5 | 1/1 | 1/1 |
| Applied AI | 4 | 1/1 | 1/1 |
| Early-career software | 5 | 4/4 | 4/5 |
| New batch | 14 | 6/6 | 6/7 |
| Both held-out batches | 25 | 8/9 (88.9%) | 8/9 (88.9%) |

Recall counts known-eligible jobs that the screening gate marked hard eligible. Relevance counts relevant labels among all jobs routed to alert. The expanded batch had four unresolved eligibility labels. One of those, [Applied Intuition's new-grad software role](https://jobs.ashbyhq.com/applied/a837cbd6-9fe4-4d74-a2dc-84f602c40694), was routed to alert despite unresolved education and experience equivalency. No known-ineligible job alerted. The combined sample missed both release targets of 95% recall and 90% relevance. It does not qualify Jev for scheduled activation.

The new sample included [C3 AI's forward-deployed new-grad role](https://c3.ai/job-description/8804558002), [Chalk's forward-deployed new-grad role](https://jobs.ashbyhq.com/chalk/927c74a5-1b40-490d-b3be-a29baec4db6f), [Julius AI's new-grad product software role](https://jobs.ashbyhq.com/julius/5e0b677a-f677-44de-93c6-f7848ab5a8e6), and [Strada's new-grad software role](https://jobs.ashbyhq.com/stradahq/626411c6-808e-4eb2-b28d-76f5d88e0af6). A separate supervised runtime probe exercised the mounted provider credentials. See [production status](PRODUCTION.md#screening-and-funding).

## Historical phase verification

The matrices below record earlier acceptance criteria.

## Evidence levels
- `SPECIFIED`: docs only.
- `IMPLEMENTED`: code exists at exact SHA.
- `UNIT_TESTED`: relevant deterministic tests pass at that SHA.
- `INTEGRATION_TESTED`: local or CI integration behavior verified against representative systems/data.
- `LIVE_VERIFIED`: authorized real Discord/source/provider test observed, with link/log and environment.
- `RELEASED`: all required gates complete and deployed; fallback still viable.
A green synthetic fixture never promotes anything to `LIVE_VERIFIED`.

## Phase 1 critical fixture matrix
At least 25 deterministic table-driven cases with expected status/reason:
(1) explicit full-time New Grad 2026, (2) 2027 cohort allowing December 2026, (3) 2027 cohort unspecified, (4) SWE I 0-2 yrs, (5) Junior Backend 0-2 yrs, (6) general SWE unknown years, (7) SWE II ambiguous, (8) SWE 3 years, (9) senior 5 years, (10) staff, (11) explicit intern title, (12) co-op, (13) internship mention in generic team description but full-time SWE I, (14) "sales analytics" nontech, (15) SWE working on sales features, (16) PhD preferred, (17) PhD required, (18) master's preferred, (19) masters degree required, (20) US citizen REQUIRED, (21) sponsorship unavailable but candidate does not need it, (22) San Jose CA and Toronto mixed, (23) Toronto-only, (24) generic Remote with no US scope, (25) US remote explicitly, (26) missing posted date, (27) SF $100k, (28) undisclosed salary, (29) same MS req via Microsoft Research, (30) identical title with different official req IDs.
Qualify 100% of clear disqualifiers excluded and 100% of clearly eligible fixtures included. All ambiguous statuses `needs_review`. Never infer citizenship.

## Phase 1 acceptance
- All `pytest` green (or exact pre-existing failures explained, not silently ignored); `validate-config` green; dry-run state SHA before/after equal.
- 13 original flags true, 2 disabled not flagged, added test source not flagged, no assertion of actual referral.
- Bounded migration summary, idempotent rerun, no duplicate alert storm, no private data in source/log.
- Real source read-only fetch with correct job URL; a real authorized webhook smoke plus Actions run evidence before LIVE_VERIFIED. Scheduling gaps measured; user told observed latency.
- Shadow compare classified jobs against baseline and sampled manual labels. Record precision/recall; do not invent improvement numbers.

## Phase 2 acceptance
P2-A and P2-UX1 code are merged. UX live delivery remains unverified. P2-R1/R2: test original-source 403/404/429/partial versus empty reporting, eligibility reasons/candidates and failed-send ACK, corrupt state, no-mutation v1 dry-run and state-safe source migration. Observe actual scheduled run counters; cron is best effort. P2-ACT: tested owner request/proposal workflow, aliases/official ATS/rights/health checks, hostile URL/collision handling and unchanged original 13 plus 2 historical disabled. New companies remain discovered; no referral or invented dot trigger. Expansion is opt-in. P2-B: reusable OFF feeds with provenance/rights gates and official employer confirmation before alerts; absent rights stays BLOCKED_SOURCE_RIGHTS. P2-C: >=30 cross-source identity/closure/reopen/adversarial cases, pre-filter storage, reclassification/search/export, legacy parity and >=72h real shadow/rollback before approved cutover. Observe a scheduled run after cutover. Missing approval/rights/72h never becomes simulated success or blocks independent implementation.

## Phase 3 acceptance
Valid and invalid signed Discord requests, replay, unauthorized owner access and privacy tests. At least 40 manually labeled job matches with per-class confusion, missing-info handling; confirmed vs proposed candidate facts; private repo read-only and scope enforcement; no public storage leak.

## Phase 4 acceptance
See `RESUME_TAILORING.md`: 24 frozen jobs, zero accepted invented numbers/ownership/title/dates; 12 owner-reviewed samples with >=10 rated improved and at least as natural; all generated PDF/DOCX pass text, link, page and preserved-field checks. A single severe hallucination fails release.

## Phase 5 acceptance — explicit single-job automation
- Dot feasibility: owner-authorized manual handoff on a verified employer application, privately transferred document and actual outcome; do not report supported direct dot API unless technically confirmed by a real test.
- Executor: wrong recipient/domain/job, altered resume/answer version, expired/replayed nonce, unauthorized user, missing legal/EEO answer, MFA/captcha, uncertain submit, duplicate retry, inconsistent provider receipt; all fail closed or `needs_input`.
- No fabricated application submission. First **actual** owner-approved external application and authoritative confirmation ID/page/receipt required before `LIVE_VERIFIED`; if blocked, report precise state rather than fake success.
- Privacy scan and budget/ToS checks. Document latency, correctly filled fields, manual takeovers and failures without claiming inflated interview success.

## Phase 6 acceptance — startup outreach and reminders
At least 20 sourced company facts, zero guessed business contacts, no unsolicited or LinkedIn automated sends, exact owner-approved email and provider receipt if sending enabled; deduplicated application/reminder events, reliable privacy/export/retention, optional Gmail read classification only with consent, user-confirmed statuses. Original 13 and Phase 5 approval/receipt ledger preserved.


## Cost/reliability/privacy gates (each phase)
- $0 recurring: explicitly record provider tier/limits, observed usage, API rate/429 handling, disabled paid fallback. Cannot guarantee free if usage charges may be incurred; requires spend cap or not deployed.
- No secrets/private documents/family contact data published to GitHub or Discord public channels.
- Source and recipient provenance, retry/backoff, no duplicate external send and a rollback procedure.
- Regression across previously released phases.
- Do not claim uptime/SLA. Record actual delay distribution, missing checks, source errors and fallback behavior.

P2-ACT candidate gates: form/CLI normalized JSON/digest parity; optional URL; aliases/canonical/provider collisions across enabled/historical entries; original roster/referrals unchanged; explicit ownership/permission provenance and unknowns before fixed-ATS read; unsafe/private-shaped input; real GH/Ashby fixture normalization; 403/404/429/empty/incomplete distinction; research mode without monitor/hiring inference; literal role/location evidence; bounded document reads, no sender or state/config writes. A verification-only provider probe is not an owner employer request or production approval. Hosted form rendering remains unassessed until available after merge.

P2-R2 source transition gates: first complete scan silent without false ACK; partial failure stays pending; duplicate IDs count once; successful empty baseline; pre-filter recording of excluded rows; later new IDs follow existing delivery; failed sends remain unacknowledged/retryable; old ACK/URL history and original roster/referrals preserved; corrupt transition metadata/config fails closed. Roll back code+source config together and preserve ledger. Baseline snapshots and provider connectivity are not live alert delivery proof.

P2-R3 verification: real site/finder provenance and root-versus-inner pagination; original empty response reproduced; partial/error versus explicit zero; repeated/capped/changed/malformed search; unsafe config/URLs; numeric stable IDs and truthful official route; complete versus missing qualifications/employment, non-full-time/seniority/citizenship exclusions; date-only/aware/naive precision; review-state date retention; no-mutation dry-run and source baseline. Unknown requirements and zero eligible counts do not establish no eligible employer openings.

P2-B fixtures/properties cover rights/off/approval boundaries, bounded/error/empty/schema/identity outcomes, original-source failure isolation, meaningful URL ID preservation, refresh/corrupt optional health, exact employer-job confirmation and no state/config/sender mutation. Current rights evaluation is metadata/policy-only; actual feed coverage/confirmed percentage is NOT_MEASURED. Synthetic properties/fixtures never satisfy live/72h gates.

P2-C1 core:64fixture cases include30+identity scenarios, provider/req/URL/legacy-hash collisions, duplicates/unknown/closed/reopen, out-of-order evidence, immutable classifications/rollback, corrupted/missing/read-only DBs, literal query/CSV/JSONL, lead confirmation and CLI boundaries. Generated distinct-URL cases ensure title-derived hashes never merge distinct jobs. Approved Plaid local capture143before-filter rows/0rejects/conflicts is not production72h evidence. See CATALOGUE.md/evidence/P2-C1-VERIFICATION.md.

C2 release checks include logical/physical history equivalence, changing derived adapter clocks without snapshot inflation, v1 backup migration, corruption/foreign memberships, content revert, off/on/failed-send/summary ACK equivalence, optional crypto absence, exact encrypted roundtrip/missing/tampered keys/bounds, workflow ACK-before-transport order and primary-receipt72h/approval rejection. Synthetic capacity1000rows×3scans retained3000logical/1000physical with8KiB repeat growth. This is not live throughput or an actual72h window; actual ordinary runs must be separately attested.
