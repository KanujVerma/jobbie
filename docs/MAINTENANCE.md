# Development checks

Use the operator-configured provider for development and review. Update the canonical docs when a change affects their accuracy. Report live evidence separately from fixture and CI results.

## Rule to enforcement

| Rule | Enforcement |
| --- | --- |
| Contributor instructions are provider-neutral. The root instructions point to the verification command and this table. | [Development contract tests](../tests/test_development_contract.py) |
| Routine CI runs local verification, comment checks and regressions, including on stacked PRs. | [Tests workflow](../.github/workflows/test.yml) and [workflow contract](../tests/test_p1_d3_verification_release.py) |
| Added Python comments use a short invariant with a test path or protocol URL. | [Comment check](../scripts/check_comments.py) and [rename regression](../tests/test_check_comments.py) |
| Verification runs real CLI commands with temporary state and without loading checkout environment files. | [Verification command](../scripts/verify), [feature map](../.verification/feature-map.json) and [environment regression](../tests/test_development_contract.py) |
| Initial or incomplete source scans cannot prove freshness. Recheck freshness before sending or retrying. | [Freshness runtime](../tests/test_freshness_runtime.py) and [delivery freshness](../tests/test_strict_alert_freshness.py) |
| Preserve delivery acknowledgements. Ambiguous outcomes block repeat delivery. | [Database state](../tests/test_database_state.py) and [delivery uncertainty](../tests/test_delivery_uncertainty.py) |
| Jobbie checks the Discord message returned by each pre-write edit. Saving requires a private receipt with the matching Undo button. Undo requires its own receipt and can cancel the exact pending choice. | [Signed feedback receipt and Undo regressions](../tests/test_discord_feedback.py) |
| A terminated Modal scan releases its own writer when the database outcome is known. An uncertain database write keeps the writer fenced. | [Modal SIGTERM regression](../tests/test_modal_entry.py) |
| Unknown source permission or ownership prevents live probes or activation. Provider holds apply during discovery. | [Company intake](../tests/test_company_intake.py), [feed rights](../tests/test_public_feeds.py) and [discovery](../tests/test_auto_discovery.py) |
| Held employers report the recorded cause without issuing a provider request. | [Public ATS holds](../tests/test_public_board_adapters.py) and [Workday holds](../tests/test_http.py) |
| Permitted public listing reads use bounded recovery and preserve known cooldowns and explicit access refusals. A legacy marker requires an individual decision. | [HTTP recovery](../tests/test_http.py) and [offline reconciliation](../tests/test_rate_limit_reconciliation.py) |
| Licensed job leads take priority over discovery directories. Board enrollment still requires employer ownership and a complete silent baseline. | [Discovery tests](../tests/test_auto_discovery.py) |
| A rejected or interrupted provider intent save cannot leak a hold into later saves. An unresolved request interrupted after dispatch remains held. | [Provider persistence and interruption regressions](../tests/test_http.py) |
| Malformed fields in licensed CSV rows leave other leads available. A partial feed cannot establish freshness or ownership. | [Feed parsing and confirmation](../tests/test_public_feeds.py) |
| A scanner heartbeat gap measures elapsed time since a completed heartbeat. Measure scheduler cadence from hosted call starts. | [Operations notice regression](../tests/test_operations_delivery.py) |
| Network preference cannot establish eligibility. | [Eligibility fixtures](../tests/test_eligibility.py) and [screening gate](../tests/test_screening_gate.py) |
| Preparation leaves submission to the owner. Recording a confirmed submission is idempotent. | [Application CLI](../tests/test_application_cli.py) and [form review](../tests/test_application_autofill.py) |
| Failed delivery logs omit webhook credentials and response bodies. | [Reliability regressions](../tests/test_p2_reliability.py) |
