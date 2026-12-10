"""Native Modal entry point; do not deploy until cutover gates are verified."""
from contextlib import contextmanager
import os
from pathlib import Path
import signal
from threading import current_thread, main_thread
from types import SimpleNamespace

import modal

ROOT = Path(__file__).resolve().parent
PACKAGED_FILES = (
    'requirements.txt', 'requirements-turso.txt',
    'main.py', 'companies.yaml', 'public-feeds.yaml', 'modal-source-manifest.txt',
)


def _safe_source_root(root):
    try:
        return root.is_dir() and not root.is_symlink() and root.resolve() == root.absolute()
    except (OSError, RuntimeError):
        return False


def _safe_project_file(root, relative):
    path = root / relative
    try:
        return (not path.is_symlink() and path.is_file()
                and path.resolve().is_relative_to(root.resolve()))
    except (OSError, RuntimeError):
        return False


if (not _safe_source_root(ROOT / 'src') or
        any(not _safe_project_file(ROOT, Path(name)) for name in PACKAGED_FILES)):
    raise ValueError('unsafe Modal source path')

SOURCE_FILES = frozenset((ROOT / 'modal-source-manifest.txt').read_text(encoding='utf-8').splitlines())
if (not SOURCE_FILES or any(Path(name).is_absolute() or '..' in Path(name).parts or
                            Path(name).suffix != '.py' for name in SOURCE_FILES)):
    raise ValueError('invalid Modal source manifest')


def _ignore_source(root, allowed, relative):
    path = root / relative
    return (not _safe_source_root(root) or relative.as_posix() not in allowed or path.is_symlink() or not path.is_file()
            or not path.resolve().is_relative_to(root.resolve()))


endpoint_mode = os.getenv("JOBBIE_DISCORD_ENDPOINT_DEPLOY", "false")
if endpoint_mode not in ("", "false", "true", "only"):
    raise ValueError("JOBBIE_DISCORD_ENDPOINT_DEPLOY must be false, true or only")
openai_mode = os.getenv("JOBBIE_OPENAI_DEPLOY", "false")
feedback_ready = os.getenv("JOBBIE_DISCORD_FEEDBACK_READY", "")
if feedback_ready not in ("", "false", "true"):
    raise ValueError("JOBBIE_DISCORD_FEEDBACK_READY must be false or true")
if feedback_ready == "true" and endpoint_mode != "true":
    raise ValueError("Discord feedback delivery requires both the scanner and the interaction handler")


class _ScanTerminated(SystemExit):
    pass


def _interrupt_scan(signum, _frame):
    """Unwind the scanner's resource stack when Modal terminates the runner."""
    raise _ScanTerminated(128 + signum)


@contextmanager
def _defer_termination():
    """Finish a writer claim or cleanup before acting on SIGTERM."""
    interrupted = False

    def remember(_signum, _frame):
        nonlocal interrupted
        interrupted = True

    previous_handler = signal.signal(signal.SIGTERM, remember)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
        if interrupted:
            _interrupt_scan(signal.SIGTERM, None)


def _package_source(image):
    image = image.env({
        "JOBBIE_DISCORD_ENDPOINT_DEPLOY": endpoint_mode,
        "JOBBIE_OPENAI_DEPLOY": openai_mode,
    }).add_local_dir(str(ROOT / "src"), "/root/src",
                     ignore=lambda path: _ignore_source(ROOT / "src", SOURCE_FILES, path))
    for relative in PACKAGED_FILES:
        image = image.add_local_file(str(ROOT / relative), "/root/" + relative)
    return image


app = modal.App('jobbie')

runtime_secret = modal.Secret.from_name("jobbie-runtime")
if endpoint_mode in ("only", "true"):
    feedback_secret = modal.Secret.from_name("jobbie-discord-feedback")

if endpoint_mode != "only":
    scanner_image = (
        modal.Image.debian_slim(python_version="3.12")
        .pip_install_from_requirements(str(ROOT / "requirements.txt"))
        .pip_install_from_requirements(str(ROOT / "requirements-turso.txt"))
    )
    if feedback_ready:
        scanner_image = scanner_image.env({"JOBBIE_DISCORD_FEEDBACK_READY": feedback_ready})
    scanner_image = _package_source(scanner_image)
    runtime_secrets = [runtime_secret]
    if openai_mode == "true":
        runtime_secrets.append(modal.Secret.from_name("jobbie-openai-verified"))
    if endpoint_mode == "true":
        runtime_secrets.append(feedback_secret)

    @app.function(image=scanner_image, schedule=modal.Cron('*/15 * * * *'),
                  secrets=runtime_secrets,
                  timeout=1080, max_containers=1, retries=0)
    def run_jobbie():
        if (os.getenv('JOBBIE_CUTOVER_READY') != 'true' or
                os.getenv('JOBBIE_LEGACY_WRITERS_STOPPED') != 'true'):
            raise RuntimeError('cutover and stopped legacy writers must be verified')
        url = os.getenv('TURSO_DATABASE_URL', '')
        if not url:
            raise RuntimeError('Turso database URL is required')
        if not os.getenv('DISCORD_WEBHOOK_URL', '').strip():
            from src.discord_feedback import FeedbackConfig

            if FeedbackConfig.from_environment() is None:
                raise RuntimeError('Discord app configuration or webhook is required')
        import sys
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        import main
        args = SimpleNamespace(command='run', config='/root/companies.yaml', dry_run=False,
                               database_turso_url=url, database_writers_stopped=True)
        if current_thread() is main_thread():
            args.defer_termination = _defer_termination
            previous_handler = signal.signal(signal.SIGTERM, _interrupt_scan)
            try:
                try:
                    result = main.do_run(args)
                finally:
                    signal.signal(signal.SIGTERM, previous_handler)
            except _ScanTerminated:
                signal.raise_signal(signal.SIGTERM)
                raise
        else:
            result = main.do_run(args)
        if result != 0:
            raise RuntimeError('Jobbie scan failed')


if endpoint_mode in ("only", "true"):
    feedback_image = _package_source(
        modal.Image.debian_slim(python_version="3.12")
        .pip_install("requests>=2.31", "beautifulsoup4>=4.12")
        .pip_install_from_requirements(str(ROOT / "requirements-turso.txt"))
    )

    @app.function(image=feedback_image,
                  secrets=[runtime_secret, feedback_secret],
                  timeout=10, max_containers=1)
    @modal.asgi_app()
    def discord_interactions():
        from src.discord_feedback import FeedbackConfig, discord_feedback_app, open_feedback_ledger

        from src.turso_atomic_lab import TursoLabState

        def load_snapshot(db):
            return TursoLabState(db).load()[0]

        return discord_feedback_app(FeedbackConfig.from_environment(endpoint=True), open_feedback_ledger, load_snapshot)
