"""Read archived source identities from a migrated ledger for owner commands."""


def has_archive(db):
    return db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_state'"
    ).fetchone() is not None


# Same latest source observation as Catalogue.query. Only transfer display fields.
_LATEST = """
    FROM jobs j
    JOIN source_state ss ON ss.rowid = (
        SELECT rowid FROM source_state WHERE job_id=j.job_id
        ORDER BY last_listing_at DESC, latest_observation_id DESC LIMIT 1
    )
    JOIN observations o ON o.id=ss.latest_observation_id
    JOIN snapshots s ON s.sha=o.snapshot_sha
"""
_COLUMNS = ("id", "company", "title", "location", "url", "source_platform", "source_posted_date")
_SELECT = "SELECT j.rowid, j.first_observed_at, j.last_observed_at, j.status, " + ", ".join(
    f"json_extract(s.payload, '$.{key}')" for key in _COLUMNS
)


def archive_rows(db, *, identity=None, args=None):
    """Page narrow projections; the SQLite and direct libSQL paths share this query."""
    conditions, params = [], []
    if identity is not None:
        conditions.append("json_extract(s.payload,'$.id')=?")
        params.append(identity)
    if args is not None:
        if args.fit:  # Archived observations have no current personal fit classification.
            return
        fields = {key: f"coalesce(json_extract(s.payload, '$.{key}'), '')"
                  for key in ("company", "title", "location")}
        searchable = " || ' ' || ".join(fields.values())
        filters = [(fields["company"], args.company), (fields["location"], args.location),
                   (fields["title"], args.role), (searchable, args.text.strip())]
        for expression, term in filters:
            if term and term.isascii():
                # SQLite's lower() handles ASCII. Leave other text to the same
                # Unicode casefold match used by the live search.
                conditions.append(f"(instr(lower({expression}), lower(?)) > 0 OR ({expression}) GLOB '*[^ -~]*')")
                params.append(term)
    last = 0
    where = " AND ".join(["j.rowid>?", *conditions])
    while True:
        rows = db.execute(_SELECT + _LATEST + " WHERE " + where + " ORDER BY j.rowid LIMIT 512",
                          (last, *params)).fetchall()
        for last, first, seen, status, *values in rows:
            record = dict(zip(_COLUMNS, values))
            record.update(first_seen=first, last_seen=seen, archive_status=status,
                          reasons=["Historical employer listing; current availability requires verification."])
            yield record.pop("id"), record
        if len(rows) < 512:
            break


def archived_job(db, identity):
    if not has_archive(db):
        return None
    found = None
    for _, entry in archive_rows(db, identity=identity):
        if found is not None and (entry["company"], entry["url"]) != (found["company"], found["url"]):
            raise ValueError("Archived source ID refers to multiple postings. Inspect catalogue history.")
        found = entry
    return found
