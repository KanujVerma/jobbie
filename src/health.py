"""Per-company adapter health, so a permanently dead adapter stops being invisible.

Pure and clock-free: `now` is always a parameter and nothing here sends, logs, or
persists. main.py owns the side effects.
"""
from __future__ import annotations
from datetime import datetime, timedelta
import html

HEALTH_STALE = "stale"
HEALTH_RECOVERED = "recovered"


def update_health(
    company_state: dict,
    fetched_count: int,
    now: datetime,
    stale_after_hours: float,
    *,
    fetch_succeeded: bool = True,
) -> str | None:
    """Record this run's fetch outcome and report any health transition.

    Returns "stale" the first run a company crosses the silence threshold,
    "recovered" the first run it produces postings again after being flagged,
    and None otherwise. Mutates company_state["health"] in place.

    fetched_count is the PRE-FILTER count. A healthy adapter routinely returns
    postings that all fail the filters; only an empty fetch means the site gave
    us nothing.
    """
    if now.tzinfo is None:
        raise ValueError("update_health: 'now' must be tz-aware")

    health = company_state.setdefault(
        "health",
        {"first_tracked_at": now.isoformat(), "last_nonempty_at": None, "alerted": False},
    )
    health.setdefault("first_tracked_at", now.isoformat())
    health.setdefault("last_nonempty_at", None)
    health.setdefault("alerted", False)
    health["last_fetch_status"] = "failed" if not fetch_succeeded else ("nonempty" if fetched_count else "empty")
    health["consecutive_failures"] = 0 if fetch_succeeded else health.get("consecutive_failures", 0) + 1
    if fetch_succeeded:
        health["last_success_at"] = now.isoformat()

    if fetched_count > 0 and fetch_succeeded:
        health["last_nonempty_at"] = now.isoformat()
        if health["alerted"]:
            health["alerted"] = False
            return HEALTH_RECOVERED
        return None

    if health["alerted"]:
        return None

    # A company that has never been seen non-empty has no healthy baseline to
    # have fallen from, so measure from when we started watching it instead.
    reference = health["last_nonempty_at"] or health["first_tracked_at"]
    if now - datetime.fromisoformat(reference) > timedelta(hours=stale_after_hours):
        health["alerted"] = True
        return HEALTH_STALE

    return None


def compute_run_diagnostics(
    state: dict,
    start_time: datetime,
    finish_time: datetime,
    configured_cadence_minutes: int,
    company_stats: dict[str, dict],
    alert_count: int,
    alert_failure_count: int = 0,
) -> dict:
    """Compute run duration and elapsed time since the last completed heartbeat.

    Timestamps are parameters. Ledger field names remain compatible with earlier heartbeats.
    """
    if start_time.tzinfo is None or finish_time.tzinfo is None:
        raise ValueError("compute_run_diagnostics: timestamps must be tz-aware")

    duration_sec = round((finish_time - start_time).total_seconds(), 2)

    # Check gap since previous run
    prev_finish_str = None
    last_heartbeat = state.get("last_heartbeat")
    if last_heartbeat and last_heartbeat.get("finished_at"):
        prev_finish_str = last_heartbeat["finished_at"]

    gap_sec = None
    scheduler_gap_detected = False
    if prev_finish_str:
        try:
            prev_finish = datetime.fromisoformat(prev_finish_str)
            gap_sec = round((start_time - prev_finish).total_seconds(), 2)
            threshold_sec = max(45 * 60, configured_cadence_minutes * 60 * 3)
            if gap_sec > threshold_sec:
                scheduler_gap_detected = True
        except Exception:
            pass

    adapters_attempted = len(company_stats)
    adapters_succeeded = sum(1 for s in company_stats.values() if s.get("status") in ("ok", "zero"))
    adapters_failed = sum(1 for s in company_stats.values() if s.get("status") == "failed")
    adapters_zero = sum(1 for s in company_stats.values() if s.get("status") == "zero")

    accepted = sum(s.get("matched", 0) for s in company_stats.values())
    review = sum(s.get("review", 0) for s in company_stats.values())
    excluded = sum(s.get("excluded", 0) for s in company_stats.values())

    return {
        "configured_cadence_minutes": configured_cadence_minutes,
        "started_at": start_time.isoformat(),
        "finished_at": finish_time.isoformat(),
        "duration_seconds": duration_sec,
        "gap_since_last_run_seconds": gap_sec,
        "scheduler_gap_detected": scheduler_gap_detected,
        "adapters_attempted": adapters_attempted,
        "adapters_succeeded": adapters_succeeded,
        "adapters_failed": adapters_failed,
        "adapters_zero_results": adapters_zero,
        "complete_source_scans": sum(s.get("freshness_scan_complete") is True for s in company_stats.values()),
        "accepted_count": accepted,
        "review_count": review,
        "excluded_count": excluded,
        "alert_success_count": alert_count,
        "alert_failure_count": alert_failure_count,
        "per_adapter_breakdown": company_stats,
    }


def record_run_heartbeat(
    state: dict, diagnostics: dict, max_history: int = 10
) -> None:
    """Save diagnostics as last_heartbeat and append to state heartbeat_history."""
    state["last_heartbeat"] = diagnostics
    history = state.setdefault("heartbeat_history", [])
    history.append(diagnostics)
    if len(history) > max_history:
        state["heartbeat_history"] = history[-max_history:]


def health_report(state: dict, now: datetime) -> dict:
    """Public counters only. Absence of evidence is never a healthy snapshot."""
    heartbeat = state.get("last_heartbeat") or {}
    finished = heartbeat.get("finished_at")
    try:
        age = (now - datetime.fromisoformat(finished)).total_seconds()
        if age < 0:
            age = None
    except (TypeError, ValueError):
        age = None
    sources = {}
    fields = ("status", "fetched", "matched", "review", "excluded", "candidates",
              "alerted", "acknowledged", "cap_suppressed", "fetch_duration_seconds", "filter_reason_counts",
              "source_revision", "source_baseline_pending", "source_baseline_scan", "baseline_suppressed",
              "freshness_scan_complete")
    for name, row in heartbeat.get("per_adapter_breakdown", {}).items():
        sources[name] = {key: row.get(key) for key in fields}
        sources[name]["has_error"] = bool(row.get("error"))
    attempted, succeeded, failed = (heartbeat.get(key) for key in
                                    ('adapters_attempted', 'adapters_succeeded', 'adapters_failed'))
    valid_counts = (all(type(value) is int and value >= 0 for value in (attempted, succeeded, failed))
                    and attempted > 0 and succeeded + failed == attempted)
    if valid_counts and sources:
        statuses = [row.get('status') for row in sources.values()]
        valid_counts = (len(statuses) == attempted
                        and sum(status in ('ok', 'zero') for status in statuses) == succeeded
                        and sum(status == 'failed' for status in statuses) == failed)
    fetch_status = ('degraded' if failed else 'all_reported_successful') if valid_counts else 'unknown'
    return {
        "snapshot_finished_at": finished,
        "snapshot_age_seconds": age,
        "snapshot_stale": age is None or age > 2700,
        "scheduler_gap_detected": heartbeat.get("scheduler_gap_detected"),
        "gap_since_last_run_seconds": heartbeat.get("gap_since_last_run_seconds"),
        "alert_success_count": heartbeat.get("alert_success_count"),
        "alert_failure_count": heartbeat.get("alert_failure_count"),
        "complete_source_scans": heartbeat.get("complete_source_scans"),
        "sources_attempted": attempted if valid_counts else None,
        "sources_succeeded": succeeded if valid_counts else None,
        "sources_failed": failed if valid_counts else None,
        "source_fetch_status": fetch_status,
        "sources": sources,
        "interpretation": "An empty source response does not establish employer-wide availability. Missing counters are unknown. Measure scheduling intervals from hosted call records. Job acknowledgements count individual deliveries.",
    }


def render_health_markdown(report: dict) -> str:
    def cell(value):
        if value is None:
            return "unknown"
        return html.escape(str(value)).replace("|", "&#124;").replace("\n", " ").replace("\r", " ")[:200]
    lines = ["## Jobbie health snapshot", "",
             f"Finished: {cell(report['snapshot_finished_at'])}. Stale: {report['snapshot_stale']}.",
             f"Time since the prior completed heartbeat: {cell(report['gap_since_last_run_seconds'])} seconds.",
             f"Job sends acknowledged: {cell(report['alert_success_count'])}; failed: {cell(report['alert_failure_count'])}.", "",
             f"Last recorded source fetches: {cell(report['sources_succeeded'])} of {cell(report['sources_attempted'])} succeeded; {cell(report['sources_failed'])} failed; complete scans: {cell(report['complete_source_scans'])}.", "",
             "| Source | Scan | Fetched | Matched | Review | Excluded | Candidates | Sent | Seconds |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for name, row in report["sources"].items():
        lines.append("| " + " | ".join(cell(v) for v in [name, row.get('status'), *[row.get(k) for k in
            ('fetched', 'matched', 'review', 'excluded', 'candidates', 'alerted', 'fetch_duration_seconds')]]) + " |")
    lines.extend(["", report["interpretation"]])
    return "\n".join(lines)


def publish_operations(sender, ops, diag, companies, persist):
    """Group significant changes on full scans, retaining an uncertain send for reconciliation."""
    from src.notifier import DeliveryUncertain
    previous = ops.get("reported", [])
    conditions = []
    for name, info in sorted(diag["per_adapter_breakdown"].items()):
        if info["status"] == "failed":
            conditions.append(f"{name}: failed or partial scan")
        elif companies.get(name, {}).get("health", {}).get("alerted"):
            conditions.append(f"{name}: prolonged gap in nonempty results")
    heartbeat_gap = "Scanner start delayed"
    if diag["scheduler_gap_detected"]:
        conditions.append(heartbeat_gap)
    delivery_problem = "Job delivery requires attention"
    if diag["alert_failure_count"] or (delivery_problem in previous and not diag["alert_success_count"]):
        conditions.append(delivery_problem)
    if conditions == ops.get("pending") or (conditions == previous and "pending" not in ops):
        return
    # Persist intent first: loss of the response must not repeat an identical notice every scan.
    ops["pending"] = conditions
    persist()
    text = ("\n".join("Gap since last scanner heartbeat" if condition == heartbeat_gap else condition
                      for condition in conditions)
            if conditions else "The latest full scan has no outstanding reported conditions.")
    try:
        acknowledged = sender.send_operations("Jobbie operations update", text)
    except DeliveryUncertain:
        return
    if acknowledged:
        ops["reported"] = conditions
    ops.pop("pending")
    persist()
