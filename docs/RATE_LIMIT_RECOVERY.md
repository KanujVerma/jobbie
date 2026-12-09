# Offline rate-limit recovery

An interrupted Discord send can have delivered without returning a response. Its durable intent stays in place until reconciled. An uncertain job delivery is never automatically retried.

The scanner uses bounded recovery for the documented public listing GETs on Ashby, Greenhouse, Lever, SmartRecruiters and Recruitee and the three configured Headcount Labs CSVs. Successful reads require no intent writes. The client retries connection timeouts and ordinary server errors at most twice. A terminal transport failure or a 429 with an absent or invalid deadline persists a one-hour cooldown. A valid `Retry-After` is persisted, and the client stops requests to that host for the rest of the scan. A 401 or 403 holds the specific listing endpoint. An abrupt stop before the response is recorded can leave an unknown remote deadline. The next eligible read uses the ordinary scan schedule.

Other provider routes and older host-wide markers still require the existing recovery checks. If the provider intent save raises before dispatch, the client restores its previous in-memory map. A process can stop between saving that intent and starting transport. Read back any durable or uncertain intent. Redirects still require a separately verified endpoint.

When a Workday host returns a confirmed 429 without a usable `Retry-After`, Jobbie waits one hour before allowing one later probe. This is a conservative local retry policy, not a claim about the provider's limit. A new 429 starts another cooldown, and a valid longer provider deadline is respected. Previously stored unknown Workday cooldowns are eligible only when the corresponding recorded source error identifies the 429 or a later blocked check, with no unresolved request. Other unknown provider deadlines remain blocked.

For manual recovery of uncertain requests or non-Workday unknown deadlines, stop all writers, including scheduled runs, and preserve a backup of the authoritative state. Local JSON has no distributed lock or hosted persistence guarantee; the operator must establish exclusive access and operate on the actual authoritative state. Check the provider's evidence for a safe retry time; if none can be established, leave that blocker in place.

On a verified copy of a local JSON state file, with a future timezone-aware time confirmed by the provider, use one of these commands (substitute the path, host, and verified time):

```sh
python -m src.rate_limit_reconciliation --state PATH --kind discord --not-before 2026-12-01T12:00:00+00:00 --verified-deadline --no-active-writer
python -m src.rate_limit_reconciliation --state PATH --kind provider --host example.com --not-before 2026-12-01T12:00:00+00:00 --verified-deadline --no-active-writer
```

The command preserves existing delivery attempts, acknowledgements and any later known deadline. It does not determine whether Discord delivered a job alert. Inspect Discord and the retained `delivery_attempts` separately; an uncertain delivery stays blocked from automatic retry even after the global rate blocker is reconciled. The sample times and host are placeholders, not recommendations. This command handles local JSON only; it is not a procedure for altering hosted state.

For an individually audited legacy marker on a permitted public listing host, use the local one-hour policy on an isolated JSON copy.

```sh
python -m src.rate_limit_reconciliation --state PATH --kind provider --host boards-api.greenhouse.io --bounded-listing-recovery --no-active-writer
```

This mode accepts only the four audited listing hosts, an exact `true` marker and an absent separate cooldown. It changes one host. Verify that the original marker represents an interrupted permitted read and check current access restrictions before using this mode. The resulting deadline is a local policy, not a provider instruction. Follow the hosted procedure below for any production change.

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

## Reconcile one hosted provider marker

The previous HTTP client could leave an in-memory host marker after an intent save was rejected. A later successful save made that marker durable even though the request had never been dispatched. The regression covers a rejected write and interruptions while saving the intent. It also verifies that a failed or unknown outcome after transport starts still holds the host.

1. Identify the exact host, affected adapters, current marker, and any saved deadline. Correlate the first appearance with the writer revision, scan logs, and provider response evidence. A later error reporting an existing hold, elapsed time, or a response from a different client cannot identify the original outcome.
2. Use the strongest evidence for that host.

   | Evidence | Decision |
   | --- | --- |
   | Authoritative records tie this marker to an operation proved to stop before dispatch. | Remove only that host key. Preserve any separate cooldown and provider permission requirement. |
   | A definitive response records a valid retry deadline, or the affected provider confirms a safe future resumption time for this client and endpoint. | Replace the pending marker with the verified deadline. Keep any later existing deadline. |
   | Workday reports 429 without a usable deadline and has no unresolved request. | Use the existing one-hour probe policy. |
   | The response, commit, permission, or required retry time remains unresolved. | Keep the hold. A Boolean marker and an incomplete log provide insufficient evidence to clear it. |

3. Before a live state change, obtain approval for the named host and change. Stop every hosted and legacy writer. Confirm writer quiescence and retain a verified backup of the authoritative ledger. Record the current revision, safety digest, and the identity and delivery digests in the private evidence.
4. Rehearse the change against an isolated copy. Use only a reviewed, revision-checked write to the authoritative safety state. Abort if the current revision or safety digest differs from the audited snapshot. Compare the before and after safety maps and confirm that only the selected host changed. Verify that Discord safety state, delivery attempts, and acknowledgement identities are identical. The local JSON command above cannot modify Turso.
5. Read back the authoritative ledger before resuming the normal schedule. Observe the first ordinary probe after the deadline. A new 429 starts another cooldown. A successful complete scan supplies source evidence. Confirm any eventual alert against its persisted acknowledgement.
