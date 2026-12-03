"""Build and verify a private SQLite cutover image from a matching frozen pair."""
import argparse
from contextlib import closing
from hashlib import sha256
from itertools import zip_longest
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from src.application_cli import opportunities
from src.atomic_state_prototype import _SCHEMA_DDL
from src.catalogue import Catalogue, CatalogueError
from src.catalogue_checkpoint import file_sha, read_checkpoint, unseal
from src.remote_atomic_import import import_frozen_history, inspect_frozen_import
from src.turso_atomic_lab import TursoLabState
from src.turso_migration import _read_source


def _verify_catalogue(original, combined):
    schema = "SELECT type, name, sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"
    for kind, name, definition in original.execute(schema):
        if combined.execute("SELECT sql FROM sqlite_master WHERE type=? AND name=?", (kind, name)).fetchall() != [(definition,)]:
            raise CatalogueError("Archived schema changed")
        if kind == "table":
            ident = '"' + name.replace('"', '""') + '"'
            sql = f"SELECT rowid, * FROM {ident} ORDER BY rowid"
            if any(a != b for a, b in zip_longest(original.execute(sql), combined.execute(sql))):
                raise CatalogueError("Archived rows changed")


def stage(checkpoint, cipher, legacy, destination, key):
    import libsql

    cp = read_checkpoint(checkpoint)
    raw, expected = _read_source(legacy)
    if sha256(raw).hexdigest() != cp["legacy_file_sha256"]:
        raise CatalogueError("Catalogue and legacy ledger are from different checkpoints")
    destination = Path(destination).expanduser().absolute()
    if (os.path.lexists(destination) or destination.parent.stat().st_uid != os.geteuid()
            or destination.parent.stat().st_mode & 0o022
            or any((p / ".git").exists() for p in destination.parents)):
        raise ValueError("Choose a new image outside Git in an owner-controlled directory")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        original = Path(tmp) / "catalogue.sqlite"
        image = Path(tmp) / "combined.sqlite"
        unseal(cp, cipher, original, key)
        with Catalogue(original, readonly=True) as catalogue:
            stats = catalogue.stats()
            ids = {r[0] for r in catalogue.db.execute("SELECT DISTINCT json_extract(payload,'$.id') FROM snapshots")}
            with closing(sqlite3.connect(image)) as staged:
                catalogue.db.backup(staged)
        image.chmod(0o600)
        with closing(libsql.connect(database=str(image), isolation_level=None)) as db:
            for ddl in _SCHEMA_DDL:
                db.execute(ddl)
            # Only the local image and the frozen source supplied here have writers stopped.
            import_frozen_history(TursoLabState(db), legacy, writers_stopped=True, expected_source=raw)
        with closing(sqlite3.connect(image, isolation_level=None)) as check:
            if check.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise CatalogueError("Could not consolidate the staged journal")
            with closing(sqlite3.connect(original.as_uri() + "?mode=ro", uri=True)) as before:
                _verify_catalogue(before, check)
            if check.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or check.execute("PRAGMA foreign_key_check").fetchone():
                raise CatalogueError("Staged database failed integrity verification")
        with closing(libsql.connect(database=str(image), isolation_level=None)) as db:
            inspect_frozen_import(TursoLabState(db), legacy, writers_stopped=True)
        if file_sha(legacy) != cp["legacy_file_sha256"] or read_checkpoint(checkpoint) != cp:
            raise CatalogueError("Frozen input changed during verification")
        receipt = {"catalogue": stats, "catalogue_source_ids": len(ids),
                   "source_ids_absent_from_legacy_search": len(ids - opportunities(expected).keys()),
                   "alert_receipts": len(expected.get("alerted_urls", {})), "lock_retained": True,
                   "checkpoint_run": cp["run_id"], "legacy_sha256": cp["legacy_file_sha256"],
                   "image_sha256": file_sha(image), "image_bytes": image.stat().st_size}
        os.link(image, destination)
        return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", default="state/catalogue_shadow_checkpoint.json")
    parser.add_argument("--cipher", default="state/catalogue-shadow/sealed.bin")
    parser.add_argument("--legacy", default="state/seen_jobs.json")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    print(json.dumps(stage(args.checkpoint, args.cipher, args.legacy, args.output, os.environ["JOBBIE_CATALOGUE_KEY"])))
