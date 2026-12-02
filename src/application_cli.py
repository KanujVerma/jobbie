"""Owner-facing views of retained jobs and private application decisions."""
from datetime import date

from src.job_identity import canonical_job_url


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


def annotate(state, command, identity, reason=None):
    item = opportunities(state).get(identity)
    if item is None:
        raise ValueError("Unknown job ID. Use jobbie search to find a retained opportunity.")
    if command == "feedback":
        reason = reason.strip()
        if not reason or len(reason) > 2000:
            raise ValueError("Feedback must contain between 1 and 2,000 characters.")
    actions = state.setdefault("owner_actions", {})
    if identity not in actions:
        keep = ("company", "title", "location", "url", "source_platform", "last_seen",
                "screening_role", "screening_fit", "source_posted_date")
        actions[identity] = {"opportunity": {key: item[key] for key in keep if key in item}}
    action = actions[identity]
    if command == "skip":
        if action.get("skipped"):
            return False
        action["skipped"] = True
    elif command == "feedback":
        feedback = action.setdefault("feedback", [])
        if reason in feedback:
            return False
        feedback.append(reason)
    else:
        raise ValueError("Unknown owner action")
    return True
