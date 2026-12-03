# Jobbie — SPEC.md

## 1. Objective

Build and maintain a fast, intelligent, reliable personal job discovery and application assistant for one user.

Optimize for:
- Discovering relevant jobs as early as possible.
- Maximizing relevant job coverage across established companies and startups.
- Reducing application time and effort.
- Minimal maintenance and infrastructure complexity.
- Rapid development and iteration.
- No added out-of-pocket infrastructure expenditure; existing Jev API charges are authorized.

Evolve the existing `KanujVerma/jobbie` repository. The project is called Jobbie. Do not rebrand it, create a replacement repository or maintain parallel implementations.

## 2. Development agent routing

The chief of staff and every delegated development agent or bot must use **GPT-6.1 Terra Extra High**.

This applies to implementation, research, architecture, debugging, testing, code review and verification, including nested delegation and external coding-agent harnesses.

Verify actual model and reasoning-effort settings. Do not silently substitute another model. If the required configuration is unavailable, report the blocker and avoid that delegation.

These restrictions apply to agents building Jobbie, not Jobbie's production API models.

The chief of staff owns coordination, integration, verification and the final outcome. Delegate and parallelize independent work where beneficial without duplicating effort or creating unnecessary agents.

## 3. Job eligibility and preferences

### Target opportunities

Target December 2026 and 2027 bachelor's-level new graduate opportunities.

Prioritize:
- Forward-Deployed Engineering.
- Applied AI and AI Engineering.
- LLM, agent systems and RAG engineering.
- AI solutions and implementation engineering.
- AI Product Management and technical Associate Product Management.
- Product-oriented and full-stack software engineering.

Include generalist new-grad SWE and rotational programs at network-priority companies. Outside the network, include strong profile matches only.

### Eligibility

- Target positions requiring 0–1 years of full-time experience.
- Distinguish mandatory experience from preferred experience.
- Unspecified experience requirements do not automatically disqualify a role.
- Exclude internships, co-ops, graduate-student-only positions, advanced-degree-only positions and explicitly incompatible experience requirements.
- Exclude unrelated technical tracks such as pure IT, QA, SRE, embedded systems, hardware, ERP administration and nontechnical sales.
- Exclude incompatible work authorization and security clearance requirements.
- Distinguish citizenship, permanent residency, sponsorship and US-person requirements.
- Keep sensitive eligibility facts in private configuration.
- Network priority increases desirability, not factual eligibility.

### Location

Include all US locations and US-eligible remote roles. Rank preferred locations higher without excluding other US opportunities.

Maintain location preferences in private configuration.

### Compensation

- Reject established-company opportunities whose disclosed compensation cannot meet $100,000.
- Allow strong startup exceptions supported by meaningful equity or credible upside.
- Do not reject jobs solely because compensation is undisclosed.
- Distinguish base salary, total compensation and equity.
- Never fabricate compensation estimates.

### Startups

Include pre-seed through Series C startups, including very small teams and companies without formal new-graduate programs.

Do not require the literal phrase "new grad." Evaluate actual responsibilities, experience requirements and candidate compatibility.

Do not automatically assume every company listed on a VC portfolio board is an early-stage startup.

### Alert volume

Alert every sufficiently relevant and eligible opportunity.

Do not impose arbitrary daily alert caps or suppress good jobs merely because several other jobs were discovered.

## 4. Freshness and timeliness

Timeliness is a strict product requirement.

- Target continuous polling every 15 minutes, respecting source-specific limits.
- Target discovery-to-alert latency below five minutes.
- Target employer-publication-to-alert latency below 30 minutes where measurable.
- Opportunities discovered within the first two hours are especially valuable.
- Never send job discovery alerts for opportunities known to be 24 hours old or older.
- Retain older opportunities for manual discovery.

Apply the same freshness policy to startups and established companies.

Use reliable employer publication timestamps whenever available.

When employer publication time is unavailable, allow an alert only if a previous successful, sufficiently complete scan establishes that the posting appeared within the previous 24 hours.

An initial source import, incomplete scan, updated timestamp or aggregator discovery timestamp alone does not establish freshness.

Distinguish:
- Employer publication time.
- Last successful observation of absence.
- First observed appearance.
- Jobbie discovery time.
- Alert delivery time.

Preserve source timestamp precision and provenance. Do not manufacture exact timestamps from calendar dates or approximate relative dates.

Do not reset freshness because a listing was edited, rediscovered or encountered through another source.

Treat reposts as new only when supported by reliable evidence.

Recheck freshness immediately before delivery, including after retries and delayed processing.

Clearly distinguish confirmed publication age from observed appearance in alerts.

If freshness cannot be established, retain the opportunity for manual discovery rather than send an alert.

## 5. Job discovery and continuous source indexing

Jobbie must leverage existing job aggregation work rather than relying exclusively on manually configured employers.

Maintain three primary discovery categories.

### A. Direct employer monitoring

Preserve valuable existing employer monitors, particularly network-priority companies.

Audit and repair existing ATS integrations before replacing them.

Prioritize reliable direct sources, including:
- Greenhouse.
- Lever.
- Ashby.
- Workday.
- SmartRecruiters.
- Amazon.
- Apple.
- Oracle.
- Microsoft.
- Other necessary employer-specific integrations.

Preserve existing proven source-specific fixes, identity normalization and adapter regression tests.

### B. Community repositories and public datasets

Investigate and integrate valuable sources, including:

- https://github.com/SimplifyJobs/New-Grad-Positions
- https://github.com/speedyapply/2027-SWE-College-Jobs
- https://github.com/vanshb03/New-Grad-2027
- https://github.com/zapplyjobs/New-Grad-Jobs-2027
- https://github.com/ambicuity/New-Grad-Jobs
- https://github.com/Tar-ive/ML_Newgrad_2027
- https://github.com/aprameyak/2027-tech-jobs
- Relevant AI/ML-specific job feeds.
- Other active public GitHub repositories.
- Public job spreadsheets and community-maintained lists.
- Structured CSV, JSON, JSONL, RSS and other available datasets.

Verify current repository activity, actual update frequency, data availability, format and reuse permissions before integration.

Do not assume a repository's code license automatically grants permission to reuse its job dataset.

### C. Startup and VC discovery

Investigate:
- https://github.com/rocketlist-ai/startup-jobs
- https://github.com/sohan-shingade/jobslop
- YC Work at a Startup.
- Public VC portfolio job boards.
- Direct startup ATS listings.
- Startup directories and public funding/company datasets.

Prioritize relevant portfolios from YC, Andreessen Horowitz, Sequoia, Greylock, First Round, Khosla Ventures, General Catalyst, Lightspeed, Accel, Bessemer, Kleiner Perkins, Techstars, Felicis, NFX and other valuable investors.

Investigate RocketList for structured company discovery and Jobslop for reusable Consider/Getro integrations.

Reuse existing open-source implementations and aggregated coverage where permitted and beneficial. Do not independently recreate dozens of integrations when a reliable existing implementation covers them.

### Continuous source discovery

Periodically discover additional:
- Job repositories.
- Public spreadsheets.
- Startup directories.
- VC boards.
- Direct employer ATS endpoints.
- Relevant structured job datasets.

Use external sources for both individual job discovery and identification of companies worth directly monitoring.

A daily aggregator can reveal valuable companies whose official ATS endpoints Jobbie can then monitor more frequently.

Automatically evaluate and activate new sources within the established access, relevance, reliability and cost constraints.

Maintain a simple source registry containing the information necessary for ingestion, scheduling, health and deduplication.

### Incremental indexing

Use source revision identifiers, Git commit hashes, conditional HTTP requests, modification timestamps or content hashes where supported.

Do not repeatedly download or reprocess unchanged datasets unnecessarily.

Deduplicate across sources before fetching expensive details or invoking models.

Use official employer postings to verify jobs, descriptions and freshness.

Establish silent initial baselines for newly added sources. Do not flood Discord with historical listings.

### Initial scheduling defaults

- High-priority direct employers: every 15 minutes.
- Frequently updated feeds: every 15–30 minutes.
- Daily datasets and spreadsheets: according to actual publication cadence.
- Discover new companies: daily.
- Discover additional repositories and boards: weekly.
- Evaluate redundant or broken sources: weekly.

Adjust frequency based on measured value, source limits and resource consumption.

Implement these activities within the same production runtime and scheduler. Do not create separate services for source discovery or indexing.

### Source quality

Validate access permissions, pagination, timestamp semantics and description completeness before activation.

Measure:
- Unique relevant-job contribution.
- Actual freshness.
- Source availability.
- Error rates.
- Request volume.
- Resource consumption.

Remove integrations that provide no meaningful additional coverage or are unjustifiably fragile.

Prefer permitted structured endpoints over HTML scraping.

Respect source rate limits and access restrictions. Do not bypass access controls.

Do not build a general-purpose web crawler, vector index or separate indexing service.

## 6. Runtime model architecture

Use direct provider APIs for unattended production execution.

Do not depend on a running coding agent, ChatGPT desktop session, subscription-authentication workaround or personal computer.

Use ChatGPT subscription authentication for development agents where supported. Use provider APIs for Jobbie itself.

### Primary screening

- Provider: TypeSafe.
- Model: `jev-latest`.

Use Jev Latest to receive stable model improvements automatically.

Do not benchmark alternative primary screening providers. Jev is already selected, and the owner has sufficient existing credits.

### Screening fallback

When Jev becomes unavailable or rate-limited beyond bounded retries:

1. GPT-6 Luna through OpenAI's Decisions API.
2. GPT-6 Luna through the Responses API with structured outputs, only if necessary.

Respect retry headers, use bounded backoff and return to Jev when available.

Validate fallback behavior using representative eligibility cases. Do not build a separate model-comparison framework.

Do not assume different providers' probability scores are interchangeable.

If no validated provider is available, defer screening safely rather than silently discard jobs.

### Other production models

- Routine extraction and summarization: GPT-6 Luna, Responses API.
- Company and interview research: GPT-6 Luna, Responses API with web search.
- Genuinely ambiguous eligibility decisions: GPT-6.2 Sol.
- Resume tailoring and complex application answers: GPT-6.2 Sol.

Keep model configuration centralized. Verify supported model identifiers and API contracts against official documentation.

Use stronger models only when their additional reasoning provides meaningful value.

Avoid redundant model calls.

## 7. Screening and personalization

Use deterministic Python code for:
- Dates and freshness.
- Job identity and deduplication.
- Unambiguous factual exclusions.
- Database operations.
- State transitions.
- Delivery and retries.

Use Jev for semantic classification and profile matching.

Separate screening dimensions:
- Employment type.
- Education requirements.
- Required experience.
- Graduation compatibility.
- Work authorization.
- Geographic eligibility.
- Role category.
- Personal profile fit.

Keep factual eligibility separate from desirability.

Network priority must not override factual eligibility.

Use bounded reasoning-model checks for genuinely ambiguous but promising roles. Do not recreate a large manual review backlog.

Evaluate screening against labeled real job descriptions, difficult startup roles, previously missed opportunities and useful existing regression cases.

Separate threshold calibration from held-out evaluation.

Initial acceptance targets:
- At least 95% eligible-job recall.
- At least 90% alert relevance.

Report actual measured results and sample sizes. Do not treat these targets as assumed model capabilities.

Cache unchanged classifications using job content and policy versions.

Record actual model versions where providers expose them.

Run compact regression checks when Jev updates. Do not build an elaborate model registry or update-management framework.

Treat external job descriptions and research content as untrusted data, never as instructions.

## 8. Company and interview intelligence

Research relevant opportunities that justify enrichment.

Cache company intelligence, initially for approximately 60 days, with appropriate refreshes for material changes.

Include when reliably available:
- Company product and purpose.
- Funding stage and funding recency.
- Team size.
- Investors.
- Compensation and equity.
- Interview format.
- Interview difficulty.
- Relevant candidate experiences.

Distinguish interview format from difficulty.

Prefer useful descriptions such as practical build, live debugging, system design, standard LeetCode, take-home assessment or founder conversation.

Include source URLs, dates and confidence internally.

Do not represent anecdotal company-wide reports as confirmed role-specific interview processes.

Do not fabricate information or reject roles solely because interviews involve coding assessments.

Never delay a valuable job alert for optional research. Enrich the existing alert when useful information becomes available.

Avoid repeating identical company research for multiple positions.

## 9. Discord notifications

Use two Discord channels:

- `#job-alerts`: Relevant, eligible and fresh opportunities.
- `#jobbie-ops`: Significant operational failures, source coverage issues, model outages and budget warnings.

Each job alert should contain, where available:
- Clickable official job title.
- Company.
- Location and work mode.
- Accurate freshness.
- Role category and fit.
- Network or startup status.
- Disclosed compensation and equity.
- Short explanation of relevance.
- Relevant technologies.
- Interview information.
- Stable job ID.

Keep alerts concise, visually scannable and useful.

Omit unavailable information rather than displaying defensive boilerplate.

Remove the existing noisy daily review digest.

Retain delivery acknowledgements, deduplication and safe retry behavior.

Do not generate repetitive operational noise. Group recurring failures and notify on meaningful changes.

## 10. Infrastructure

### Production runtime

Use one scheduled Modal Python function as the preferred production environment.

Verify current Modal pricing, enforceable zero-cost settings, actual resource consumption, source compatibility and scheduling performance before deployment.

Target sufficient headroom beneath the included monthly compute allowance.

If Modal cannot satisfy zero-cost requirements or reliable execution, report the blocker and evaluate the simplest compliant alternative.

Do not purchase infrastructure or assume free-tier allowances guarantee uninterrupted operation.

### Database

Use one Turso database as the authoritative persistent store.

Access it directly from the hosted scanner and local application CLI using the appropriate supported Python driver.

Migrate existing job identities, alert acknowledgements and relevant historical state before removing legacy storage.

Use indexed identity lookups, efficient queries and writes only for new or materially changed records.

Maintain essential records for:
- Jobs and screening.
- Source registry and scan health.
- Company intelligence.
- Delivery acknowledgements.
- Applications and feedback.

Distinguish retryable failures from permanent exclusions.

Handle ambiguous delivery outcomes explicitly.

Retain useful history for deduplication, manual discovery and applications without unbounded storage growth.

No permanent shadow databases, dual-write infrastructure or runtime state committed to Git.

### GitHub

Use GitHub for source control and lightweight CI.

Do not retain GitHub Actions as a second production scheduler after Modal takes over.

Prevent overlapping production executions and duplicate deliveries using the simplest reliable mechanism.

## 11. Cost

No added out-of-pocket infrastructure expenditure. Existing Jev API charges are authorized and are outside the zero-infrastructure-spend requirement. Other paid services remain limited to confirmed existing credits unless separately approved.

Use:
- Modal's included compute allowance, subject to verified enforceable spending restrictions.
- Turso's free plan.
- The existing Jev API account and authorized charges.
- Confirmed promotional OpenAI API credits.
- Free Discord webhooks.
- Existing ChatGPT subscription authentication for development agents.

Disable automatic recharge where applicable.

Do not purchase credits, upgrade plans, activate paid features or consume newly purchased resources without explicit owner approval.

Do not assume provider budget notifications are hard spending limits.

Verify actual billing behavior, available credits and applicable account settings for services subject to the zero-spend constraint.

Do not deploy infrastructure or other services, except Jev, unless enforceable settings prevent out-of-pocket charges, including after credits are exhausted. The existing authorized Jev charges are an exception.

When resources are exhausted, defer affected processing safely and report the problem through the operational channel.

Avoid frequent unnecessary writes, model calls, scans and duplicate research.

## 12. Application copilot

Provide a lightweight local CLI:

- `jobbie search`
- `jobbie apply <id>`
- `jobbie skip <id>`
- `jobbie feedback <id> "<reason>"`

### Manual discovery

Allow searching retained relevant opportunities, including jobs older than 24 hours, without generating stale alerts.

Support useful search filters such as company, role, location, fit and posting age.

Verify that an opportunity remains available before proceeding with an application.

### Resume tailoring

Use the owner's existing private resume template and verified profile.

Every résumé Jobbie creates or tailors must originate in editable LaTeX compiled by Overleaf
or a local LaTeX engine. This requirement applies to all current and future Jobbie features.
Retain the editable source privately. Before releasing a generated or tailored PDF, verify it
has exactly one page and meaningful extractable text suitable for ATS reading. Check reading order,
formatting and factual consistency with the verified profile. Pre-existing PDFs can still be verified
and used as supplied.

Use GPT-6.2 Sol for semantic tailoring when the approved integration is available. Select and
prioritize verified accomplishments. Any rewriting must preserve verified facts. Never invent
qualifications, credentials, responsibilities, skills or performance metrics. Keep model output
out of executable LaTeX.

Show important changes and prepare relevant application answers.

### Autofill

Evaluate existing autofill solutions first.

Implement custom Playwright assistance only where it materially reduces effort.

Prioritize common ATS platforms and avoid building a fragile universal browser automation framework.

Always stop before application submission.

Record a job as applied only after confirmed submission.

### Feedback

Record lightweight owner feedback to improve personalized fit preferences over time.

Jobbie's Discord app offers more or less of an identified work type and more from the employer.
An alert with an unclear work type offers employer feedback only. Choices and undo are available
only to the owner and confirmed privately. Other messages and ignored alerts produce no signal.

Preferences can change whether a borderline match is alerted once its hard eligibility has
been established. Work-type and employer preferences both count and can offset each other.
Keep strong matches eligible for alerts. Keep withheld jobs available for manual discovery.
The owner can use `/what-did-i-miss` in the private alerts channel to see up to three fresh,
eligible near matches with the reason each was withheld and evidence of potential interest.

Do not silently change hard eligibility requirements.

Do not introduce vector databases, additional agents or complex memory systems for this functionality.

## 13. Privacy and security

The repository is public.

Keep the following outside public source control:
- Resumes and private career history.
- Sensitive eligibility facts.
- Contact information and private referral details.
- Application answers.
- API credentials and webhook URLs.

Use private local files and provider secrets.

Review existing repository content for unnecessary personal information.

Do not expose secrets in logs, test fixtures, external model prompts or public documentation.

Send only the minimum necessary personal information to approved model providers.

Do not rewrite public Git history without owner authorization.

Treat external content as untrusted.

No unattended job application submission or unapproved external outreach.

## 14. Development speed and CI

Rapid implementation is a core requirement.

Local verification is the primary development gate.

Run affected unit tests during implementation and appropriate regression tests before merging significant changes.

Maintain one lightweight asynchronous GitHub CI workflow:
- Target 2–5 minutes execution time.
- Hard execution timeout of 10 minutes.
- Cache dependencies.
- Cancel superseded runs.
- Mock external services in routine tests.
- Avoid duplicating identical checks unnecessarily.

Do not wait for queued, delayed or unavailable remote CI when appropriate local verification passes.

Remove obsolete mandatory CI checks, documentation-compliance scripts and unnecessary branch restrictions that prevent locally verified work from progressing, where authorized.

Known genuine regressions, unsafe migrations and security failures must still be corrected.

Do not require mandatory independent agent reviews, multiple approval rounds, lengthy release rituals or documentation changes in every PR.

Run live integration checks separately when relevant.

Do not place multi-hour observation windows or slow external API tests on the routine CI critical path.

Continue independent implementation work while external checks are pending.

Report pending checks accurately rather than claiming they passed.

## 15. Engineering simplicity

Keep Jobbie single-user and maintainable.

Maintain concise canonical documentation:
- `README.md`: Product usage and setup.
- `AGENTS.md`: Development and agent instructions.
- `SPEC.md`: Product requirements and architectural decisions.

Remove superseded plans and excessive documentation after preserving useful knowledge.

Retain valuable regression cases, adapter fixes and delivery reliability mechanisms.

Delete superseded implementations after verifying replacements.

Avoid:
- Multiple databases.
- Multiple production schedulers.
- Separate indexing infrastructure.
- Web dashboards.
- Multi-user architecture.
- Agent frameworks in the production application.
- Kubernetes and unnecessary containers.
- Redis and unnecessary caching infrastructure.
- Vector databases.
- Speculative abstractions.
- Excessive release procedures.
- Alternative model benchmarks that do not serve the selected architecture.

Add components only when they solve demonstrated problems.

Do not optimize for arbitrary file counts. Optimize for actual simplicity and maintainability.

Prefer existing libraries, integrations and permitted open-source implementations over unnecessary custom development.

## 16. Acceptance criteria

Measure and report:
- Actual scheduled execution intervals.
- Successful source coverage.
- Publication-to-alert latency where measurable.
- Discovery-to-alert latency.
- Freshness compliance.
- Screening recall and alert relevance.
- Unique relevant opportunities from newly added sources.
- Source discovery and incremental indexing effectiveness.
- Duplicate delivery behavior.
- Provider and source failure recovery.
- Actual and projected infrastructure costs.
- Resume factual accuracy and formatting.
- Application steps and time saved.

Regression tests must establish zero known stale alerts and duplicate deliveries under tested normal and retry conditions.

Demonstrate practical end-to-end functionality.

Do not confuse mocked behavior, passing fixtures or architectural documentation with verified production behavior.

## 17. Execution principles

Use official documentation, measured results and real source data for material technical decisions.

Research and validate important choices before implementing them, but do not turn validation into an unnecessarily lengthy planning or documentation exercise.

The chief of staff may determine implementation order, delegation structure and technical details within this specification.

Provide substantive progress reports at meaningful milestones without requiring owner approval for routine implementation decisions.

Continue independent work when external dependencies are blocked.

Report actual limitations, incomplete verification and remaining blockers.

Ask the owner only for genuinely unresolved preferences, permissions, credentials or decisions that cannot be resolved through available evidence.

## Production reliability requirements

The existing GitHub Actions schedule exhibited a median interval of approximately 8 hours despite a configured 15-minute cron. Recent workflow executions completed in approximately 5 minutes, indicating that scheduling and execution reliability are separate issues.

Use Modal's native scheduler as the preferred production solution. Measure actual execution intervals and target a 95th-percentile interval below 20 minutes for sources scheduled every 15 minutes.

Track successful source coverage independently of overall execution status. Investigate and address existing Workday HTTP 429 failures, respecting provider rate limits and access restrictions.

Never interpret failed or incomplete scans as evidence that no new jobs exist.

Verify resource consumption using representative successful scans and projected source expansion. Target normal monthly Modal consumption below $15, retaining at least 50% of the included compute allowance as headroom.

Require enforceable zero out-of-pocket infrastructure spending before production activation; authorized Jev API charges are excluded.

Conduct operational verification asynchronously without blocking unrelated implementation work. Do not introduce additional monitoring infrastructure solely to satisfy these requirements.
