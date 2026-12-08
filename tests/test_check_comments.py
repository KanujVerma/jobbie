import shutil
import subprocess
import sys
from pathlib import Path


def test_comment_check_finds_added_comment_in_renamed_python_file(tmp_path):
    def git(*args):
        return subprocess.run(['git', *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout

    git('init', '-q')
    git('config', 'user.email', 'test@example.test')
    git('config', 'user.name', 'Test')
    (tmp_path / 'scripts').mkdir()
    shutil.copy(Path('scripts/check_comments.py'), tmp_path / 'scripts/check_comments.py')
    original = tmp_path / 'original.py'
    original.write_text('value = 1\n' * 50)
    git('add', '.')
    git('commit', '-qm', 'base')
    original.rename(tmp_path / 'renamed.py')
    with (tmp_path / 'renamed.py').open('a') as source:
        source.write('# This narrates the next step.\n')
    git('add', '-A')
    result = subprocess.run([sys.executable, 'scripts/check_comments.py', '--base', 'HEAD'],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert 'renamed.py:51' in result.stdout
