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
