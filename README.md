# jobbie

**Personal, Discord-first new-grad job search assistant.** Canonical repository: [KanujVerma/jobbie](https://github.com/KanujVerma/jobbie).

Read the [product requirements](SPEC.md), [development instructions](AGENTS.md) and [production status](docs/PRODUCTION.md).

## Job discovery and screening

- Jobbie configures 22 active source entries and keeps two historical entries disabled in `companies.yaml`.
- The hosted scanner uses deterministic freshness and deduplication checks before semantic screening. Its configured fallback is OpenAI Decisions. The screening order starts with Jev when its credential and policy validation are configured.
- Network priority ranks eligible jobs and keeps referral status unconfirmed. Job alerts require demonstrated freshness and a confirmed delivery updates the ledger.

Search locally held opportunities with `python main.py review-search --text "engineer"`.
Results need review and may be older than 24 hours; they are not alerts. Add
`--fresh-only` to see only jobs with current verified freshness evidence.

## Original 13 network-priority monitored sources (verified against `companies.yaml`)
Micron; Salesforce; CrowdStrike; Intel; Applied Materials; Western Digital; SanDisk; Plaid; Oracle; Microsoft Research; Microsoft; Amazon; Apple.

Two disabled historical configurations: Snowflake and Applied Digital. Microsoft and Microsoft Research are separate *source entries*, not two unrelated employers. Do not automatically tag discovered companies as having referrals.

## Getting started (local)
```bash
git clone https://github.com/KanujVerma/jobbie.git
cd jobbie
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
./scripts/verify
pytest -q
```

An operational `python main.py run --dry-run` makes real source requests and can persist provider request and rate-limit safety state. See [rate-limit recovery](docs/RATE_LIMIT_RECOVERY.md). Do not run a real alert scan with a new/empty state unless backfill and delivery are explicitly reviewed.

GitHub Actions alerts use the existing `DISCORD_WEBHOOK_URL` secret. **Never expose Discord credentials** in public issues, commits or logs. `python main.py test-discord` sends a REAL message. Use it only with an owner-approved test destination.

Discord feedback is an opt-in for the private database-backed scanner. Use the existing Modal
workspace only after verifying enforceable spending controls. Install the Discord app bot with
access to view the private alerts channel, send messages and embed links. Register its signed
interaction handler before the first scanner cutover with `JOBBIE_DISCORD_ENDPOINT_DEPLOY=only` when deploying the existing
Modal app. Give the handler's `jobbie-discord-feedback` secret the application ID and public key
(`DISCORD_APPLICATION_ID`, `DISCORD_PUBLIC_KEY`), channel and owner IDs
(`DISCORD_ALERT_CHANNEL_ID`, `DISCORD_OWNER_ID`), and access to the scanner's Turso ledger
(`TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`). Configure the existing Radar Worker's `/jobbie` route with
the Jobbie public key, application and channel IDs, and the resulting Modal HTTPS URL. Set the
Worker route as the Discord app's Interactions Endpoint URL. It defers the private reply before
forwarding the signed request. Modal publishes Undo before saving a choice. Verify signed PING,
cold and warm clicks, and Undo before enabling delivery with buttons. In `only` mode the Modal
app contains only the receiver.
Once the frozen Turso ledger has been verified and the legacy writer is stopped, deploy the same
app with `JOBBIE_DISCORD_ENDPOINT_DEPLOY=true` to include the scanner on its 15-minute schedule.
Redeploying a running scanner with `only` removes its schedule.

For the scanner, supply the same Discord IDs and public key, `DISCORD_BOT_TOKEN`, and
`JOBBIE_DISCORD_FEEDBACK_READY=true` in its runtime configuration or Modal deployment environment once verified.
The scanner creates the preference table in its existing private ledger before it first
posts buttons. Preferences affect the next scan. The Discord app can post without a job webhook.
Clear the readiness flag to resume ordinary delivery when a job webhook is configured.

With the app installed in the alerts server and its credentials loaded securely, run
`python -m src.discord_feedback --register-missed-command GUILD_ID` once to register
`/what-did-i-miss` in that server. The command replies privately to the configured owner in the
alerts channel with up to three recent, eligible near matches and the evidence for each.
Tap a work-type or employer button on the private reply to see more eligible matches. Undo is available on the confirmation. Jobbie reads the last saved scan and checks freshness again when invoked.

## Actual deployment and cadence

Modal schedules the production scanner every 15 minutes. Turso holds the authoritative job and delivery history. The old GitHub Actions scanner is disabled and `state/seen_jobs.json` is a historical snapshot. See the dated [production status](docs/PRODUCTION.md) for observed cadence, coverage and delivery evidence and [operations](docs/OPERATIONS.md) for recovery rules.

## Current development

Current requirements are in [SPEC.md](SPEC.md). Development and CI use isolated state for [verification](docs/MAINTENANCE.md). Consult the production record before using any historical phase procedure.

Keep credentials, personal profile data and webhook URLs outside this public repository. Do not reset delivery history or send unapproved applications or outreach.

The screening runtime requires each enabled provider's `JOBBIE_*_VALIDATED` flag and a matching `JOBBIE_*_VALIDATED_POLICY` value from `src/screening_gate.py`. Decisions, Responses and reasoning each require their own attestation. Jev also needs a calibrated confidence threshold. Verify provider quality before setting these values.

### Search and annotate retained opportunities

From the checkout with the Python environment active, run `./jobbie search "engineer" --location Chicago`. Search includes older opportunities and accepts `--company`, `--role`, `--fit`, and `--posted-since YYYY-MM-DD`. A posting-date filter includes only records with a known posting date. Historical delivery receipts may have only a company, job ID, and link.

For private decisions, select your existing private ledger with the same database options as the scanner. For example, in a shell where the Turso address and credential are already configured after cutover:

```bash
db=(--database-turso-url "$TURSO_DATABASE_URL" --database-writers-stopped)
./jobbie search --company Plaid "${db[@]}"
./jobbie skip "$job_id" "${db[@]}"
./jobbie feedback "$job_id" "Prefer roles with more customer-facing work" "${db[@]}"
./jobbie search --include-skipped "${db[@]}"
```

Use the writer-stop flag only after the legacy writers have stopped. A local private database can be selected with `--database-atomic-sqlite PATH`. Feedback and skips are stored in that database. The default search reads the public JSON history and cannot write owner decisions to it. Skipping hides the job in your search results. Feedback records your reason and leaves eligibility rules intact.

On a migrated private database, add `--include-archive` to `jobbie search` to include older employer observations. The returned archive status is historical. Application preparation rechecks the exact job ID and link on the employer board before using it.

Run `./jobbie apply "$job_id" "${db[@]}"` to look up the job on its configured employer board. A matching current posting returns the official application link, title, location, description, and available pay information. If the source is unavailable or the job no longer matches, preparation stops. Open the verified link to apply. After you receive submission confirmation, run `./jobbie apply "$job_id" --confirm-submitted "${db[@]}"` to record it privately. Repeating that command preserves the first recorded timestamp.

#### Company and interview research

Use `./jobbie research "$job_id" "${db[@]}"` to read cached research. To add or refresh facts, include `--import-file FILE`. [Secureframe research](examples/secureframe-research.json) shows the format. Each fact has a source URL, confidence label and verification date. Company facts apply across roles. Include the exact job ID for role-specific observations. Interview format, difficulty and anecdotal candidate experiences are separate topics. A newer check can replace a fact when circumstances change. Jobbie hides facts once their check is 60 days old.

The application view includes the current notes. Initial job alerts can include cached employer-reported product and interview information without waiting for a research request.

Once a private database scan has confirmed its alerts, it can research one recent alert per run using GPT-6 Luna and OpenAI web search. The request contains the employer, public posting details and any configured public careers link. Company facts are reused across openings. Preparation suggestions are labeled as inferences and cite a supporting fact. The original alert can be edited with cited employer-reported facts, and the private research view retains the full notes.

Enable this only after verifying that the existing bound OpenAI credential supports Luna web search and that account controls prevent out-of-pocket charges. Set `JOBBIE_OPENAI_RESEARCH_VALIDATED_POLICY=public-research-v1` with the existing `JOBBIE_OPENAI_BUDGET_VERIFIED=true`, credential version and screening cache key. The scanner considers confirmed alerts from the last seven days. It shares the Responses API cooldown and skips another lookup for the same alert after an uncertain outcome. Dry runs and legacy JSON scans skip automatic research.

#### Résumé preparation

Add `--resume /private/resume.pdf` to `jobbie apply` to verify an existing PDF. To compile your own trusted
LaTeX template, use `--resume /private/resume.tex --resume-output /private/new-resume.pdf`.
Install pdfLaTeX and Poppler (`pdfinfo`, `pdftotext`) on PATH. Jobbie disables shell escape,
checks for one page and meaningful searchable text, and returns the paths and hashes. Tectonic
can render compatible templates from a local cache when pdfLaTeX is unavailable. Choose a new
output path in an owner-controlled directory outside Git checkouts. The original LaTeX stays in place.

Add `--tailor-resume` to prioritize bullets already in your LaTeX résumé. It recognizes
`\resumeItem{...}` entries inside `\resumeItemListStart` and `\resumeItemListEnd` in Experience
and Projects sections. It keeps every bullet under its original heading, preserves the other
sections, and checks that the extracted words are preserved after reordering. The receipt
lists each changed group's original and updated bullet IDs.

For a custom bullet list, add a standalone `% JOBBIE_ACCOMPLISHMENTS` line inside the list
and use `--resume-accomplishments /private/accomplishments.json`. The file must be an owner-only
JSON object mapping short IDs to approved plain-text accomplishments, such as
`{"queues":"Built Python queues for the lab's reporting workflow."}`. Jobbie selects up to
four items, checks that their text can be extracted in order, and reports selected and omitted IDs.

Both tailoring modes save an owner-only `.tex` beside the PDF. Keep the output beside the
template if it depends on relative local assets. Local tailoring uses keyword overlap.
Add `--tailoring-model` to send the verified public job title and description and the candidate
bullet text to GPT-6.2 Sol for ranking. The reasoning configuration, spending controls and
matching credential binding must already be verified. Jobbie saves provider cooldowns in the
private ledger and stops the model run on failed validation, a cooldown, or an invalid selection.

Add `--profile-file /private/profile.json` to include supplied facts for form filling. CLI output
can contain private information. These commands prepare files locally and stop before submission.

Job discovery and interactions go to `#jobs`. The existing `DISCORD_OPS_WEBHOOK_URL` sends operational notices to `#radar`. Full live scans group source failures, prolonged empty results, gaps between scanner heartbeats and job-delivery problems into a change report. Repeated identical conditions stay quiet. A later confirmed job delivery clears a delivery problem. Dry runs suppress operational notices.

A research import also refreshes the original Discord job alert when the private ledger has its message receipt and the matching Discord app or job webhook is configured. Only the employer-reported product and interview fields are displayed there. Unchanged fields require no Discord request. Use `jobbie research "$job_id" --update-alert` with the same database options to reconcile an edit. Historical alerts without message IDs remain available in Jobbie's research view.

For Greenhouse postings, add `--questions` to `jobbie apply` to retrieve the employer's current public application question labels, required flags, field types and choices. Jobbie checks the returned posting ID and URL before showing them. Applicant data stays local. Other boards return the verified application link.

With `--questions --profile-file /private/profile.json`, the packet includes per-question answers and their sources. In the private profile, `skills` accepts a list of verified skills. The optional `application` object accepts `first_name`, `last_name`, `preferred_first_name`, `email`, `phone`, and separate booleans for `us_work_authorized` and `requires_sponsorship` (now or in the future). Omit unknowns. A missing skill or preference leaves the question for you.

For an experience or goals question, put approved first-person sentences in `application.statements` and add `--answer-model` to opt in. Only the relevant employer question labels and those statements go to the configured GPT-6.2 Sol API. Jobbie assembles the selected sentences verbatim as a draft for review. You control when the answers go into the employer form.

Where the employer permits assisted entry on a Greenhouse guest form, run `./jobbie apply "$job_id" --fill-review --profile-file /private/profile.json "${db[@]}"`. Install the local browser once with `python -m playwright install chromium`. Review the exact posting in the new window and confirm in the terminal to fill matching empty contact fields and verified yes/no questions. Jobbie reports counts, keeps the review window offline while filling and reconnects only when you choose to finish manually. Complete the remaining fields and submit yourself. Use MyGreenhouse's own autofill if you choose to sign in.

Jobbie also checks the [RocketList startup directory](https://github.com/rocketlist-ai/startup-jobs) weekly when automatic discovery has room. It downloads the company metadata when the release checksum changes. Up to one directory candidate per day goes through the existing official-board verification and silent first scan. Directory entries cannot create job alerts or establish posting dates. Company data is attributed to [RocketList](https://rocketlist.ai) under its [dataset license](https://github.com/rocketlist-ai/startup-jobs/blob/main/DATA_LICENSE.md).

Startup discovery also checks a daily sample from the [a16z portfolio API](https://speedrun-talent-network.com/developers) and [YC-tagged Hacker News job stories](https://github.com/HackerNews/API). It retains employer-board candidates, using the same verification, daily candidate limit, and silent first scan.

`jobbie feedback` can record a posting verdict with `--verdict apply`, `pass`, or `unsure`. Consistent examples across employers can refine future borderline alerts. Use `--about-work` when a pass explicitly concerns the kind of work. Explicit preferences remain authoritative, and the normal eligibility, job-description, and freshness requirements still apply.
