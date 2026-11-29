"""Option A dispatch classifier. Approval is not an OS sandbox or a fence override."""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
import stat
from collections.abc import Iterator, Set
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from proscenium.configuration import default_config_path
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
USER_INPUT_TOOL = "ask_user"
TASK_COMPLETE_TOOL = "task_complete"
SELF_RESTART = "Finish cleanly and ask the owner to run `proscenium service restart`."
_CREDENTIAL = re.compile(
    r"(?i)\b(?:github_token|gh_token|blendswap_key|proscenium_\w*_token|(?:set[-_])?cookie(?:s)?|authorization|password|api[-_]key|access[-_]token|secret[-_]key)\b"
)
_TOKEN_VALUE = re.compile(r"(?i)(?:gh[pousr]_|github_pat_|ya29\.|1//)[a-z0-9_-]*")
_SECRET_KEY = r"(?:refresh[-_]?token|access[-_]?token|id[-_]?token|auth[-_]?token|client[-_]?secret|private[-_]?key|secret[-_]?key|api[-_]?key|github[-_]?token|gh[-_]?token|blendswap[-_]?key|password|passwd|token|cookie|authorization|secret)"
_FIELD_NAME = rf"(?:[\w-]+[-_])?{_SECRET_KEY}"
_SECRET_NAME = re.compile(rf"(?i){_FIELD_NAME}")
_SECRET_FIELD = re.compile(rf"(?i)(?<![\w-]){_FIELD_NAME}(?:\\?[\"'])?\s*[:=]\s*")
_SECRET_FLAG = re.compile(rf"(?i)(?<![\w-])--{_FIELD_NAME}(?![\w-])")
_JSON_SECRET_KEY = rf'"{_FIELD_NAME}"[ \t]*:'
_JSON_SECRET_HEADER = re.compile(rf"(?i){_JSON_SECRET_KEY}[ \t\r\n]*$")
_JSON_MULTILINE_SECRET = re.compile(
    rf"(?i){_JSON_SECRET_KEY}[ \t]*\r?\n[ \t\r\n]*"
    r'(?:"(?:[^"\\\r\n]|\\[^\r\n])*"|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?)'
    r"(?=[ \t\r\n,}\]]|$)"
)
_SECRET_BLOCK = re.compile(
    rf"(?i)^\ufeff?(?P<indent>[ \t]*)(?:-[ \t]+)?[\"']?{_FIELD_NAME}[\"']?[ \t]*[:=]"
    r"(?:[ \t]*(?:[!&][^\s#]+[ \t]+)*[|>](?:[1-9][+-]?|[+-][1-9]?)?)?"
    r"[ \t]*(?:#.*)?\r?$"
)
_PEM = re.compile(r"(?i)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_BEARER = re.compile(r"(?i)\bbearer\s+\S+")
_STREAM_BOUNDARY = re.compile(rf"(?i)\bbearer\b|-----BEGIN|\b{_FIELD_NAME}\b|%")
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
    "gcloud",
    ".gcloud",
    "gh",
    "credentials.db",
    "access_tokens.db",
    "adc.json",
    "legacy_credentials",
    "secrets.json",
    "secret.json",
    "token.json",
    "token",
    "stored_tokens",
    ".huggingface",
    "secret",
    "secrets",
    "apikey",
    "api_key",
    "oauth",
    ".password-store",
    "chromium",
    "google-chrome",
    "bravesoftware",
    "microsoft-edge",
    ".mozilla",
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
_SERVICE_LIST = {"list-units", "list-unit-files"}
_UNIT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]{0,127}")
_UNIT_GLOB = r"(?!-)(?=[a-zA-Z0-9_.@-]*\*)[a-zA-Z0-9_.@*-]+"
_SHELL_META = re.compile(r"[;&|<>\r\n`$*?\[\]{}\\#()]")
_SHELL_TOKEN = re.compile(
    r"""(?P<space>[ \t\r]+)|(?P<comment>\#[^\n]*)|"""
    r"""(?P<operator>&>>|&>|<<<|<<-|<<|>>|<>|>\||>&|<&|&&|\|\||\|&|[;&|<>()\n])|"""
    r"""(?P<word>(?:'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\[\s\S]|[^\s'"\\;&|<>()])+)"""
)
_SHELL_REDIRECT = {">", ">>", ">|", "&>", "&>>", "<", "<>", ">&", "<&", "<<", "<<-", "<<<"}
_SHELL_PROCESS_CONTROL = {"kill", "pkill", "killall", "systemd-run"}
_SHELL_READERS = {
    "cat",
    "cut",
    "diff",
    "du",
    "echo",
    "file",
    "grep",
    "head",
    "ls",
    "printf",
    "pwd",
    "rg",
    "sort",
    "stat",
    "tail",
    "wc",
}
_SHELL_CHECKOUT_WRITERS = {"git", "make", "npm", "uv"}
_SHELL_OUTPUT_OPTIONS = {
    "--output",
    "--output-file",
    "--output-document",
    "--dump-header",
    "--cookie-jar",
    "--write-out",
    "--output-dir",
    "--trace",
    "--trace-ascii",
    "--stderr",
    "--etag-save",
}
_CURL_CREDENTIAL_OPTIONS = {
    "--user",
    "--proxy-user",
    "--oauth2-bearer",
    "--netrc-file",
    "--netrc",
    "--netrc-optional",
    "--key",
    "--pass",
    "--proxy-pass",
    "--proxy-key",
    "--cert",
    "--proxy-cert",
    "--cookie",
}
_CURL_OUTPUT_SHORT = {"o", "c", "D", "w"}
_CURL_CREDENTIAL_SHORT = {"u", "U", "E", "n", "b"}
# Other curl short options that consume a value, including in a cluster.
_CURL_VALUE_SHORT = set("AKCdeFhHmPQrtTxyYXz")
_SHELL_PATH_WRITERS = {
    "cp",
    "dd",
    "install",
    "ln",
    "mkdir",
    "mv",
    "rm",
    "rmdir",
    "tee",
    "touch",
    "truncate",
    "unlink",
}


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
            or part.startswith("user.conf")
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


def _systemd_system_roots() -> tuple[Path, ...]:
    return (
        _SYSTEMD_SYSTEM_ROOT.parent / "environment.d",
        *(
            _SYSTEMD_SYSTEM_ROOT / name
            for name in (
                "user",
                "user.conf",
                _USER_MANAGER_DROPINS,
                "user-generators",
                "user-environment-generators",
            )
        ),
    )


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
    system_roots = _systemd_system_roots()
    roots.update(root for root in system_roots if root.is_symlink() or root.exists())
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
            if (
                source in system_roots
                and not source.is_symlink()
                and not os.access(source, os.R_OK)
            ):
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
    decoded = unquote(text)
    return bool(
        _CREDENTIAL.search(decoded)
        or _TOKEN_VALUE.search(decoded)
        or _SECRET_FIELD.search(decoded)
        or _SECRET_FLAG.search(decoded)
        or _BEARER.search(decoded)
        or _PEM.search(decoded)
    )


def credential_key(key: str) -> bool:
    return bool(_SECRET_NAME.fullmatch(key) or credential_text(key))


def _redact_secret_blocks(text: str) -> str:
    result: list[str] = []
    indent: int | None = None
    for line in text.split("\n"):
        if indent is not None:
            if not line.strip() or len(line) - len(line.lstrip(" \t")) > indent:
                continue
            indent = None
        # A quoted key with a pending JSON value is not indentation-delimited.
        # Leave unmatched JSON to the subsequent fail-closed multiline pass.
        if (block := _SECRET_BLOCK.fullmatch(line)) and not _JSON_SECRET_HEADER.search(line):
            indent = len(block["indent"])
            result.append("[redacted]")
        else:
            result.append(line)
    return "\n".join(result)


def sanitise_text(text: str) -> str:
    # Encoded credentials, multi-line fields and unfinished PEM blocks must not
    # leave their continuation lines in the output.
    decoded = unquote(text)
    if _PEM.search(decoded) or (decoded != text and credential_text(decoded)):
        return "[redacted]"
    # JSON values can be on the next line without any additional indentation.
    # Consume them before treating indent-delimited YAML fields.
    text = _redact_secret_blocks(_JSON_MULTILINE_SECRET.sub("[redacted]", text))
    if any(
        text[match.end() : match.end() + 1] in ("{", "[") for match in _SECRET_FIELD.finditer(text)
    ):
        return "[redacted]"
    for pattern in (_SECRET_FIELD, _BEARER):
        if any("\n" in match[0] or "\r" in match[0] for match in pattern.finditer(text)):
            return "[redacted]"
    return "".join(
        "[redacted]" + ("\n" if line.endswith("\n") else "") if credential_text(line) else line
        for line in re.findall(r"[^\n]*\n|[^\n]+$", text)
    )


def stream_sensitive_line(line: str) -> bool:
    # Stop releasing the prefix before any line that could open a multi-line
    # field, encoded credential, Bearer value or private-key block.
    return bool(
        _SECRET_BLOCK.fullmatch(line.removesuffix("\n"))
        or _JSON_SECRET_HEADER.search(line)
        or credential_text(line)
        or _STREAM_BOUNDARY.search(line)
    )


def _secret_path(path: Path) -> bool:
    for component in path.parts:
        name = component.lower()
        if (
            name.startswith((".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"))
            or name in _PROTECTED
            or re.fullmatch(r"(?:.*credentials.*|.*service.*account.*)\.json", name)
            or name.endswith((".pem", ".key", ".p12", ".pfx", ".sqlite3-wal", ".sqlite3-shm"))
        ):
            return True
    parts = {p.lower() for p in path.parts}
    return (
        (".config" in parts and bool(parts & {"gh", "hub", "mixamo"}))
        or ("huggingface" in parts and bool(parts & {".cache", "token", "stored_tokens"}))
        or ("opencode" in parts and bool(parts & {"auth", "token", "tokens"}))
        or (
            "copilot" in parts
            and bool(parts & {"auth", "token", "tokens", "cache", "session-state"})
        )
    )


@dataclass(frozen=True)
class Scope:
    app_root: Path
    data_directory: Path
    config_path: Path
    project_roots: tuple[Path, ...] = ()

    def path(
        self,
        raw: str,
        *,
        write: bool = False,
        require_file: bool = True,
        private_config: bool = False,
        allow_system_hardlinks: bool = False,
    ) -> Path:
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
        if resolved.is_file():
            info = resolved.stat()
            if info.st_nlink != 1 and not (
                allow_system_hardlinks
                and resolved.is_relative_to(Path("/usr"))
                and info.st_uid == 0
                and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            ):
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
                _overlaps(candidate, path)
                for candidate in (lexical, resolved)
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
            if require_file and (
                resolved.is_dir() or (resolved.exists() and not resolved.is_file())
            ):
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


def _read_probe_arguments(exe: str, args: list[str], *, unit_globs: bool = False) -> bool:
    unit = rf"(?:{_UNIT.pattern}|{_UNIT_GLOB})" if unit_globs else _UNIT.pattern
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


SYSTEM_BIN_DIRS = tuple(Path(p) for p in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"))
_SYSTEM_BIN_PARENTS = {Path("/"), Path("/usr"), *SYSTEM_BIN_DIRS}


def _read_probe(exe: str, args: list[str], command: str) -> bool:
    unit_globs = (
        exe == "/usr/bin/systemctl"
        and len(args) >= 2
        and args[0] == "--user"
        and args[1] in _SERVICE_LIST
    )
    if unit_globs:
        # Inspect whole raw words: shlex has already discarded the quoting in args.
        command = _SHELL_TOKEN.sub(
            lambda token: "pattern" if re.fullmatch(rf"'{_UNIT_GLOB}'", token[0]) else token[0],
            command,
        )
    path = Path(exe)
    return (
        not _SHELL_META.search(command)
        and _read_probe_arguments(path.name, args, unit_globs=unit_globs)
        and trusted_system_binary(path) is not None
    )


def trusted_system_binary(path: Path) -> Path | None:
    if path.parent not in SYSTEM_BIN_DIRS:
        return None
    try:
        for _ in range(16):
            for component in (*reversed(path.parents), path):
                info = component.lstat()
                if info.st_uid != 0:
                    return None
                if stat.S_ISLNK(info.st_mode):
                    link = component.parent / component.readlink()
                    if ".." in link.parts:
                        return None
                    if component == path:
                        if link.parent not in SYSTEM_BIN_DIRS:
                            return None
                    elif link not in _SYSTEM_BIN_PARENTS:
                        return None
                    path = link / path.relative_to(component) if component != path else link
                    break
                if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or (
                    os.geteuid() != 0 and os.access(component, os.W_OK, effective_ids=True)
                ):
                    return None
            else:
                if (
                    path.parent in SYSTEM_BIN_DIRS
                    and stat.S_ISREG(info.st_mode)
                    and os.access(path, os.X_OK)
                ):
                    return path
                return None
    except OSError:
        return None
    return None


def find_trusted_system_binary(name: str) -> Path | None:
    path = Path(name)
    if path.is_absolute():
        return trusted_system_binary(path)
    if not name or path.name != name or name in {".", ".."}:
        return None
    return next(
        (
            verified
            for directory in SYSTEM_BIN_DIRS
            if (verified := trusted_system_binary(directory / name))
        ),
        None,
    )


def _shell_segments(command: str) -> list[tuple[list[str], list[tuple[str, str]]]]:
    # Keep quoted punctuation as data, not operators. This is a lexical pass,
    # not an interpreter for substitutions, shell functions or subprocesses.
    tokens = []
    pos = 0
    while pos < len(command):
        token = _SHELL_TOKEN.match(command, pos)
        if token is None:
            raise ValueError("Unparseable shell token")
        pos = token.end()
        if token.lastgroup == "operator":
            tokens.append((True, token[0]))
        elif token.lastgroup == "word":
            tokens.append((False, shlex.split(token[0])[0]))
    segments = []
    words: list[str] = []
    redirects: list[tuple[str, str]] = []
    pending = None
    for operator, value in tokens:
        if pending is not None:
            if operator or not value:
                raise ValueError("Redirection has no target")
            redirects.append((pending, value))
            pending = None
        elif not operator:
            words.append(value)
        elif value in _SHELL_REDIRECT:
            pending = value
        elif words or redirects:
            segments.append((words, redirects))
            words, redirects = [], []
    if pending is not None:
        raise ValueError("Redirection has no target")
    if words or redirects:
        segments.append((words, redirects))
    return segments


def _shell_operand(word: str, *, options: bool) -> str:
    if options and (word.startswith("--") or re.match(r"^[a-zA-Z_][\w]*=", word)):
        word = word.partition("=")[2]
    elif options and re.match(r"^-[a-zA-Z]+(?:/|\.{1,2}/|~/)", word):
        word = re.sub(r"^-[a-zA-Z]+", "", word)
    if word.startswith("@"):
        word = word[1:]
    if re.match(r"^[\w+.-]+://", word) and not word.startswith("file:"):
        url = urlsplit(word)
        if url.username is not None or url.password is not None:
            raise PolicyViolation("Credential-bearing URLs are prohibited.")
        return ""
    return word


def _shell_args(exe: str, args: list[str]) -> Iterator[tuple[str, bool]]:
    """Yield lexical operands tagged as read/default or explicit output."""
    options = True
    remaining = iter(args)
    for arg in remaining:
        if options and arg == "--":
            options = False
            continue
        flag, equal, value = arg.partition("=")
        output = options and flag in _SHELL_OUTPUT_OPTIONS
        attached = bool(equal)
        if options and exe == "curl":
            if flag in _CURL_CREDENTIAL_OPTIONS:
                raise PolicyViolation(
                    "Curl options that supply or load credentials are prohibited."
                )
            if arg.startswith("-") and not arg.startswith("--"):
                for index, short in enumerate(arg[1:], 2):
                    if short in _CURL_CREDENTIAL_SHORT:
                        raise PolicyViolation(
                            "Curl options that supply or load credentials are prohibited."
                        )
                    if short in _CURL_OUTPUT_SHORT:
                        flag, value = "-" + short, arg[index:]
                        output, attached = True, bool(value)
                        break
                    if short in _CURL_VALUE_SHORT:
                        # Do not mistake characters in a value for clustered flags.
                        if index == len(arg):
                            operand = _shell_operand(next(remaining, ""), options=False)
                        else:
                            operand = _shell_operand(arg[index:], options=False)
                        if operand:
                            yield operand, False
                        break
                else:
                    continue
                if not output:
                    continue
        elif options and arg.startswith(("-o", "-O")):
            flag, value = arg[:2], arg[2:]
            output, attached = True, bool(value)
        elif (
            options and exe == "sort" and (cluster := re.fullmatch(r"-[bdfgiMhnRrusVz]+o(.*)", arg))
        ):
            flag, value = "-o", cluster[1]
            output, attached = True, bool(value)
        if output:
            value = value if attached else next(remaining, "")
            if not value:
                raise PolicyViolation("Shell output option has no reviewable destination.")
            if exe == "curl" and flag in {"--write-out", "-w"}:
                paths = re.findall(r"%output\{(?:>>)?([^}]+)\}", value)
                if paths:
                    for path in paths:
                        yield path, True
                    continue
                if value.startswith("@"):
                    yield _shell_operand(value, options=False), False
                    continue
                if "%{" in value:
                    continue
            if value != "-":
                yield value, True
            continue
        operand = _shell_operand(arg, options=options)
        if operand and (not options or not operand.startswith("-")):
            yield operand, False


def _shell_path(value: str, cwd: Path, scope: Scope, *, write: bool = False) -> Path:
    for prefix in ("$HOME/", "${HOME}/"):
        if value.startswith(prefix):
            value = "~/" + value.removeprefix(prefix)
    if value.startswith(("~", "file:")) or Path(value).is_absolute():
        path = value
    else:
        path = str(cwd / value)
    resolved = scope.path(path, write=write, require_file=False, allow_system_hardlinks=not write)
    for private in (default_config_path().parent, Path.home() / ".config/proscenium"):
        if _overlaps(Path(path).expanduser(), private) or _overlaps(resolved, private.resolve()):
            raise PolicyViolation("Read private configuration only through grip_read_config.")
    return resolved


def _shell_command_words(words: list[str]) -> tuple[list[str], list[str], bool]:
    index = 0
    environment = []
    while index < len(words) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[index], re.S):
        environment.append(words[index].partition("=")[2])
        index += 1
    prefixed = index != 0
    while index < len(words) and Path(words[index]).name == "env":
        prefixed = True
        if "/" in words[index]:
            environment.append(words[index])
        index += 1
        while index < len(words) and words[index].startswith("-"):
            option = words[index]
            index += 1
            if option == "--":
                break
            if option in {"-", "-i", "--ignore-environment"}:
                continue
            if option in {"-u", "--unset"} and index < len(words):
                index += 1
                continue
            if option.startswith(("-u", "--unset=")) and option not in {"-u", "--unset="}:
                continue
            # Options such as -S and -C change the command or its working directory.
            raise PolicyViolation("Unsupported env option prevents reviewing the shell command.")
        while index < len(words) and "=" in words[index]:
            environment.append(words[index].partition("=")[2])
            index += 1
        if index == len(words):
            raise PolicyViolation("Unfiltered environment dumps are prohibited.")
    return words[index:], environment, prefixed


def _shell(command: str, scope: Scope) -> PolicyResult:
    if not command.strip() or len(command.encode()) > 16 * 1024 or "\x00" in command:
        return deny("Shell command is empty, oversized or contains a NUL byte.")
    if credential_text(command):
        return deny("Credentials, auth headers and secret values are prohibited.")
    try:
        segments = _shell_segments(command.replace("\\\n", ""))
        if not segments:
            return deny("Shell command is empty.")
        lexical = command + " " + " ".join(word for words, _ in segments for word in words)
        if credential_text(lexical):
            return deny("Credentials, auth headers and secret values are prohibited.")
        control = "|".join(
            sorted(_SERVICE_MUTATIONS | _SHELL_PROCESS_CONTROL | {"try-reload-or-restart", "link"})
        )
        if re.search(r"(?i)\b(?:proscenium|uvicorn)\b", lexical) and re.search(
            rf"(?i)(?<![\w-])(?:{control})(?![\w-])", lexical
        ):
            return deny(SELF_RESTART)

        targets = set()
        directories = {scope.app_root}
        for words, redirects in segments:
            words, environment, prefixed = _shell_command_words(words)
            exe = Path(words[0]).name if words else ""
            args = words[1:]
            if (
                len(segments) == 1
                and not prefixed
                and not redirects
                and words
                and _read_probe(words[0], args, command)
            ):
                return PolicyResult("allow", command, [], "Run a verified read-only probe")
            if exe in _SHELL_PROCESS_CONTROL:
                return deny(SELF_RESTART)
            if exe in {"printenv", "export", "set"} and not args:
                return deny("Unfiltered environment dumps are prohibited.")
            operands = list(_shell_args(exe, args))
            read_args = (
                exe in _SHELL_READERS
                or exe == "git"
                and bool(args)
                and args[0] in {"diff", "grep", "log", "show", "status", "rev-parse"}
                or exe == "sed"
                and not any(a.startswith(("-i", "--in-place")) for a in args)
                or exe in {"cd", "systemctl", "journalctl"}
                or _read_probe_arguments(exe, args)
            )
            if (
                exe in _SHELL_CHECKOUT_WRITERS
                and not read_args
                and any(
                    cwd.is_relative_to(root) for cwd in directories for root in scope.project_roots
                )
            ):
                return deny("Direct writes to registered workspaces are prohibited.")
            next_directories = set()
            for cwd in directories:
                for raw in environment:
                    value = _shell_operand(raw, options=False)
                    if value and (
                        "/" in value
                        or value.startswith("file:")
                        or re.fullmatch(r"[\w .@+-]+", value)
                    ):
                        path = _shell_path(value, cwd, scope)
                        if "/" in value or path.exists():
                            targets.add(str(path))
                for operator, target in redirects:
                    if operator in {"<<", "<<-", "<<<"} or (
                        operator in {">&", "<&"} and re.fullmatch(r"\d+-?|-", target)
                    ):
                        continue
                    targets.add(str(_shell_path(target, cwd, scope, write=">" in operator)))
                if words and "/" in words[0]:
                    targets.add(str(_shell_path(words[0], cwd, scope)))
                for value, explicit_output in operands:
                    if explicit_output:
                        targets.add(str(_shell_path(value, cwd, scope, write=True)))
                        continue
                    path_like = "/" in value or value.startswith((".", "~", "file:"))
                    if not path_like and not re.fullmatch(r"[\w .@+-]+", value):
                        continue
                    path = _shell_path(value, cwd, scope)
                    if (
                        path_like
                        or path.exists()
                        or (
                            not read_args
                            and (
                                Path(value).suffix
                                or cwd != scope.app_root
                                or exe in _SHELL_PATH_WRITERS
                            )
                        )
                    ):
                        if not read_args:
                            path = _shell_path(value, cwd, scope, write=True)
                        targets.add(str(path))
                    if exe == "cd" and path.is_dir():
                        next_directories.add(path)
            directories.update(next_directories)
            if len(directories) > 16:
                return deny("Shell working directories cannot be safely reviewed.")
        return PolicyResult(
            "ask",
            command,
            sorted(targets),
            "Run shell command from the Proscenium checkout (review the exact command before approving)",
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
