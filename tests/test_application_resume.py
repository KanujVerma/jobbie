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
import time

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
        if state_expected is not None:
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
    monkeypatch.setenv("JOBBIE_OPENAI_REASONING_VALIDATED", "true")
    monkeypatch.setenv("JOBBIE_OPENAI_REASONING_VALIDATED_POLICY", POLICY)
    monkeypatch.setenv("JOBBIE_OPENAI_REASONING_CREDENTIAL_VERSION", version)
    monkeypatch.setenv("JOBBIE_SCREENING_CACHE_KEY", key.decode())
    for setting in ("JOBBIE_JEV_VALIDATED", "JOBBIE_OPENAI_RESPONSES_VALIDATED",
                    "JOBBIE_OPENAI_DECISIONS_VALIDATED", "JOBBIE_SCREENING_PROFILE_FILE",
                    "JOBBIE_SCREENING_PROFILE_JSON", "JOBBIE_SCREENING_PROFILE_VERSION"):
        monkeypatch.delenv(setting, raising=False)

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
    return {"status": "completed", "model": "gpt-6.2-sol-2026-12-02",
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
                       "reported_model": "gpt-6.2-sol-2026-12-02", "selected_ids": ["deploy", "queues"],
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


ORIGINAL_TEMPLATE = r"""\documentclass{article}
\input{glyphtounicode}
\pdfgentounicode=1
\newcommand{\resumeItemListStart}{\begin{itemize}}
\newcommand{\resumeItemListEnd}{\end{itemize}}
\newcommand{\resumeItem}[1]{\item #1}
\begin{document}
\section{Education}
\resumeItemListStart
\resumeItem{Completed a bachelor's degree in computing at North Example University.}
\resumeItemListEnd
\section{Technical Skills}
\resumeItemListStart
\resumeItem{Research documentation and reproducible analysis.}
\resumeItem{Python services and PostgreSQL reporting queues.}
\resumeItem{Technical writing for lab volunteers.}
\resumeItemListEnd
\section{Experience}
\subsection*{North Lab}
\resumeItemListStart
\resumeItem{Presented an operations poster to the research club.}
% Synthetic inter-item comment.
\resumeItem{Built \textbf{Python {\emph{queues}}} for reporting,
  improving throughput by 20\%.}
\resumeItem{Documented onboarding steps for new lab volunteers.}
\resumeItemListEnd
\subsection*{South Studio}
\resumeItemListStart
\resumeItem{Presented research findings to the design team.}
\resumeItem{Maintained \texttt{PostgreSQL} services for internal records.}
\resumeItemListEnd
\section{Projects}
\subsection*{Notebook}
\resumeItemListStart
\resumeItem{Prepared synthetic sample data for demonstrations.}
\resumeItem{Automated Python reporting for a university lab.}
\resumeItem{Collected requirements from student researchers.}
\resumeItemListEnd
\subsection*{Translation}
\resumeItemListStart
\resumeItem{Edited public translations for a student organization.}
\resumeItem{Maintained cultural archives for a student organization.}
\resumeItemListEnd
\end{document}
"""


@pytest.mark.skipif(not all(shutil.which(x) for x in ("pdflatex", "pdfinfo", "pdftotext")),
                    reason="requires local pdfLaTeX and Poppler")
@pytest.mark.parametrize("mode", ["local", "openai"])
def test_apply_tailors_original_bullets_within_their_groups(
    apply_resume, configure_resume_model, tmp_path, mode,
):
    run, _, _ = apply_resume
    bind, _, state = configure_resume_model
    template = tmp_path / "owner.tex"
    template.write_text(ORIGINAL_TEMPLATE)
    dest = tmp_path / "original-tailored.pdf"
    options = ["--resume", template, "--resume-output", dest, "--tailor-resume"]
    network = None
    if mode == "openai":
        bind()
        options.append("--tailoring-model")

        def network(http):
            def reply(request):
                payload = json.loads(request.body)
                data = json.loads(payload["input"][1]["content"])
                candidates = data["approved_accomplishments"]
                assert candidates["group-3-item-2"] == "Built Python queues for reporting, improving throughput by 20%."
                assert "group-1-item-1" not in candidates
                assert "group-2-item-2" not in candidates
                result = _model_result("group-5-item-2", "group-4-item-2", "group-3-item-2")
                return 200, {}, json.dumps(result)

            http.add_callback(responses.POST, RESPONSES_URL, callback=reply, content_type="application/json")

    code, captured = run(*options, network=network, state_expected=state)
    assert code == 0, captured.err
    receipt = json.loads(captured.out)["resume"]
    assert [group["group"] for group in receipt["tailoring"]["reordered_groups"]] == [3, 4, 5]
    assert template.read_text() == ORIGINAL_TEMPLATE
    editable = dest.with_suffix(".tex").read_text()
    assert r"\resumeItem{Built \textbf{Python {\emph{queues}}} for reporting," in editable
    text = " ".join(subprocess.check_output(["pdftotext", str(dest), "-"], text=True).split())
    assert text.index("Research documentation") < text.index("Python services and PostgreSQL reporting queues")
    assert text.index("North Lab") < text.index("Built Python queues") < text.index("Presented an operations poster")
    assert text.index("Documented onboarding steps") < text.index("South Studio")
    assert text.index("South Studio") < text.index("Maintained PostgreSQL services") < text.index("Presented research findings")
    assert text.index("Notebook") < text.index("Automated Python reporting") < text.index("Prepared synthetic sample data")
    assert text.index("Translation") < text.index("Edited public translations") < text.index("Maintained cultural archives")


def test_apply_rejects_unsupported_bullet_structure(apply_resume, tmp_path):
    run, _, _ = apply_resume
    template = tmp_path / "broken.tex"
    template.write_text(ORIGINAL_TEMPLATE.replace(r"\resumeItem{Built", r"\item{Built"))
    dest = tmp_path / "rejected-layout.pdf"
    code, captured = run("--resume", template, "--resume-output", dest, "--tailor-resume")
    assert code == 1 and "Unsupported LaTeX bullet layout" in captured.err
    assert not dest.exists() and not dest.with_suffix(".tex").exists()


@pytest.mark.parametrize(("override", "value", "expected"), [
    ("JOBBIE_OPENAI_BUDGET_VERIFIED", "false", "verified spending controls"),
    ("JOBBIE_OPENAI_REASONING_VALIDATED_POLICY", "another-policy", "validated GPT-6.2 Sol"),
    ("OPENAI_API_KEY", "replacement-token", "bound OpenAI credential"),
])
def test_model_refuses_unapproved_configuration(
    apply_resume, resume_inputs, configure_resume_model, monkeypatch, tmp_path, override, value, expected,
):
    run, _, _ = apply_resume
    bind, _, state = configure_resume_model
    bind()
    monkeypatch.setenv(override, value)
    base, facts = resume_inputs
    dest = tmp_path / "blocked.pdf"
    code, captured = run("--resume", base, "--resume-output", dest, "--resume-accomplishments",
                         facts, "--tailoring-model", state_expected=state)
    assert code == 1 and expected in captured.err
    assert not dest.exists()


@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.2-sol-pro"])
def test_model_refuses_a_response_from_another_model(
    apply_resume, resume_inputs, configure_resume_model, tmp_path, model,
):
    run, _, _ = apply_resume
    bind, _, state = configure_resume_model
    bind()
    base, facts = resume_inputs
    dest = tmp_path / "wrong-model.pdf"
    result = _model_result("deploy")
    result["model"] = model

    def network(http):
        http.post(RESPONSES_URL, json=result)

    code, captured = run("--resume", base, "--resume-output", dest, "--resume-accomplishments",
                         facts, "--tailoring-model", network=network, state_expected=state)
    assert code == 1 and "(invalid)" in captured.err
    assert not dest.exists()


@pytest.mark.parametrize("retry_after", [None, "120"])
def test_model_cooldown_is_persisted_and_blocks_the_next_apply(
    apply_resume, resume_inputs, configure_resume_model, tmp_path, retry_after,
):
    run, db_path, _ = apply_resume
    bind, _, state = configure_resume_model
    bind()
    base, facts = resume_inputs
    dest = tmp_path / "limited.pdf"
    args = ("--resume", base, "--resume-output", dest, "--resume-accomplishments", facts, "--tailoring-model")

    def network(http):
        http.post(RESPONSES_URL, status=429, headers={"Retry-After": retry_after} if retry_after else {})

    code, captured = run(*args, network=network, state_expected=None)
    assert code == 1 and "(rate_limited)" in captured.err
    with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
        persisted, _ = AtomicState(db).load()
    deadline = persisted["screening_provider_limits"][RESPONSES_URL]
    if retry_after:
        assert 0 < deadline - time.time() <= int(retry_after)
    else:
        assert deadline is None
    assert {key: value for key, value in persisted.items() if key != "screening_provider_limits"} == state
    code, captured = run(*args, state_expected=persisted)
    assert code == 1 and "(rate_limited)" in captured.err
    assert not dest.exists() and not dest.with_suffix(".tex").exists()


def test_apply_prepares_verified_answers_and_keeps_them_when_model_unavailable(
    apply_resume, configure_resume_model, tmp_path, monkeypatch,
):
    run, _, _ = apply_resume
    bind, _, state = configure_resume_model
    bind()
    profile = tmp_path / "application.json"
    profile.write_text(json.dumps({"application": {"email": "local@example.com",
                                                   "statements": ["I built a compiler."]}}))
    profile.chmod(0o600)

    def employer(http):
        http.get(BOARD_URL + "/101", json={
            "id": 101, "absolute_url": "https://job-boards.greenhouse.io/example/jobs/101",
            "questions": [{"label": label, "required": True, "fields": [{"type": kind}]}
                          for label, kind in (("Email", "input_text"), ("Describe a project", "textarea"))],
        })

    def network(http):
        employer(http)
        body = _model_result()
        body["output"][0]["content"][0]["text"] = '{"1":[0]}'
        http.post(RESPONSES_URL, json=body)

    options = ("--questions", "--profile-file", profile, "--answer-model")
    code, captured = run(*options, state_expected=state, network=network)
    assert code == 0, captured.err
    answers = json.loads(captured.out)["application_answers"]
    assert [r["answer"] for r in answers] == ["local@example.com", "I built a compiler."]
    monkeypatch.delenv("JOBBIE_OPENAI_BUDGET_VERIFIED")
    code, captured = run(*options, state_expected=state, network=employer)
    assert code == 0, captured.err
    result = json.loads(captured.out)
    assert result["application_answers"][0] == answers[0]
    assert result["application_answers"][1]["status"] == "needs_owner"
    assert "verified spending" in result["answer_model_status"]


def test_apply_fill_review_reads_exact_public_questions_and_keeps_private_values_off_stdout(
    apply_resume, tmp_path, monkeypatch, capsys,
):
    run, _, _ = apply_resume
    profile = tmp_path / "application.json"
    profile.write_text(json.dumps({"application": {"email": "candidate@example.invalid"}}))
    profile.chmod(0o600)
    url = "https://job-boards.greenhouse.io/example/jobs/101"
    questions = [{"label": "Email", "required": True, "fields": [{"name": "email", "type": "input_text"}]}]
    review_calls = []

    def review(packet, facts):
        review_calls.append((packet["application_url"], packet["application_questions"], facts["application"]))

    monkeypatch.setattr("src.application_autofill.review_greenhouse", review)

    def network(http):
        http.get(BOARD_URL + "/101", json={"id": 101, "absolute_url": url, "questions": questions},
                 match=[responses.matchers.query_param_matcher({"questions": "true"})])

    code, output = run("--fill-review", "--profile-file", profile, network=network)
    assert code == 0, output.err
    assert review_calls == [(url, questions, {"email": "candidate@example.invalid"})]
    assert "candidate@example.invalid" not in output.out + output.err

    monkeypatch.setattr(sys, "argv", ["jobbie", "apply", IDENTITY, "--fill-review", "--confirm-submitted"])
    with pytest.raises(SystemExit) as result:
        main.main()
    output = capsys.readouterr()
    assert result.value.code == 2
    assert "separately from confirming submission" in output.err
    assert len(review_calls) == 1
