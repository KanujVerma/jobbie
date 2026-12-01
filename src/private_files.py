"""Read owner-only files without following symbolic links."""
import os
import stat


def _token_from_file(path):
    if not hasattr(os, 'O_NOFOLLOW'):
        raise ValueError('safe token file access unavailable')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError('token file must be owner-only and regular')
        data = stream.read(16385)
    if not data or len(data) > 16384:
        raise ValueError('invalid token file')
    return data.decode('utf-8').strip()
