# Production recovery status

Observed December 8, 2026. [SPEC.md](../SPEC.md) defines the requirements. Use [operations](OPERATIONS.md) for recovery procedures.

## Hosted scanner and delivery

The Modal scanner runs on the 15-minute schedule with Turso as the authoritative ledger. GitHub's legacy scanner workflow is disabled. Modal v10 deployed the merge of [PR #112](https://github.com/KanujVerma/jobbie/pull/112) at `de89b81657d4633d0fcc893a50071628e2389b4e`. The 11:00 and 11:15 CST ordinary runs persisted heartbeats and released their writer, with Turso readback at revisions 12042 and 12047. All 16 historical job acknowledgements matched the pre-recovery digest. Each run recorded zero new job sends and zero pending deliveries. Discord acknowledged two operations notices.

Modal showed eight consecutive v10 scheduled failures from 11:00 through 12:45 CST. The two readbacks recorded 0 of 22 successful employer fetches and zero complete scans. The 12:30 log again recorded all 22 failed. The last v9 completed heartbeat at 04:02 CST recorded one complete source, one partial source and 20 failed or held. Job discovery and fresh Discord delivery with a persisted acknowledgement remain unverified after #112.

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

The four confirmed Workday 429s qualify for the existing one-hour probe policy. The 12:15 ordinary scan tried each exactly once and received four new 429s without `Retry-After`, extending the cooldowns to at least 13:15 CST. Existing uncertainty on Salesforce and the other pending hosts requires provider evidence and operator-approved reconciliation of authoritative state. Microsoft also needs provider evidence of a safe deadline. Keep the ledger and its delivery history intact, and observe the next ordinary scan after a documented recovery. [Recovery conditions](RATE_LIMIT_RECOVERY.md)

## Source repair candidate

All three licensed Headcount Labs CSV feeds returned HTTP 200 in a bounded local capture. The deployed parser discarded each response when a location exceeded 512 characters. Local replay of the exact captured bodies after row isolation retained 398 of 400 entry-level rows, 138 of 139 new-grad software rows and 394 of 400 AI/ML rows. That is 930 attributed leads and 920 distinct canonical URLs, with zero employer confirmations. Nine rows were rejected under the existing bounds. A separate read-only CLI check received the same body digests and lead counts in 0.66 seconds. Replay took 45 ms locally and serialized about 1.05 MB of cache for the three responses. Feed observations require a separate official source match before use as job evidence. [Feed contract](PUBLIC_FEEDS.md)

The local candidate preserves actionable host hold reasons, labels heartbeat gaps accurately and removes the unused per-run alert cap setting and writer. Existing acknowledgement and historical suppression fields are still readable. This candidate needs a reviewed release and an ordinary hosted scan before it can establish any production effect. [Development checks](MAINTENANCE.md)

## Screening and spend

The production receipt showed Jev unconfigured and OpenAI Decisions enabled. [PR #100](https://github.com/KanujVerma/jobbie/pull/100) records four supervised live Decisions cases on the scoped credential. The post-#112 source outage prevented a new hosted screening call. Responses fallback and the reasoning provider were disabled in the scanner readback. TypeSafe's console lists one active key for another integration. The Jobbie runtime had no mounted `JEV_API_KEY` or Jev policy attestation. A dedicated authorized credential, calibration and subsequent held-out evaluation are still required. [Jev Playground evidence](EVALS.md#december-8-jev-exploratory-evaluation)

The existing OpenAI transfer key was active on December 8, with $0.01 metered against a $1 monthly key cap. It expires December 23 and the current promotional grant expires December 24. A separately named, revoked Jobbie key appears in the project history. Verify the mounted key binding and grants before treating the fallback as sustainable past those dates. [OpenAI spend controls](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform)

At 100 requests per day, 2,000 input tokens each and 30 days, published input rates project to about $0.25 for Jev or $0.60 if the same workload ran entirely on Luna Decisions with uncached input. Actual request counts, caching and token use at restored source coverage remain unmeasured. [TypeSafe pricing](https://help.typesafe.ai/articles/5187202169-how-much-does-jev-cost) · [OpenAI Decisions pricing](https://developers.openai.com/api/docs/guides/decisions#pricing-and-availability)

The Turso readback measured 122,150,912 logical database bytes. Public Free allowances are 5 GB of storage, 500 million rows read and 10 million rows written monthly. Actual organization plan, monthly usage, sync bytes and overage setting need authenticated account evidence. A database readback establishes persistence and logical size. [Turso pricing](https://turso.tech/pricing) · [Organization usage](https://docs.turso.tech/api-reference/organizations/usage)

Based on 96 pre-recovery Modal call records, median start gap was 899.9 s and p95 was 916.5 s over 95 intervals. The 71 successful calls had median execution time 118.2 s and p95 189.0 s. The calls had degraded source coverage. Modal reported $0.37 metered and $0 billed at the observation, with a $20 usage limit and a $0 out-of-pocket limit. A $0.05 observed day projects to $1.50 over 30 days at that degraded rate. The 11:00 to 11:06 window reached a highest one-minute average of 0.106 CPU cores and 0.223 GiB RAM. It recorded 291,450,496 ingress bytes and 55,739,002 egress bytes across the call and subsequent idle time. Full-coverage costs and publication-to-alert and discovery-to-alert latency remain unmeasured. [Modal budgets](https://modal.com/docs/guide/budgets)

## Open PR reconciliation

The four-PR stack [#39](https://github.com/KanujVerma/jobbie/pull/39), [#40](https://github.com/KanujVerma/jobbie/pull/40), [#41](https://github.com/KanujVerma/jobbie/pull/41) and [#42](https://github.com/KanujVerma/jobbie/pull/42) proposes a separate private Discord service, SQLite vault and ranking stack. The active spec and merged implementation use Modal, one authoritative Turso ledger and the private CLI. Close the stack as superseded after approval. Any still-needed owner evidence workflow belongs in a scoped change to the current application path.

[PR #57](https://github.com/KanujVerma/jobbie/pull/57) combines a legacy authorization heuristic with an unmerged Northwood Space board. Semantic screening owns eligibility on the hosted path. Evaluate the board independently under current ownership and provider rules. [PR #67](https://github.com/KanujVerma/jobbie/pull/67) adds a manual employer-link comparison. Current discovery checks employer links on the existing registration path. Keep a manual comparison only if an operator workflow demonstrates a remaining need. Neither branch is needed for core recovery.
