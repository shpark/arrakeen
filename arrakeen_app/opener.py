"""Opens the page in the browser of this computer: its own Arrakeen, or over SSH that of another computer.

The browser gets a one-time link. The token itself is never in a command, and never passes through here."""

import http.client
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from arrakeen_app import state
from arrakeen_app.state import StateError

# Runs on the other computer after the source of state.py, so Arrakeen's folder there need not be known.
HELPER = b'''
import sys
try:
    folder = state_dir(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))
    for line in sys.stdin:
        print({"port": running_port, "link": new_link, "waits": link_waits}[line.strip()](folder), flush=True)
except StateError as error:
    print("error:", error, flush=True)
'''


def browsers():
    """The commands that can open an address, best first."""
    for command in filter(None, os.environ.get("BROWSER", "").split(os.pathsep)):
        yield shlex.split(command)
    if sys.platform == "darwin":
        yield ["open"]
    elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        yield ["xdg-open"]


def show(port, code, waits, seconds):
    """Give the one-time link to a browser. Returns the command that opened it."""
    for command in browsers():
        try:
            process = subprocess.Popen([*command, f"http://127.0.0.1:{port}/open/{code}"], start_new_session=True,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            continue
        deadline = time.monotonic() + seconds
        while waits():
            if process.poll():
                break  # it failed: try the next one
            if time.monotonic() > deadline:
                raise StateError(f"{command[0]} was started, but no browser asked for the page.")
            time.sleep(0.05)
        else:
            return command[0]
    raise StateError("Found no browser that could be started here.")


def open_local(folder, seconds):
    port = state.running_port(folder)
    if port is None:  # without it another program could sit on the port and get the link
        raise StateError("The server is not running. Start it with: python3 arrakeen.py serve")
    try:
        return show(port, state.new_link(folder), lambda: state.link_waits(folder), seconds)
    except StateError as error:
        raise StateError(f"{error} Open the address yourself. It is printed by: python3 arrakeen.py url") from None


# ---------- another computer ----------

def host_name(text):
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", text):  # above all no option for ssh
        raise ValueError
    return text


class Connection:
    """One SSH connection that stays when this program ends, and carries the port of the page."""

    def __init__(self, folder, host):
        self.host = host
        self.socket = Path(folder) / f"ssh-{host}"

    def _ssh(self, *words):
        # In a file: ssh keeps its error output open in the background, and a pipe would never end.
        with tempfile.TemporaryFile("w+") as errors:
            try:
                done = subprocess.run(["ssh", "-S", self.socket, *words], stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=errors)
            except FileNotFoundError:
                raise StateError("This needs the command ssh.") from None
            errors.seek(0)
            return done.returncode == 0, errors.read().strip()

    def is_open(self):
        return self._ssh("-O", "check", self.host)[0]

    def start(self):
        self.socket.unlink(missing_ok=True)  # left behind by a crash
        good, errors = self._ssh("-f", "-N", "-M", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", self.host)
        if not good:
            raise StateError(f"Cannot connect with: ssh {self.host}\n{errors}".strip())

    def forward(self, port):
        """False if the port is taken here. Asking again for the same one is fine."""
        return self._ssh("-O", "forward", "-o", "ExitOnForwardFailure=yes",
                         "-L", f"127.0.0.1:{port}:127.0.0.1:{port}", self.host)[0]

    def end(self):
        return self._ssh("-O", "exit", self.host)[0]


class Helper:
    """Asks for the port and the one-time links of the Arrakeen on the other computer."""

    def __init__(self, connection):
        self.host = connection.host
        source = Path(state.__file__).read_bytes() + HELPER
        run = shlex.join(["python3", "-c", f"import sys; exec(sys.stdin.buffer.read({len(source)}))"])
        self.process = subprocess.Popen(["ssh", "-T", "-S", connection.socket, self.host, run], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self.process.stdin.write(source)

    def ask(self, word):
        try:
            self.process.stdin.write(word.encode() + b"\n")
            answer = self.process.stdout.readline().decode().strip()
        except BrokenPipeError:
            answer = ""
        if not answer:
            raise StateError(f"{self.host} did not answer. It needs Python 3.9 or newer as python3.")
        if answer.startswith("error: "):
            raise StateError(f"On {self.host}: {answer.removeprefix('error: ')}")
        return answer

    def waits(self):
        return self.ask("waits") == "True"

    def close(self):
        self.process.stdin.close()
        self.process.stdout.close()
        self.process.wait(10)


def open_remote(folder, host, seconds):
    connection = Connection(folder, host)
    is_new = not connection.is_open()
    if is_new:
        connection.start()
    done = False
    try:
        helper = Helper(connection)
        try:
            port = helper.ask("port")
            if port == "None":
                raise StateError(f"Arrakeen is not running on {host}. Start it there with: python3 arrakeen.py serve")
            check_way(helper, int(port), connection.forward(int(port)))
            command = show(port, helper.ask("link"), helper.waits, seconds)
        finally:
            helper.close()
        done = True
        return command
    finally:
        if is_new and not done:
            connection.end()


def check_way(helper, port, forwarded):
    """The port here must lead to the Arrakeen there, not to another program or this computer's own Arrakeen."""
    status = None
    try:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.request("GET", f"/open/{helper.ask('link')}")
        status = connection.getresponse().status
        connection.close()
    except (OSError, http.client.HTTPException):
        pass
    if not helper.waits():
        return
    if status == 404 and forwarded:
        raise StateError(f"The Arrakeen that answers on port {port} is too old for this. Update it on {helper.host} "
                         "and start it again.")
    raise StateError(f"Port {port} of this computer does not lead to {helper.host}. Another program uses it, perhaps "
                     f"an Arrakeen here. Stop that one, or start the one on {helper.host} with: serve --port N")
