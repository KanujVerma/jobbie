"""Prepare and validate local application materials."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unicodedata

from src.private_files import _token_from_file
from src.screening_providers import REASONING_MODEL, _input_ok
from src.turso_migration import _unique_pairs


_MARKER = re.compile(r"(?m)^[ \t]*% JOBBIE_ACCOMPLISHMENTS[ \t]*\r?$")
_MAX_SELECTED = 4
_COMMON_WORDS = frozenset({
    "and", "are", "for", "from", "have", "into", "our", "that", "the", "their", "this", "was", "will", "with", "you", "your",
})
_TEX_ESCAPES = str.maketrans({
    "\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "$": r"\$", "&": r"\&",
    "%": r"\%", "#": r"\#", "_": r"\_", "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
})


def _tool(args, description, *, timeout=15, cwd=None, env=None):
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                              check=True, timeout=timeout, cwd=cwd, env=env).stdout
    except (OSError, subprocess.SubprocessError):
        # Compiler and PDF parser output can contain private résumé text and paths.
        raise ValueError(description) from None


def _resume_words(text):
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())


def _pdf_text(pdf, *, generated=False, required_text=()):
    env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"}
    info = _tool(["pdfinfo", pdf], "Could not inspect the PDF. Check the file and install Poppler.", env=env)
    pages = re.search(rb"^Pages:\s+(\d+)\s*$", info, re.MULTILINE)
    if pages is None or int(pages[1]) != 1:
        raise ValueError("The résumé must render to exactly one page.")
    text = _tool(["pdftotext", "-enc", "UTF-8", pdf, "-"],
                 "Could not extract text. Check the PDF and install Poppler.", env=env).decode("utf-8")
    if generated:
        words = _resume_words(text)
        readable = [word for word in words if word.isalpha() and len(word) > 1]
        if len(readable) < 20 or len(set(readable)) < 10 or "\ufffd" in text:
            raise ValueError("The rendered résumé must contain meaningful extractable text.")
        extracted = " " + " ".join(words) + " "
        position = 0
        for line in required_text:
            phrase = " " + " ".join(_resume_words(line)) + " "
            match = extracted.find(phrase, position)
            if match < 0:
                raise ValueError("A selected accomplishment could not be extracted in reading order.")
            position = match + len(phrase) - 1
    elif not any(word.isalpha() for word in text.split()):
        raise ValueError("The PDF has no extractable words.")
    return text


def _new_output(output):
    requested = Path(output).expanduser().absolute()
    try:
        parent = requested.parent.resolve(strict=True)
        info = parent.stat()
    except OSError:
        raise ValueError("Choose an existing private output folder.") from None
    if (not parent.is_dir() or info.st_uid != os.geteuid() or info.st_mode & 0o022
            or any((folder / ".git").exists() for folder in (parent, *parent.parents))):
        raise ValueError("Choose an owner-controlled private output folder outside Git checkouts.")
    dest = parent / requested.name
    if dest.suffix.lower() != ".pdf" or os.path.lexists(dest):
        raise ValueError("Choose a new PDF output path.")
    return dest


def _compile(staged_tex, template_dir):
    # Only compile an explicitly supplied owner template. The engine receives no
    # application credentials, and all Jobbie-supplied content is escaped text.
    path = os.environ.get("PATH", os.defpath)
    env = {"PATH": path, "HOME": str(staged_tex.parent), "LC_ALL": "C"}
    if shutil.which("pdflatex", path=path):
        engine = "pdflatex"
        env["TEXINPUTS"] = str(template_dir) + os.pathsep
        commands = [
            engine, "-no-shell-escape", "-halt-on-error", "-interaction=nonstopmode",
            "-file-line-error", staged_tex.name,
        ]
        cwd = staged_tex.parent
    elif shutil.which("tectonic", path=path):
        engine = "tectonic"
        env["HOME"] = str(Path.home())
        commands = [engine, "--untrusted", "--only-cached", "--outdir", staged_tex.parent, staged_tex]
        cwd = template_dir
    else:
        raise ValueError("Install pdfLaTeX and make it available on PATH.")
    _tool(commands, f"{engine} could not render the résumé. Check the template and local TeX packages.",
          timeout=90, cwd=cwd, env=env)
    return engine


def _approved_accomplishments(path):
    try:
        facts = json.loads(_token_from_file(path), object_pairs_hook=_unique_pairs)
    except (OSError, ValueError):
        raise ValueError("Use an owner-only JSON file of approved accomplishment IDs and text.") from None
    if not isinstance(facts, dict) or not 1 <= len(facts) <= 32:
        raise ValueError("Supply between 1 and 32 approved accomplishments.")
    for key, line in facts.items():
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", key) or not isinstance(line, str)
                or not 1 <= len(line) <= 350 or not line.isprintable()
                or not _resume_words(line)):
            raise ValueError("Use short plain-text accomplishments with simple unique IDs.")
    return facts


def _local_selection(opening, facts):
    role_terms = {word for word in _resume_words(opening["title"] + " " + opening["description"])
                  if len(word) >= 3 and word not in _COMMON_WORDS}
    scores = {key: len(role_terms.intersection(_resume_words(line))) for key, line in facts.items()}
    ranked = sorted(scores, key=scores.get, reverse=True)
    return [key for key in ranked[:_MAX_SELECTED] if scores[key]], {"method": "local"}


def _model_selection(opening, facts, state):
    from src.screening_runtime import configured_screening

    try:
        gate = configured_screening()
        bound = gate.configure_bound_reasoning(state)
    except (OSError, ValueError):
        bound = False
    if not bound:
        raise ValueError("Tailoring requires an existing verified, bound OpenAI credential.")
    job = {"title": opening["title"], "description": opening["description"]}
    status, selected, reported = gate.screener.select_resume_accomplishments(
        job, facts, gate.config, limit=_MAX_SELECTED,
    )
    if status != "ok":
        raise ValueError(f"OpenAI tailoring did not return a usable result ({status}).")
    return selected, {"method": "openai", "requested_model": REASONING_MODEL, "reported_model": reported}


def verified_resume(source, output=None, *, opening=None, accomplishments=None, model_state=None):
    """Verify an existing PDF or render an owner template and keep its LaTeX source."""
    try:
        source = Path(source).expanduser().resolve(strict=True)
        source_data = source.read_bytes() if source.is_file() else None
    except OSError:
        raise ValueError("Choose a readable LaTeX source or existing PDF.") from None
    suffix = source.suffix.lower()
    if suffix not in {".tex", ".pdf"} or source_data is None:
        raise ValueError("Choose a LaTeX source or an existing PDF.")
    if bool(output) != (suffix == ".tex"):
        raise ValueError("Provide --resume-output only when rendering a LaTeX source.")
    if accomplishments and not output:
        raise ValueError("Tailoring requires a LaTeX template and new output.")
    source_hash = hashlib.sha256(source_data).hexdigest()
    if not output:
        text = _pdf_text(source)
        if source.read_bytes() != source_data:
            raise ValueError("The PDF changed during verification.")
        return {"source": str(source), "source_sha256": source_hash, "pdf": str(source),
                "pdf_sha256": source_hash, "pages": 1, "extracted_words": len(text.split())}

    dest = _new_output(output)
    source_dest = dest.with_suffix(".tex") if accomplishments else source
    if accomplishments and os.path.lexists(source_dest):
        raise ValueError("Choose an output basename with no existing LaTeX source.")
    tailoring = None
    required_text = []
    rendered_data = source_data
    if accomplishments:
        template = source_data.decode("utf-8")
        if len(_MARKER.findall(template)) != 1:
            raise ValueError("Place one standalone % JOBBIE_ACCOMPLISHMENTS marker inside the template's bullet list.")
        facts = _approved_accomplishments(accomplishments)
        if model_state is None:
            selected, details = _local_selection(opening, facts)
        else:
            selected, details = _model_selection(opening, facts, model_state)
        if selected == []:
            raise ValueError("No relevant approved accomplishments were selected.")
        if (not isinstance(selected, list) or len(selected) > _MAX_SELECTED
                or any(not isinstance(key, str) or key not in facts for key in selected)
                or len(set(selected)) != len(selected)):
            raise ValueError("Tailoring did not select a valid set of approved accomplishments.")
        required_text = [facts[key].strip() for key in selected]
        items = "\n".join(r"\item " + line.translate(_TEX_ESCAPES) for line in required_text)
        rendered_data = _MARKER.sub(lambda _: items, template).encode("utf-8")
        tailoring = {**details, "selected_ids": selected, "omitted_ids": [key for key in facts if key not in selected]}

    with tempfile.TemporaryDirectory(prefix=".jobbie-resume-", dir=dest.parent) as directory:
        staged_tex = Path(directory) / "resume.tex"
        staged_tex.write_bytes(rendered_data)
        staged_tex.chmod(0o600)
        engine = _compile(staged_tex, source.parent)
        pdf = staged_tex.with_suffix(".pdf")
        text = _pdf_text(pdf, generated=True, required_text=required_text)
        if source.read_bytes() != source_data or staged_tex.read_bytes() != rendered_data:
            raise ValueError("The LaTeX source changed during preparation.")
        pdf_hash = hashlib.sha256(pdf.read_bytes()).hexdigest()
        pdf.chmod(0o600)
        linked_source = False
        try:
            if accomplishments:
                os.link(staged_tex, source_dest)
                linked_source = True
            os.link(pdf, dest)
        except OSError:
            if linked_source:
                source_dest.unlink()
            raise ValueError("Could not publish the résumé at the requested output path.") from None

    receipt = {"source": str(source_dest), "source_sha256": hashlib.sha256(rendered_data).hexdigest(),
               "pdf": str(dest), "pdf_sha256": pdf_hash, "pages": 1, "engine": engine,
               "extracted_words": len(text.split())}
    if tailoring:
        receipt["tailoring"] = tailoring
    return receipt


def application_facts(path, opening):
    raw = _token_from_file(path)
    profile = json.loads(raw)
    evidence = {"title": opening["title"], "description": opening["description"]}
    if not profile or not _input_ok(evidence, profile):
        raise ValueError("The private profile must use supported factual fields.")
    return {"source": str(Path(path).resolve()), "facts": profile}
