# Production recovery status

Observed December 8, 2026. [SPEC.md](../SPEC.md) defines the requirements. Use [operations](OPERATIONS.md) for recovery procedures.

## Hosted scanner and delivery

The Modal scanner runs every 15 minutes with Turso as the authoritative ledger. The legacy GitHub scanner is disabled. Modal v10 deployed the writer cleanup from [PR #112](https://github.com/KanujVerma/jobbie/pull/112). Modal v11 deployed the source, feed, and reporting changes from [PR #113](https://github.com/KanujVerma/jobbie/pull/113).

The first ordinary v11 call at 16:15 CST completed **0 of 22** employer scans. The writer was released, all 16 prior job acknowledgements matched the pre-deployment digest, and the ledger recorded zero new or pending job deliveries. The 16:30 and 16:45 calls also reported failure. Fresh hosted discovery and a new persisted Discord job acknowledgement remain unverified.

## Employer coverage

This table joins the enabled roster with the 11:00 and 11:15 scan receipts and persisted provider safety records. A failure or hold cannot establish a quiet board. The two disabled historical configurations, Snowflake and Applied Digital, were outside the scheduled scan.

| Source | Request host | First post-recovery blocker |
| --- | --- | --- |
| Micron | `micron.wd1.myworkdayjobs.com` | Observed HTTP 429 without `Retry-After`. |
| Salesforce | `salesforce.wd12.myworkdayjobs.com` | Unresolved prior request. Pending marker takes precedence over the older cooldown. |
| CrowdStrike | `crowdstrike.wd5.myworkdayjobs.com` | Observed HTTP 429 without `Retry-After`. |
| Intel | `intel.wd1.myworkdayjobs.com` | Observed HTTP 429 without `Retry-After`. |
| Applied Materials | `amat.wd1.myworkdayjobs.com` | Observed HTTP 429 without `Retry-After`. |
| Western Digital | `api.smartrecruiters.com` | Unresolved prior request shared with SanDisk. |
| SanDisk | `api.smartrecruiters.com` | Same shared pending marker as Western Digital. |
| Plaid | `api.ashbyhq.com` | Shared unresolved prior request. |
| Oracle | `eeho.fa.us2.oraclecloud.com` | Unresolved prior request. |
| Microsoft Research | `www.microsoft.com` | Unresolved prior WordPress careers request. |
| Microsoft | `apply.careers.microsoft.com` | Separate saved rate-limit hold with an unknown deadline. |
| Amazon | `www.amazon.jobs` | Unresolved prior request shared by every category pass. |
| Apple | `jobs.apple.com` | Unresolved prior request. |
| Perplexity | `api.ashbyhq.com` | Same shared pending marker as Plaid. |
| Secureframe | `api.ashbyhq.com` | Same shared pending marker as Plaid. |
| Vertex Service Partners | `boards-api.greenhouse.io` | Shared unresolved prior request. |
| Netic | `api.ashbyhq.com` | Same shared pending marker as Plaid. |
| Linear | `api.ashbyhq.com` | Same shared pending marker as Plaid. |
| Composio | `api.ashbyhq.com` | Same shared pending marker as Plaid. |
| Novita AI | `api.ashbyhq.com` | Same shared pending marker as Plaid. |
| NewsBreak | `boards-api.greenhouse.io` | Same shared pending marker as Vertex Service Partners. |
| Scale AI | `boards-api.greenhouse.io` | Same shared pending marker as Vertex Service Partners. |

The pending markers affected 17 entries across eight hosts. A ninth marker on `api.lever.co` also blocked Lever discovery. Ashby, Greenhouse and Lever discovery must respect their existing API holds. The 22 attempts supplied no evidence of a bad board slug or URL. The scanner did lose known hold reasons at some adapter boundaries, which made those failures look generic.

Four Workday hosts returned new 429s on permitted hourly probes. The other provider holds in the table are local decisions based on persisted state. Retained logs show several holds before the December 8 shutdown; the original outcomes are unavailable. A local regression reproduction also generated a false hold with zero outgoing requests after an intent write was rejected and the in-memory marker was later saved. The production Boolean markers lack the evidence needed to classify them as that defect. See [provider recovery](RATE_LIMIT_RECOVERY.md#december-8-provider-recovery) for the decision and procedure for each host.

## Feed recovery and employer expansion

The v11 scanner's first ordinary run loaded 656 cached leads. A separate read-only replay of that image with three previously captured licensed feed responses retained 930 leads across 920 distinct URLs and isolated nine malformed rows. The replay measured zero employer confirmations. [Feed contract](PUBLIC_FEEDS.md)

Two independent Recruitee XML offer feeds returned HTTP 200 after the robots check on December 8. Each employer links to its board from its careers page. The XML listings matched the IDs returned by the JSON API that day. The adapter candidate uses the documented XML feed. The February 10, 2027 Careers Site API token requirement excludes that feed. [Recruitee XML feed](https://support.recruitee.com/en/articles/8213076-faq-api) · [Token scope and deadline](https://docs.recruitee.com/reference/authentication-1)

| Employer | Published listings | Description and requirements available |
| --- | ---: | ---: |
| [Constructive Dialogue Institute](https://constructivedialogue.org/careers/) | 4 | 4 |
| [Aikido Security](https://www.aikido.dev/company/careers) | 76 | 75 |

The existing scanner has no deployed Recruitee adapter. Local XML replay through the adapter candidate normalized all 80 listings and generated a silent baseline for each board without altering a retained acknowledgement. These are source and local adapter counts. Hosted activation and its first scheduled baseline remain pending. Persimmons' documented public Workable endpoint returned a redirect. Planview, Boeing, and BAE Systems have readable employer pages and still need a verified complete automated source.

## Screening and funding

The scanner has a dedicated Jev credential. A supervised hosted probe exercised live Jev and OpenAI Decisions with public job evidence and a fictional profile. It reached Decisions after an injected definitive authentication failure and deferred after an injected ambiguous Jev outcome. The scheduled scanner still selects its attested OpenAI Decisions route. The expanded Jev evaluation missed the release targets. [Screening evaluation](EVALS.md#december-8-complete-posting-evaluation)

The OpenAI account showed an active grant expiring December 24 and a linked ChatGPT subscription benefit. Eligible subscriptions renew their grant with the paid subscription. A successor grant had yet to appear in the credit ledger. The account showed no paid API billing. Keep billing and auto-recharge off. Verify the mounted credential's validity and project binding separately from the next grant in the same organization. With no available credit, screening defers unresolved jobs. Employer scans and deterministic freshness checks can still run. [OpenAI subscription credit rules](https://developers.openai.com/api/docs/guides/chatgpt-api-credits)

Turso database readback established persistence and measured approximately 122 MB of logical database size. The Turso platform rejected the CLI organization lookup without an account login. Verify the current plan, usage, sync bytes, and overage setting with organization access. [Turso login](https://docs.turso.tech/cli/auth/login) · [Organization usage](https://docs.turso.tech/api-reference/organizations/usage)

## Open PR reconciliation

The four-PR stack [#39](https://github.com/KanujVerma/jobbie/pull/39), [#40](https://github.com/KanujVerma/jobbie/pull/40), [#41](https://github.com/KanujVerma/jobbie/pull/41) and [#42](https://github.com/KanujVerma/jobbie/pull/42) proposes a separate private Discord service, SQLite vault and ranking stack. The active spec and merged implementation use Modal, one authoritative Turso ledger and the private CLI. The stack was closed as superseded on December 8. Any still-needed owner evidence workflow belongs in a scoped change to the current application path.

[PR #57](https://github.com/KanujVerma/jobbie/pull/57) combines a legacy authorization heuristic with an unmerged Northwood Space board. Semantic screening owns eligibility on the hosted path. Evaluate the board independently under current ownership and provider rules. [PR #67](https://github.com/KanujVerma/jobbie/pull/67) adds a manual employer-link comparison. Current discovery checks employer links on the existing registration path. Keep a manual comparison only if an operator workflow demonstrates a remaining need. Neither branch is needed for core recovery.
