"""Application résumé acceptance using a synthetic applicant and public board response."""
import hashlib
import json
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys

import pytest
import responses
from cryptography.fernet import Fernet

import main
from src.atomic_state_prototype import AtomicState
from src.screening_gate import POLICY, ScreeningGate
from src.screening_providers import REASONING_MODEL, ScreeningConfig


TEX = r"""\documentclass{article}
\input{glyphtounicode}
\pdfgentounicode=1
\begin{document}
\ifnum\pdfshellescape=0\else\errmessage{Shell escape is enabled}\fi
\section*{Morgan Example}
\input{details.tex}
\section*{Selected accomplishments}
\begin{itemize}
% JOBBIE_ACCOMPLISHMENTS
\item Documented reproducible onboarding steps for lab volunteers.
\end{itemize}
\end{document}
"""
ACCOMPLISHMENTS = {
    "poster": "Presented a research poster for the university computing club.",
    "queues": "Built Python queues for the lab's data & reporting workflow.",
    "deploy": "Deployed Python services and maintained PostgreSQL migration scripts.",
}
IDENTITY = "Example::greenhouse::example:101"
BOARD_URL = "https://boards-api.greenhouse.io/v1/boards/example/jobs"
RESPONSES_URL = "https://api.openai.com/v1/responses"


@pytest.fixture
def apply_resume(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    db_path = tmp_path / "ledger.db"
    config = tmp_path / "companies.yaml"
    config.write_text("""
companies:
  - name: Example
    adapter: greenhouse
    config:
      board_token: example
      board_url: https://job-boards.greenhouse.io/example
      employer_careers_url: https://example.com/careers
""")
    state = {"version": 2, "companies": {}, "review_queue": {IDENTITY: {
        "company": "Example", "url": "https://job-boards.greenhouse.io/example/jobs/101",
    }}}
    with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
        AtomicState.initialize(db, state)
    opening = json.loads((Path(__file__).parent / "fixtures/greenhouse_public_synthetic.json").read_text())
    opening["jobs"][0]["content"] = "<p>Build Python queues for reporting and maintain PostgreSQL services.</p>"

    def run(*options, state_expected=state, network=None):
        monkeypatch.setattr(sys, "argv", [
            "jobbie", "--config", str(config), "apply", IDENTITY, "--database-atomic-sqlite",
            str(db_path), "--database-writers-stopped", *map(str, options),
        ])
        with responses.RequestsMock() as http:
            http.get(BOARD_URL, json=opening)
            if network:
                network(http)
            with pytest.raises(SystemExit) as result:
                main.main()
        with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
            assert AtomicState(db).load()[0] == state_expected
        return result.value.code, capsys.readouterr()

    return run, db_path, state


@pytest.fixture
def resume_inputs(tmp_path):
    base = tmp_path / "original.tex"
    base.write_text(TEX)
    (tmp_path / "details.tex").write_text(
        r"\noindent Software engineer with a degree in computing and experience delivering "
        r"maintainable applications for a university lab.\par"
    )
    accomplishments = tmp_path / "accomplishments.json"
    accomplishments.write_text(json.dumps(ACCOMPLISHMENTS))
    accomplishments.chmod(0o600)
    return base, accomplishments


@pytest.mark.skipif(not all(shutil.which(x) for x in ("pdflatex", "pdfinfo", "pdftotext")),
                    reason="requires local pdfLaTeX and Poppler")
def test_apply_renders_pdftex_template_then_verifies_existing_pdf(apply_resume, resume_inputs, tmp_path):
    run, _, _ = apply_resume
    base, _ = resume_inputs
    dest = tmp_path / "baseline.pdf"
    code, captured = run("--resume", base, "--resume-output", dest)
    assert code == 0, captured.err
    receipt = json.loads(captured.out)["resume"]
    assert receipt["engine"] == "pdflatex"
    assert receipt["source"] == str(base.resolve())
    assert receipt["pages"] == 1 and receipt["extracted_words"] >= 20
    assert receipt["pdf_sha256"] == hashlib.sha256(dest.read_bytes()).hexdigest()
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert base.read_text() == TEX

    code, captured = run("--resume", dest)
    assert code == 0, captured.err
    assert json.loads(captured.out)["resume"]["pdf_sha256"] == receipt["pdf_sha256"]


@pytest.mark.skipif(not all(shutil.which(x) for x in ("pdflatex", "pdfinfo", "pdftotext")),
                    reason="requires local pdfLaTeX and Poppler")
def test_apply_tailors_with_only_matching_approved_accomplishments(
    apply_resume, resume_inputs, tmp_path,
):
    run, _, _ = apply_resume
    base, accomplishments = resume_inputs
    new_pdf = tmp_path / "tailored.pdf"
    code, captured = run("--resume", base, "--resume-output", new_pdf,
                         "--resume-accomplishments", accomplishments)
    assert code == 0, captured.err
    receipt = json.loads(captured.out)["resume"]
    assert receipt["tailoring"] == {
        "method": "local", "selected_ids": ["queues", "deploy"], "omitted_ids": ["poster"],
    }
    new_tex = new_pdf.with_suffix(".tex")
    assert receipt["source"] == str(new_tex.resolve())
    assert stat.S_IMODE(new_tex.stat().st_mode) == stat.S_IMODE(new_pdf.stat().st_mode) == 0o600
    assert TEX == base.read_text()
    assert r"data \& reporting" in new_tex.read_text()
    text = subprocess.check_output(["pdftotext", str(new_pdf), "-"], text=True)
    text = " ".join(text.split())
    assert text.index("Built Python queues") < text.index("Deployed Python services")
    assert "data & reporting workflow" in text
    assert "Morgan Example" in text and "research poster" not in text
    code, captured = run("--resume", new_tex, "--resume-output", tmp_path / "recompiled.pdf")
    assert code == 0, captured.err
    assert json.loads(captured.out)["resume"]["source_sha256"] == receipt["source_sha256"]


@pytest.mark.skipif(not all(shutil.which(x) for x in ("pdflatex", "pdfinfo", "pdftotext")),
                    reason="requires local pdfLaTeX and Poppler")
@pytest.mark.parametrize(("content", "message"), [
    ("Visible", "meaningful extractable text"),
    (TEX, "exactly one page"),
])
def test_apply_does_not_publish_unqualified_generated_pdf(
    apply_resume, resume_inputs, tmp_path, content, message,
):
    run, _, _ = apply_resume
    base, _ = resume_inputs
    if content == TEX:
        base.write_text(TEX.replace(r"\end{document}", r"\newpage Second page\end{document}"))
    else:
        base.write_text(r"\documentclass{article}\begin{document}" + content + r"\end{document}")
    new_pdf = tmp_path / "failed.pdf"
    code, captured = run("--resume", base, "--resume-output", new_pdf)
    assert code == 1 and message in captured.err
    assert not new_pdf.exists()


@pytest.fixture
def configure_resume_model(apply_resume, monkeypatch):
    _, db_path, state = apply_resume
    token, version, key = "synthetic-token", "test-v1", Fernet.generate_key()
    monkeypatch.setenv("OPENAI_API_KEY", token)
    monkeypatch.setenv("JOBBIE_OPENAI_BUDGET_VERIFIED", "true")
    monkeypatch.setenv("JOBBIE_OPENAI_RESPONSES_VALIDATED", "true")
    monkeypatch.setenv("JOBBIE_OPENAI_RESPONSES_VALIDATED_POLICY", POLICY)
    monkeypatch.setenv("JOBBIE_OPENAI_REASONING_VALIDATED", "true")
    monkeypatch.setenv("JOBBIE_OPENAI_REASONING_VALIDATED_POLICY", POLICY)
    monkeypatch.setenv("JOBBIE_OPENAI_REASONING_CREDENTIAL_VERSION", version)
    monkeypatch.setenv("JOBBIE_SCREENING_CACHE_KEY", key.decode())
    monkeypatch.setenv("JOBBIE_SCREENING_PROFILE_VERSION", "synthetic")
    monkeypatch.setenv("JOBBIE_SCREENING_PROFILE_JSON", '{"skills":["private synthetic screening profile"]}')
    monkeypatch.delenv("JOBBIE_SCREENING_PROFILE_FILE", raising=False)

    def bind():
        config = ScreeningConfig(openai_token=token, openai_budget_verified=True, reasoning_validated=True,
                                 reasoning_credential_version=version)
        gate = ScreeningGate(None, config, {}, "synthetic", key)
        with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
            store = AtomicState(db)
            store.acquire()
            _, revision = store.load()
            assert gate._authorize_openai(state, lambda: store.save(state, revision), token, None) == "allowed"
            store.release()

    return bind, token, state


def _model_result(*selected):
    return {"status": "completed", "model": "gpt-6.2-sol-fixture",
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps({"selected_ids": selected})},
            ]}]}


@pytest.mark.skipif(not all(shutil.which(x) for x in ("pdflatex", "pdfinfo", "pdftotext")),
                    reason="requires local pdfLaTeX and Poppler")
def test_apply_model_ranks_only_approved_ids(
    apply_resume, resume_inputs, configure_resume_model, tmp_path,
):
    run, _, _ = apply_resume
    bind, token, state = configure_resume_model
    bind()
    base, facts = resume_inputs
    dest = tmp_path / "ranked.pdf"

    def network(http):
        def reply(request):
            payload = json.loads(request.body)
            assert request.headers["Authorization"] == f"Bearer {token}"
            assert payload["model"] == REASONING_MODEL and payload["store"] is False
            assert payload["max_output_tokens"] <= 1024
            assert "private synthetic screening profile" not in request.body.decode()
            data = json.loads(payload["input"][1]["content"])
            assert set(data) == {"job", "approved_accomplishments"}
            assert data["approved_accomplishments"] == ACCOMPLISHMENTS
            assert "Morgan Example" not in request.body.decode()
            return 200, {}, json.dumps(_model_result("deploy", "queues"))

        http.add_callback(responses.POST, RESPONSES_URL, callback=reply, content_type="application/json")

    code, captured = run("--resume", base, "--resume-output", dest, "--resume-accomplishments",
                         facts, "--tailoring-model", network=network, state_expected=state)
    assert code == 0, captured.err
    receipt = json.loads(captured.out)["resume"]["tailoring"]
    assert receipt == {"method": "openai", "requested_model": "gpt-6.2-sol",
                       "reported_model": "gpt-6.2-sol-fixture", "selected_ids": ["deploy", "queues"],
                       "omitted_ids": ["poster"]}
    text = subprocess.check_output(["pdftotext", str(dest), "-"], text=True)
    assert text.index("Deployed Python") < text.index("Built Python")


@pytest.mark.parametrize("bound", [False, True])
def test_apply_model_fails_closed(apply_resume, resume_inputs, configure_resume_model, tmp_path, bound):
    run, _, _ = apply_resume
    bind, _, state = configure_resume_model
    base, facts = resume_inputs
    dest = tmp_path / "rejected.pdf"
    network = None
    if bound:
        bind()

        def network(http):
            http.post(RESPONSES_URL, json=_model_result("unverified"))

    code, captured = run("--resume", base, "--resume-output", dest, "--resume-accomplishments",
                         facts, "--tailoring-model", network=network, state_expected=state)
    assert code == 1
    assert ("approved accomplishments" if bound else "bound OpenAI credential") in captured.err
    assert not dest.exists() and not dest.with_suffix(".tex").exists()


def test_tailoring_preserves_an_existing_editable_source(apply_resume, resume_inputs, tmp_path):
    run, _, _ = apply_resume
    base, facts = resume_inputs
    dest = tmp_path / "existing.pdf"
    editable = dest.with_suffix(".tex")
    editable.write_text("Existing draft")
    code, captured = run("--resume", base, "--resume-output", dest, "--resume-accomplishments", facts)
    assert code == 1 and "no existing LaTeX source" in captured.err
    assert editable.read_text() == "Existing draft" and not dest.exists()
