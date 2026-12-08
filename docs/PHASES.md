# Jobbie delivery roadmap archive

The 2026-11-11 roadmap is preserved for phase history. See [SPEC.md](../SPEC.md) for current requirements and [development checks](MAINTENANCE.md) for verification.

**Evidence:** Phase 1 and Phase 2A were implemented/merged; P2-A Greenhouse/Ashby API reads verified but no additional employer boards are production enabled. See [STATUS.md](STATUS.md) for actual main HEAD. P2-UX1 #29 is merged; ordinary webhook acceptance is verified in schedule43100310762, with client rendering unassessed. Other future slots are **PLANNED**, not implementation claims. PR slot IDs are stable design labels, not GitHub numeric PRs.

| Order | PR slot / phase | User-visible completion | Dependencies |
|---|---|---|---|
| Shipped | Phase 1 + hardening (#12–18) | New-grad filtering and original 13 Network Priority stars | Existing bot |
| Shipped code | P2-A (#23, docs #24) | Public adapters available; original Plaid uses Ashby after #31; additional boards stay OFF | Phase 1 |
| Shipped code | P2-UX1 (#29) | Source-grounded cards; ordinary HTTP204 ACKs observed | P2-A merged |
| Merged #30/#31/#33 | P2-R1/R2/R3 reliability | Failure/empty distinction, dry-run safety, actionable health, state-safe original-source repairs | P2-UX1 merged |
| Shipped code (#32) | P2-ACT owner-directed intake | Issue form, tested portable CLI requests and disabled reviewed proposals for monitor/startup-research | P2-R1; activation separately approved |
| Merged #34; all feeds OFF | P2-B optional public feeds | Reusable OFF capability, rights/provenance/official-link checks; activate only if permitted and owner-approved | P2-A; expansion optional |
| C1 #35/C2 #36 merged; live gates pending | P2-C canonical catalogue | SQLite pre-filter identity/history/search/export; legacy delivery authority through >=72h shadow and approved cutover | Existing normalized adapters; feed activation optional |
| 3A | P3-A — Signed Discord interactions | Real private buttons/commands, allowlist, durable task status | P2-C |
| 3B | P3-B — Private store + basic app ledger | Saved jobs, owner-only docs/versioned uploads, append-only application event/attempt records | P3-A |
| 3C | P3-C — Candidate evidence | Owner-confirmed facts and explicitly approved GitHub project evidence, no private leaks | P3-B |
| 3D | P3-D — Ranking/search | Deterministic fit explanations; AI only where verified and budgeted | P3-C |
| 4A | P4-A — Resume quality bench | Role/company evidence selection, 24-case benchmark, provider privacy/quality | P3-D |
| 4B | P4-B — Fact-preserving tailored drafts | Structured edit ops, unsupported-claim rejection, source traceability | P4-A |
| 4C | P4-C — PDF/DOCX rendering | Immutable previewable one-page PDF/DOCX with hashes and parse/layout tests | P4-B |
| 4D | P4-D — Private edit approval + packet draft | Authenticated before/after review with why; `Approve resume` and `Prepare application packet` (UNSENT, unapproved for submission) | P4-C |
| 5A | P5-A — Dot feasibility pilot | One approved single-job manual dot handoff, actual outcome and supported-trigger investigation | P4-D |
| 5B | P5-B — App executor protocol | Authenticated one-job packet, approval digest, idempotent attempts, receipts, pause/rollback | P5-A |
| 5C | P5-C — Browser fallback | Optional local scoped Playwright/Stagehand for employer forms if dot can't act | P5-B; site permissions |
| 5D | P5-D — Approved submission rollout | Owner-approved real application with authoritative confirmation and audit, fail closed on uncertainties | P5B/C as needed |
| 6A | P6-A — Startup discovery | Verified employer roles vs proactive outreach targets; product/project match evidence | P5 gate |
| 6B | P6-B — Contact + approved outreach | Public business contacts and individually approved email, no LinkedIn auto-DM | P6-A |
| 6C | P6-C — Follow-ups and feedback | Application reminders, recruiter/response statuses, outcome-informed ranking, privacy/export | P6-B |

**Optional operational mini-PR:** P2-OPS1 may assess more reliable $0-compatible scheduling once actual source activation makes timely delivery important; do not treat the existing `*/15` GitHub cron as a delivery SLA. Do not sneak this into P2-UX1.

## Release boundaries
- P2-UX1 is PRESENTATION-ONLY. Do not enable a new employer, add an account, alter persistent state or create a fake button.
- P2-ACT is owner-directed intake, replacing mandatory expansion. Proposals are disabled; only a separately approved exact company can be enabled. Preserve 13 original flags and 2 historical disabled entries. Missing approvals/rights never block independent implementation. No company is requested by this roadmap itself.
- Phase 3 moves basic application records early because later approval/execution must reference immutable job/resume IDs. Auto-submit remains impossible here.
- Phase 4 never submits an application. It only signs `Approve resume` and optionally `Prepare application packet` as an UNSENT DRAFT. Phase 5 introduces per-job `Approve & Apply` authorization (job/URL/answer/resume hash/nonce) alongside a tested executor.
- Phase 5 starts with a dot manual-handoff test. A supported direct dot API is UNKNOWN; no claimed automated trigger until verified. If unavailable, keep manual handoff or a separately approved local browser runner. No vendor ToS evasion or hidden paid runtime.
- Phase 6 rehouses previously planned Phase 5 startup outreach and Phase 6 reminders/feedback. Old phase documents and goal prompts must follow this new plan.

## Phase specifications
- [P2-B/C](phases/PHASE-2.md)
- [Phase 3](phases/PHASE-3.md)
- [Phase 4](phases/PHASE-4.md)
- [Phase 5](phases/PHASE-5.md) and [AUTO_APPLY.md](AUTO_APPLY.md)
- [Phase 6](phases/PHASE-6.md)
- [NOTIFICATIONS_V2.md](NOTIFICATIONS_V2.md) and [RESUME_TAILORING.md](RESUME_TAILORING.md)

Merged P2-ACT CLI/form/helper and onboarding are in COMPANY_INTAKE.md; it does not wait for an employer shortlist or activate one. Source repair/CI, OFF feeds, catalogue and real shadow/cutover gates remain separate work.

P2-B disabled JSON lead/confirmation capability merged in #34; PUBLIC_FEEDS.md records blocked real-source rights. No actual feed ingestion/coverage is claimed. Oracle #33 is merged; ordinary baselines are VERIFIED_LIVE in43140198821. C1 is merged; C2 #36 is merged; ordinary live shadow/72h/cutover gates remain.

P2-C review scopes: C1 SQLite normalized identity/source history/query/reclassification; C2 pre-filter persistent encrypted shadow, parity/rollback and operational gates. Both required; owner requests safe shadow deployment while real72h evidence accrues, but canonical cutover still needs exact approval.

C1 #35 merged1614d804; C2 compact persistent shadow merged in #36 at830dcd13; ordinary live verification remains. Original source baselines are VERIFIED_LIVE in43140198821. No catalogue72h window or cutover approval yet; current implementation facts do not satisfy those operational gates.
