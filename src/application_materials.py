"""Prepare and validate local application materials without uploading personal files."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from src.private_files import _token_from_file
from src.screening_providers import _input_ok


def verified_resume(source, output=None):
    """Check an existing PDF or compile an owner-supplied template with its local assets."""
    source = Path(source).expanduser().resolve(strict=True)
    suffix = source.suffix.lower()
    if suffix not in {".tex", ".pdf"} or not source.is_file():
        raise ValueError("Choose a LaTeX source or an existing PDF.")
    if bool(output) != (suffix == ".tex"):
        raise ValueError("Provide --resume-output only when rendering a LaTeX source.")
    dest = Path(output).expanduser().absolute() if output else source
    if output and (dest.suffix.lower() != ".pdf" or dest.exists()):
        raise ValueError("Choose a new PDF output path.")
    if output and dest.parent.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("Choose a private output folder outside the Jobbie checkout.")
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(dir=dest.parent if output else None) as directory:
        pdf = source
        if output:
            subprocess.run(["tectonic", "--untrusted", "--outdir", directory, str(source)],
                           cwd=source.parent, check=True, capture_output=True, timeout=120)
            pdf = Path(directory) / source.with_suffix(".pdf").name
        info = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, check=True, timeout=15,
                              env={**os.environ, "LC_ALL": "C"})
        pages = re.search(rb"^Pages:\s+(\d+)\s*$", info.stdout, re.MULTILINE)
        if pages is None or int(pages[1]) != 1:
            raise ValueError("The résumé must render to exactly one page.")
        text = subprocess.run(["pdftotext", "-enc", "UTF-8", str(pdf), "-"],
                              capture_output=True, check=True, timeout=15).stdout.decode("utf-8")
        if not any(word.isalpha() for word in text.split()):
            raise ValueError("The PDF has no extractable words.")
        if hashlib.sha256(source.read_bytes()).hexdigest() != source_hash:
            raise ValueError("The résumé source changed during preparation.")
        pdf_hash = hashlib.sha256(pdf.read_bytes()).hexdigest()
        if output:
            pdf.chmod(0o600)
            os.link(pdf, dest)
    return {"source": str(source), "source_sha256": source_hash, "pdf": str(dest),
            "pdf_sha256": pdf_hash, "pages": 1, "extracted_words": len(text.split())}


def application_facts(path, opening):
    raw = _token_from_file(path)
    profile = json.loads(raw)
    evidence = {"title": opening["title"], "description": opening["description"]}
    if not profile or not _input_ok(evidence, profile):
        raise ValueError("The private profile must use supported factual fields.")
    return {"source": str(Path(path).resolve()), "facts": profile}
