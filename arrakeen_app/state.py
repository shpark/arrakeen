"""The state folder: the access token and the port of the running server."""

import errno
import fcntl
import hmac
import os
import re
import secrets
import stat
import tempfile
import time
from pathlib import Path

DEFAULT_PORT = 8787


class StateError(Exception):
    """A problem the user can fix. The message never contains the token."""


def state_dir(claude_dir, env=os.environ, others=()):
    """Find the state folder, create it if needed, and check that it is private.
    others: more folders of the programs that Arrakeen only reads."""
    if env.get("ARRAKEEN_STATE_DIR"):
        folder = Path(env["ARRAKEEN_STATE_DIR"])
    elif os.path.isabs(env.get("XDG_STATE_HOME", "")):  # the XDG rules ignore relative paths
        folder = Path(env["XDG_STATE_HOME"]) / "arrakeen"
    else:
        folder = Path.home() / ".local/state/arrakeen"

    folder = Path(os.path.realpath(folder))
    usual = [Path.home() / name for name in (".claude", ".codex", ".gemini")]
    for program in (claude_dir, *others, *filter(None, [env.get("CODEX_HOME")]), *usual):
        if folder.is_relative_to(os.path.realpath(program)):
            raise StateError(f"The state folder {folder} is inside the folder of Claude Code, "
                             "Codex or agy. Set ARRAKEEN_STATE_DIR to another place.")
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = folder.stat()
    except OSError as error:
        raise StateError(f"Cannot create the state folder {folder}: {error.strerror}") from None
    if st.st_uid != os.geteuid():
        raise StateError(f"The state folder {folder} belongs to another user. "
                         "Set ARRAKEEN_STATE_DIR to a folder of your own.")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise StateError(f"Other users can open the state folder {folder}. "
                         f"Fix it with: chmod 700 '{folder}'")
    return folder


# ---------- token ----------

def load_token(folder):
    """The token of this state folder, created on first use."""
    path = Path(folder) / "token"
    try:
        try:
            return _read_token(path)
        except FileNotFoundError:
            _create_token(path)
            return _read_token(path)
    except OSError as error:
        raise StateError(f"Cannot use the token file {path}: {error.strerror}") from None


def _create_token(path):
    # mkstemp creates the file with mode 0600. The link makes the complete file appear at once,
    # and fails if another process was faster: then its token counts.
    fd, temporary = tempfile.mkstemp(prefix=".token-", dir=path.parent)
    try:
        with open(fd, "w") as f:
            f.write(secrets.token_urlsafe(32) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.link(temporary, path)
    except FileExistsError:
        pass
    finally:
        os.unlink(temporary)


def _read_token(path):
    fix = f"Delete it to get a new token: rm '{path}'"
    try:
        # O_NONBLOCK: opening a pipe must not hang.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise StateError(f"The token file {path} is a symlink. {fix}") from None
        raise
    with open(fd, "rb") as f:
        st = os.fstat(fd)  # of the opened file, so it cannot be swapped after the check
        if not stat.S_ISREG(st.st_mode):
            raise StateError(f"The token file {path} is not a regular file. {fix}")
        if st.st_uid != os.geteuid():
            raise StateError(f"The token file {path} belongs to another user. {fix}")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise StateError(f"Other users can read the token file {path}. {fix}")
        content = f.read(1000).strip()
    if not re.fullmatch(rb"[A-Za-z0-9_-]{43}", content):
        raise StateError(f"The token file {path} is damaged. {fix}")
    return content.decode()


# ---------- one-time link ----------

LINK_LIFETIME = 60  # seconds


def new_link(folder):
    """A code that opens the page once, so that the token itself stays out of command arguments.
    Only the newest one counts."""
    code = secrets.token_urlsafe(32)
    try:
        fd, temporary = tempfile.mkstemp(prefix=".link-", dir=folder)  # with mode 0600
        with open(fd, "w") as f:
            f.write(code)
        os.replace(temporary, Path(folder) / "link")
    except OSError as error:
        raise StateError(f"Cannot write to the state folder {folder}: {error.strerror}") from None
    return code


def use_link(folder, code):
    """Whether this is the code of new_link(). True only once, and only for a minute."""
    path = Path(folder) / "link"
    try:
        right = hmac.compare_digest(path.read_bytes(), code.encode())
        if not right or abs(time.time() - path.stat().st_mtime) > LINK_LIFETIME:
            return False
        path.unlink()  # fails for all but one of several requests at the same time
        return True
    except OSError:
        return False


def link_waits(folder):
    """Whether the newest code is still unused."""
    return (Path(folder) / "link").exists()


# ---------- port of the running server ----------

class PortFile:
    """Held by the running server. The lock ends with the process, even after a crash,
    so an old port is never mistaken for a running server."""

    def __init__(self, folder):
        self._file = _open_port_file(folder)
        deadline = time.monotonic() + 0.5
        while not _lock(self._file, fcntl.LOCK_EX):
            # running_port() holds the lock for a moment, a running server keeps it.
            if time.monotonic() > deadline:
                self._file.close()
                raise StateError("Arrakeen is already running with this state folder. "
                                 "Its address: python3 arrakeen.py url")
            time.sleep(0.02)
        self._file.truncate(0)

    def write(self, port):
        self._file.write(str(port))
        self._file.flush()

    def close(self):
        self._file.close()


def running_port(folder):
    """The port of the running server, or None."""
    with _open_port_file(folder) as f:
        if _lock(f, fcntl.LOCK_SH):
            return None  # nobody holds it
        content = f.read(10)
    return int(content) if re.fullmatch("[0-9]+", content) else None


def _open_port_file(folder):
    path = Path(folder) / "port"
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        return open(fd, "r+")
    except OSError as error:
        reason = error.strerror or "not a regular file"  # a pipe fails without a strerror
        raise StateError(f"Cannot open {path}: {reason}") from None


def _lock(f, kind):
    try:
        fcntl.flock(f, kind | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
