# Offline rate-limit recovery

An interrupted provider request or Discord webhook may have received a 429 whose deadline was lost. Jobbie blocks the affected provider host, or all Discord sends, until the uncertain request is reconciled. A timeout also leaves the marker in place. An uncertain job delivery remains separately recorded and is never automatically retried. Provider redirects fail closed; a source that needs a redirect must be configured and verified separately before it can be scanned.

When a Workday host returns a confirmed 429 without a usable `Retry-After`, Jobbie waits one hour before allowing one later probe. This is a conservative local retry policy, not a claim about the provider's limit. A new 429 starts another cooldown, and a valid longer provider deadline is respected. Previously stored unknown Workday cooldowns are eligible only when the corresponding recorded source error identifies the 429 or a later blocked check, with no unresolved request. Other unknown provider deadlines remain blocked.

For manual recovery of uncertain requests or non-Workday unknown deadlines, stop all writers, including scheduled runs, and preserve a backup of the authoritative state. Local JSON has no distributed lock or hosted persistence guarantee; the operator must establish exclusive access and operate on the actual authoritative state. Check the provider's evidence for a safe retry time; if none can be established, leave that blocker in place.

On a verified copy of a local JSON state file, with a future timezone-aware time confirmed by the provider, use one of these commands (substitute the path, host, and verified time):

```sh
python -m src.rate_limit_reconciliation --state PATH --kind discord --not-before 2026-12-01T12:00:00+00:00 --verified-deadline --no-active-writer
python -m src.rate_limit_reconciliation --state PATH --kind provider --host example.com --not-before 2026-12-01T12:00:00+00:00 --verified-deadline --no-active-writer
```

The command preserves existing delivery attempts, acknowledgements and any later known deadline. It does not determine whether Discord delivered a job alert. Inspect Discord and the retained `delivery_attempts` separately; an uncertain delivery stays blocked from automatic retry even after the global rate blocker is reconciled. The sample times and host are placeholders, not recommendations. This command handles local JSON only; it is not a procedure for altering hosted state.

## December 8 provider recovery

Read the ordinary scan logs before scheduling a probe. The saved host marker only records an unfinished request. Existing markers cannot distinguish a crash, a lost HTTP response, or an internal write failure.

| Host or provider | Observed state | Supported recovery |
| --- | --- | --- |
| Workday for Micron, CrowdStrike, Intel, and Applied Materials | Confirmed 429 without a usable deadline on the ordinary probes | Retain the existing one-hour policy. An observed later provider deadline takes precedence. Confirm permitted automation with each employer or its Workday administrator before changing access or cadence. [Workday site terms](https://www.workday.com/en-us/legal/site-terms.html) |
| Workday for Salesforce | An unresolved request takes precedence over the older cooldown | Obtain the tenant operator's permission and safe retry window for its careers endpoint. An older 429 or the other tenants' cooldowns cannot resolve the pending request. [Workday career sites](https://doc.workday.com/workday-education/en-us/course-manuals/recruiting-for-administrators/career-sites.html) |
| Ashby | Local pending marker on the shared API host | Use the documented published board GET after Ashby confirms a safe resumption window for the affected client. Scope the first read to a verified board. [Ashby Job Postings API](https://developers.ashbyhq.com/docs/public-job-posting-api) |
| Greenhouse | Local pending marker on the shared API host | Ask Greenhouse to confirm the safe resumption window for the Job Board GET. Its unauthenticated read contract does not specify recovery from an unknown prior response. [Greenhouse Job Board API](https://docs.greenhouse.io/job-board) |
| Lever | Local pending marker on the discovery API host | Use the published Postings API after Lever confirms a safe resumption window. The documented application POST limit cannot be applied to board GETs. [Lever Postings API](https://github.com/lever/postings-api) |
| SmartRecruiters | Local pending marker shared by Western Digital and SanDisk | Ask which quota or deadline applies to the public Posting API and the affected client. The Customer API documentation describes 429 rejection headers. It does not recover a lost Posting API response. [Posting API](https://developers.smartrecruiters.com/docs/posting-api) · [Throttling policies](https://developers.smartrecruiters.com/docs/throttling-policies) |
| Oracle | Local pending marker on the Candidate Experience host | Use the official career site for manual discovery. Obtain Oracle's approval and retry guidance for automated access to the tenant endpoint. [Oracle career-site search](https://docs.oracle.com/en/cloud/saas/talent-management/faimh/searching-jobs-on-a-career-site.html) |
| Microsoft Research | Local pending marker on the research site's host | Use the official research careers page for manual discovery. Seek documented automation permission and retry guidance for the configured request. [Microsoft Research careers](https://www.microsoft.com/en-us/research/careers/) |
| Microsoft Careers | Saved cooldown with an unknown deadline | Seek Microsoft Careers or its platform operator's guidance on the existing endpoint and cooldown. Keep the cooldown active until the deadline is known. [Microsoft Careers FAQ](https://careers.microsoft.com/v2/global/en/hiringfaqs.html) |
| Amazon | Local pending marker on the jobs host | Use the employer career site for manual discovery. Obtain a permitted read interface and retry window from Amazon before resuming automation. [Amazon Jobs conditions](https://www.amazon.jobs/en/privacy_page?notice_id=us-conditions-english&region_id=region_us) |
| Apple | Local pending marker on the jobs host | Keep automation on hold pending an Apple-authorized interface or written permission. Apple's site terms restrict automated monitoring. [Apple site terms](https://www.apple.com/legal/internet-services/terms/site.html) |

A deterministic reproduction rejected the intent write before dispatch. The HTTP client had already changed the in-memory pending map. A later save of that map produced a hold despite zero outgoing requests. A fix can roll back a marker on a definitive pre-dispatch write rejection. An uncertain request or database write still requires reconciliation. Existing Boolean markers contain insufficient history for a bulk clear.

After receiving provider evidence, stop all hosted writers and retain a verified authoritative backup. Reconcile only the named host through an approved Turso procedure with a verified retry deadline. The local JSON command above cannot alter Turso. Confirm the change with a readback and observe the next ordinary scheduled source scan. Preserve longer deadlines, pending Discord deliveries, and historical acknowledgements.
