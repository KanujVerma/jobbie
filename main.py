from __future__ import annotations
import argparse
import importlib
import logging
import os
import sys
import json
import time
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone

from src.config import load_config, validate_config
from src.storage import (
    StateCorruptionError,
    load_state,
    save_state,
    is_first_run,
    mark_first_run_complete,
    classify_jobs,
    mark_alerted,
    update_last_checked,
    prune_seen_jobs,
    is_url_alerted,
    record_alerted_url,
    record_review_job,
    remove_review_job,
    normalize_url,
)
from src.health import (
    update_health,
    HEALTH_STALE,
    HEALTH_RECOVERED,
    compute_run_diagnostics,
    record_run_heartbeat,
    health_report,
    render_health_markdown,
    publish_operations,
)
from contextlib import ExitStack, nullcontext

_LAZY_IMPORTS = {
    "add_catalogue_parser": ("src.catalogue_cli", "add_catalogue_parser"),
    "cmd_catalogue": ("src.catalogue_cli", "cmd_catalogue"),
    "add_shadow_parser": ("src.catalogue_operations", "add_shadow_parser"),
    "cmd_shadow": ("src.catalogue_operations", "cmd_shadow"),
    "canonical_job_url": ("src.job_identity", "canonical_job_url"),
    "load_dotenv": ("dotenv", "load_dotenv"),
    "ADAPTER_REGISTRY": ("src.adapters", "ADAPTER_REGISTRY"),
    "AtomicState": ("src.atomic_state_prototype", "AtomicState"),
    "browser_required": ("src.adapters", "browser_required"),
    "HTTPClient": ("src.http", "HTTPClient"),
    "recover_workday_probe_deadlines": ("src.http", "recover_workday_probe_deadlines"),
    "BrowserClient": ("src.browser", "BrowserClient"),
    "AlertRefreshUnavailable": ("src.notifier", "AlertRefreshUnavailable"),
    "Notifier": ("src.notifier", "Notifier"),
    "apply_filter_pipeline": ("src.filtering", "apply_filter_pipeline"),
    "apply_screening_prefilter": ("src.filtering", "apply_screening_prefilter"),
    "source_review_reason": ("src.eligibility", "source_review_reason"),
    "run_loop": ("src.scheduler", "run_loop"),
    "apply_source_baseline": ("src.source_migration", "apply_source_baseline"),
    "validate_source_revision": ("src.source_migration", "validate_source_revision"),
    "observe_scan": ("src.freshness", "observe_scan"),
    "assess_freshness": ("src.freshness", "assess_freshness"),
    "source_key": ("src.freshness", "source_key"),
    "collect_feeds": ("src.public_feeds", "collect_feeds"),
    "confirm_lead": ("src.public_feeds", "confirm_lead"),
    "build_official_index": ("src.public_feeds", "build_official_index"),
    "ShadowBridge": ("src.catalogue_shadow", "ShadowBridge"),
}


def __getattr__(name: str):
    target = _LAZY_IMPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def _resolve(name: str):
    if name in globals():
        return globals()[name]
    return __getattr__(name)

_SOURCE_REVIEW_PREFIX = "source eligibility: needs_review: "

_FIXED_ADAPTER_HOSTS = {
    "greenhouse": "boards-api.greenhouse.io",
    "ashby": "api.ashbyhq.com",
    "lever": "api.lever.co",
    "smartrecruiters": "api.smartrecruiters.com",
    "amazon_jobs": "www.amazon.jobs",
    "apple_jobs": "jobs.apple.com",
    "microsoft_research": "www.microsoft.com",
}


def _safe_url_host(raw: object) -> str | None:
    from urllib.parse import urlsplit

    if not isinstance(raw, str) or not raw:
        return None
    try:
        host = urlsplit(raw).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def _company_host_key(company_cfg: dict) -> str:
    adapter_key = company_cfg.get("adapter") or ""
    config = company_cfg.get("config") or {}
    if adapter_key == "recruitee":
        slug = config.get("board_slug")
        if isinstance(slug, str) and slug:
            return f"{slug.lower()}.recruitee.com"
    if adapter_key == "oracle_careers":
        return _safe_url_host(config.get("base_url")) or "eeho.fa.us2.oraclecloud.com"
    if adapter_key == "amazon_jobs":
        return _safe_url_host(config.get("base_url")) or _FIXED_ADAPTER_HOSTS["amazon_jobs"]
    if adapter_key == "apple_jobs":
        return _safe_url_host(config.get("search_url")) or _FIXED_ADAPTER_HOSTS["apple_jobs"]
    if adapter_key in _FIXED_ADAPTER_HOSTS:
        return _FIXED_ADAPTER_HOSTS[adapter_key]
    for field in ("base_url", "url", "board_url", "feed_url", "careers_url"):
        host = _safe_url_host(config.get(field))
        if host:
            return host
    return f"{adapter_key}:{company_cfg.get('name', '')}"


def _fetch_company_source(company_cfg: dict, adapter_cls, http, *, browser=None, screening=None):
    cname = company_cfg["name"]
    adapter = adapter_cls(cname, company_cfg.get("config", {}), http, browser=browser)
    if screening is not None and getattr(adapter, 'defer_screening_details', None) is False:
        adapter.defer_screening_details = True
    fetched = []
    observation_times = {}
    fetch_error: str | None = None
    fetch_status = None
    adapter_succeeded = False
    fetch_start = time.monotonic()
    scan_started_at = datetime.now(timezone.utc)
    try:
        for job in adapter.fetch():
            fetched.append(job)
            url = _resolve("canonical_job_url")(job.url)
            if url:
                observation_times.setdefault(url, datetime.now(timezone.utc))
        adapter_succeeded = True
    except Exception as e:
        fetch_error = str(e)
        response = getattr(e, 'response', None)
        fetch_status = getattr(response, 'status_code', None)
        if fetch_status is None:
            import re
            match = re.fullmatch(r'public board (?:returned )?HTTP (401|403)', fetch_error)
            fetch_status = int(match.group(1)) if match else None
        logging.getLogger(__name__).error(f"{cname}: fetch failed: {e}", exc_info=True)
    query_errors = getattr(adapter, "fetch_errors", [])
    if isinstance(query_errors, list) and query_errors:
        adapter_succeeded = False
        fetch_error = ", ".join(query_errors)
    fetch_duration = round(time.monotonic() - fetch_start, 2)
    return {
        "adapter": adapter,
        "fetched": fetched,
        "observation_times": observation_times,
        "adapter_succeeded": adapter_succeeded,
        "fetch_error": fetch_error,
        "fetch_status": fetch_status,
        "fetch_duration": fetch_duration,
        "scan_started_at": scan_started_at,
    }


def _parse_workers(args) -> int:
    raw_workers = getattr(args, "workers", 1)
    requested_workers = 1 if raw_workers is None or hasattr(raw_workers, "_mock_name") else raw_workers
    if isinstance(requested_workers, bool) or not isinstance(requested_workers, int) or requested_workers < 1:
        raise ValueError("workers must be a positive integer")
    return requested_workers


class _ScanResources(ExitStack):
    def __init__(self, defer_termination):
        super().__init__()
        self.defer_termination = defer_termination

    def __exit__(self, *exception):
        with self.defer_termination():
            return super().__exit__(*exception)


def _register_database_close(resources, db):
    """Close once without masking an in-flight interruption or driver error."""
    from src.database_state import StateOutcomeUnknown
    from src.turso_migration import _is_control_signal
    def close(_type, original, _traceback):
        try:
            db.close()
        except BaseException as error:
            if original is not None:
                if _is_control_signal(error) and not _is_control_signal(original):
                    raise
                return False
            if _is_control_signal(error):
                raise
            raise StateOutcomeUnknown('database close outcome unknown') from None
        return False
    resources.push(close)


def _register_database_release(resources, database):
    """Retain an uncertain lock outcome without replacing cancellation."""
    from src.database_state import StateOutcomeUnknown
    from src.turso_migration import _is_control_signal
    def release(_type, original, _traceback):
        if database.unknown or database.token is None:
            return False
        try:
            database.release()
        except BaseException as error:
            database.unknown = True
            logging.getLogger(__name__).error('Database release outcome unknown; reconcile before restart')
            if original is not None:
                if _is_control_signal(error) and not _is_control_signal(original):
                    raise
                return False
            if _is_control_signal(error):
                raise
            raise StateOutcomeUnknown('database release outcome unknown') from None
        return False
    resources.push(release)


def _local_database(args, resources):
    """Select an explicitly configured ledger."""
    path = vars(args).get('database_sqlite')
    atomic_path = vars(args).get('database_atomic_sqlite')
    remote_url = vars(args).get('database_turso_url')
    token_file = vars(args).get('database_token_file')
    if sum((path is not None, atomic_path is not None, remote_url is not None)) > 1:
        raise ValueError('select only one database')
    if token_file is not None and remote_url is None:
        raise ValueError('token file requires a Turso database')
    if path is None and atomic_path is None and remote_url is None:
        return None
    if vars(args).get('database_writers_stopped') is not True:
        raise ValueError('database selection requires independently stopped legacy writers')
    if remote_url is not None:
        from src.turso_runtime import open_turso_state
        from src.private_files import _token_from_file
        token = _token_from_file(token_file) if token_file else os.getenv('TURSO_AUTH_TOKEN', '')
        if not token:
            raise ValueError('Turso credential required')
        store = open_turso_state(remote_url, token)
        _register_database_close(resources, store.db)
        return store
    chosen = path if atomic_path is None else atomic_path
    if not chosen:
        raise ValueError('database path cannot be empty')
    import sqlite3
    from pathlib import Path
    uri = Path(chosen).resolve().as_uri() + '?mode=rw'
    db = sqlite3.connect(uri, uri=True, isolation_level=None if atomic_path is not None else '')
    _register_database_close(resources, db)
    if atomic_path is not None:
        store = _resolve("AtomicState")(db)
    else:
        from src.database_state import DatabaseState
        store = DatabaseState(db)
    store.load()  # Reject an uninitialized or corrupt ledger, never fall back.
    return store


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def cmd_validate_config(args) -> int:
    _resolve("load_dotenv")()
    try:
        config = load_config(args.config)
    except Exception as e:
        print(f"ERROR: Failed to load config: {e}")
        return 1

    errors = validate_config(config, _resolve("ADAPTER_REGISTRY"), dry_run=True)
    if errors:
        for err in errors:
            print(f"ERROR: {err}")
        return 1
    print("Config is valid.")
    return 0


def cmd_needs_browser(args) -> int:
    """Print `true` or `false` — does this config need Chromium installed?

    stdout is a machine-readable answer consumed by the CI workflow, so it stays
    exactly one lowercase word. Diagnostics go to stderr; a config that cannot be
    loaded exits non-zero rather than printing a guess, and the workflow treats
    that as `true` so a broken probe never silently guts a scrape.
    """
    _resolve("load_dotenv")()
    try:
        config = load_config(args.config)
    except Exception as e:
        print(f"ERROR: Failed to load config: {e}", file=sys.stderr)
        return 1

    print("true" if _resolve("browser_required")(config.companies, _resolve("ADAPTER_REGISTRY")) else "false")
    return 0


def cmd_test_discord(args) -> int:
    from src.database_state import StateOutcomeUnknown
    try:
        with ExitStack() as resources:
            result = _cmd_test_discord(args, resources)
        if result == 0:
            print('Discord test message sent successfully.')
        return result
    except StateOutcomeUnknown:
        print('ERROR: Database outcome unknown; reconcile before restart.', file=sys.stderr)
        return 1


def _cmd_test_discord(args, resources) -> int:
    _resolve("load_dotenv")()
    webhook_url = os.getenv("DISCORD_WEBHOOK_URL", "")
    if not webhook_url:
        print("ERROR: DISCORD_WEBHOOK_URL is not set.")
        return 1

    try:
        config = load_config(args.config)
        state_path = config.defaults.get("state_path", "state/seen_jobs.json")
        database = _local_database(args, resources)
        if database is None:
            state = load_state(state_path, raise_on_corrupt=True, persist_migration=False)
            persist = lambda: save_state(state, state_path)
        else:
            database.acquire()
            _register_database_release(resources, database)
            state, revision = database.load()
            def persist():
                nonlocal revision
                revision = database.save_safety(state, revision)
    except Exception as error:
        print(f"ERROR: Cannot safely load delivery state ({type(error).__name__}).")
        return 1
    notifier = _resolve("Notifier")(webhook_url)
    notifier.configure_rate_limit(state, persist)
    ok = notifier.send_summary(
        title="🧪 Job Alert Bot — Test",
        description="Webhook is working correctly. Bot is configured.",
    )
    if ok:
        return 0
    else:
        print("ERROR: Failed to send Discord test message.")
        return 1


def do_run(args, *, database=None, screening=None) -> int:
    from src.database_state import StateOutcomeUnknown
    try:
        return _run_with_resources(args, database=database, screening=screening)
    except StateOutcomeUnknown:
        logging.getLogger(__name__).error('Database outcome unknown; stopping run')
        return 1


def _run_with_resources(args, *, database=None, screening=None) -> int:
    _resolve("load_dotenv")()
    with _ScanResources(getattr(args, 'defer_termination', nullcontext)) as resources:
        if database is None:
            try:
                database = _local_database(args, resources)
            except Exception as error:
                logging.getLogger(__name__).error('Cannot select database (%s)', type(error).__name__)
                return 1
        if database is not None and screening is None and getattr(args, 'dry_run', False) is not True:
            from src.turso_atomic_lab import TursoLabState
            if isinstance(database, TursoLabState):
                try:
                    from src.screening_runtime import configured_screening
                    screening = configured_screening()
                except Exception as error:
                    logging.getLogger(__name__).error('Screening unavailable (%s); refusing a live Turso run', type(error).__name__)
                    return 1
        try:
            result = _do_run(args, resources, database=database, screening=screening)
        except Exception:
            if database is not None and database.unknown:
                logging.getLogger(__name__).error('Database outcome unknown; stopping run')
                return 1
            raise
        if database is not None and database.unknown:
            logging.getLogger(__name__).error('Database outcome unknown; stopping run')
            return 1
        return result


def _company_request_host(company_cfg: dict) -> str | None:
    cfg = company_cfg.get("config") or {}
    adapter = company_cfg.get("adapter")
    if adapter == "recruitee":
        slug = str(cfg.get("board_slug") or "").strip().lower()
        return f"{slug}.recruitee.com" if slug else None
    if adapter == "oracle_careers":
        return _safe_url_host(cfg.get("base_url")) or "eeho.fa.us2.oraclecloud.com"
    if adapter == "amazon_jobs":
        return _safe_url_host(cfg.get("base_url")) or _FIXED_ADAPTER_HOSTS["amazon_jobs"]
    if adapter == "apple_jobs":
        return _safe_url_host(cfg.get("search_url")) or _FIXED_ADAPTER_HOSTS["apple_jobs"]
    if adapter in _FIXED_ADAPTER_HOSTS:
        return _FIXED_ADAPTER_HOSTS[adapter]
    for field in ("base_url", "api_base_url", "url", "board_url", "feed_url", "careers_url"):
        host = _safe_url_host(cfg.get(field))
        if host:
            return host
    return None


def _next_enabled_company(
    companies: list[dict], index: int, adapter_registry: dict | None = None
) -> dict | None:
    registry = _resolve("ADAPTER_REGISTRY") if adapter_registry is None else adapter_registry
    for candidate in companies[index + 1:]:
        if not candidate.get("enabled", True):
            continue
        if candidate.get("adapter") not in registry:
            continue
        return candidate
    return None


def _do_run(args, resources, *, database=None, screening=None) -> int:
    logger = logging.getLogger(__name__)
    run_start = datetime.now(timezone.utc)

    try:
        config = load_config(args.config)
    except Exception as e:
        logger.error(f"Failed to load config: {e}")
        return 1

    try:
        for company in config.companies:
            _resolve("validate_source_revision")(company)
    except ValueError as error:
        logger.error("Invalid source revision: %s", error)
        return 1

    state_path = config.defaults.get("state_path", "state/seen_jobs.json")
    revision = None
    if database is not None:
        if database.token is None:
            _register_database_release(resources, database)
        try:
            with resources.defer_termination():
                database.acquire()
        except Exception as error:
            logger.error("Cannot acquire database writer (%s)", type(error).__name__)
            return 1

    def read_state(*, raw=False):
        nonlocal revision
        if database is None:
            if raw and os.path.exists(state_path):
                with open(state_path, encoding="utf-8") as source:
                    return json.load(source)
            return load_state(state_path, raise_on_corrupt=True,
                              persist_migration=not raw and not getattr(args, "dry_run", False))
        value, revision = database.load()
        if not raw:
            from src.storage import migrate_state
            migrate_state(value)
        return value

    def write_state(value):
        nonlocal revision
        if database is None:
            save_state(value, state_path)
        else:
            revision = database.save(value, revision)

    def write_safety():
        nonlocal revision
        if database is None:
            write_state(state)
        else:
            revision = database.save_safety(state, revision)

    try:
        state = read_state()
    except Exception as e:
        logger.error("Failed to load state (%s); aborting run", type(e).__name__)
        return 1

    shadow = _resolve("ShadowBridge")(config, state, run_start, dry_run=getattr(args, "dry_run", False))
    resources.callback(shadow.close)

    first_run = is_first_run(state)

    ttl_days = int(config.defaults.get("first_seen_ttl_days", 180))
    prune_seen_jobs(state, ttl_days, datetime.now(timezone.utc))

    # Initial imports are silent, including legacy first-run flags.
    notify = not first_run

    webhook_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    feedback_config, feedback = None, None
    discord_preferences_loaded = None
    if (database is not None and not getattr(args, "dry_run", False)
            and os.getenv("JOBBIE_DISCORD_FEEDBACK_READY") == "true"):
        from src.discord_feedback import FeedbackConfig, load_alert_preferences

        feedback_config = FeedbackConfig.from_environment()
        if feedback_config is not None:
            feedback = load_alert_preferences(database.db)
            if feedback is None:
                feedback_config = None
                if not webhook_url:
                    logger.error("Cannot initialize Discord app delivery and no webhook is configured")
                    return 1
    if database is not None and isinstance(getattr(screening, "profile", None), dict):
        from src.discord_feedback import AlertPreferences

        if feedback is not None:
            discord_preferences_loaded = len(feedback.directions)
        feedback = (feedback or AlertPreferences({})).with_target_roles(state.get("owner_actions"))
    notifier = _resolve("Notifier")(webhook_url) if webhook_url or feedback_config is not None else None
    if notifier is not None:
        notifier.configure_rate_limit(state, write_safety)
        if feedback_config is not None:
            notifier.configure_feedback(feedback_config)

    ops_url = os.getenv("DISCORD_OPS_WEBHOOK_URL", "").strip()
    ops_notifier = None
    if ops_url and not getattr(args, "dry_run", False):
        import re
        pattern = r"https://discord\.com/api/(?:v[0-9]+/)?webhooks/([0-9]+)/[A-Za-z0-9_-]+"
        ops_target = re.fullmatch(pattern, ops_url)
        job_target = re.match(pattern, webhook_url)
        if not ops_target or (job_target and job_target[1] == ops_target[1]):
            logger.error("Configure a distinct Discord webhook for operations notices")
        else:
            ops_notifier = _resolve("Notifier")(ops_url)
            ops_state = state.setdefault("discord_operations", {})
            ops_notifier.configure_rate_limit(ops_state, lambda: write_state(state))

    http = _resolve("HTTPClient")(
        user_agent=config.user_agent,
        timeout=15,
        max_retries=3,
    )
    def persist_provider_limits():
        if database is not None:
            write_safety()
            return
        if not getattr(args, "dry_run", False):
            write_state(state)
            return
        # A dry run does not commit observations or acknowledgements, but its
        # real network requests still need crash-safe provider rate protection.
        # Preserve the original representation when saving only safety fields.
        persisted = read_state(raw=True)
        for key in ("provider_rate_limit_until", "provider_requests_pending"):
            if key in state:
                persisted[key] = state[key]
            else:
                persisted.pop(key, None)
        write_state(persisted)
    recovered = _resolve("recover_workday_probe_deadlines")(state, config.companies, datetime.now(timezone.utc))
    if recovered:
        persist_provider_limits()
        logger.info('Scheduled conservative Workday recovery probes for %d hosts', recovered)
    http.configure_rate_limit(state, persist_provider_limits, public_listing_reads=True)

    stale_after_hours = float(config.defaults.get("adapter_stale_after_hours", 24))
    alert_count = 0
    alert_failures = 0
    any_company_succeeded = False
    companies_attempted = 0
    company_stats: dict[str, dict] = {}
    feed_leads, feed_reports = [], []
    feed_confirmations = set()
    feed_manifest = config.defaults.get("public_feeds_manifest")
    if feed_manifest:
        feed_state = state.get("feed_health", {})
        feed_leads, feed_reports = _resolve("collect_feeds")(feed_manifest, feed_state, http=http)
        if database is not None and database.unknown:
            logger.error('Database outcome unknown after feed collection; stopping run')
            return 1
        if isinstance(feed_state, dict) and feed_state:
            state["feed_health"] = feed_state
    shadow.leads(feed_leads)

    alerted_urls: set[str] = {
        canonical for key in state.get("alerted_urls", {})
        if (canonical := _resolve("canonical_job_url")(key)) is not None
    }

    # Add previously verified sources and consider one new feed candidate.
    # A candidate is persisted only after its first complete silent scan.
    from dataclasses import asdict
    from src.auto_discovery import (MAX_AUTO_SOURCES, SourceAccessUnresolved, SourceRateLimited, choose_candidate, monitor_key,
                                    register_completed_baseline, registered_monitors, revalidate_monitors,
                                    verify_ashby_candidate, verify_greenhouse_candidate, verify_lever_candidate)
    companies = list(config.companies)
    if screening is not None:
        registered = registered_monitors(state, companies)
        all_pending = registered_monitors(state, companies + registered, pending=True)
        all_dynamic = registered + all_pending
        try:
            verified_dynamic = revalidate_monitors(state, all_dynamic, run_start, lambda: write_state(state),
                allow_network=not getattr(args, 'dry_run', False))
        except Exception as error:
            logger.error('Cannot persist source revalidation (%s)', type(error).__name__)
            return 1
        companies += verified_dynamic
        pending_sources = [source for source in all_pending if source in verified_dynamic]
    else:
        all_dynamic, pending_sources, verified_dynamic = [], [], []
    new_source = None
    directory_enabled = config.defaults.get("rocketlist_discovery") is True
    portfolios_enabled = config.defaults.get("startup_portfolio_discovery") is True
    if (screening is not None and (feed_manifest or directory_enabled or portfolios_enabled)
            and len(all_dynamic) < MAX_AUTO_SOURCES
            and not getattr(args, 'dry_run', False) and not getattr(args, 'company', None)):
        rows = [asdict(lead) for lead in feed_leads]
        directory = []
        known_sources = list(config.companies) + all_dynamic
        candidate = choose_candidate(rows, known_sources, state, run_start)
        if candidate is None and (directory_enabled or portfolios_enabled):
            from src.startup_directory import refresh_directory, refresh_portfolios

            cache = state.setdefault("rocketlist_directory", {})
            if run_start.timestamp() >= cache.get("next_candidate", 0):
                if portfolios_enabled:
                    portfolio_cache = state.setdefault("startup_portfolios", {})
                    directory.extend(refresh_portfolios(portfolio_cache, http, run_start.timestamp(), lambda: write_state(state)))
                if directory_enabled:
                    refresh_directory(cache, http, run_start.timestamp(), lambda: write_state(state))
                    directory.extend(cache.get("boards", ()))
            candidate = choose_candidate([], known_sources, state, run_start, directory=directory)
        if candidate is not None:
            key = candidate['provider'] + ':' + candidate['board_id'].casefold()
            from_directory = candidate in directory
            if from_directory:
                cache["next_candidate"] = run_start.timestamp() + 86400
            state.setdefault('auto_source_attempts', {})[key] = run_start.timestamp()
            try:
                # A crash or rate limit must not cause repeated discovery reads.
                write_state(state)
                verify = {'ashby': verify_ashby_candidate, 'lever': verify_lever_candidate,
                          'greenhouse': verify_greenhouse_candidate}[candidate['provider']]
                new_source = verify(candidate)
            except SourceAccessUnresolved:
                state['auto_source_attempts'][key] = 'blocked'
                write_state(state)
                logger.warning('Automatic source verification paused for unresolved access')
            except SourceRateLimited as error:
                import math
                delay = (error.retry_after if type(error.retry_after) in (int, float)
                         and math.isfinite(error.retry_after) and error.retry_after >= 0 else 0)
                state['auto_source_attempts'][key] = run_start.timestamp() + max(0, delay - 86400)
                write_state(state)
                logger.warning('Automatic source verification stopped by a rate limit')
            except Exception as error:
                logger.error('Cannot persist automatic discovery state (%s)', type(error).__name__)
                return 1
            if new_source is not None:
                pending = state.setdefault('auto_source_pending', {})
                if not isinstance(pending, dict) or len(pending) >= 100:
                    logger.error('Invalid or full automatic source queue')
                    return 1
                pending[key] = new_source
                if from_directory:
                    origin = {"source": candidate["source_ids"][0]}
                    if origin["source"] == "rocketlist":
                        origin = {"source": cache["attribution"], "digest": cache["digest"]}
                    state.setdefault("auto_source_origins", {})[key] = origin
                stamps = state.setdefault('auto_source_verified_at', {})
                if not isinstance(stamps, dict):
                    logger.error('Invalid automatic source verification state')
                    return 1
                stamps[monitor_key(new_source)] = run_start.timestamp()
                try:
                    write_state(state)
                except Exception as error:
                    logger.error('Cannot persist verified source (%s)', type(error).__name__)
                    return 1
                pending_sources.append(new_source)
                companies.append(new_source)

    # Determine which companies to process
    if getattr(args, "company", None):
        companies = [c for c in companies if c.get("name") == args.company]

    delay_range = config.defaults.get("request_delay_seconds", [2, 4])
    min_delay = float(delay_range[0]) if isinstance(delay_range, list) else 2.0
    max_delay = float(delay_range[1]) if isinstance(delay_range, (list, tuple)) and len(delay_range) > 1 else 4.0

    requested_workers = _parse_workers(args)
    browser_needed = _resolve("browser_required")
    adapter_registry = _resolve("ADAPTER_REGISTRY")
    browser = _resolve("BrowserClient")() if browser_needed(companies, adapter_registry) else None
    prefetched: dict[int, dict] = {}
    eligible_groups: dict[str, list[tuple[int, dict]]] = {}

    if hasattr(http, "reset_host_pacing"):
        http.reset_host_pacing()

    try:
        for index, company_cfg in enumerate(companies):
            if not company_cfg.get("enabled", True):
                continue
            adapter_key = company_cfg.get("adapter")
            if adapter_key not in adapter_registry or browser_needed([company_cfg], adapter_registry):
                continue
            eligible_groups.setdefault(_company_host_key(company_cfg), []).append((index, company_cfg))
        eligible_count = sum(len(items) for items in eligible_groups.values())
        if (
            requested_workers > 1
            and eligible_count > 1
            and len(eligible_groups) > 1
            and database is None
            and hasattr(http, "_state_lock")
            and hasattr(http, "polite_delay_for_host")
        ):
            from concurrent.futures import ThreadPoolExecutor, as_completed

            def run_host_group(host_key: str, group: list[tuple[int, dict]]):
                group_results: dict[int, dict] = {}
                for pos, (idx, cfg) in enumerate(group):
                    adapter_cls = adapter_registry[cfg["adapter"]]
                    before = getattr(http, "thread_requests_started", 0)
                    group_results[idx] = _fetch_company_source(
                        cfg, adapter_cls, http, browser=None, screening=screening
                    )
                    after = getattr(http, "thread_requests_started", 0)
                    if pos + 1 < len(group) and after != before:
                        http.polite_delay_for_host(host_key, min_delay, max_delay)
                return group_results

            executor = ThreadPoolExecutor(max_workers=min(requested_workers, len(eligible_groups)))
            failed = False
            try:
                futures = [
                    executor.submit(run_host_group, host_key, group)
                    for host_key, group in eligible_groups.items()
                ]
                for future in as_completed(futures):
                    prefetched.update(future.result())
            except BaseException:
                failed = True
                raise
            finally:
                executor.shutdown(wait=True, cancel_futures=failed)

        for index, company_cfg in enumerate(companies):
            if database is not None and database.unknown:
                logger.error('Database outcome unknown; stopping run')
                return 1
            if not company_cfg.get("enabled", True):
                continue

            cname = company_cfg["name"]
            adapter_key = company_cfg.get("adapter")

            if adapter_key not in adapter_registry:
                logger.debug(f"Skipping {cname}: adapter '{adapter_key}' not registered")
                continue

            requests_before = http.requests_started
            was_prefetched = index in prefetched
            if was_prefetched:
                result = prefetched[index]
                adapter = result["adapter"]
                fetched = result["fetched"]
                observation_times = result["observation_times"]
                adapter_succeeded = result["adapter_succeeded"]
                fetch_error = result["fetch_error"]
                fetch_status = result["fetch_status"]
                fetch_duration = result["fetch_duration"]
                scan_started_at = result["scan_started_at"]
                companies_attempted += 1
            else:
                adapter_cls = adapter_registry[adapter_key]
                adapter = adapter_cls(cname, company_cfg.get("config", {}), http, browser=browser)
                if screening is not None and getattr(adapter, 'defer_screening_details', None) is False:
                    adapter.defer_screening_details = True

                fetched = []
                observation_times = {}
                companies_attempted += 1
                fetch_error = None
                fetch_status = None
                adapter_succeeded = False
                fetch_start = time.monotonic()
                scan_started_at = datetime.now(timezone.utc)
                try:
                    for job in adapter.fetch():
                        if database is not None and database.unknown:
                            logger.error('Database outcome unknown during source fetch; stopping run')
                            return 1
                        fetched.append(job)
                        url = _resolve("canonical_job_url")(job.url)
                        if url:
                            observation_times.setdefault(url, datetime.now(timezone.utc))
                    adapter_succeeded = True
                except Exception as e:
                    if database is not None and database.unknown:
                        logger.error('Database outcome unknown after source fetch; stopping run')
                        return 1
                    fetch_error = str(e)
                    response = getattr(e, 'response', None)
                    fetch_status = getattr(response, 'status_code', None)
                    if fetch_status is None:
                        import re
                        match = re.fullmatch(r'public board (?:returned )?HTTP (401|403)', fetch_error)
                        fetch_status = int(match.group(1)) if match else None
                    logger.error(f"{cname}: fetch failed: {e}", exc_info=True)
                if database is not None and database.unknown:
                    logger.error('Database outcome unknown after source fetch; stopping run')
                    return 1

                query_errors = getattr(adapter, "fetch_errors", [])
                if isinstance(query_errors, list) and query_errors:
                    adapter_succeeded = False
                    fetch_error = ", ".join(query_errors)
            if (company_cfg in verified_dynamic + pending_sources and
                    (fetch_status in (401, 403) or fetch_error in ('HTTP 401', 'HTTP 403'))):
                key = monitor_key(company_cfg)
                state.setdefault('auto_source_verified_at', {}).pop(key, None)
                state.setdefault('auto_source_recheck_after', {})[key] = 'blocked'
                try:
                    write_state(state)
                except Exception as error:
                    logger.error('Cannot persist source access refusal (%s)', type(error).__name__)
                    return 1
            any_company_succeeded = any_company_succeeded or adapter_succeeded
            if not was_prefetched:
                fetch_duration = round(time.monotonic() - fetch_start, 2)
            freshness_scan_complete = adapter_succeeded and getattr(adapter, 'complete_scan_evidence', False) is True
            source_snapshot = _resolve("source_key")(company_cfg)
            _resolve("observe_scan")(state, source_snapshot, fetched, scan_started_at,
                         datetime.now(timezone.utc), complete=freshness_scan_complete,
                         observation_times=observation_times, successful=adapter_succeeded)
            shadow.observe(company_cfg, fetched, adapter_succeeded)
            if feed_leads:
                official_index = _resolve("build_official_index")(fetched, company_cfg)
                for lead in feed_leads:
                    confirmation = _resolve("confirm_lead")(lead, official_index, company_cfg)
                    if confirmation is not None:
                        feed_confirmations.add((confirmation.source_id, confirmation.lead_id))
                        shadow.confirm(lead, company_cfg, confirmation)

            # Adapter health. Keyed on pre-filter count.
            company_state = state["companies"].setdefault(
                cname, {"last_checked_at": None, "seen_jobs": {}}
            )
            if not adapter_succeeded:
                company_state["last_error"] = fetch_error
                company_state["last_error_at"] = datetime.now(timezone.utc).isoformat()
            else:
                company_state.pop("last_error", None)
                company_state.pop("last_error_at", None)

            verdict = update_health(
                company_state, len(fetched), datetime.now(timezone.utc), stale_after_hours,
                fetch_succeeded=adapter_succeeded,
            )
            if verdict and webhook_url and not ops_url and not getattr(args, "dry_run", False):
                if verdict == HEALTH_STALE:
                    sent = notifier.send_summary(
                        title="⚠️ Source needs attention",
                        description=(
                            f"**{cname}** has no complete nonempty scan for over "
                            f"{stale_after_hours:.0f}h. Latest scan: "
                            f"{'failed or partial' if not adapter_succeeded else 'empty response'}. "
                            "Inspect Actions health report and the official careers page. "
                            "This does not establish that the employer has no openings."
                        ),
                    )
                    if not sent:
                        company_state["health"]["alerted"] = False
                elif verdict == HEALTH_RECOVERED:
                    notifier.send_summary(
                        title="✅ Adapter recovered",
                        description=f"**{cname}** is returning postings again.",
                    )

            # Apply filter pipeline
            # Preserve the original monitors' transition behavior. Newly
            # discovered sources must first establish a complete snapshot.
            baseline_complete = (adapter_succeeded if company_cfg.get('cohort') == 'original_2026_11_04'
                                 else freshness_scan_complete)
            source_baseline_pending = _resolve("apply_source_baseline")(
                fetched, cname, company_cfg, state, datetime.now(timezone.utc),
                fetch_succeeded=baseline_complete,
            )
            if company_cfg in pending_sources and register_completed_baseline(state, company_cfg, complete=baseline_complete):
                state['auto_source_pending'].pop(monitor_key(company_cfg), None)
            source_config = company_cfg.get("config", {})
            # Date filtering belongs at delivery; keep older eligible jobs available
            # for manual discovery and do not treat approximate dates as instants.
            discovery_filters = dict(config.filters, freshness_hours=0)
            is_network = bool(company_cfg.get("network_priority", False))
            cohort = str(company_cfg.get("cohort", "discovered"))
            referral_status = str(company_cfg.get("referral_status", "unconfirmed" if is_network else "unavailable"))

            matched = []
            pending_detail_review = set()
            review_count = 0
            excluded_count = 0
            filter_reasons = {}
            reason_counts = Counter()
            loop_now = datetime.now(timezone.utc)
            for job in fetched:
                source_reason = _resolve("source_review_reason")(job)
                if source_reason:
                    filtered_job, reasons = None, [_SOURCE_REVIEW_PREFIX + source_reason]
                elif screening is not None:
                    filtered_job, reasons = _resolve("apply_screening_prefilter")(job, discovery_filters)
                else:
                    filtered_job, reasons = _resolve("apply_filter_pipeline")(job, discovery_filters, source_config)
                if filtered_job is not None:
                    filtered_job = replace(
                        filtered_job,
                        network_priority=is_network,
                        cohort=cohort,
                        referral_status=referral_status,
                    )
                    matched.append(filtered_job)
                    prior_review = state.get("review_queue", {}).get(job.id, {})
                    if job.description_complete is not True and any(
                        reason.startswith(_SOURCE_REVIEW_PREFIX) for reason in prior_review.get("reasons", ())
                    ):
                        # A board summary cannot clear a hold from employer detail.
                        pending_detail_review.add(job.id)
                    elif adapter_succeeded:
                        remove_review_job(state, job.id)
                else:
                    # Check why filtered_job was None
                    is_needs_review = any("needs_review" in r for r in reasons)
                    is_excluded = any("excluded" in r for r in reasons) or any("location: dropped" in r for r in reasons)

                    if not is_needs_review and not is_excluded and any("freshness: stale" in r for r in reasons):
                        # Dropped at Step 0 purely for freshness. Evaluate location & eligibility to check if review is needed
                        from src.filtering import filter_location
                        loc_res = filter_location(job, config.filters)
                        if not loc_res.passes:
                            is_excluded = True
                            reasons.append(f"location: {loc_res.reason}")
                        else:
                            from src.eligibility import classify_eligibility
                            verdict = classify_eligibility(job, config.filters)
                            if verdict.status == "needs_review":
                                is_needs_review = True
                                reasons.append(f"eligibility: {verdict.status}: {', '.join(verdict.reasons)}")
                            elif verdict.status == "excluded":
                                is_excluded = True
                                reasons.append(f"eligibility: {verdict.status}: {', '.join(verdict.reasons)}")

                    if is_needs_review:
                        review_count += 1
                        review_job = replace(
                            job,
                            network_priority=is_network,
                            cohort=cohort,
                            referral_status=referral_status,
                        )
                        record_review_job(state, review_job, reasons, loop_now)
                    else:
                        excluded_count += 1
                        if is_excluded:
                            remove_review_job(state, job.id)
                filter_reasons[job.id] = reasons
                reason_counts.update(reasons)

            # Record per-company stats for health reporting
            company_stats[cname] = {
                "status": "failed" if not adapter_succeeded else ("zero" if len(fetched) == 0 else "ok"),
                "error": fetch_error,
                "fetched": len(fetched),
                "matched": len(matched),
                "excluded": excluded_count,
                "fetch_duration_seconds": fetch_duration,
                "freshness_scan_complete": freshness_scan_complete,
                "filter_reason_counts": dict(reason_counts),
                "source_revision": company_cfg.get("source_revision"),
                "source_baseline_scan": source_baseline_pending,
                "source_baseline_pending": bool(company_cfg.get("source_revision")) and (
                    company_state.get("source_revision") != company_cfg.get("source_revision")
                ),
                "baseline_suppressed": sum(
                    bool(company_state.get("seen_jobs", {}).get(jid, {}).get("baseline_suppressed"))
                    for jid in {job.id for job in fetched}
                ),
            }

            # Classify against first_seen state for individual alerts
            freshness_hours = 24.0
            now = loop_now
            projection = shadow.project(company_cfg, fetched, matched, state, freshness_hours, now)
            alert_candidates = classify_jobs(
                matched, cname, state, freshness_hours, now,
                verbose=getattr(args, "verbose", False),
            )
            shadow.compare(company_cfg, matched, alert_candidates, projection, state)

            for job in matched:
                if job.id in pending_detail_review:
                    continue
                if not adapter_succeeded:
                    record_review_job(state, job, ["source: partial scan; retained for manual discovery"], loop_now)
                elif not _resolve("assess_freshness")(state, job, datetime.now(timezone.utc)).fresh:
                    record_review_job(state, job, ["freshness: retained for manual discovery"], loop_now)

            actually_alerted: list = []
            alerted = 0

            for job in alert_candidates:
                delivery_outcome = "skipped"
                evidence = _resolve("assess_freshness")(state, job, datetime.now(timezone.utc))
                if notify and adapter_succeeded and not getattr(args, "dry_run", False) and evidence.fresh:
                    url_key = _resolve("canonical_job_url")(job.url)
                    already_alerted = bool(
                        url_key and (url_key in alerted_urls or is_url_alerted(job.url, state))
                    )
                    indexed_alert = (
                        database.identity(normalize_url(job.url))
                        if database and url_key and not (already_alerted and isinstance(database, _resolve("AtomicState")))
                        else None
                    )
                    if url_key and (indexed_alert is not None or already_alerted):
                        actually_alerted.append(job)
                        delivery_outcome = "dedup"
                    elif url_key in state.get("delivery_attempts", {}):
                        logger.warning("%s: delivery outcome unknown; reconciliation required before retry", cname)
                    else:
                        pending_review = job.id in pending_detail_review
                        if pending_review and screening is None:
                            shadow.delivery(company_cfg, job, "skipped", now)
                            continue
                        if screening is not None:
                            if notifier is None:
                                if not pending_review:
                                    record_review_job(state, job, ["screening: delivery unavailable"], loop_now)
                                shadow.delivery(company_cfg, job, "skipped", now)
                                continue
                            enrich = getattr(adapter, 'enrich_for_screening', None)
                            if callable(enrich):
                                detailed_job = enrich(job)
                                if detailed_job is None:
                                    company_stats[cname]['screening_detail_failures'] = (
                                        company_stats[cname].get('screening_detail_failures', 0) + 1)
                                    if not pending_review:
                                        record_review_job(state, job, ["screening: employer detail unavailable"], loop_now)
                                    shadow.delivery(company_cfg, job, "skipped", now)
                                    continue
                                job = detailed_job
                                source_reason = _resolve("source_review_reason")(job)
                                if source_reason:
                                    record_review_job(state, job, [_SOURCE_REVIEW_PREFIX + source_reason], loop_now)
                                    review_count += 1
                                    shadow.delivery(company_cfg, job, "skipped", now)
                                    continue
                            if pending_review:
                                if job.description_complete is not True:
                                    shadow.delivery(company_cfg, job, "skipped", now)
                                    continue
                                remove_review_job(state, job.id)
                            if callable(enrich) and not _resolve("assess_freshness")(state, job, datetime.now(timezone.utc)).fresh:
                                record_review_job(state, job, ["freshness: retained for manual discovery"], loop_now)
                                shadow.delivery(company_cfg, job, "skipped", now)
                                continue
                            decision = screening.evaluate(job, state, lambda: write_state(state))
                            # Model latency must never extend the freshness window.
                            evidence = _resolve("assess_freshness")(state, job, datetime.now(timezone.utc))
                            if not evidence.fresh:
                                record_review_job(state, job, ["freshness: retained for manual discovery"], loop_now)
                                shadow.delivery(company_cfg, job, "skipped", now)
                                continue
                            send_alert, miss = decision.route == "alert", None
                            if feedback is not None:
                                from src.application_cli import preference_matches

                                matches = preference_matches(state, {
                                    "company": job.company, "title": job.title, "location": job.location,
                                    "screening_role": decision.role_category,
                                })
                                preference = next((matches[field] for field in ("title", "company", "location", "role")
                                                   if field in matches), None)
                                send_alert, miss = feedback.adjust(job, decision, screening.profile, preference=preference)
                            if not send_alert:
                                if miss is not None and freshness_scan_complete:
                                    from src.discord_feedback import retain_soft_miss

                                    retain_soft_miss(state, job, miss, source_snapshot, loop_now)
                                else:
                                    record_review_job(state, job, ["screening: retained for manual discovery"], loop_now)
                                shadow.delivery(company_cfg, job, "skipped", now)
                                continue
                            job = replace(job, screening_role=decision.role_category,
                                          screening_fit=decision.profile_fit)
                        sent = False
                        uncertain = False
                        if notifier is not None:
                            # Persist the intent before the side effect. If the
                            # process stops after POST, the next run must not
                            # silently retry an unacknowledged delivery.
                            attempts = state.setdefault("delivery_attempts", {})
                            attempts[url_key] = {"status": "uncertain", "created_at": datetime.now(timezone.utc).isoformat()}
                            try:
                                write_state(state)
                            except Exception as exc:
                                logger.error("Cannot persist delivery intent (%s); refusing to send", type(exc).__name__)
                                return 1
                            try:
                                guard = lambda: adapter_succeeded and _resolve("assess_freshness")(state, job, datetime.now(timezone.utc)).fresh
                                from src.company_intelligence import cached_research
                                notes = cached_research(state, job.company, job.id)
                                options = {"research": notes} if notes else {}
                                sent = notifier.send_job_alert(job, guard=guard, freshness=evidence, **options)
                            except Exception as exc:
                                uncertain = True
                                logger.warning("%s: delivery outcome unknown (%s); reconciliation required", cname, type(exc).__name__)
                        if sent:
                            delivery_outcome = "ack"
                            if url_key:
                                alerted_urls.add(url_key)
                                record_alerted_url(job.url, cname, job.id, state, datetime.now(timezone.utc))
                                if database is not None:
                                    from src.discord_feedback import _work_type

                                    state["alerted_urls"][normalize_url(job.url)].update(
                                        title=job.title, location=job.location, screening_role=job.screening_role,
                                        screening_fit=job.screening_fit, source_posted_date=job.source_posted_date,
                                        source_platform=job.source_platform, work_type=_work_type(job))
                                    receipt = getattr(notifier, "last_alert_receipt", None)
                                    if isinstance(receipt, dict):
                                        state["alerted_urls"][normalize_url(job.url)]["discord_receipt"] = receipt
                            mark_alerted([job], cname, state)
                            state.get("delivery_attempts", {}).pop(url_key, None)
                            alert_count += 1
                            alerted += 1
                            actually_alerted.append(job)
                        else:
                            if not uncertain:
                                state.get("delivery_attempts", {}).pop(url_key, None)
                                delivery_outcome = "failed"
                            alert_failures += 1
                        if notifier is not None:
                            try:
                                write_state(state)
                            except Exception as exc:
                                logger.error("Cannot persist delivery result (%s); stopping", type(exc).__name__)
                                return 1
                shadow.delivery(company_cfg, job, delivery_outcome, now)

            # Persist first_seen state (always) and alert status (only when not dry-run)
            mark_alerted(actually_alerted, cname, state)
            update_last_checked(cname, state, now)
            company_stats[cname].update({
                "candidates": len(alert_candidates),
                "review": review_count,
                "alerted": alerted,
                "acknowledged": len(actually_alerted),
            })
            logger.info(
                "%s: status=%s fetched=%d matched=%d review=%d excluded=%d candidates=%d alerted=%d duration=%.2fs",
                cname, company_stats[cname]["status"], len(fetched), len(matched),
                review_count, excluded_count, len(alert_candidates), alerted, fetch_duration,
            )

            if getattr(args, "verbose", False):
                if config.filters.get("mode") == "new_grad_full_time":
                    print(
                        f"{cname}: fetched={len(fetched)} matched={len(matched)} "
                        f"review={review_count} excluded={excluded_count} "
                        f"candidates={len(alert_candidates)} alerted={alerted}"
                    )
                else:
                    print(
                        f"{cname}: fetched={len(fetched)} matched={len(matched)} "
                        f"candidates={len(alert_candidates)} alerted={alerted}"
                    )

            touched_hosts = http.drain_request_hosts() if hasattr(http, "drain_request_hosts") else set()
            if not was_prefetched:
                next_company = _next_enabled_company(companies, index, adapter_registry)
                if next_company is not None:
                    next_host = _company_request_host(next_company)
                    if browser_needed([company_cfg], adapter_registry) and browser_needed([next_company], adapter_registry):
                        http.polite_delay(min_delay, max_delay)
                    elif next_host is not None:
                        delay_fn = getattr(http, "delay_needed_for_host", None)
                        remaining = delay_fn(next_host, min_delay, max_delay) if callable(delay_fn) else None
                        if isinstance(remaining, (int, float)) and not isinstance(remaining, bool):
                            if remaining > 0:
                                http.polite_delay(remaining, remaining)
                            elif (
                                http.requests_started != requests_before
                                and next_host in touched_hosts
                                and next_host not in getattr(http, "_host_last_request", {})
                            ):
                                http.polite_delay(min_delay, max_delay)
                        elif http.requests_started != requests_before and next_host in touched_hosts:
                            http.polite_delay(min_delay, max_delay)

    finally:
        if hasattr(http, "close_worker_sessions"):
            http.close_worker_sessions()
        if browser is not None:
            browser.close()

    # Summary mode: send one embed (legacy first run)
    # Historical jobs are retained for manual discovery, never sent as a backfill.
    summary_ack_count = set()

    if first_run and any_company_succeeded:
        mark_first_run_complete(state)

    # Compute diagnostics and record heartbeat
    run_finish = datetime.now(timezone.utc)
    shadow_report = shadow.finish(state, run_finish, summary_ack_count)
    cadence_min = int(config.defaults.get("schedule_minutes", 15))
    diag = compute_run_diagnostics(
        state, run_start, run_finish, cadence_min, company_stats, alert_count, alert_failure_count=alert_failures
    )
    if discord_preferences_loaded is not None:
        diag["discord_preferences_loaded"] = discord_preferences_loaded
    record_run_heartbeat(state, diag)
    if shadow.requested:
        diag["catalogue_shadow"] = shadow_report
        if getattr(args, "verbose", False):
            print("Catalogue shadow: " + json.dumps(shadow_report, sort_keys=True))
    if feed_manifest:
        diag["optional_feeds"] = feed_reports
        diag["feed_lead_count"] = len(feed_leads)
        diag["feed_confirmed_count"] = len(feed_confirmations)
    gap_display = f"{diag['gap_since_last_run_seconds']}s" if diag['gap_since_last_run_seconds'] is not None else "initial"
    logger.info(
        "Run heartbeat: duration=%.2fs, gap_since_prior_finish=%s, heartbeat_gap=%s, adapters=%d/%d (zero=%d), matched=%d, review=%d, excluded=%d, alerted=%d",
        diag["duration_seconds"],
        gap_display,
        diag["scheduler_gap_detected"],
        diag["adapters_succeeded"],
        diag["adapters_attempted"],
        diag["adapters_zero_results"],
        diag["accepted_count"],
        diag["review_count"],
        diag["excluded_count"],
        diag["alert_success_count"],
    )
    if diag["scheduler_gap_detected"]:
        gap_mins = diag["gap_since_last_run_seconds"] / 60.0
        logger.warning(
            "Scanner heartbeat gap: %.1f minutes since the previous recorded finish (configured cadence %d min).",
            gap_mins, cadence_min,
        )

    if not getattr(args, "dry_run", False):
        try:
            write_state(state)
            shadow.legacy_saved(True)
        except Exception as e:
            shadow.legacy_saved(False)
            logger.error("Failed to save state (%s)", type(e).__name__)
            return 1

    if ops_notifier and not getattr(args, "company", None):
        publish_operations(ops_notifier, ops_state, diag, state["companies"], lambda: write_state(state))

    if database is not None and notifier is not None and not getattr(args, "dry_run", False):
        from src.automatic_research import enrich_delivered_alert
        enrich_delivered_alert(state, lambda: write_state(state), notifier, companies,
                               company_filter=getattr(args, "company", None))

    # Backstop against silent death.
    if not any_company_succeeded:
        if companies_attempted == 0:
            logger.error(
                "No companies were processed. Check the config and any --company filter."
            )
        else:
            logger.error(
                "All %d companies failed to fetch. Treating this run as failed.",
                companies_attempted,
            )
        return 1

    return 0


def cmd_run(args) -> int:
    return do_run(args)


def cmd_health(args, *, database=None) -> int:
    """Read an existing snapshot without polling employers or constructing a sender."""
    with ExitStack() as resources:
        return _cmd_health(args, resources, database)


def _cmd_health(args, resources, database):
    try:
        if database is None:
            database = _local_database(args, resources)
        if database is None:
            config = load_config(args.config)
            state = load_state(config.defaults.get("state_path", "state/seen_jobs.json"),
                               raise_on_corrupt=True, persist_migration=False)
        else:
            state, _ = database.load()
        report = health_report(state, datetime.now(timezone.utc))
    except Exception as error:
        print(f"ERROR: cannot read health snapshot ({type(error).__name__})", file=sys.stderr)
        return 1
    print(render_health_markdown(report) if args.format == "markdown" else json.dumps(report, indent=2))
    return 0


def cmd_database_import(args):
    """Import frozen history to an empty remote destination and retain its lock."""
    try:
        if vars(args).get('database_writers_stopped') is not True:
            raise ValueError('independently stopped writers required')
        from src.turso_migration import _read_source
        from src.turso_runtime import prepare_empty_turso_state, resume_empty_turso_preparation
        from src.remote_atomic_import import import_frozen_history
        from src.private_files import _token_from_file
        source_before, _ = _read_source(args.source)
        token_file = vars(args).get('database_token_file')
        token = _token_from_file(token_file) if token_file else os.getenv('TURSO_AUTH_TOKEN', '')
        if not token:
            raise ValueError('Turso credential required')
        with ExitStack() as resources:
            if vars(args).get('resume_empty_preparation') is True:
                database = resume_empty_turso_preparation(args.database_turso_url, token, writers_stopped=True)
            else:
                database = prepare_empty_turso_state(args.database_turso_url, token)
            _register_database_close(resources, database.db)
            import_frozen_history(database, args.source, writers_stopped=True, expected_source=source_before)
        print('History imported; writer lock retained for verification and guarded recovery.')
        return 0
    except Exception as error:
        print(f'ERROR: cannot import history ({type(error).__name__}); preserve destination.', file=sys.stderr)
        return 1


def cmd_database_recovery(args):
    """Inspect or release an exact stopped-writer checkpoint without state writes."""
    try:
        with ExitStack() as resources:
            database = _local_database(args, resources)
            if database is None:
                raise ValueError('database required')
            source = vars(args).get('source')
            if source is not None:
                from src.remote_atomic_import import inspect_frozen_import
                if any(vars(args).get(key) is not None for key in ('token', 'revision', 'digest')):
                    raise ValueError('source verification cannot use a supplied checkpoint')
                checkpoint = inspect_frozen_import(database, source, writers_stopped=args.database_writers_stopped)
                if args.apply:
                    database.recover_lock(**checkpoint, writers_stopped=args.database_writers_stopped)
                    message = 'History matches; lock released. Unresolved delivery outcomes remain blocked.'
                else:
                    message = 'History matches; writer lock retained.'
            elif args.apply:
                database.recover_lock(args.token, args.revision, args.digest, writers_stopped=args.database_writers_stopped)
                message = 'Lock released; unresolved delivery and request outcomes remain blocked.'
            else:
                message = json.dumps(database.recovery_checkpoint(), sort_keys=True)
        print(message)
        return 0
    except Exception as error:
        print(f'ERROR: cannot recover database lock ({type(error).__name__})', file=sys.stderr)
        return 1


def _intake_file(path: str, *, issue_text=False):
    """Read only a bounded local request/evidence document, never a URL."""
    try:
        if path == "-":
            payload = sys.stdin.buffer.read(1024 * 1024 + 1)
        else:
            with open(path, "rb") as source:
                payload = source.read(1024 * 1024 + 1)
        if len(payload) > 1024 * 1024:
            raise ValueError("intake document exceeds 1 MiB")
        value = payload.decode("utf-8")
        return value if issue_text else json.loads(value)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValueError("cannot read bounded UTF-8 intake document") from None


def cmd_company_request(args) -> int:
    from src.company_intake import normalize_request, parse_issue_request
    try:
        if args.issue_file:
            if any((args.careers_url, args.alias, args.role, args.location, args.priority, args.intent)):
                raise ValueError("issue-file cannot be combined with manual request fields")
            result = parse_issue_request(_intake_file(args.issue_file, issue_text=True))
        else:
            result = normalize_request({"schema_version": 1, "name": args.name,
                "careers_url": args.careers_url, "aliases": args.alias,
                "roles": args.role, "locations": args.location,
                "priority": args.priority or "normal", "intent": args.intent or "monitor"})
    except ValueError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def cmd_company_proposal(args) -> int:
    from src.company_intake import build_proposal
    try:
        request = _intake_file(args.request)
        evidence = _intake_file(args.evidence) if args.evidence else None
        config = load_config(args.config)
        result = build_proposal(request, config.companies, evidence, live_check=args.live_check)
    except (OSError, TypeError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def cmd_feed_check(args) -> int:
    """Explicit read-only feed inspection; configured OFF/rights gates still apply."""
    from dataclasses import asdict
    leads, reports = _resolve("collect_feeds")(args.manifest, {}, allow_network=args.allow_network)
    print(json.dumps({"sources": reports, "leads": [asdict(lead) for lead in leads]},
                     indent=2, default=lambda value: value.isoformat()))
    return 0


def cmd_feed_search(args, *, database=None) -> int:
    """Search retained unverified feed leads without contacting providers."""
    from src.public_feeds import CandidateAmbiguity, all_cached_leads_for_candidate, candidate_boards, load_manifest, propose_candidate, search_cached_leads
    try:
        with ExitStack() as resources:
            config=load_config(args.config)
            if database is None:
                database=_local_database(args,resources)
            if database is None:
                state=load_state(config.defaults.get('state_path','state/seen_jobs.json'),
                                 raise_on_corrupt=True,persist_migration=False)
            else:
                state,_=database.load()
            manifest=config.defaults.get('public_feeds_manifest','public-feeds.yaml')
            sources=load_manifest(manifest)
            if getattr(args, 'proposal_evidence', None):
                rows=all_cached_leads_for_candidate(state.get('feed_health',{}),sources)
            else:
                rows=search_cached_leads(state.get('feed_health',{}),args.text,sources,limit=args.limit)
        if getattr(args, 'proposal_evidence', None):
            if getattr(args, 'boards', False):
                raise ValueError('boards and proposal-evidence cannot be combined')
            evidence = _intake_file(args.proposal_evidence)
            output = propose_candidate(rows, config.companies, evidence, live_check=args.live_check)
        else:
            if getattr(args, 'live_check', False):
                raise ValueError('live-check requires proposal-evidence')
            output = candidate_boards(rows) if getattr(args, 'boards', False) else rows
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except CandidateAmbiguity:
        print('ERROR: candidate employer name is missing or ambiguous', file=sys.stderr)
        return 1
    except Exception as error:
        print(f'ERROR: cannot search retained leads ({type(error).__name__})',file=sys.stderr)
        return 1


def cmd_owner_action(args, *, database=None) -> int:
    from src.application_cli import annotate, ApplicationUnavailable, opportunities, prepare_application
    from src.company_intelligence import cached_research, save_research
    try:
        with ExitStack() as resources:
            if database is None:
                database = _local_database(args, resources)
            if database is None:
                print("Select a private Jobbie database for owner decisions.", file=sys.stderr)
                return 1
            if args.command != "research" or args.import_file or args.update_alert:
                database.acquire()
                _register_database_release(resources, database)
            state, revision = database.load()
            item = opportunities(state).get(args.id)
            if item is None:
                from src.catalogue_search import archived_job
                try:
                    item = archived_job(getattr(database, "db", None), args.id)
                except ValueError as error:
                    print(str(error), file=sys.stderr)
                    return 1
            if args.command == "research":
                if not item or not item.get("company"):
                    print("Unknown job ID.", file=sys.stderr)
                    return 1
                company = item["company"]
                if args.import_file:
                    if save_research(state, company, args.id, _intake_file(args.import_file)):
                        revision = database.save(state, revision)
                notes = cached_research(state, company, args.id)
                if args.import_file or args.update_alert:
                    ack = state.get("alerted_urls", {}).get(normalize_url(item.get("url")), {})
                    receipt = ack.get("discord_receipt") if ack.get("job_id") == args.id else None
                    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
                    app_config = None
                    if receipt and "application_id" in receipt:
                        from src.discord_feedback import FeedbackConfig

                        app_config = FeedbackConfig.from_environment()
                    if receipt and (webhook or app_config is not None):
                        def persist_safety():
                            nonlocal revision
                            revision = database.save_safety(state, revision)

                        sender = _resolve("Notifier")(webhook)
                        sender.configure_rate_limit(state, persist_safety)
                        if app_config is not None:
                            sender.configure_feedback(app_config)
                        before = receipt["research_fields"]
                        try:
                            updated = sender.refresh_alert(receipt, args.id, notes)
                        except _resolve("AlertRefreshUnavailable"):
                            updated = False
                        if not updated:
                            print("Research is saved; the original alert update was not confirmed.", file=sys.stderr)
                            return 1
                        if before != receipt["research_fields"]:
                            database.save(state, revision)
                    elif args.update_alert:
                        print("The original alert has no usable Discord configuration or message receipt.", file=sys.stderr)
                        return 1
                print(json.dumps(notes, indent=2))
                return 0
            if args.command == "apply" and not args.confirm_submitted:
                config = load_config(args.config)
                http = _resolve("HTTPClient")(config.user_agent, timeout=15, max_retries=0)
                resources.callback(http.session.close)

                def persist_safety():
                    nonlocal revision
                    revision = database.save_safety(state, revision)

                http.configure_rate_limit(state, persist_safety)
                fill_review = getattr(args, "fill_review", False)
                try:
                    prepared = prepare_application(state, args.id, config, http, _resolve("ADAPTER_REGISTRY"),
                                                   questions=fill_review or getattr(args, "questions", False),
                                                   retained=item)
                except ApplicationUnavailable as error:
                    print(str(error), file=sys.stderr)
                    return 1
                from functools import partial
                from src.application_answers import prepare_answers
                from src.application_materials import (
                    application_facts, model_answer_selection, model_resume_selection, verified_resume,
                )

                if fill_review:
                    from src.application_autofill import review_greenhouse

                    resources.close()
                    try:
                        review_greenhouse(prepared, application_facts(args.profile_file, prepared))
                    except ValueError as error:
                        print(str(error), file=sys.stderr)
                        return 1
                    return 0

                def run_model(select, *inputs):
                    model_state, model_revision = database.load()

                    def save_limits():
                        nonlocal model_revision
                        model_revision = database.save(model_state, model_revision)

                    return select(*inputs, state=model_state, persist=save_limits)

                resume_options = {}
                if getattr(args, "tailoring_model", False):
                    def rank_for_resume(opening, facts, limit):
                        try:
                            return run_model(model_resume_selection, opening, facts, limit)
                        finally:
                            resources.close()
                    resume_options["ranker"] = rank_for_resume

                try:
                    if getattr(args, "profile_file", None):
                        profile = application_facts(args.profile_file, prepared)
                        prepared["application_facts"] = {k: profile[k] for k in ("source", "facts")}
                        if "application_questions" in prepared:
                            draft = partial(run_model, model_answer_selection) if getattr(args, "answer_model", False) else None
                            questions = prepared["application_questions"]
                            try:
                                answers = prepare_answers(questions, profile, draft=draft)
                            except ValueError as error:
                                if draft is None:
                                    raise
                                prepared["answer_model_status"] = str(error)
                                answers = prepare_answers(questions, profile)
                            prepared["application_answers"] = answers
                    if not getattr(args, "tailoring_model", False):
                        resources.close()  # Finish database work before compiling private documents.
                    if getattr(args, "resume", None):
                        prepared["resume"] = verified_resume(
                            args.resume, args.resume_output, opening=prepared,
                            accomplishments=getattr(args, "resume_accomplishments", None),
                            tailor_original=getattr(args, "tailor_resume", False), **resume_options,
                        )
                except ValueError as error:
                    print(str(error), file=sys.stderr)
                    return 1
                print(json.dumps(prepared, ensure_ascii=True, indent=2))
                return 0
            try:
                preference = next(((direction, getattr(args, direction)) for direction in ("prefer", "avoid", "clear")
                                   if getattr(args, direction, None)), None)
                changed = annotate(state, args.command, args.id, getattr(args, "reason", None), preference=preference,
                                   verdict=getattr(args, "verdict", None), about_work=getattr(args, "about_work", False),
                                   item=item)
            except ValueError as error:
                print(str(error), file=sys.stderr)
                return 1
            if changed:
                database.save(state, revision)
        print("Saved." if changed else "Already recorded.")
        return 0
    except Exception as error:
        print(f"Could not record decision ({type(error).__name__}).", file=sys.stderr)
        return 1


def cmd_review_search(args, *, database=None) -> int:
    """Search held opportunities without contacting providers or modifying state."""
    try:
        from types import SimpleNamespace
        if not 1 <= args.limit <= 1000:
            raise ValueError('limit must be between 1 and 1000')
        with ExitStack() as resources:
            config = load_config(args.config)
            if database is None:
                database = _local_database(args, resources)
            if database is None:
                state = load_state(config.defaults.get('state_path', 'state/seen_jobs.json'),
                                   raise_on_corrupt=True, persist_migration=False)
            else:
                state, _ = database.load()
            from src.application_cli import opportunities, matches_search, preference_matches
            owner_search = getattr(args, 'command', None) == 'search'
            queue = opportunities(state) if owner_search else state.get('review_queue', {})
            if not isinstance(queue, dict):
                raise ValueError('invalid review queue')
            fields = ('company', 'title', 'location', 'url', 'source_platform', 'reasons', 'first_seen', 'last_seen')
            rows = []
            now = datetime.now(timezone.utc)
            items = queue.items()
            if owner_search and getattr(args, "include_archive", False):
                from itertools import chain
                from src.catalogue_search import archive_rows, has_archive
                db = getattr(database, "db", None)
                if not has_archive(db):
                    print("Select a migrated private database to include its job archive.", file=sys.stderr)
                    return 1
                archived = ((key, row) for key, row in archive_rows(db, args=args) if key not in queue)
                items = chain(items, archived)
            for identity, item in items:
                if not isinstance(identity, str) or not isinstance(item, dict):
                    continue
                action = state.get('owner_actions', {}).get(identity, {}) if owner_search else {}
                if owner_search and ((action.get('skipped') and not args.include_skipped)
                                     or not matches_search(item, args, state)):
                    continue
                searchable = ' '.join(item.get(key, '') if isinstance(item.get(key, ''), str) else ''
                                      for key in ('company', 'title', 'location'))
                if args.text.casefold().strip() not in searchable.casefold():
                    continue
                freshness = _resolve("assess_freshness")(state, SimpleNamespace(url=item.get('url')), now)
                if getattr(args, 'fresh_only', False) and not freshness.fresh:
                    continue
                rows.append({'id': identity, **{key: item.get(key) for key in fields},
                             'freshness_verified': freshness.fresh, 'freshness_basis': freshness.basis,
                             'freshness_expires_at': freshness.expires_at.isoformat() if freshness.expires_at else None})
                if owner_search:
                    if "archive_status" in item:
                        rows[-1]["archive_status"] = item["archive_status"]
                    matches = preference_matches(state, item)
                    rows[-1]["preference_matches"] = matches
                    rows[-1]["preference_score"] = sum(1 if value == "prefer" else -1 for value in matches.values())
                    rows[-1].update(skipped=bool(action.get('skipped')), feedback=action.get('feedback', []),
                                    submission_recorded_at=action.get('submission_recorded_at'),
                                    fit=item.get('screening_fit'), role=item.get('screening_role'),
                                    source_posted_date=item.get('source_posted_date'))
            rows.sort(key=lambda row: (row.get('preference_score', 0), row['last_seen'] if isinstance(row['last_seen'], str) else '', row['id']),
                      reverse=True)
        print(json.dumps(rows[:args.limit], ensure_ascii=False, indent=2))
        return 0
    except Exception as error:
        print(f'ERROR: cannot search review queue ({type(error).__name__})', file=sys.stderr)
        return 1


def cmd_daemon(args) -> int:
    _parse_workers(args)
    _resolve("load_dotenv")()
    try:
        config = load_config(args.config)
    except Exception as e:
        logging.getLogger(__name__).error(f"Failed to load config: {e}")
        return 1

    try:
        with ExitStack() as resources:
            _local_database(args, resources)
    except Exception as error:
        logging.getLogger(__name__).error('Cannot select database (%s)', type(error).__name__)
        return 1

    interval = config.defaults.get("schedule_minutes", 15)

    def run_fn():
        do_run(args)

    _resolve("run_loop")(run_fn, interval_minutes=interval)
    return 0  # unreachable


def main():
    parser = argparse.ArgumentParser(
        prog="job-alert",
        description="Monitor career sites for job postings and alert via Discord.",
    )
    parser.add_argument(
        "--config",
        default="companies.yaml",
        help="Path to companies YAML config (default: companies.yaml)",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # validate-config
    subparsers.add_parser("validate-config", help="Validate the YAML config")
    health_parser = subparsers.add_parser("health", help="Read existing source/delivery health; no network or writes")
    health_parser.add_argument("--format", choices=("json", "markdown"), default="json")
    request_parser = subparsers.add_parser("company-request", help="Create a portable owner company request; no network or writes")
    request_source = request_parser.add_mutually_exclusive_group(required=True)
    request_source.add_argument("--name")
    request_source.add_argument("--issue-file", help="Saved company issue form Markdown, or - for stdin")
    request_parser.add_argument("--careers-url")
    request_parser.add_argument("--alias", action="append", default=[])
    request_parser.add_argument("--role", action="append", default=[])
    request_parser.add_argument("--location", action="append", default=[])
    request_parser.add_argument("--priority", choices=("normal", "high", "low"))
    request_parser.add_argument("--intent", choices=("monitor", "startup-research"))
    proposal_parser = subparsers.add_parser("company-proposal", help="Verify supplied evidence and print an OFF proposal; never activates")
    proposal_parser.add_argument("--request", required=True, help="Portable request JSON file, or - for stdin")
    proposal_parser.add_argument("--evidence", help="Manually source-verified evidence JSON file")
    proposal_parser.add_argument("--live-check", action="store_true", help="Read the fixed public ATS endpoint after supplied permission/ownership checks")
    feed_parser = subparsers.add_parser("feed-check", help="Inspect optional leads; disabled-source and rights checks apply")
    feed_parser.add_argument("--manifest", default="public-feeds.yaml")
    feed_parser.add_argument("--allow-network", action="store_true")
    feed_search_parser = subparsers.add_parser("feed-search", help="Search retained, unverified feed leads")
    feed_search_parser.add_argument("--text", default="")
    feed_search_parser.add_argument("--limit", type=int, default=100)
    feed_search_parser.add_argument("--boards", action="store_true", help="Group unverified employer board candidates")
    feed_search_parser.add_argument("--proposal-evidence", help="Independently reviewed source evidence JSON; never activates")
    feed_search_parser.add_argument("--live-check", action="store_true", help="Read the fixed ATS API after evidence and rights checks")
    review_search_parser = subparsers.add_parser('review-search', help='Search locally held opportunities')
    review_search_parser.add_argument('--text', default='')
    review_search_parser.add_argument('--limit', type=int, default=100)
    review_search_parser.add_argument('--fresh-only', action='store_true', help='Only show jobs with verified 24-hour freshness')
    from datetime import date
    search_parser = subparsers.add_parser("search", help="Search retained jobs and private feedback")
    search_parser.add_argument("text", nargs="?", default="")
    for field in ("company", "role", "location", "fit"):
        search_parser.add_argument("--" + field)
    search_parser.add_argument("--posted-since", type=date.fromisoformat, metavar="YYYY-MM-DD")
    search_parser.add_argument("--include-archive", action="store_true",
                               help="Include historical employer listings from the migrated catalogue")
    search_parser.add_argument("--include-skipped", action="store_true")
    search_parser.add_argument("--fresh-only", action="store_true")
    search_parser.add_argument("--limit", type=int, default=100)
    skip_parser = subparsers.add_parser("skip", help="Hide a retained job from your search results")
    feedback_parser = subparsers.add_parser("feedback", help="Save private feedback for a retained job")
    apply_parser = subparsers.add_parser("apply", help="Verify an employer posting before applying")
    apply_parser.add_argument("--confirm-submitted", action="store_true",
                              help="Record that you already submitted this application")
    apply_parser.add_argument("--resume", help="Existing private résumé PDF or LaTeX source")
    apply_parser.add_argument("--resume-output", help="New private PDF path for a LaTeX source")
    tailoring_mode = apply_parser.add_mutually_exclusive_group()
    tailoring_mode.add_argument("--tailor-resume", action="store_true",
                                help="Prioritize original LaTeX bullets within their existing job or project")
    tailoring_mode.add_argument("--resume-accomplishments",
                                help="Owner-only JSON of approved accomplishments for LaTeX tailoring")
    apply_parser.add_argument("--tailoring-model", action="store_true",
                              help="Send approved accomplishments to the configured GPT-6.2 Sol API for ranking")
    apply_parser.add_argument("--questions", action="store_true", help="Read supported public application questions")
    apply_parser.add_argument("--fill-review", action="store_true",
                              help="Review and fill known empty fields in a local Greenhouse guest window")
    apply_parser.add_argument("--answer-model", action="store_true",
                              help="Use verified GPT-6.2 Sol to select approved statements for open questions")
    apply_parser.add_argument("--profile-file", help="Owner-only verified profile for application facts")
    research_parser = subparsers.add_parser("research", help="View or update sourced company and interview notes")
    research_parser.add_argument("--update-alert", action="store_true", help="Refresh the original private job alert")
    research_parser.add_argument("--import-file", help="Local JSON of verified public-source research")
    for owner_parser in (skip_parser, feedback_parser, apply_parser, research_parser):
        owner_parser.add_argument("id")
    feedback_parser.add_argument("reason", nargs="?")
    feedback_parser.add_argument("--verdict", choices=("apply", "pass", "unsure"), help="Record how you feel about this posting")
    feedback_parser.add_argument("--about-work", action="store_true", help="The reason is about the work itself")
    from src.application_cli import PREFERENCE_FIELDS
    preferences = feedback_parser.add_mutually_exclusive_group()
    for direction, description in (("prefer", "Move matching jobs up"), ("avoid", "Move matching jobs down"),
                                   ("clear", "Remove an earlier preference")):
        preferences.add_argument("--" + direction, choices=PREFERENCE_FIELDS,
                                 help=description + " in search for this job's selected attribute")
    _resolve("add_catalogue_parser")(subparsers)
    _resolve("add_shadow_parser")(subparsers)

    # needs-browser
    subparsers.add_parser(
        "needs-browser",
        help="Print true/false: does any enabled company require a browser?",
    )

    # test-discord
    discord_parser = subparsers.add_parser("test-discord", help="Send a test Discord webhook message")

    # run
    run_parser = subparsers.add_parser("run", help="Run one scrape cycle")
    run_parser.add_argument("--company", help="Only process this company by name")
    run_parser.add_argument("--dry-run", action="store_true", help="Don't send alerts or save observations; provider safety state is saved")
    run_parser.add_argument("--workers", type=int, default=1, help="Maximum concurrent host workers for HTTP fetches (1 for sequential)")
    run_parser.add_argument("--verbose", action="store_true", help="Verbose output")
    run_parser.add_argument(
        "--firehose-first-run",
        action="store_true",
        help="On first run, notify all found jobs",
    )
    run_parser.add_argument(
        "--summary-first-run",
        action="store_true",
        help="On first run, send one summary embed",
    )
    run_parser.add_argument(
        "--rerun-backfill",
        action="store_true",
        help="Force re-running the 7-day migration backfill summary without resetting seen state",
    )

    # daemon
    daemon_parser = subparsers.add_parser("daemon", help="Run continuously on schedule")
    daemon_parser.add_argument("--company", help="Only process this company by name")
    daemon_parser.add_argument("--dry-run", action="store_true")
    daemon_parser.add_argument("--workers", type=int, default=1, help="Maximum concurrent host workers for HTTP fetches (1 for sequential)")
    daemon_parser.add_argument("--verbose", action="store_true")
    # These flags only take effect on the first run cycle; subsequent cycles ignore them.
    daemon_parser.add_argument(
        "--firehose-first-run",
        action="store_true",
        help="On first run, notify all found jobs",
    )
    daemon_parser.add_argument(
        "--summary-first-run",
        action="store_true",
        help="On first run, send one summary embed",
    )
    daemon_parser.add_argument(
        "--rerun-backfill",
        action="store_true",
        help="Force re-running the 7-day migration backfill summary without resetting seen state",
    )

    import_parser = subparsers.add_parser('database-import', help='Import frozen history into an empty Turso database')
    import_parser.add_argument('--source', required=True)
    import_parser.add_argument('--database-turso-url', required=True)
    import_parser.add_argument('--database-token-file')
    import_parser.add_argument('--database-writers-stopped', action='store_true')
    import_parser.add_argument('--resume-empty-preparation', action='store_true',
                               help='Resume an exact empty schema prefix after independent inspection')

    recovery_parser = subparsers.add_parser('database-recovery', help='Inspect or release a stopped database writer lock')
    recovery_parser.add_argument('--apply', action='store_true')
    recovery_parser.add_argument('--token')
    recovery_parser.add_argument('--revision', type=int)
    recovery_parser.add_argument('--digest')
    recovery_parser.add_argument('--source', help='Compare an imported ledger to its frozen source before recovery')
    for selected in (run_parser, daemon_parser, health_parser, discord_parser, recovery_parser, feed_search_parser, review_search_parser,
                     search_parser, skip_parser, feedback_parser, apply_parser, research_parser):
        database_options = selected.add_mutually_exclusive_group()
        database_options.add_argument('--database-sqlite', help='Existing local experimental SQLite ledger')
        database_options.add_argument('--database-atomic-sqlite', help='Existing local atomic SQLite prototype ledger')
        database_options.add_argument('--database-turso-url', help='Explicit existing Turso ledger URL')
        selected.add_argument('--database-token-file', help='Owner-only Turso credential file; otherwise TURSO_AUTH_TOKEN')
        selected.add_argument('--database-writers-stopped', action='store_true',
                              help='Attest all legacy and previous database writers are stopped')

    args = parser.parse_args()
    if args.command == "apply":
        if args.confirm_submitted and any((args.resume, args.profile_file, args.resume_output,
                                           args.resume_accomplishments, args.tailor_resume,
                                           args.tailoring_model, args.questions, args.fill_review)):
            parser.error("Prepare documents separately from confirming submission.")
        if args.fill_review and (not args.profile_file or args.resume or args.answer_model):
            parser.error("--fill-review requires --profile-file. Prepare résumés and model answers separately.")
        if args.answer_model and not (args.profile_file and args.questions):
            parser.error("--answer-model requires --questions and --profile-file.")
        if args.resume_output and not args.resume:
            parser.error("--resume-output requires --resume.")
        if (args.resume_accomplishments or args.tailor_resume) and not args.resume_output:
            parser.error("Tailoring requires a LaTeX source and --resume-output.")
        if args.tailoring_model and not (args.resume_accomplishments or args.tailor_resume):
            parser.error("--tailoring-model requires --tailor-resume or --resume-accomplishments.")
    setup_logging(verbose=getattr(args, "verbose", False))

    if args.command == "validate-config":
        sys.exit(cmd_validate_config(args))
    elif args.command == "needs-browser":
        sys.exit(cmd_needs_browser(args))
    elif args.command == "test-discord":
        sys.exit(cmd_test_discord(args))
    elif args.command == "health":
        sys.exit(cmd_health(args))
    elif args.command == 'database-recovery':
        sys.exit(cmd_database_recovery(args))
    elif args.command == 'database-import':
        sys.exit(cmd_database_import(args))
    elif args.command == "company-request":
        sys.exit(cmd_company_request(args))
    elif args.command == "company-proposal":
        sys.exit(cmd_company_proposal(args))
    elif args.command == "feed-check":
        sys.exit(cmd_feed_check(args))
    elif args.command == "feed-search":
        sys.exit(cmd_feed_search(args))
    elif args.command in ('skip', 'feedback', 'apply', 'research'):
        sys.exit(cmd_owner_action(args))
    elif args.command in ('search', 'review-search'):
        sys.exit(cmd_review_search(args))
    elif args.command == "catalogue":
        sys.exit(_resolve("cmd_catalogue")(args))
    elif args.command == "catalogue-shadow":
        sys.exit(_resolve("cmd_shadow")(args))
    elif args.command == "run":
        sys.exit(cmd_run(args))
    elif args.command == "daemon":
        sys.exit(cmd_daemon(args))


if __name__ == "__main__":
    main()
