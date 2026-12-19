import base64
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Optional

from models import Session

if getattr(sys, "frozen", False):
    # PyInstaller's --onefile mode extracts bundled data files to a
    # temporary directory at runtime (sys._MEIPASS), not next to the actual
    # exe — Path(sys.executable).parent would silently fail to find bundled
    # assets like the icon once packaged.
    _BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
else:
    _BASE_DIR = Path(__file__).resolve().parent
_ICON_PATH = _BASE_DIR / "assets" / "icon.png"


def find_program(name: str) -> Optional[str]:
    """The full path of a program found in PATH, and nowhere else.

    Windows' own search (and shutil.which) also looks in the current folder
    and the folder PolySSH.exe is in, ahead of PATH. For a downloaded exe
    that is the Downloads folder, where any stray wt.exe or ssh.exe would be
    run in place of the real one."""
    if os.path.dirname(name):  # the user spelled out a path themselves
        return name if os.path.isfile(name) else None
    extensions = [""]
    if sys.platform == "win32" and not os.path.splitext(name)[1]:
        extensions = [".exe", ".com"]
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        folder = folder.strip('"')
        if not os.path.isabs(folder):
            continue
        for extension in extensions:
            candidate = os.path.join(folder, name + extension)
            # lexists, not isfile: wt.exe is a Store app alias that can't be stat'ed
            if os.path.lexists(candidate) and not os.path.isdir(candidate):
                if sys.platform == "win32" or os.access(candidate, os.X_OK):
                    return candidate
    return None


def find_ssh() -> Optional[str]:
    return find_program("ssh")


def _ssh_program() -> str:
    """What to put at the front of an ssh command line. Windows gets the full
    path (see find_program); elsewhere the shell's PATH lookup is already safe."""
    if sys.platform != "win32":
        return "ssh"
    path = find_ssh()
    if not path:
        raise RuntimeError("ssh was not found in PATH.")
    return path


class InvalidSessionError(RuntimeError):
    """A session field holds something that must not reach a command line."""


# Allow-lists, not block-lists: a value is used only if every character is one
# that belongs there. None may start with "-", which ssh would read as an option.
_HOSTNAME = re.compile(r"[\w\[:][\w.:%\[\]-]*")
_USERNAME = re.compile(r"[\w.\\][\w.@\\$-]*")
_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")


def _check_host(hostname: Optional[str], port: object) -> None:
    if not _HOSTNAME.fullmatch(hostname or ""):
        raise InvalidSessionError(f"Hostname has characters that aren't allowed: {hostname!r}")
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise InvalidSessionError(f"Port must be a number between 1 and 65535: {port!r}")


def validate_session(session: Session) -> None:
    """Refuse a session whose fields could be read as options or commands.
    Checked here, not only in the editor, because the database can be synced,
    shared or edited by hand."""
    _check_host(session.hostname, session.port)
    if session.username and not _USERNAME.fullmatch(session.username):
        raise InvalidSessionError(f"Username has characters that aren't allowed: {session.username!r}")
    if session.proxy_jump:
        for hop in session.proxy_jump.split(","):
            hop = hop.strip()
            if hop.startswith("ssh://"):
                hop = hop[len("ssh://"):]
            user, at, host = hop.rpartition("@")
            if not _HOSTNAME.fullmatch(host) or (at and not _USERNAME.fullmatch(user)):
                raise InvalidSessionError(f"ProxyJump isn't a valid jump host list: {session.proxy_jump!r}")
    if session.background_color and not _COLOR.fullmatch(session.background_color):
        raise InvalidSessionError(f"Background colour must look like #1a2b3c: {session.background_color!r}")


DEFAULT_IDENTITY_MARKER = "*"

_OPENSSH_KEY_MAGIC = b"openssh-key-v1\x00"


def is_security_key_file(path: str) -> bool:
    """True if the file is an OpenSSH key for a FIDO2/security-key type
    (sk-ssh-ed25519@openssh.com, sk-ecdsa-sha2-nistp256@openssh.com).

    The key type sits in the unencrypted public section of the file, so this
    works for passphrase-protected keys too. Anything unreadable or in a
    different format is treated as an ordinary key.

    A public key file (.pub, one line starting with the key type) is accepted
    too, since it is easy to pick the wrong file of the pair."""
    try:
        if path.lower().endswith(".pub"):
            with open(path, "r", encoding="ascii", errors="ignore") as f:
                fields = f.readline().split()
            return bool(fields) and fields[0].startswith("sk-")
        with open(path, "rb") as f:
            data = f.read(65536).decode("ascii", errors="ignore")
        body = "".join(line for line in data.splitlines() if line and not line.startswith("-----"))
        raw = base64.b64decode(body)
        if not raw.startswith(_OPENSSH_KEY_MAGIC):
            return False
        pos = len(_OPENSSH_KEY_MAGIC)

        def read_string() -> bytes:
            nonlocal pos
            (n,) = struct.unpack(">I", raw[pos:pos + 4])
            value = raw[pos + 4:pos + 4 + n]
            pos += 4 + n
            return value

        read_string()  # cipher name
        read_string()  # kdf name
        read_string()  # kdf options
        pos += 4       # number of keys
        public_blob = read_string()
        (n,) = struct.unpack(">I", public_blob[:4])
        return public_blob[4:4 + n].startswith(b"sk-")
    except Exception:
        return False


def parse_identity_files(identity_file: Optional[str]) -> list[str]:
    """All identity files registered on this session, in display order,
    with any leading selection marker stripped. Session editor UI use only
    — ssh itself only ever gets the one file get_selected_identity picks."""
    if not identity_file:
        return []
    lines = [line.strip() for line in identity_file.splitlines() if line.strip()]
    return [
        line[len(DEFAULT_IDENTITY_MARKER):] if line.startswith(DEFAULT_IDENTITY_MARKER) else line
        for line in lines
    ]


def get_selected_identity(identity_file: Optional[str]) -> Optional[str]:
    """The one registered identity actually used to connect: whichever
    entry is marked with a leading '*', or the first one if none is
    marked. Several keys can stay registered on a session for quick
    switching (e.g. multiple YubiKeys used from different locations)
    without ssh ever attempting more than the one currently selected —
    trying several in sequence turned out to be unreliable on Windows
    (a wrong-device attempt can trigger a spurious PIN prompt and burn
    through the server's LoginGraceTime before reaching the right one)."""
    if not identity_file:
        return None
    lines = [line.strip() for line in identity_file.splitlines() if line.strip()]
    for line in lines:
        if line.startswith(DEFAULT_IDENTITY_MARKER):
            return line[len(DEFAULT_IDENTITY_MARKER):]
    return lines[0] if lines else None


def resolve_identity_file(identity_file: str, identity_key_dir: Optional[str]) -> str:
    """Resolve one stored identity file entry to an actual path.

    A bare filename (e.g. "id_ed25519_sk_gan-staging") is resolved against
    the configured key directory, so sessions stay portable — only the one
    directory setting needs to change between machines, not every session.
    A value that already has directory components (a key picked from outside
    the key directory) is used as-is.
    """
    p = Path(identity_file)
    if p.is_absolute() or len(p.parts) > 1:
        resolved = str(p.expanduser())
    elif identity_key_dir:
        resolved = str(Path(identity_key_dir).expanduser() / identity_file)
    else:
        resolved = identity_file
    return _private_key_for_security_key(resolved)


def portable_path(path: str) -> str:
    """The form of a path to store: anything inside the user's home folder
    becomes ~/… (forward slashes), which each machine expands to its own home,
    so synced sessions and settings mean the same thing everywhere. Paths
    already written with ~, relative paths and paths outside the home folder
    are left as they are."""
    text = path.strip()
    if not text:
        return text
    if text == "~" or text.startswith(("~/", "~\\")):
        return text.replace("\\", "/")
    candidate = Path(text)
    if not candidate.is_absolute():
        return text
    try:
        relative = candidate.relative_to(Path.home())
    except ValueError:
        return text
    return "~/" + relative.as_posix() if relative.parts else "~"


def _private_key_for_security_key(path: str) -> str:
    """If a security key's .pub file was picked, use the private key file
    beside it. ssh given a .pub only looks the key up in an agent, and an
    agent can't complete the touch or fingerprint step; the private file is
    what lets ssh talk to the key itself. Ordinary keys are left exactly as
    chosen."""
    if path.lower().endswith(".pub") and is_security_key_file(path) and os.path.isfile(path[:-4]):
        return path[:-4]
    return path


def build_ssh_args(session: Session, identity_key_dir: Optional[str] = None) -> list[str]:
    validate_session(session)
    args: list[str] = [_ssh_program()]

    # "local" adds nothing on purpose: ssh's own behaviour (agent, ~/.ssh/config,
    # default keys, then a password prompt) is exactly what that method means.
    if session.auth_method == "password":
        args += ["-o", "PubkeyAuthentication=no"]
    elif session.auth_method == "keyfile":
        selected = get_selected_identity(session.identity_file)
        if selected:
            key_path = resolve_identity_file(selected, identity_key_dir)
            args += ["-o", "IdentitiesOnly=yes", "-i", key_path]
            # A security key has to be signed for by ssh itself, which talks
            # to the key and waits for the touch. If a desktop keyring agent
            # has picked the key up from ~/.ssh (GNOME Keyring does), ssh
            # asks the agent first; the agent can't do the touch, refuses,
            # and ssh then treats that key as already tried and falls
            # through to a password prompt.
            if is_security_key_file(key_path) and not key_path.lower().endswith(".pub"):
                args += ["-o", "IdentityAgent=none"]

    if session.proxy_jump:
        args += ["-J", session.proxy_jump]

    if session.port != 22:
        args += ["-p", str(session.port)]

    target = session.hostname
    if session.username:
        target = f"{session.username}@{target}"

    args += ["--", target]  # nothing after "--" is ever read as an option
    return args


class HostKeyChangedError(RuntimeError):
    """The server presented a different host key from the one saved in
    known_hosts (typically after the server's OS was reinstalled)."""


def _host_key_names(session: Session) -> list[str]:
    """The names a session's host key can be filed under in known_hosts.

    ssh -G reports the effective config, so a Host alias, HostName or
    HostKeyAlias in ~/.ssh/config is honoured. The address(es) the name
    resolves to are included too, because ssh may have saved those separately.
    """
    host, port = session.hostname, session.port
    _check_host(host, port)
    aliased = False
    ssh = find_ssh()
    if ssh:
        kwargs: dict = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            out = subprocess.run(
                [ssh, "-G", "-p", str(port), "--", host],
                capture_output=True, text=True, timeout=10, **kwargs,
            ).stdout
            config = {}
            for line in out.splitlines():
                key, _, value = line.partition(" ")
                config.setdefault(key.lower(), value.strip())
            aliased = bool(config.get("hostkeyalias"))
            host = config.get("hostkeyalias") or config.get("hostname") or host
            port = int(config.get("port") or port)
        except Exception:
            pass

    def entry(name: str) -> str:
        return name if port == 22 else f"[{name}]:{port}"

    names = [entry(host)]
    if not aliased:
        try:
            import ipaddress
            import socket
            try:
                ipaddress.ip_address(host)
            except ValueError:
                for info in socket.getaddrinfo(host, None):
                    address = info[4][0].split("%")[0]
                    if entry(address) not in names:
                        names.append(entry(address))
        except Exception:
            pass
    return names


def forget_host_key(session: Session, known_hosts_file: Optional[str] = None) -> list[str]:
    """Remove a session's saved host key(s) from known_hosts using
    ssh-keygen -R, which also handles hashed entries and keeps a .old backup.

    Returns the names that were actually removed (empty if nothing was
    saved). Raises RuntimeError if ssh-keygen is missing or fails."""
    keygen = find_program("ssh-keygen")
    if not keygen:
        raise RuntimeError("ssh-keygen was not found in PATH.")

    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    removed: list[str] = []
    for name in _host_key_names(session):
        cmd = [keygen, "-R", name]
        if known_hosts_file:
            cmd += ["-f", known_hosts_file]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15, **kwargs)
        output = (result.stdout or "") + (result.stderr or "")
        if re.search(r"^# Host .* found: line", output, re.MULTILINE):
            removed.append(name)
        elif result.returncode != 0 and not any(
            phrase in output.lower() for phrase in ("not found", "does not exist", "no such file")
        ):
            raise RuntimeError(output.strip() or f"ssh-keygen exited with code {result.returncode}.")
    return removed


def test_connection(
    session: Session, identity_key_dir: Optional[str] = None, timeout: int = 10
) -> str:
    """Attempt a non-interactive SSH connection with no visible terminal.

    Returns a human-readable success message. Raises RuntimeError with an
    informative message on failure.
    """
    selected_is_sk = False
    if session.auth_method == "keyfile":
        selected = get_selected_identity(session.identity_file)
        if selected:
            key_path = resolve_identity_file(selected, identity_key_dir)
            if not os.path.isfile(key_path):
                raise RuntimeError(f"Key file not found:\n{key_path}")
            selected_is_sk = is_security_key_file(key_path)

    ssh_args = build_ssh_args(session, identity_key_dir)
    args = [
        ssh_args[0],
        "-o", "BatchMode=yes",
        # A test must never save a host key: trusting a new server is the
        # user's decision, made at ssh's own prompt on Connect.
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"ConnectTimeout={timeout}",
        *ssh_args[1:],
        "exit",
    ]

    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    # ConnectTimeout only bounds the initial network connection. A security
    # key needs extra time on top of that for a person to notice it blinking,
    # touch it, and possibly retry after a failed fingerprint match — so its
    # overall watchdog budget is larger, not just its network timeout. Only
    # ever one identity is attempted (see get_selected_identity), so this
    # doesn't need to scale with how many are registered.
    if selected_is_sk:
        overall_timeout = timeout + 25
    else:
        overall_timeout = timeout + 5

    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=overall_timeout, **kwargs,
        )
    except subprocess.TimeoutExpired:
        if selected_is_sk:
            raise RuntimeError(
                f"No response from {session.hostname} within {overall_timeout}s while "
                "waiting on FIDO2 authentication.\nMake sure the security key is "
                "plugged in and touch it promptly once it starts blinking."
            )
        raise RuntimeError(f"Connection to {session.hostname} timed out after {timeout}s.")
    except FileNotFoundError:
        raise RuntimeError("ssh was not found in PATH.")

    if result.returncode == 0:
        return f"Successfully connected to {session.hostname}."

    stderr = (result.stderr or "").strip() or f"ssh exited with code {result.returncode}."

    lowered = stderr.lower()
    if "host identification has changed" in lowered:
        raise HostKeyChangedError(
            f"The host key for {session.hostname} doesn't match the one saved in known_hosts."
        )
    if "host key is known for" in lowered:
        raise RuntimeError(
            f"The host key for {session.hostname} hasn't been verified on this computer yet.\n\n"
            "Use Connect once to check and accept it, then test again."
        )

    if "permission denied" in stderr.lower():
        if session.auth_method == "keyfile":
            if selected_is_sk:
                raise RuntimeError(
                    f"{stderr}\n\n"
                    "This usually means the security key wasn't plugged in, the "
                    "touch/fingerprint wasn't confirmed in time, or the fingerprint "
                    "didn't match. Reconnect the key and try again, or use Connect "
                    "to retry interactively."
                )
            raise RuntimeError(
                f"{stderr}\n\n"
                "Either the server doesn't accept this key, or the key has a "
                "passphrase and isn't loaded in an SSH agent (this test can't "
                "prompt for it, though Connect would)."
            )
        # password / local: BatchMode can't answer an interactive prompt, so a
        # denial here only means this headless test can't verify it — unless
        # the server's own list of accepted methods doesn't include a password
        # method at all, in which case Connect can't fall back to one either.
        offered = re.search(r"permission denied \(([^)]*)\)", stderr, re.IGNORECASE)
        if offered:
            methods = {m.strip() for m in offered.group(1).split(",")}
            if not methods & {"password", "keyboard-interactive"}:
                if session.auth_method == "local":
                    raise RuntimeError(
                        f"{stderr}\n\n"
                        f"This server only accepts: {', '.join(sorted(methods))}, "
                        "and none of the keys ssh found on this machine matched."
                    )
                raise RuntimeError(
                    f"{stderr}\n\n"
                    "This server doesn't accept password login "
                    f"(it only offers: {', '.join(sorted(methods))}). "
                    "Change this session's authentication method."
                )
        return (
            f"Reached {session.hostname}, but authentication requires "
            "interactive input (e.g. a password) that this automated test "
            "can't supply.\nConnectivity and the server configuration look "
            "correct — use Connect to complete a real login."
        )

    raise RuntimeError(stderr)


def launch_session(
    session: Session,
    identity_key_dir: Optional[str] = None,
    font_face: Optional[str] = None,
    font_size: Optional[int] = None,
    terminal_cols: Optional[int] = None,
    terminal_rows: Optional[int] = None,
    terminal_command: Optional[str] = None,
) -> None:
    ssh_args = build_ssh_args(session, identity_key_dir)
    color = session.background_color
    # Windows shows its own security-key dialog, so only the other platforms
    # need a line in the terminal.
    notice = None if sys.platform == "win32" else _security_key_notice(session, identity_key_dir)

    if sys.platform == "win32":
        _launch_windows(
            session.id, session.name, ssh_args, color, font_face, font_size,
            terminal_cols, terminal_rows,
        )
    elif sys.platform == "darwin":
        _launch_macos(
            session.name, ssh_args, color, font_face, font_size, terminal_cols, terminal_rows, notice
        )
    else:
        _launch_linux(
            session.name, ssh_args, color, terminal_cols, terminal_rows, notice, terminal_command
        )


def _security_key_banner() -> str:
    """The boxed notice shown above ssh, as a printf format string: a blank
    line, the box (blue, with the heading in amber), and another blank line.
    Colours are 256-colour codes, which every common terminal supports
    (Terminal.app has no 24-bit colour)."""
    amber, blue, reset = r"\033[38;5;214m", r"\033[38;5;39m", r"\033[0m"
    width = 57
    inner = width - 2
    heading = "SECURITY VERIFICATION:"
    body = "- Please touch your security key when it flashes."
    margin = " "

    star = blue + "*" + reset
    edge = margin + blue + "*" * width + reset
    empty = margin + star + " " * inner + star
    heading_row = margin + star + "   " + amber + heading + reset + " " * (inner - 3 - len(heading)) + star
    body_row = margin + star + "   " + blue + body + reset + " " * (inner - 3 - len(body)) + star
    box = [edge, empty, heading_row, body_row, empty, edge]
    return r"\n" + r"\n".join(box) + r"\n\n"


_SECURITY_KEY_NOTICE = _security_key_banner()


def _security_key_notice(session: Session, identity_key_dir: Optional[str]) -> Optional[str]:
    """A line to print in the new terminal before ssh starts, when the session
    logs in with a FIDO2 security key. ssh doesn't always say that it is
    waiting for a touch (on Linux the terminal can sit blank, with only the
    key itself flashing), so say it ourselves."""
    if session.auth_method != "keyfile":
        return None
    selected = get_selected_identity(session.identity_file)
    if selected and is_security_key_file(resolve_identity_file(selected, identity_key_dir)):
        return _SECURITY_KEY_NOTICE
    return None


# ------------------------------------------------------------------
# Windows
# ------------------------------------------------------------------

def launch_session_with_settings(session: Session, settings) -> None:
    """launch_session() with the user's saved terminal/key settings applied;
    shared by the main window and the headless --dial path."""
    launch_session(
        session,
        identity_key_dir=settings.identity_key_dir,
        font_face=settings.font_face,
        font_size=settings.font_size,
        terminal_cols=settings.terminal_cols,
        terminal_rows=settings.terminal_rows,
        terminal_command=settings.terminal_command,
    )


def _launch_windows(
    session_id: Optional[int],
    title: Optional[str],
    ssh_args: list[str],
    color: Optional[str],
    font_face: Optional[str],
    font_size: Optional[int],
    terminal_cols: Optional[int],
    terminal_rows: Optional[int],
) -> None:
    # wt has no CLI mechanism for ad-hoc per-tab font, size, or background —
    # every variant of --font-face/--font-size/--initialCols/--initialRows
    # was tested and confirmed to abort the launch outright, on new-tab and
    # even on a brand-new window. terminal_cols/terminal_rows are
    # consequently unsupported on Windows, the same way konsole has no
    # size/font args.
    #
    # Background color used to be injected via an OSC 11 escape sequence
    # written to the tab's own console. That leaked across tabs: opening a
    # second tab in the same reused "polyssh" window would reset the first
    # tab's background back to black, because both tabs resolved to the same
    # underlying wt profile and OSC 11 mutated that shared, live profile
    # state rather than a value scoped to one pane. Font and background are
    # now both set via a dedicated hidden wt profile *per session*, so
    # simultaneously open tabs never share a profile and can't interfere
    # with each other. This stays a Windows-only mechanism confined to this
    # function.
    wt = find_program("wt")
    if not wt:
        raise RuntimeError(
            "Windows Terminal (wt) was not found.\n"
            "Install Windows Terminal from the Microsoft Store."
        )
    cmd = [wt, "-w", "polyssh", "new-tab"]

    if title:
        # Without --suppressApplicationTitle, the remote shell's own prompt
        # setup (most Linux .bashrc/.zshrc defaults emit an OSC title
        # sequence) overwrites this the moment the session becomes
        # interactive — confirmed directly: identical launch with vs.
        # without the flag showed the title surviving only with it present.
        cmd += ["--title", _wt_title(title), "--suppressApplicationTitle"]

    if session_id is not None:
        profile_guid = _ensure_session_profile(session_id, font_face, font_size, color)
        if profile_guid:
            cmd += ["-p", profile_guid]

    # ssh is run directly, one argument per argument. There is deliberately no
    # shell in between: nothing in a path or name can be interpreted as code.
    cmd += ["--", *(_wt_argument(a) for a in ssh_args)]

    subprocess.Popen(cmd)


def _wt_argument(value: str) -> str:
    """wt treats ';' as "start another command", even inside quotes, unless
    it is written as '\\;'."""
    return value.replace(";", "\\;")


def _wt_title(name: str) -> str:
    """A session name made safe for the tab title: no control characters, no
    ';' and no leading '-' that wt would take for an option."""
    title = "".join(c for c in name if c.isprintable()).replace(";", ",").lstrip("-")
    return title or "PolySSH"


_POLYSSH_WT_NAMESPACE = uuid.UUID("d2f6a6d2-8f0a-4c1e-9a9b-2f6a6d2d2f6a")


def _session_profile_guid(session_id: int) -> str:
    return "{" + str(uuid.uuid5(_POLYSSH_WT_NAMESPACE, f"polyssh-session-{session_id}")) + "}"


def _wt_settings_path() -> Optional[Path]:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return None
    for candidate in (
        Path(local) / "Packages" / "Microsoft.WindowsTerminal_8wekyb3d8bbwe"
        / "LocalState" / "settings.json",
        Path(local) / "Packages" / "Microsoft.WindowsTerminalPreview_8wekyb3d8bbwe"
        / "LocalState" / "settings.json",
        Path(local) / "Microsoft" / "Windows Terminal" / "settings.json",
    ):
        if candidate.exists():
            return candidate
    return None


def _ensure_session_profile(
    session_id: int,
    font_face: Optional[str],
    font_size: Optional[int],
    background_color: Optional[str],
) -> Optional[str]:
    """Create/update a hidden wt profile dedicated to this one session and
    set its font/background/icon there, so overrides never touch the
    user's own profiles and never bleed into another session's tab.
    Returns the profile guid to pass to `wt -p`, or None if there's
    nothing to customize or wt's settings.json can't be found/updated."""
    has_icon = _ICON_PATH.exists()
    if not (font_face or font_size or background_color or has_icon):
        return None

    path = _wt_settings_path()
    if path is None:
        return None

    guid = _session_profile_guid(session_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        original = json.loads(json.dumps(data))
        profile_list = data.setdefault("profiles", {}).setdefault("list", [])

        profile = next((p for p in profile_list if p.get("guid") == guid), None)
        if profile is None:
            profile = {
                "guid": guid,
                "name": f"PolySSH session {session_id}",
                "hidden": True,
            }
            profile_list.append(profile)

        font = profile.setdefault("font", {})
        if font_face:
            font["face"] = font_face
        else:
            font.pop("face", None)
        if font_size:
            font["size"] = font_size
        else:
            font.pop("size", None)
        if not font:
            profile.pop("font", None)

        if background_color:
            profile["background"] = background_color
        else:
            profile.pop("background", None)

        if has_icon:
            profile["icon"] = str(_ICON_PATH)
        else:
            profile.pop("icon", None)

        # Keeps the tab title PolySSH gives it. Set in the profile as well as
        # on the command line, because wt forgets a command-line-only setting
        # when it reloads settings.json.
        profile["suppressApplicationTitle"] = True

        # Windows Terminal reloads when this file changes, and a reload at the
        # moment a tab opens can undo that tab's settings. Most connects change
        # nothing here, so only write when something actually differs.
        if data != original:
            path.write_text(json.dumps(data, indent=4), encoding="utf-8")
        return guid
    except Exception:
        return None


def remove_session_profile(session_id: int) -> None:
    """Best-effort cleanup of a session's dedicated wt profile once the
    session itself is deleted, so settings.json doesn't accumulate stale
    hidden profiles forever. Silently does nothing on non-Windows platforms
    or if wt's settings.json can't be found."""
    path = _wt_settings_path()
    if path is None:
        return

    guid = _session_profile_guid(session_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        profile_list = data.get("profiles", {}).get("list", [])
        filtered = [p for p in profile_list if p.get("guid") != guid]
        if len(filtered) != len(profile_list):
            data["profiles"]["list"] = filtered
            path.write_text(json.dumps(data, indent=4), encoding="utf-8")
    except Exception:
        pass


# ------------------------------------------------------------------
# macOS
# ------------------------------------------------------------------
#
# NOTE: implemented from documented Terminal.app AppleScript behavior —
# there is no Mac available in this environment to actually run it against.
# Everything below is reasoned through carefully but genuinely unverified;
# please confirm it works on real hardware and report back anything wrong.

def _launch_macos(
    title: Optional[str],
    ssh_args: list[str],
    color: Optional[str],
    font_face: Optional[str],
    font_size: Optional[int],
    terminal_cols: Optional[int],
    terminal_rows: Optional[int],
    notice: Optional[str] = None,
) -> None:
    # Terminal.app's `do script "command"` with no target reliably opens a
    # fresh window and returns a reference to the new tab. The alternative —
    # opening a new tab in an existing window, to consolidate sessions the
    # way the Windows Terminal integration does — requires driving System
    # Events with a synthetic Cmd+T keystroke, which needs the user to grant
    # Accessibility permissions to Terminal/osascript in System Settings on
    # first run. That's a failure mode with no way to test around it here,
    # so this deliberately opens one window per connection instead: it needs
    # no special permissions and is far more likely to just work.
    import shlex

    cmd = " ".join(shlex.quote(a) for a in ssh_args)
    if notice:
        cmd = f"printf {shlex.quote(notice)}; {cmd}"

    script_lines = [
        'tell application "Terminal"',
        "activate",
        f'set newTab to do script "{_applescript_escape(cmd)}"',
    ]
    if title:
        script_lines.append(f'set custom title of newTab to "{_applescript_escape(title)}"')
    if color:
        r, g, b = _hex_to_applescript_rgb(color)
        script_lines.append(f"set background color of newTab to {{{r}, {g}, {b}}}")
    if font_face:
        script_lines.append(f'set font name of newTab to "{_applescript_escape(font_face)}"')
    if font_size:
        script_lines.append(f"set font size of newTab to {font_size}")
    if terminal_cols:
        script_lines.append(f"set number of columns of newTab to {terminal_cols}")
    if terminal_rows:
        script_lines.append(f"set number of rows of newTab to {terminal_rows}")
    script_lines.append("end tell")

    try:
        subprocess.Popen(["osascript", "-e", "\n".join(script_lines)])
    except FileNotFoundError:
        raise RuntimeError("osascript was not found. This launch path requires macOS.")


def _applescript_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _hex_to_applescript_rgb(hex_color: str) -> tuple[int, int, int]:
    """AppleScript color specifications use 16-bit-per-channel values
    (0-65535), not the 0-255 used by hex color strings; 257 = 65535/255 is
    the exact scaling factor between the two ranges."""
    h = hex_color.lstrip("#")
    r = int(h[0:2], 16) * 257
    g = int(h[2:4], 16) * 257
    b = int(h[4:6], 16) * 257
    return r, g, b


# ------------------------------------------------------------------
# Linux
# ------------------------------------------------------------------
#
# Every connection runs through one small shell script (written below) that
# does everything PolySSH controls: the window title, the background colour,
# the security-key banner, running ssh, and keeping the window open if ssh
# itself fails. The terminal's only job is to run `sh script`, so what differs
# between terminals is just the few words in front of that command.

# (executable, arguments placed before the command, window-size option or None).
# The first one installed is used. Only gnome-terminal has been run so far; the
# others follow each terminal's documented command line. A terminal that is not
# listed can be set in Settings instead of being added here.
_LINUX_TERMINALS = [
    ("gnome-terminal", ["--"], ["--geometry={cols}x{rows}"]),
    ("konsole", ["-e"], None),
    ("xfce4-terminal", ["-x"], ["--geometry={cols}x{rows}"]),
    ("mate-terminal", ["-x"], ["--geometry={cols}x{rows}"]),
    ("x-terminal-emulator", ["-e"], None),
    ("xterm", ["-e"], ["-geometry", "{cols}x{rows}"]),
]


def _linux_terminal_command(
    script: str,
    terminal_cols: Optional[int],
    terminal_rows: Optional[int],
    terminal_command: Optional[str],
) -> Optional[list[str]]:
    """The command that opens a terminal running the launcher script, or None
    if no known terminal is installed. A terminal command set in Settings
    (for example "alacritty -e") wins over the built-in list; if that one
    can't be found it is an error, not a silent fallback, so a typo shows."""
    import shlex

    run = ["sh", script]
    if terminal_command and terminal_command.strip():
        try:
            custom = shlex.split(terminal_command)
        except ValueError as e:
            raise RuntimeError(f"The terminal command in Settings can't be read: {e}")
        program = find_program(custom[0]) if custom else None
        if not program:
            raise RuntimeError(
                f"The terminal command in Settings was not found: {terminal_command.strip()}"
            )
        return [program, *custom[1:], *run]

    for name, before, size_option in _LINUX_TERMINALS:
        program = find_program(name)
        if not program:
            continue
        size: list[str] = []
        if size_option and terminal_cols and terminal_rows:
            size = [part.format(cols=terminal_cols, rows=terminal_rows) for part in size_option]
        return [program, *size, *before, *run]
    return None


def _launch_linux(
    title: Optional[str],
    ssh_args: list[str],
    color: Optional[str],
    terminal_cols: Optional[int],
    terminal_rows: Optional[int],
    notice: Optional[str] = None,
    terminal_command: Optional[str] = None,
) -> None:
    script = _write_sh_launcher(ssh_args, title, color, notice)
    try:
        command = _linux_terminal_command(script, terminal_cols, terminal_rows, terminal_command)
        if command is None:
            raise RuntimeError(
                "No terminal emulator found.\n"
                "Install one (GNOME Terminal, Konsole, XFCE Terminal, MATE Terminal or XTerm), "
                "or enter your terminal's command in Settings."
            )
        subprocess.Popen(command)
    except Exception:
        try:
            os.remove(script)
        except OSError:
            pass
        raise


def _write_sh_launcher(
    ssh_args: list[str],
    title: Optional[str],
    color: Optional[str],
    notice: Optional[str] = None,
) -> str:
    """Write the temporary shell script a terminal runs for one connection:
    set the window title and background (terminal escape sequences, which
    every common terminal understands), print the notice, run ssh, and hold
    the window open if ssh could not connect."""
    import shlex

    cmd = " ".join(shlex.quote(a) for a in ssh_args)
    lines = [
        "#!/bin/sh",
        # The shell has already opened this file, so deleting it now is safe
        # and leaves nothing behind however the window ends up closed.
        'rm -f -- "$0"',
    ]
    if title:
        lines.append(f"printf '\\033]0;%s\\007' {shlex.quote(title)}")
    if color:
        lines.append(f"printf '\\033]11;{color}\\007'")
    if notice:
        lines.append(f"printf {shlex.quote(notice)}")
    lines += [
        cmd,
        "status=$?",
        # 255 is ssh's own code for failing to connect or log in. Any other
        # code belongs to the remote session (say, a last command that failed)
        # and must not keep the window open.
        'if [ "$status" -eq 255 ]; then',
        "  printf '\\nssh could not connect (exit code 255).\\nPress Enter to close. '",
        "  read -r _",
        "fi",
        'exit "$status"',
    ]

    fd, path = tempfile.mkstemp(suffix=".sh", prefix="polyssh_")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(path, 0o700)
    return path
