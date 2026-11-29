"""Option A dispatch classifier. Approval is not an OS sandbox or a fence override."""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
import stat
from collections.abc import Set
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from proscenium.contracts import canonical

READ_TOOLS = frozenset(
    {
        "grip_inspect_environment",
        "grip_list_projects",
        "grip_read_config",
        "grip_inspect_import_source",
        "search_web",
    }
)
MUTATION_TOOLS = frozenset(
    {
        "grip_manage_service",
        "grip_update_config",
        "grip_write_file",
        "grip_import_project",
        "grip_backup_project",
        "grip_verify_backup",
    }
)
NATIVE_TOOLS = {
    "view": "read",
    "bash": "shell",
    "web_fetch": "url",
}
SELF_RESTART = "Finish cleanly and ask the owner to run `proscenium service restart`."
_CREDENTIAL = re.compile(
    r"(?i)\b(?:github_token|gh_token|blendswap_key|proscenium_\w*_token|gh[pousr]_[a-z0-9]{12,}|github_pat_[a-z0-9_]{12,}|(?:set[-_])?cookie(?:s)?|authorization|password|api[-_]key|access[-_]token|secret[-_]key)\b|\bbearer\s+\S+"
)
_PROTECTED = {
    ".envrc",
    ".direnv",
    ".ssh",
    ".git-credentials",
    ".netrc",
    "hosts.yml",
    "shadow",
    "gshadow",
    ".copilot",
    "github-copilot",
    "copilot-runtime",
    "auth.json",
    "auth.db",
    "credentials",
    "credentials.json",
    "tokens.json",
    "cookies",
    ".npmrc",
    ".pypirc",
    "registry.sqlite3",
    "state.sqlite3",
    "grip.sqlite3",
    "owner.lock",
    ".git",
    ".proscenium",
    ".aws",
    ".azure",
    ".gnupg",
    ".docker",
    ".kube",
    ".gitconfig",
    ".curlrc",
    ".bashrc",
    ".zshrc",
    ".profile",
    ".bash_history",
    ".zsh_history",
    "keyrings",
    "hosts.yaml",
    "cookies.sqlite",
    "login data",
}
_SERVICE_MUTATIONS = {
    "start",
    "stop",
    "restart",
    "reload",
    "try-restart",
    "reload-or-restart",
    "disable",
    "enable",
    "mask",
    "unmask",
    "kill",
    "edit",
    "revert",
    "uninstall",
}
_SERVICE_READ = {
    "status",
    "is-active",
    "is-enabled",
    "list-units",
    "list-unit-files",
    "show",
}
_UNIT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]{0,127}")
_SHELL_META = re.compile(r"[;&|<>\n\r]")


@dataclass(frozen=True)
class PolicyResult:
    disposition: Literal["allow", "ask", "deny"]
    command_text: str
    target_paths: list[str]
    summary: str


class PolicyViolation(ValueError):
    """Fixed, model-safe explanation of a denied operation."""


def deny(reason: str) -> PolicyResult:
    return PolicyResult("deny", "", [], reason)


def is_proscenium_unit(unit: str) -> bool:
    return Path(unit).name.lower().startswith("proscenium")


def is_proscenium_unit_path(path: Path) -> bool:
    parts = tuple(part.lower() for part in path.parts)
    return any(
        part.startswith("proscenium")
        and (
            "systemd" in parts[:i]
            or re.search(
                r"\.(?:service|socket|timer|target|path|slice|scope|mount|automount|swap)", part
            )
        )
        for i, part in enumerate(parts)
    )


_UNIT_TYPE = r"(?:service|socket|timer|target|slice|scope|path|mount|automount|swap)"
_NAMED_UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,126}\." + _UNIT_TYPE)
_USER_MANAGER_DROPINS = "user.conf.d"
_SYSTEMD_SYSTEM_ROOT = Path("/etc/systemd")
_SHARED_SYSTEMD = {
    "unit.d",
    "user.conf",
    _USER_MANAGER_DROPINS,
    "system.conf",
    "system.conf.d",
    "user-generators",
    "user-environment-generators",
    "system-generators",
    "system-environment-generators",
}


def _check_systemd_fence(path: Path) -> None:
    parts = tuple(part.lower() for part in path.parts)
    if is_proscenium_unit_path(path):
        raise PolicyViolation(SELF_RESTART)
    if "environment.d" in parts or (
        "systemd" in parts
        and any(
            part in _SHARED_SYSTEMD
            or re.fullmatch(_UNIT_TYPE + r"\.d", part)
            or part.endswith((".wants", ".requires", ".upholds"))
            for part in parts[parts.index("systemd") + 1 :]
        )
    ):
        raise PolicyViolation("Writes to shared systemd configuration are prohibited.")


def systemd_write_target(path: Path) -> str | None:
    """Return the named user unit for a permitted filename, not approval of its contents."""
    _check_systemd_fence(path)
    parts = tuple(part.lower() for part in path.parts)
    if "systemd" not in parts:
        return None
    index = parts.index("systemd") + 1
    subtree = parts[index:]
    if subtree[:1] == ("user",):
        entries = path.parts[index + 1 :]
        if len(entries) == 1 and _NAMED_UNIT.fullmatch(entries[0]):
            return entries[0]
        if (
            len(entries) == 2
            and entries[0].endswith(".d")
            and _NAMED_UNIT.fullmatch(entries[0][:-2])
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.conf", entries[1])
        ):
            return entries[0][:-2]
    raise PolicyViolation("Only a specific external user unit or its named drop-in can be edited.")


def systemd_configuration_aliases(target: Path) -> tuple[Path, ...]:
    """Find logical configuration paths that resolve to the write target."""
    home = Path.home()
    config = {home / ".config"}
    data = {home / ".local/share"}
    for variable, directories in (("XDG_CONFIG_HOME", config), ("XDG_DATA_HOME", data)):
        value = Path(os.environ.get(variable, ""))
        if value.is_absolute():
            directories.add(value)
    roots = {
        base / "systemd" / name for base in config | data for name in {"user", *_SHARED_SYSTEMD}
    } | {base / "environment.d" for base in config}
    # This optional system-wide directory also configures the user manager.
    system_dropins = _SYSTEMD_SYSTEM_ROOT / _USER_MANAGER_DROPINS
    if os.access(system_dropins, os.R_OK | os.X_OK):
        roots.add(system_dropins)
    stack: list[tuple[Path, frozenset[Path]]] = [(root, frozenset()) for root in sorted(roots)]
    matches = set()
    scanned = 0
    try:
        while stack:
            source, ancestors = stack.pop()
            resolved = source.resolve()
            if resolved == target:
                systemd_write_target(source)
                matches.add(source)
            try:
                info = source.stat()
            except FileNotFoundError:
                continue  # A dangling file link was checked by resolve() above.
            if not stat.S_ISDIR(info.st_mode):
                continue
            if target.is_relative_to(resolved) and target != resolved:
                # A directory link can also reference a not-yet-created drop-in.
                alias = source / target.relative_to(resolved)
                if alias.resolve() == target:
                    systemd_write_target(alias)
                    matches.add(alias)
            if resolved in ancestors or len(ancestors) >= 24:
                raise PolicyViolation(
                    "The systemd configuration contains an unreviewable directory link."
                )
            with os.scandir(source) as entries:
                for entry in entries:
                    scanned += 1
                    if scanned > 4096:
                        raise PolicyViolation(
                            "The systemd configuration exceeds the inspection limit."
                        )
                    stack.append((Path(entry.path), ancestors | {resolved}))
    except (OSError, RuntimeError) as exc:
        raise PolicyViolation(
            "The user's systemd configuration could not be inspected safely."
        ) from exc
    return tuple(sorted(matches))


def credential_text(text: str) -> bool:
    return bool(
        _CREDENTIAL.search(unquote(text))
        or re.search(r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----", text)
    )


def _secret_path(path: Path) -> bool:
    for component in path.parts:
        name = component.lower()
        if (
            name.startswith((".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"))
            or name in _PROTECTED
            or name.endswith((".pem", ".key", ".p12", ".pfx", ".sqlite3-wal", ".sqlite3-shm"))
        ):
            return True
    parts = {p.lower() for p in path.parts}
    return ("mixamo" in parts and ".config" in parts) or (
        "copilot" in parts and bool(parts & {"auth", "token", "tokens", "cache", "session-state"})
    )


@dataclass(frozen=True)
class Scope:
    app_root: Path
    data_directory: Path
    config_path: Path
    project_roots: tuple[Path, ...] = ()

    def path(self, raw: str, *, write: bool = False, private_config: bool = False) -> Path:
        if (
            not raw
            or any(c in raw for c in ("\x00", "\n", "\r"))
            or raw.startswith(("file:", "~"))
            and not raw.startswith("~/")
        ):
            raise PolicyViolation("The target path cannot be safely resolved.")
        raw_path = Path(raw).expanduser()
        lexical = raw_path if raw_path.is_absolute() else self.app_root / raw_path
        resolved = lexical.resolve()
        config_dir = self.config_path.parent.resolve()
        if not (private_config and lexical == resolved == self.config_path.absolute()) and (
            any(_overlaps(candidate, config_dir) for candidate in (lexical, resolved))
            or any(parent.resolve().is_relative_to(config_dir) for parent in lexical.parents)
        ):
            raise PolicyViolation("Read private configuration only through grip_read_config.")
        for path in (lexical, resolved, *(parent.resolve() for parent in lexical.parents)):
            if (
                _secret_path(path)
                or any(path.is_relative_to(Path(p)) for p in ("/proc", "/dev", "/sys", "/run/user"))
                or path.is_relative_to(self.data_directory / "copilot-runtime")
                or path.is_relative_to(self.data_directory / "grip")
            ):
                raise PolicyViolation("Credential and private runtime paths are prohibited.")
        if resolved.is_file() and resolved.stat().st_nlink != 1:
            raise PolicyViolation("Hard-linked files cannot be safely attributed.")
        if write:
            if any(
                _overlaps(candidate, root)
                for root in self.project_roots
                for candidate in (lexical, resolved)
            ):
                raise PolicyViolation(
                    "Direct writes to registered workspaces are prohibited. Use the typed project tools."
                )
            if any(
                _overlaps(resolved, path)
                for path in (self.config_path.resolve(), self.data_directory)
            ):
                raise PolicyViolation(
                    "Use the typed configuration or recovery tool, not a raw write."
                )
            for candidate in (lexical, resolved):
                systemd_write_target(candidate)
            for parent in lexical.parents:
                # Preserve protected intermediate aliases even if a later `..`
                # escapes the resolved directory.
                _check_systemd_fence(parent.resolve())
            if resolved.is_dir() or (resolved.exists() and not resolved.is_file()):
                raise PolicyViolation("Grip writes need an ordinary file target.")
            if any(
                resolved.is_relative_to(Path(p))
                for p in ("/etc", "/usr", "/run", "/var/lib", "/boot")
            ):
                raise PolicyViolation("Raw writes to operating-system paths are prohibited.")
        return resolved

    def safe_read(self, path: Path) -> bool:
        home = Path.home()
        config = home / ".config"
        roots = (
            self.app_root,
            config / "systemd/user",
            config / "LM Studio",
            config / "comfyui",
            home / ".cache/lm-studio/logs",
            self.data_directory / "logs",
        )
        return any(path.is_relative_to(root.resolve()) for root in roots)


def _overlaps(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def _url(url: str) -> bool:
    try:
        if credential_text(url) or any(c.isspace() or ord(c) < 32 or c == "\\" for c in url):
            return False
        value = urlsplit(url)
        if (
            value.scheme not in {"http", "https"}
            or not value.hostname
            or value.username is not None
            or value.password is not None
            or value.fragment
        ):
            return False
        if value.query:  # An opaque query may be a signed URL even without a recognisable key.
            return False
        host = value.hostname.rstrip(".").lower()
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return bool(
                re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]+", host)
            ) and not host.endswith((".localhost", ".local", ".internal", ".test", ".invalid"))
    except (TypeError, ValueError):
        return False


def _flags(
    args: list[str],
    flags: set[str],
    valued: Set[str] = frozenset(),
    *,
    positional: str | None = None,
) -> bool:
    tokens = iter(args)
    for arg in tokens:
        flag, equal, value = arg.partition("=")
        if arg in flags:
            continue
        if flag in valued:
            value = value if equal else next(tokens, "")
            if not re.fullmatch(r"[\w][\w .,:@+/-]{0,127}", value) or value.startswith("/"):
                return False
            continue
        if positional is None or not re.fullmatch(positional, arg):
            return False
    return True


def _read_probe(exe: str, args: list[str]) -> bool:
    unit = _UNIT.pattern
    if exe == "systemctl":
        if len(args) < 2 or args[0] != "--user" or args[1] not in _SERVICE_READ:
            return False
        unit_args = iter(args[2:])
        reviewed = []
        property_set = False
        for arg in unit_args:
            flag, equal, value = arg.partition("=")
            if flag in {"-p", "--property"}:
                value = value if equal else next(unit_args, "")
                if not value or set(value.split(",")) - {
                    "Id",
                    "Names",
                    "LoadState",
                    "ActiveState",
                    "SubState",
                    "MainPID",
                    "FragmentPath",
                    "UnitFileState",
                }:
                    return False
                property_set = True
            else:
                reviewed.append(arg)
        # Unfiltered show exposes Environment, ExecStart and arbitrary unit secrets.
        return (args[1] != "show" or property_set) and _flags(
            reviewed,
            {"--no-pager", "--plain", "--no-legend", "--failed", "--all"},
            {"--type", "--state"},
            positional=unit,
        )
    if exe == "journalctl":
        limits = [
            value if equal else (args[i + 1] if i + 1 < len(args) else "")
            for i, arg in enumerate(args)
            for flag, equal, value in [arg.partition("=")]
            if flag in {"-n", "--lines"}
        ]
        return (
            "--user" in args
            and "--no-pager" in args
            and len(limits) == 1
            and bool(re.fullmatch(r"[1-9][0-9]{0,2}", limits[0]))
            and int(limits[0]) <= 200
            and _flags(
                args,
                {"--user", "--no-pager", "-q", "--quiet"},
                {"-u", "--unit", "-n", "--lines", "--since", "--until"},
            )
        )
    if exe == "nvidia-smi":
        return _flags(
            args,
            {"-q", "--query", "-L", "--list-gpus", "--help", "--version"},
            {"--id", "-i", "--query-gpu", "--query-compute-apps", "--format"},
        )
    if exe == "lms":
        return len(args) == 1 and args[0] in {"ls", "ps", "status", "version", "--version"}
    if exe in {"blender", "uv", "node", "npm"}:
        return args == ["--version"]
    if exe in {"ffmpeg", "ffprobe"}:
        return args == ["-version"]
    if exe == "gh":
        return args == ["auth", "status"]
    if exe == "mixamo":
        return args in (["--help"], ["--version"])
    return False


def _shell(command: str, scope: Scope) -> PolicyResult:
    if re.search(r"(?i)\b(?:proscenium|uvicorn)\b", command) and re.search(
        r"(?i)\b(?:stop|restart|reload|disable|mask|uninstall|kill|pkill|killall)\b", command
    ):
        return deny(SELF_RESTART)
    if len(command) > 16000 or "\x00" in command or re.search(r"[`$*?\[\]{}\\\n\r#()]", command):
        return deny("Shell expansions, substitutions and obfuscated commands are prohibited.")
    if "|" in command and any(quote in command for quote in ("'", '"')):
        return deny("Quoted pipelines are not safely reviewable.")
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
        lexer.whitespace_split = True
        segments: list[list[str]] = [[]]
        for token in lexer:
            if token == "|":
                segments.append([])
            else:
                segments[-1].append(token)
        if any(not seg for seg in segments):
            return deny("Malformed shell command.")
        commands = []
        automatic = len(segments) == 1 and not _SHELL_META.search(command)
        for exe, *args in segments:
            if exe in {"kill", "pkill", "killall", "systemd-run"}:
                return deny(SELF_RESTART)
            if exe in {"git", "curl"}:
                return deny(
                    "Use grip_inspect_environment for host-owned Git and loopback diagnostics."
                )
            if any(_SHELL_META.search(a) for a in args):
                # Resolve potential write targets for the hard fences, but never
                # grant the native SDK a file effect it cannot bind to an inode.
                for i, arg in enumerate(args[:-1]):
                    if arg in {">", ">>", "<"}:
                        scope.path(args[i + 1], write=arg != "<")
                return deny(
                    "Shell redirections and compound commands are prohibited. Use typed Grip tools."
                )
            if not _read_probe(exe, args):
                if exe == "proscenium" and args in (["status"], ["doctor"], ["service", "status"]):
                    automatic = False
                elif (
                    exe == "echo"
                    and args
                    and all(
                        re.fullmatch(r"[a-zA-Z0-9 ._:,-]{1,120}", a) and not a.startswith("-")
                        for a in args
                    )
                ):
                    automatic = False
                elif (
                    len(segments) > 1
                    and exe == "head"
                    and len(args) == 2
                    and args[0] == "-n"
                    and re.fullmatch(r"[1-9][0-9]?", args[1])
                ):
                    automatic = False
                else:
                    return deny(
                        "Command effects cannot be safely bounded. Prefer a typed Grip tool."
                    )
            commands.append(exe)
        return PolicyResult(
            "allow" if automatic else "ask",
            command,
            [],
            "Run " + " | ".join(commands) + " from the Proscenium checkout",
        )
    except PolicyViolation as exc:
        return deny(str(exc))
    except (OSError, ValueError, RuntimeError):
        return deny("Shell command or targets could not be safely parsed.")


def classify(kind: str, name: str, arguments: dict[str, Any], scope: Scope) -> PolicyResult:
    if kind == "write" or name in {"write", "edit"}:
        return deny("Native edits are prohibited. Use grip_write_file.")
    try:
        text = canonical(arguments).decode()
        if credential_text(text):
            return deny("Credentials, auth headers and secret values are prohibited.")
        if kind == "shell" and name == "bash":
            command = arguments.get("fullCommandText", arguments.get("command"))
            return (
                _shell(command, scope)
                if isinstance(command, str)
                else deny("Missing shell command.")
            )
        if kind == "url" and name == "web_fetch":
            url = arguments.get("url")
            if not isinstance(url, str) or not _url(url):
                return deny("Only public URLs without credentials are permitted.")
            return PolicyResult(
                "ask" if re.search(r"(?i)\bpurchase\b", unquote(url)) else "allow",
                url,
                [],
                "Fetch public URL",
            )
        if kind in {"read", "write"} and NATIVE_TOOLS.get(name) == kind:
            path = next(
                (arguments[k] for k in ("path", "fileName", "file_path") if k in arguments), None
            )
            if not isinstance(path, str):
                return deny("The file operation has no reviewable target.")
            target = scope.path(path, write=kind == "write")
            proposed = arguments.get("diff")
            if not isinstance(proposed, str) or not proposed:
                proposed = text
            return PolicyResult(
                "allow" if kind == "read" and scope.safe_read(target) else "ask",
                proposed,
                [str(target)],
                "Read file" if kind == "read" else "Edit file",
            )
        if kind != "custom-tool" or name not in READ_TOOLS | MUTATION_TOOLS:
            return deny("Tool not on the Grip allowlist.")
        if name == "grip_manage_service" and is_proscenium_unit(arguments.get("unit", "")):
            return deny(SELF_RESTART)
        if name == "grip_write_file":
            path = scope.path(arguments["path"], write=True)
            return PolicyResult("ask", text, [str(path)], "Replace the selected text file")
        paths = {
            str(scope.path(v))
            for k, v in arguments.items()
            if k.endswith("_path") and isinstance(v, str)
        }
        for k in ("query",):
            if isinstance(arguments.get(k), str) and re.search(
                r"(?i)(?:\.env\b|\.ssh\b|/etc/shadow|~/.config/mixamo|copilot-runtime)",
                arguments[k],
            ):
                return deny("Credential paths must not be sent to a public service.")
        return PolicyResult(
            "allow" if name in READ_TOOLS else "ask",
            text,
            sorted(paths),
            name.removeprefix("grip_").replace("_", " "),
        )
    except (OSError, KeyError, TypeError, RuntimeError):
        return deny("Tool arguments could not be safely validated.")
    except PolicyViolation as exc:
        return deny(str(exc))
    except ValueError:
        return deny("Invalid or protected target.")
