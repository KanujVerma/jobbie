"""Owner-facing views of retained jobs and private application decisions."""
from datetime import date, datetime, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

from src.adapters.public_board import PublicBoardError, public_https_url, validate_public_board_config
from src.auto_discovery import registered_monitors, revalidate_monitors
from src.job_identity import canonical_job_url
from src.company_intelligence import cached_research


def opportunities(state):
    rows = {}
    for url, ack in state.get("alerted_urls", {}).items():
        identity = ack.get("job_id")
        if identity:
            rows[identity] = {**ack, "url": url, "last_seen": ack.get("alerted_at")}
    for identity, item in state.get("review_queue", {}).items():
        rows[identity] = {**rows.get(identity, {}), **item}
    for identity, action in state.get("owner_actions", {}).items():
        rows.setdefault(identity, action["opportunity"])
    return rows


def matches_search(item, args, state):
    for field, term in (("company", args.company), ("location", args.location),
                        ("screening_fit", args.fit)):
        if term and term.casefold() not in (item.get(field) or "").casefold():
            return False
    if args.role and not any(args.role.casefold() in (item.get(field) or "").casefold()
                             for field in ("title", "screening_role")):
        return False
    if args.posted_since:
        key = canonical_job_url(item.get("url"))
        evidence = state.get("freshness_evidence", {}).get("jobs", {}).get(key, {})
        published = item.get("source_posted_date") or (evidence.get("published_at") or "")[:10]
        try:
            return date.fromisoformat(published) >= args.posted_since
        except (TypeError, ValueError):
            return False
    return True


class ApplicationUnavailable(ValueError):
    """The requested listing could not be verified with the official source."""


def _application_hosts(source):
    platform, cfg = source["adapter"], source["config"]
    if platform in {"greenhouse", "ashby"}:
        return validate_public_board_config(platform, cfg).allowed_job_hosts
    if platform in {"workday", "eightfold_pcsx", "oracle_careers"}:
        origin = cfg.get("careers_url") if platform == "oracle_careers" else cfg.get("base_url")
        return {urlsplit(origin or "").hostname}
    return {
        "lever": {"jobs.lever.co", "jobs.eu.lever.co"},
        "smartrecruiters": {"jobs.smartrecruiters.com"},
        "amazon_jobs": {"www.amazon.jobs", "amazon.jobs"},
        "apple_jobs": {"jobs.apple.com"},
        "microsoft_research": {"www.microsoft.com", "apply.careers.microsoft.com"},
    }.get(platform, set())


def prepare_application(state, identity, config, http, adapters, *, questions=False, retained=None):
    if retained is None:
        retained = opportunities(state).get(identity)
    if not retained:
        raise ApplicationUnavailable("Unknown job ID. Use jobbie search to find an opportunity.")
    static = config.companies
    dynamic = registered_monitors(state, static)
    # The scanner owns network revalidation of discovered boards.
    verified = revalidate_monitors(state, dynamic, datetime.now(timezone.utc), lambda: None,
                                   allow_network=False)
    sources = [s for s in [*static, *verified]
               if s.get("enabled", True) and s["name"] == retained.get("company")]
    if len(sources) != 1:
        raise ApplicationUnavailable("This employer has no unique, active verified source.")
    source = sources[0]
    cls = adapters.get(source["adapter"])
    hosts = _application_hosts(source)
    old_url = public_https_url(retained.get("url"), hosts)
    if not old_url or cls is None or cls.requires_browser:
        raise ApplicationUnavailable("Automatic verification is unavailable for this listing.")
    adapter = cls(source["name"], source["config"], http)
    if hasattr(adapter, "defer_screening_details"):
        adapter.defer_screening_details = True
    expected = canonical_job_url(old_url)
    for job in adapter.fetch():
        url = public_https_url(job.url, hosts)
        if job.id == identity and url and expected and canonical_job_url(url) == expected:
            enrich = getattr(adapter, "enrich_for_screening", None)
            if job.description_complete is not True and callable(enrich):
                detailed = enrich(job)
                if detailed is not None:
                    detail_url = public_https_url(detailed.url, hosts)
                    if (detailed.id != identity or detailed.company != job.company or not detail_url
                            or canonical_job_url(detail_url) != expected):
                        raise ApplicationUnavailable("The employer detail does not match the verified posting.")
                    job = detailed
            packet = {"id": identity, "title": job.title, "company": job.company, "location": job.location,
                    "application_url": url, "verified_at": datetime.now(timezone.utc).isoformat(),
                    "employment_type": job.employment_type, "salary": job.salary,
                    "research": cached_research(state, job.company, identity),
                    "description": job.raw_text, "description_complete": job.description_complete,
                    "submission_recorded_at": state.get("owner_actions", {}).get(identity, {}).get("submission_recorded_at")}
            if job.equity:
                packet["equity"] = job.equity
            if job.description_complete is not True:
                packet["description_status"] = "Only a listing summary was available. Review the employer posting for full qualifications."
            host = urlsplit(url).hostname
            if source["adapter"] == "ashby" and host == "jobs.ashbyhq.com":
                packet["autofill"] = ("On the Application tab, use Autofill from resume if offered. "
                                      "Upload the verified PDF, then review the parsed fields and "
                                      "answer any remaining employer questions before submitting.")
            elif source["adapter"] == "greenhouse" and host in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
                packet["autofill"] = ("If the form offers Autofill my application, use your existing "
                                      "MyGreenhouse profile and review its saved resume and answers. "
                                      "You can also complete the employer form directly.")
            if questions:
                lookup = getattr(adapter, "application_questions", None)
                if lookup is None:
                    packet["question_status"] = "Review the application form at the verified link."
                else:
                    try:
                        packet["application_questions"] = lookup(job)
                    except PublicBoardError:
                        packet["question_status"] = "Questions could not be verified. Review the employer form."
            return packet
    raise ApplicationUnavailable("The employer source did not confirm this exact posting. Availability is unknown.")


PREFERENCE_FIELDS = {"company": "company", "location": "location", "role": "screening_role", "title": "title"}


def _preference_value(item, field):
    value = item.get(PREFERENCE_FIELDS[field])
    return " ".join(value.casefold().split()) if isinstance(value, str) else ""


def preference_matches(state, item):
    matches = {}
    for field, values in state.get("search_preferences", {}).items():
        if field in PREFERENCE_FIELDS:
            direction = values.get(_preference_value(item, field))
            if direction in {"prefer", "avoid"}:
                matches[field] = direction
    return matches


def annotate(state, command, identity, reason=None, *, preference=None, verdict=None, about_work=False, item=None):
    if item is None:
        item = opportunities(state).get(identity)
    if item is None:
        raise ValueError("Unknown job ID. Use jobbie search to find a retained opportunity.")
    if command == "feedback":
        reason = (reason or "").strip()
        if len(reason) > 2000 or (not reason and not verdict):
            raise ValueError("Give a verdict or feedback of up to 2,000 characters.")
    if verdict or about_work:
        if command != "feedback" or verdict not in {"apply", "pass", "unsure"} or (about_work and not reason):
            raise ValueError("Work feedback needs a posting verdict and a reason about the work.")
    changed_preference = False
    if preference:
        direction, field = preference
        if command != "feedback" or direction not in {"prefer", "avoid", "clear"} or field not in PREFERENCE_FIELDS:
            raise ValueError("Invalid search preference.")
        value = _preference_value(item, field)
        if not value or (field == "role" and value == "unknown"):
            raise ValueError(f"This job has no known {field} to use for ranking.")
        values = state.setdefault("search_preferences", {}).setdefault(field, {})
        if direction == "clear":
            changed_preference = values.pop(value, None) is not None
        elif values.get(value) != direction:
            values[value] = direction
            changed_preference = True
    actions = state.setdefault("owner_actions", {})
    if identity not in actions:
        keep = ("company", "title", "location", "url", "source_platform", "last_seen",
                "screening_role", "screening_fit", "source_posted_date", "archive_status")
        actions[identity] = {"opportunity": {key: item[key] for key in keep if key in item}}
    action = actions[identity]
    if command == "skip":
        if action.get("skipped"):
            return False
        action["skipped"] = True
    elif command == "feedback":
        feedback = action.setdefault("feedback", [])
        changed = changed_preference
        if verdict:
            from src.discord_feedback import _work_type

            work = item.get("work_type") or _work_type(SimpleNamespace(
                title=item.get("title") or "", raw_text=item.get("raw_text") or item.get("description") or "",
            ))
            signal = {"verdict": verdict, "work": work if verdict == "apply" or about_work else None}
            if action.get("fit_feedback") != signal:
                action["fit_feedback"] = signal
                changed = True
        if reason and reason not in feedback:
            feedback.append(reason)
            changed = True
        return changed
    elif command == "apply":
        if action.get("submission_recorded_at"):
            return False
        action["submission_recorded_at"] = datetime.now(timezone.utc).isoformat()
    else:
        raise ValueError("Unknown owner action")
    return True
