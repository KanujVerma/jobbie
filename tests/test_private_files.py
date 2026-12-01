import pytest

from src.private_files import _token_from_file


def test_private_file_rejects_group_access_and_symlinks(tmp_path):
    path = tmp_path / 'secret'
    path.write_text('synthetic-token')
    path.chmod(0o600)
    assert _token_from_file(path) == 'synthetic-token'
    path.chmod(0o644)
    with pytest.raises(ValueError, match='owner-only'):
        _token_from_file(path)
    path.chmod(0o600)
    link = tmp_path / 'link'
    link.symlink_to(path)
    with pytest.raises(OSError):
        _token_from_file(link)
