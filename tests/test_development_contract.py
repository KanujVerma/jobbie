import re
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGENT_FILES = {'AGENTS.md', 'CLAUDE.md', 'GEMINI.md', 'CONTRIBUTING.md', '.cursorrules'}
DEVELOPMENT_DOCS = {
    '.github/PULL_REQUEST_TEMPLATE.md',
    'docs/DECISIONS.md',
    'docs/EVALS.md',
    'docs/MAINTENANCE.md',
    'docs/PHASES.md',
}
AGENT_FORMATS = {'.md', '.mdc', '.txt', '.json', '.yaml', '.yml', '.toml'}
AGENT_DIRECTORIES = (
    '.agents/', '.claude/', '.cursor/', '.github/instructions/', '.github/prompts/',
    '.github/PULL_REQUEST_TEMPLATE/', 'docs/agent-prompts/',
)
MODEL_OR_AGENT = re.compile(
    r'\bgpt[- ]?\d|\b(?:claude|codex|gemini|anthropic|chatgpt|openai|cursor|deepseek|grok|qwen)\b'
    r'|\b(?:opus|sonnet|haiku|terra|fable|sol|luna)\b',
    re.IGNORECASE,
)
DEVELOPMENT_SECTION = re.compile(r'^(?:development\b|engineering simplicity\b|execution principles\b)', re.I)


def test_contributor_instructions_use_the_operator_configured_provider():
    paths = subprocess.check_output(
        ['git', 'ls-files', '-z'],
        cwd=ROOT, text=True,
    ).split('\0')
    findings = []
    for name in sorted(set(paths)):
        path = ROOT / name
        if not (path.name in AGENT_FILES or name in DEVELOPMENT_DOCS
                or (name.startswith(AGENT_DIRECTORIES) and path.suffix in AGENT_FORMATS)):
            continue
        if path.is_file():
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if MODEL_OR_AGENT.search(line):
                    findings.append(f'{name}:{number}')

    development = False
    for number, line in enumerate((ROOT / 'SPEC.md').read_text().splitlines(), 1):
        if line.startswith('## '):
            heading = re.sub(r'^## (?:\d+\. )?', '', line)
            development = bool(DEVELOPMENT_SECTION.match(heading))
        if development and MODEL_OR_AGENT.search(line):
            findings.append(f'SPEC.md:{number}')
    assert not findings, f'Use the operator-configured provider in contributor instructions: {", ".join(findings)}'


def test_root_router_points_to_executable_checks_and_rule_table():
    router = (ROOT / 'AGENTS.md').read_text()
    assert len(router.splitlines()) < 80
    assert '`./scripts/verify`' in router
    assert '(docs/MAINTENANCE.md#rule-to-enforcement)' in router
    assert '## Rule to enforcement' in (ROOT / 'docs/MAINTENANCE.md').read_text()


def test_verification_children_ignore_dotenv_next_to_the_cli(tmp_path):
    cli = tmp_path / 'bin' / 'jobbie.py'
    cli.parent.mkdir()
    cli.write_text(
        'import os\n'
        'from dotenv import load_dotenv\n'
        'load_dotenv()\n'
        'raise SystemExit(os.getenv("JOBBIE_DOTENV_SENTINEL"))\n'
    )
    cli.with_name('.env').write_text('JOBBIE_DOTENV_SENTINEL=unexpected checkout setting\n')
    scratch = tmp_path / 'scratch'
    scratch.mkdir()

    environment = runpy.run_path(str(ROOT / 'scripts/verify'))['cli_environment']()
    run = subprocess.run([sys.executable, str(cli)], cwd=scratch, env=environment, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr


@pytest.mark.parametrize('instruction', [
    'Use Opus 4.6 High for every independent review.',
    'Use Sonnet 4.6 for every implementation pass.',
])
def test_provider_guard_detects_bare_model_family_pins(instruction):
    assert MODEL_OR_AGENT.search(instruction)
