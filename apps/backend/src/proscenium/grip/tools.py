"""Bounded host tools. SDK handlers in GripService own admission and execution fencing."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import sqlite3
import stat
import subprocess
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from copilot.tools import Tool, ToolHandler
from jsonschema import Draft202012Validator

from proscenium.api.errors import DomainError
from proscenium.auth import Caller
from proscenium.configuration import APP_ROOT, Settings, default_config_path
from proscenium.contracts import canonical
from proscenium.copilot.native import (
    Configuration,
    is_blender_mcp_configured,
    is_blendswap_mcp_configured,
)
from proscenium.operator.diagnostics import doctor_checks
from proscenium.previews.config import Rendering
from proscenium.projects.importer import import_project
from proscenium.providers.service import ProviderService
from proscenium.services import Services

from . import files
from .policy import (
    SELF_RESTART,
    SYSTEM_BIN_DIRS,
    PolicyResult,
    Scope,
    classify,
    credential_key,
    credential_text,
    find_trusted_system_binary,
    is_proscenium_unit,
    is_proscenium_unit_path,
    sanitise_text,
    systemd_configuration_aliases,
    systemd_write_target,
)

_STRING = {"type": "string", "minLength": 1, "maxLength": 4096}
SCHEMAS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "grip_inspect_environment": ("Inspect workstation readiness and live service status.", {}, []),
    "grip_list_projects": ("List registered project metadata and work/job counts.", {}, []),
    "grip_read_config": (
        "Read sanitised Proscenium configuration, not private file bytes.",
        {},
        [],
    ),
    "grip_inspect_import_source": (
        "Inspect a local project root or import manifest without writing.",
        {"source_path": _STRING},
        ["source_path"],
    ),
    "grip_manage_service": (
        "Request start, stop or restart of an identified external user service.",
        {"unit": _STRING, "action": {"enum": ["start", "stop", "restart"]}},
        ["unit", "action"],
    ),
    "grip_update_config": (
        "Request a validated top-level settings patch. Changed keys are replaced, not recursively merged.",
        {"updates": {"type": "object", "minProperties": 1}},
        ["updates"],
    ),
    "grip_write_file": (
        "Replace a bounded UTF-8 text file outside registered workspaces after explicit approval.",
        {
            "path": _STRING,
            "content": {"type": "string", "maxLength": files.LIMIT},
            "expected_sha256": {
                "anyOf": [
                    {"type": "null"},
                    {
                        "type": "string",
                        "pattern": "^[a-f0-9]{64}$",
                        "minLength": 64,
                        "maxLength": 64,
                    },
                ]
            },
        },
        ["path", "content"],
    ),
    "grip_import_project": (
        "Request import into an existing standalone workspace. Source is a local host import manifest or a folder with import.json.",
        {"source_path": _STRING, "target_path": _STRING, "manifest_path": _STRING},
        ["source_path", "target_path"],
    ),
    "grip_backup_project": (
        "Request an offline recovery backup. Reports offline prerequisites without bypassing them.",
        {"project_id": _STRING, "target_path": _STRING},
        ["project_id", "target_path"],
    ),
    "grip_verify_backup": (
        "Request verification of a private recovery backup.",
        {"backup_path": _STRING},
        ["backup_path"],
    ),
    "search_web": (
        "Discover public web sources. Do not send private context or credentials.",
        {
            "query": {**_STRING, "maxLength": 512},
            "limit": {"type": "integer", "minimum": 1, "maximum": 15},
        },
        ["query"],
    ),
}


def schema(name: str) -> dict[str, Any]:
    _, props, required = SCHEMAS[name]
    return {
        "type": "object",
        "properties": props,
        "required": required,
        "additionalProperties": False,
    }


def definitions(handler: Callable[[str], ToolHandler]) -> list[Tool]:
    # The host handler itself is the approval gate, including revalidation and
    # one-use consumption. No SDK-level custom-tool grant can bypass it.
    return [
        Tool(
            name=name,
            description=description,
            parameters=schema(name),
            handler=handler(name),
            skip_permission=True,
            defer="never",
        )
        for name, (description, _, _) in SCHEMAS.items()
    ]


class GripToolError(DomainError):
    """Fixed Grip tool guidance, never raw filesystem or provider exceptions."""


def _failure(message: str, *, code: str = "invalid_request", status: int = 422) -> GripToolError:
    return GripToolError(code, status, message)


def safe_value(value: Any) -> Any:
    """Keep named secrets and credential-looking strings out of model-facing summaries."""
    if isinstance(value, dict):
        return {key: safe_value(item) for key, item in value.items() if not credential_key(key)}
    if isinstance(value, (tuple, list)):
        return [safe_value(item) for item in value]
    if isinstance(value, str):
        return sanitise_text(value)
    return value


def activity_counts(services: Services, project_id: str) -> dict[str, int]:
    root = Path(services.registry.get(project_id)["path"])
    path = root / ".proscenium/state.sqlite3"
    if path.resolve() != path or not root.is_dir():
        raise _failure("Project activity location could not be verified.")
    if not path.exists():
        return {"active_work": 0, "unfinished_jobs": 0}
    try:
        # Inspect the existing representation without initialising or migrating a
        # creative workspace, including one registered by an older backend.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            work, jobs = db.execute(
                "SELECT count(CASE WHEN namespace='work' AND json_extract(body,'$.state') "
                "NOT IN ('completed','failed','stopped') THEN 1 END), "
                "count(CASE WHEN namespace='jobs' AND json_extract(body,'$.state') "
                "NOT IN ('succeeded','failed','cancelled') THEN 1 END) "
                "FROM records WHERE namespace IN ('work','jobs')"
            ).fetchone()
            return {"active_work": int(work), "unfinished_jobs": int(jobs)}
    except sqlite3.Error as exc:
        raise _failure("Project activity could not be observed.") from exc


def project_rows(services: Services) -> tuple[str | None, list[dict[str, Any]]]:
    with services.registry.store.transaction(write=False) as tx:
        active = tx.get("registry", "active", required=False)
        return active["project_id"] if active else None, tx.all("projects")


def build_scope(services: Services) -> Scope:
    _, projects = project_rows(services)
    settings = services.settings
    return Scope(
        APP_ROOT.resolve(),
        settings.data_directory.resolve(),
        settings._config_path or default_config_path(),
        tuple(Path(p["path"]).resolve() for p in projects),
    )


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    executable = find_trusted_system_binary(args[0])
    if executable is None:
        raise FileNotFoundError("Verified system diagnostic binary is unavailable")
    args = (str(executable), *args[1:])
    environment = {
        name: os.environ[name]
        for name in (
            "HOME",
            "USER",
            "LANG",
            "XDG_RUNTIME_DIR",
            "DBUS_SESSION_BUS_ADDRESS",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
        )
        if name in os.environ
    }
    environment.update(
        PATH=os.pathsep.join(map(str, SYSTEM_BIN_DIRS)),
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        SYSTEMD_PAGER="",
    )
    return subprocess.run(
        args,
        cwd=APP_ROOT,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=8,
        env=environment,
        stdin=subprocess.DEVNULL,
        check=False,
    )


def _probe(*args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return _run(*args)
    except (OSError, subprocess.SubprocessError):
        return None


def _identity(path: Path) -> list[str] | None:
    try:
        return _file_identity(path.stat())
    except FileNotFoundError:
        return None


def _file_identity(info: os.stat_result) -> list[str]:
    return [
        str(v) for v in (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    ]


def _bounded_file(path: Path, limit: int = 1024 * 1024) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise _failure("Expected a bounded, ordinary non-linked file.")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise _failure("File exceeds the inspection limit.")
    return data


def _real_source(
    raw: str, scope: Scope, *, write: bool = False, private_config: bool = False
) -> Path:
    path = scope.path(raw, write=write, private_config=private_config)
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = scope.app_root / candidate
    if path != candidate.absolute():
        raise _failure("Use a canonical path without links or parent traversal.")
    return path


_UNIT_DEPENDENCIES = (
    "Conflicts",
    "PartOf",
    "RequiredBy",
    "BoundBy",
    "BindsTo",
    "ConsistsOf",
    "Triggers",
    "TriggeredBy",
    "Wants",
    "Requires",
    "Upholds",
    "OnFailure",
    "OnSuccess",
    "PropagatesStopTo",
    "StopPropagatedFrom",
    "Requisite",
    "RequisiteOf",
    "ConflictedBy",
)
_UNIT_EXECS = (
    "ExecStart",
    "ExecStartPre",
    "ExecStartPost",
    "ExecStop",
    "ExecStopPost",
    "ExecReload",
    "ExecCondition",
)
_UNIT_PROPERTIES = (
    "Id",
    "Names",
    "LoadState",
    "ActiveState",
    "SubState",
    "FragmentPath",
    "DropInPaths",
    "Environment",
    "WorkingDirectory",
    *_UNIT_EXECS,
    *_UNIT_DEPENDENCIES,
)
_UNIT_EFFECT = re.compile(
    r"(?i)proscenium|(?:^|[^\w])(?:systemctl|pkill|killall|kill|uvicorn)(?:$|[^\w])"
)
_EXEC_META = re.compile(r"[;&|<>`$%\\\n\r{}()]")
_SHELL_INTERPRETERS = {"sh", "bash", "dash", "zsh", "fish", "ksh", "csh", "tcsh"}
_EXEC_WRAPPERS = {"env", "busybox"}
_LANGUAGE_INTERPRETER = re.compile(
    r"(?:perl|ruby|php|lua|luajit|tclsh|wish|python|pypy|node|julia|rscript|pwsh|osascript|deno|bun)[\w.-]*"
)
_AWK_INTERPRETERS = {"awk", "gawk", "mawk", "nawk"}
_INLINE_CODE_OPTION = re.compile(r"-[eEc].*|--(?:eval|exec)(?:=.*)?")
_INSTALL_TARGETS = {"default.target", "graphical-session.target"}
_IMPLICIT_DEPENDENCIES = {
    "Conflicts": {"shutdown.target"},
    "Requires": {"basic.target", "sysinit.target"},
}


def _unit_denied() -> GripToolError:
    return _failure(
        "Cannot verify the external unit is independent of Proscenium. Manage it outside Grip.",
        code="permission_denied",
        status=403,
    )


def _reviewable_exec(command: str) -> list[str]:
    if _EXEC_META.search(command) or _UNIT_EFFECT.search(command) or credential_text(command):
        raise _unit_denied()
    try:
        argv = shlex.split(command)
        path = Path(argv[0]) if argv else Path()
        resolved = path.resolve()
        if (
            not path.is_absolute()
            or ".." in path.parts
            or path.name in _EXEC_WRAPPERS
            or resolved.name in _EXEC_WRAPPERS
            or any(_INLINE_CODE_OPTION.fullmatch(arg) for arg in argv[1:])
            or _UNIT_EFFECT.search(str(resolved))
            or credential_text(str(resolved))
        ):
            raise _unit_denied()
        return argv
    except (OSError, RuntimeError, ValueError) as exc:
        raise _unit_denied() from exc


def _execution_source(path: Path, *, executable: bool) -> dict[str, Any]:
    # Bounded reads of the same fd used for the identity. Reject special
    # files before opening and confirm the opened inode is still regular.
    if not stat.S_ISREG(path.lstat().st_mode):
        raise _unit_denied()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (executable and not os.access(path, os.X_OK)):
            raise _unit_denied()
        full = info.st_size <= 16 * 1024 * 1024
        content = stream.read(info.st_size + 1 if full else 1024 * 1024)
        identity = _file_identity(info)
        if (full and len(content) != info.st_size) or identity != _file_identity(
            os.fstat(stream.fileno())
        ):
            raise _unit_denied()
    try:
        text = content.decode("utf-8") if b"\x00" not in content else None
    except UnicodeError:
        text = None
    if content.startswith(b"#!") and text is None:
        raise _unit_denied()
    if text is not None and (
        info.st_size > 1024 * 1024 or _UNIT_EFFECT.search(text) or credential_text(text)
    ):
        raise _unit_denied()
    return {
        "identity": identity,
        "kind": "text" if text is not None else "binary",
        "sha256" if full else "head_sha256": hashlib.sha256(content).hexdigest(),
    }


def _interpreter_entrypoint(names: set[str], args: list[str]) -> str | None:
    if not (
        names & (_SHELL_INTERPRETERS | _AWK_INTERPRETERS)
        or any(_LANGUAGE_INTERPRETER.fullmatch(name) for name in names)
    ):
        return None

    # AWK and PowerShell can treat an unflagged positional argument as code.
    # Require explicit file selection. Deno and Bun need their run subcommand.
    if names & _AWK_INTERPRETERS:
        if not args or args.pop(0) != "-f":
            raise _unit_denied()
    elif any(name.startswith("pwsh") for name in names):
        if not args or args.pop(0).lower() != "-file":
            raise _unit_denied()
    elif any(name.startswith(("deno", "bun")) for name in names):
        if not args or args.pop(0) != "run":
            raise _unit_denied()
    else:
        # Do not admit inline code, module execution, preloads or stdin. Only
        # these known options may precede a direct script file.
        if any(name.startswith(("python", "pypy")) for name in names):
            while args and args[0] in {"-u", "-B", "-I", "-O", "-OO", "-s", "-S", "-P"}:
                args.pop(0)
        elif any(name.startswith("node") for name in names) and args[:1] == ["--no-warnings"]:
            args.pop(0)
        if args[:1] == ["--"]:
            args.pop(0)

    if not args or not args[0] or args[0].startswith("-"):
        raise _unit_denied()
    return args[0]


def _execution_sources(
    commands: dict[str, list[str]], directory: str, scope: Scope
) -> tuple[dict[str, Any], dict[str, str]]:
    cwd = Path(directory) if directory else Path.home()
    if not cwd.is_absolute() or ".." in cwd.parts:
        raise _unit_denied()
    sources: dict[str, Any] = {}
    paths: dict[str, str] = {}

    def bind(logical: Path, *, executable: bool = False, entrypoint: bool = False) -> Path:
        path = scope.path(str(logical), allow_system_hardlinks=executable)
        if _UNIT_EFFECT.search(str(path)) or credential_text(str(path)) or len(paths) >= 64:
            raise _unit_denied()
        if executable and not os.access(path, os.X_OK):
            raise _unit_denied()
        if str(path) not in sources:
            sources[str(path)] = _execution_source(path, executable=executable)
        if entrypoint and sources[str(path)]["kind"] != "text":
            raise _unit_denied()
        paths[str(logical)] = str(path)
        return path

    for invocations in commands.values():
        for command in invocations:
            exe, *args = _reviewable_exec(command)
            binary = bind(Path(exe), executable=True)
            if entrypoint := _interpreter_entrypoint(
                {Path(exe).name.lower(), binary.name.lower()}, args
            ):
                bind(cwd / entrypoint, entrypoint=True)
            else:
                for arg in args:
                    if not arg.startswith("-") and (candidate := cwd / arg).is_file():
                        bind(candidate)
                        break
    return sources, paths


@dataclass(frozen=True)
class UnitText:
    commands: dict[str, list[str]]
    directory: str | None
    reset_commands: set[str]


def _read_unit_file(path: Path) -> tuple[str, UnitText]:
    content = _bounded_file(path, 64 * 1024)
    return hashlib.sha256(content).hexdigest(), _validate_unit_text(content.decode("utf-8"))


def _validate_unit_text(text: str) -> UnitText:
    if len(text.encode()) > 64 * 1024:
        raise _unit_denied()
    if _UNIT_EFFECT.search(text):
        raise _failure(SELF_RESTART, code="permission_denied", status=403)
    if credential_text(text):
        raise _unit_denied()
    allowed = {
        "Unit": {"Description", "Documentation", "After", "Before", *_UNIT_DEPENDENCIES},
        "Service": {
            "Type",
            "WorkingDirectory",
            "Environment",
            "Restart",
            "RestartSec",
            "TimeoutStartSec",
            "TimeoutStopSec",
            "RemainAfterExit",
            "StandardOutput",
            "StandardError",
            "MemoryMax",
            "CPUQuota",
            *_UNIT_EXECS,
        },
        "Install": {"WantedBy", "RequiredBy", "Alias"},
    }
    section = ""
    commands: dict[str, list[str]] = {}
    directory: str | None = None
    reset_commands: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            if line.endswith("\\"):
                raise _unit_denied()
            continue
        if (
            not line.isprintable()
            or any(c in line for c in "\\$")
            or ("%" in line and not re.fullmatch(r"CPUQuota\s*=\s*[0-9]+(?:\.[0-9]+)?%", line))
        ):
            raise _unit_denied()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            if section not in allowed:
                raise _unit_denied()
            continue
        key, equal, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not equal or key not in allowed.get(section, set()):
            raise _unit_denied()
        if key == "WorkingDirectory":
            directory = value  # Empty clears the setting. None means it was not specified.
        if not value:
            if key in _UNIT_EXECS:
                reset_commands.add(key)
                commands.pop(key, None)
            continue
        if key == "WantedBy" and set(value.split()) <= _INSTALL_TARGETS:
            continue
        if section == "Install" or key in _UNIT_DEPENDENCIES:
            raise _unit_denied()
        if key in _UNIT_EXECS:
            _reviewable_exec(value)
            commands.setdefault(key, []).append(value)
        if key in {"StandardOutput", "StandardError"} and value not in {
            "inherit",
            "null",
            "journal",
            "journal+console",
            "kmsg",
            "kmsg+console",
            "tty",
        }:
            raise _unit_denied()
    return UnitText(commands, directory, reset_commands)


def _unit_state(unit: str, scope: Scope, *, allow_linked_sources: bool = False) -> dict[str, Any]:
    if is_proscenium_unit(unit):
        raise _failure(SELF_RESTART, code="permission_denied", status=403)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,126}(?:\.service)?", unit):
        raise _unit_denied()
    result = _probe(
        "systemctl",
        "--user",
        "show",
        "--all",
        "--no-pager",
        "-p",
        ",".join(_UNIT_PROPERTIES),
        "--",
        unit,
    )
    if result is None or result.returncode or len(result.stdout) > 16000:
        raise _unit_denied()
    pairs = [line.split("=", 1) for line in result.stdout.splitlines() if "=" in line]
    fields: dict[str, Any] = dict(pairs)
    if (
        len(pairs) != len(fields)
        or set(_UNIT_PROPERTIES) - fields.keys()
        or fields["LoadState"] != "loaded"
        or not fields["Id"].endswith(".service")
        or not fields["FragmentPath"]
        or not fields["Names"]
        or not fields["ExecStart"]
    ):
        raise _unit_denied()
    reviewed = (
        "Id",
        "Names",
        "FragmentPath",
        "DropInPaths",
        "Environment",
        "WorkingDirectory",
        *_UNIT_DEPENDENCIES,
        *_UNIT_EXECS,
    )
    if any(_UNIT_EFFECT.search(fields[key]) for key in reviewed):
        raise _failure(SELF_RESTART, code="permission_denied", status=403)
    if any(credential_text(fields[key]) for key in reviewed):
        raise _unit_denied()
    commands: dict[str, list[str]] = {}
    for key in _UNIT_EXECS:
        if fields[key]:
            commands[key] = []
            for entry in re.split(r"(?<=\})\s*;?\s*(?=\{)", fields[key]):
                match = re.fullmatch(r"\{ path=([^ ;]+) ; argv\[\]=([^;]+) ; [^{}]+ \}", entry)
                if match is None or match[1] != _reviewable_exec(match[2])[0]:
                    raise _unit_denied()
                commands[key].append(match[2].strip())
    # Without a verified dependency closure, another unit could propagate a
    # stop or start back to Proscenium through an innocuous alias.
    if any(
        set(fields[key].split()) - _IMPLICIT_DEPENDENCIES.get(key, set())
        for key in _UNIT_DEPENDENCIES
    ):
        raise _unit_denied()
    try:
        sources = {}
        unit_files = []
        for raw in (fields["FragmentPath"], *shlex.split(fields["DropInPaths"])):
            logical = Path(raw)
            if not logical.is_absolute() or ".." in logical.parts:
                raise _unit_denied()
            systemd_write_target(logical)
            if allow_linked_sources:
                path = scope.path(raw)
            else:
                path = _real_source(raw, scope)
            if is_proscenium_unit_path(path) or _UNIT_EFFECT.search(str(path)):
                raise _unit_denied()
            systemd_write_target(path)
            digest, unit_text = _read_unit_file(path)
            unit_files.append((logical, path, unit_text))
            sources[str(path)] = {"sha256": digest, "identity": _identity(path)}
        exec_sources, exec_paths = _execution_sources(commands, fields["WorkingDirectory"], scope)
        if sources.keys() & exec_sources.keys():
            raise _unit_denied()
        fields["sources"] = sources | exec_sources
        fields["unit_files"] = unit_files
        fields["exec_commands"] = commands
        fields["definition"] = hashlib.sha256(
            canonical(
                {
                    **{key: fields[key] for key in reviewed if key not in _UNIT_EXECS},
                    "sources": fields["sources"],
                    "executable_paths": exec_paths,
                    "exec_commands": commands,
                }
            )
        ).hexdigest()
    except (OSError, ValueError, UnicodeError) as exc:
        raise _unit_denied() from exc
    return fields


@dataclass(frozen=True)
class _UnitSource:
    unit: str
    source: Path
    fragment: bool


_UNIT_SOURCE_PROPERTIES = frozenset({"Id", "Names", "FragmentPath", "DropInPaths"})


def _probe_loaded_unit_sources() -> subprocess.CompletedProcess[str] | None:
    # The wildcard is a literal systemctl pattern, expanded by the manager over
    # loaded units. No model input or lifecycle operation is passed here.
    return _probe(
        "systemctl",
        "--user",
        "show",
        "--all",
        "--no-pager",
        "-p",
        ",".join(sorted(_UNIT_SOURCE_PROPERTIES)),
        "--",
        "*",
    )


def _loaded_unit_sources() -> tuple[_UnitSource, ...]:
    result = _probe_loaded_unit_sources()
    if result is None:
        raise _unit_denied()
    if result.returncode:
        if not result.stdout.strip() and result.stderr.strip() in {
            "Failed to connect to bus: No such file or directory",
            "Failed to connect to bus: No medium found",
            "Failed to connect to bus: $DBUS_SESSION_BUS_ADDRESS and $XDG_RUNTIME_DIR not defined (consider using --machine=<user>@.host --user to connect to bus of other user)",
        }:
            return ()  # No user manager is reachable. The disk scan still applies.
        raise _unit_denied()
    if len(result.stdout) > 1024 * 1024:
        raise _unit_denied()
    references: list[_UnitSource] = []
    blocks = result.stdout.strip().split("\n\n") if result.stdout.strip() else []
    if len(blocks) > 1024:
        raise _unit_denied()
    for block in blocks:
        entries = [line.partition("=") for line in block.splitlines()]
        fields = {key: value for key, equal, value in entries if equal}
        if len(entries) != len(fields) or set(fields) - _UNIT_SOURCE_PROPERTIES:
            raise _unit_denied()
        if not any(fields.get(key) for key in ("FragmentPath", "DropInPaths")):
            continue  # Transient or departed unit with no backing reference.
        if set(fields) != _UNIT_SOURCE_PROPERTIES or not fields["Id"]:
            raise _unit_denied()
        try:
            names = {fields["Id"], *shlex.split(fields["Names"])}
            dropins = shlex.split(fields["DropInPaths"])
        except ValueError as exc:
            raise _unit_denied() from exc
        unit = next((name for name in sorted(names) if is_proscenium_unit(name)), fields["Id"])
        paths = [
            (fields["FragmentPath"], True),
            *((p, False) for p in dropins),
        ]
        for raw, fragment in paths:
            if not raw:
                continue
            source = Path(raw)
            if not source.is_absolute() or ".." in source.parts:
                raise _unit_denied()
            references.append(_UnitSource(unit, source, fragment))
        if len(references) > 4096:
            raise _unit_denied()
    return tuple(references)


def _edited_unit_sources(
    unit_files: list[tuple[Path, Path, UnitText]],
    target: Path,
    source: Path,
    proposed: UnitText,
    scope: Scope,
) -> tuple[dict[str, Any], dict[str, str]]:
    # The first file is the main fragment. Replace the exact file in the
    # stack, retaining all other directives and drop-ins in systemd order.
    fragment, *dropins = [
        (logical, proposed if resolved == target else text)
        for logical, resolved, text in unit_files
    ]
    if not any(resolved == target for _, resolved, _ in unit_files):
        dropins.append((source, proposed))
    if len({path.name for path, _ in dropins}) != len(dropins):
        raise _unit_denied()  # Do not guess same-name drop-in precedence.

    directory = ""  # An unset user-unit working directory defaults to HOME.
    commands: dict[str, list[str]] = {}
    for _, text in (fragment, *sorted(dropins, key=lambda row: row[0].name)):
        if text.directory is not None:
            directory = text.directory
        for key in text.reset_commands:
            commands.pop(key, None)
        for key, values in text.commands.items():
            commands.setdefault(key, []).extend(values)
    return _execution_sources(commands, directory, scope)


def _systemd_write_evidence(
    scope: Scope, target: Path, *, existed: bool, content: str
) -> dict[str, Any]:
    sources: set[_UnitSource] = set()
    for path in {target, *systemd_configuration_aliases(target)}:
        if unit := systemd_write_target(path):
            sources.add(_UnitSource(unit, path, path.name == unit))
    for loaded in _loaded_unit_sources():
        if loaded.source.resolve() == target:
            systemd_write_target(loaded.source)  # A protected logical path wins over any alias.
            if is_proscenium_unit(loaded.unit):
                raise _failure(SELF_RESTART, code="permission_denied", status=403)
            sources.add(loaded)
    if not sources:
        return {}
    proposed = _validate_unit_text(content)
    units = {}
    aliases = []
    proposed_sources = {}
    for ref in sorted(
        sources, key=lambda source: (source.unit, str(source.source), source.fragment)
    ):
        if ref.unit not in units:
            units[ref.unit] = _unit_state(ref.unit, scope, allow_linked_sources=True)
        current = units[ref.unit]
        if (
            current["Id"] != ref.unit
            or (ref.fragment and Path(current["FragmentPath"]).resolve() != target)
            or (existed and str(target) not in current["sources"])
        ):
            raise _unit_denied()
        aliases.append({"unit": ref.unit, "source": str(ref.source), "fragment": ref.fragment})
        if ref.unit not in proposed_sources:
            try:
                proposed_sources[ref.unit] = _edited_unit_sources(
                    current["unit_files"], target, ref.source, proposed, scope
                )
            except (OSError, ValueError, RuntimeError) as exc:
                raise _unit_denied() from exc
    return {
        "unit_sources": aliases,
        "proposed_sources": proposed_sources,
        "unit_definitions": {name: state["definition"] for name, state in units.items()},
        "unit_commands": [
            f"FragmentPath: {state['FragmentPath']}\n"
            + "\n".join(
                f"Loaded ExecStart: {command}" for command in state["exec_commands"]["ExecStart"]
            )
            for state in units.values()
        ]
        + [f"Proposed ExecStart: {command}" for command in proposed.commands.get("ExecStart", ())],
    }


def _config_plan(scope: Scope, updates: dict[str, Any]) -> tuple[files.FileState, str, str]:
    path = _real_source(str(scope.config_path), scope, private_config=True)
    prior = files.snapshot(path)
    if (
        prior.data is None
        or prior.mode != 0o600
        or any(path.is_relative_to(root) for root in scope.project_roots)
    ):
        raise _failure(
            "The selected config.json must be an owner-owned 0600 file outside project workspaces."
        )
    before = prior.data
    original = json.loads(before)
    if not isinstance(original, dict):
        raise _failure("Selected configuration is not a JSON object.")
    candidate = original | updates
    encoded = (
        json.dumps(candidate, indent=2, ensure_ascii=False, allow_nan=False, sort_keys=True) + "\n"
    )
    try:
        settings = Settings._from_json_text(encoded, config_dir=path.parent, config_path=path)
        Rendering(**settings.rendering)
        if settings.runtime:
            Configuration.load(settings.runtime, require_worker=False)
        ProviderService.validate_options(settings.provider_options)
    except (TypeError, ValueError, DomainError) as exc:
        raise _failure(
            "The proposed configuration does not pass Studio startup validation."
        ) from exc
    if not settings.data_directory.is_absolute() or (
        settings.frontend_directory is not None and not settings.frontend_directory.is_absolute()
    ):
        raise _failure("Runtime and frontend paths must be absolute.")
    before_keys = json.dumps(
        {k: original[k] for k in updates if k in original}, indent=2, sort_keys=True
    )
    after_keys = json.dumps(updates, indent=2, sort_keys=True)
    if credential_text(before_keys) or credential_text(after_keys):
        raise _failure(
            "This change touches credential-bearing values. The owner must edit it outside Grip.",
            code="permission_denied",
            status=403,
        )
    diff = "\n".join(
        difflib.unified_diff(
            before_keys.splitlines(),
            after_keys.splitlines(),
            fromfile=str(path),
            tofile=str(path),
            lineterm="",
            n=10000,
        )
    )
    if not diff:
        diff = "No change to the requested configuration values."
    return prior, encoded, diff


@dataclass(frozen=True)
class Prepared:
    policy: PolicyResult
    evidence: dict[str, Any]
    execute: Callable[[], Any]


def _replace_config(path: Path, prior: files.FileState, candidate: str) -> dict[str, Any]:
    files.replace(path, prior, candidate.encode())
    return {
        "path": str(path),
        "written": True,
        "running_settings_unchanged": True,
        "next_step": SELF_RESTART,
    }


def _file_diff(path: Path, before: bytes | None, after: str) -> str:
    import io

    def lines(value: str) -> list[str]:
        return list(io.StringIO(value, newline="\n"))

    return "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for line in difflib.unified_diff(
            lines((before or b"").decode("utf-8")),
            lines(after),
            fromfile=str(path) if before is not None else "/dev/null",
            tofile=str(path),
            n=3,
        )
    ) or (f"Create empty file {path}" if before is None else f"No content change to {path}")


def _git_summary() -> dict[str, Any]:
    prefix = ("git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")
    status = _probe(
        *prefix,
        "status",
        "--porcelain=v2",
        "--branch",
        "-z",
        "--no-renames",
        "--ignore-submodules=all",
        "--untracked-files=normal",
    )
    if status is None:
        return {"status": "unavailable"}
    branches = _probe(
        *prefix, "for-each-ref", "--format=%(refname:short)", "--count=100", "refs/heads"
    )
    worktrees = _probe(*prefix, "worktree", "list", "--porcelain", "-z")
    records = (
        status.stdout.split("\0")
        if status and not status.returncode and len(status.stdout) <= 1024 * 1024
        else []
    )
    changed = sum(row.startswith(("1 ", "u ")) for row in records)
    untracked = sum(row.startswith("? ") for row in records)
    branch = next(
        (row.removeprefix("# branch.head ") for row in records if row.startswith("# branch.head ")),
        None,
    )
    return {
        "branch": branch,
        "clean": not (changed or untracked) if records else None,
        "changed_count": changed if records else None,
        "untracked_count": untracked if records else None,
        "local_branches": branches.stdout.splitlines()[:100]
        if branches and not branches.returncode and len(branches.stdout) < 64 * 1024
        else [],
        "worktree_paths": [
            row.removeprefix("worktree ")
            for row in worktrees.stdout.split("\0")
            if row.startswith("worktree ")
        ][:100]
        if worktrees and not worktrees.returncode and len(worktrees.stdout) < 128 * 1024
        else [],
    }


def _configuration_metadata(settings: Settings) -> dict[str, Any]:
    raw_servers = settings.runtime.get("mcp_servers", {})
    # This is declaration metadata, not an MCP/authentication health probe.
    # Never resolve bearer_token_env or consult credential files.
    mcps = {
        name: {
            key: value
            for key, value in server.items()
            if (key in {"type", "url", "command"} and isinstance(value, str))
            or (key == "args" and isinstance(value, (str, list)))
        }
        for name, server in (raw_servers.items() if isinstance(raw_servers, dict) else ())
        if isinstance(name, str) and isinstance(server, dict)
    }
    executables = {
        name: isinstance(path, str) and find_trusted_system_binary(path) is not None
        for name in ("blender", "ffmpeg", "ffprobe")
        for path in [settings.rendering.get(name, name)]
    }
    editor = settings.runtime.get("unity_editor")
    return {
        "blender_mcp_configured": is_blender_mcp_configured(mcps),
        "blendswap_mcp_declared": is_blendswap_mcp_configured(mcps),
        "rendering_executables_present": executables,
        "rendering_ready": all(executables.values())
        and settings.rendering.get("profile_id", "blender-cpu") in settings.execution_profiles,
        "unity_editor_present": isinstance(editor, str) and Path(editor).is_file(),
    }


def _environment(services: Services) -> dict[str, Any]:
    settings = services.settings
    endpoints = []
    observed: dict[str, int] = {}
    with httpx.Client(timeout=1.5, trust_env=False, follow_redirects=False) as client:
        for entry in settings.services[:16]:
            address = urlsplit(entry["endpoint"])
            if address.scheme not in {"http", "https"} or address.hostname not in {
                "127.0.0.1",
                "localhost",
                "::1",
            }:
                continue
            provider_id = entry["provider_id"]
            capabilities = set(entry["capabilities"])
            if (
                capabilities & {"image", "image_to_3d", "audio", "video"}
                or "comfy" in provider_id.lower()
            ):
                route = "/system_stats"
            elif "vlm" in capabilities or "lmstudio" in provider_id.lower():
                route = "/v1/models"
            else:
                continue
            url = f"{address.scheme}://{address.netloc}{route}"
            try:
                with client.stream("GET", url) as reply:
                    observed[url] = reply.status_code
                    endpoints.append({"provider_id": provider_id, "status": reply.status_code})
            except httpx.HTTPError:
                endpoints.append({"provider_id": provider_id, "reachable": False})

    def doctor_probe(url: str) -> int:
        # Never dispatch a second request or follow a configured path prefix.
        if url not in observed:
            raise ValueError("Not an observed fixed loopback endpoint")
        return observed[url]

    def doctor_runner(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _run(*command)

    def doctor_which(name: str) -> str | None:
        path = find_trusted_system_binary(name)
        return str(path) if path is not None else None

    doctor_view = {
        "checks": doctor_checks(
            settings._config_path,
            runner=doctor_runner,
            probe=doctor_probe,
            which=doctor_which,
            check_github_auth=False,
        )
    }
    try:
        with socket.create_connection(("127.0.0.1", 9876), timeout=0.5):
            blender = True
    except OSError:
        blender = False
    gpu = _probe(
        "nvidia-smi", "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"
    )
    gpu_available = gpu is not None and gpu.returncode == 0
    active = services.registry.active_id()
    return {
        "doctor": doctor_view,
        "configuration_status": _configuration_metadata(settings),
        "loopback_services": endpoints,
        "blender_mcp_reachable": blender,
        "mixamo_available": find_trusted_system_binary("mixamo") is not None,
        "gpu_probe_status": "available" if gpu_available else "unavailable",
        "gpu_name_total_free_mib": gpu.stdout.splitlines()[:16]
        if gpu and not gpu.returncode
        else [],
        "disk_free_bytes": shutil.disk_usage(settings.data_directory).free,
        "active_project": {"project_id": active, **activity_counts(services, active)}
        if active
        else None,
        "git": _git_summary(),
    }


def _projects(services: Services) -> dict[str, Any]:
    active, rows = project_rows(services)
    items: list[dict[str, Any]] = []
    for row in rows[:200]:
        project_id = row["project_id"]
        try:
            counts: dict[str, int | None] = {**activity_counts(services, project_id)}
        except (DomainError, OSError):
            counts = {"active_work": None, "unfinished_jobs": None}
        items.append(
            {
                **{k: row[k] for k in ("project_id", "name", "path", "state")},
                "active": project_id == active,
                **counts,
            }
        )
    return {"projects": items, "truncated": len(rows) > len(items)}


def _inspect(path: Path, scope: Scope) -> dict[str, Any]:
    if path.is_file():
        raw = json.loads(_bounded_file(path))
        return {
            "path": str(path),
            "kind": "manifest",
            "import_format": isinstance(raw, dict)
            and raw.get("schema_version") == "1.0"
            and "import_id" in raw,
        }
    if not path.is_dir():
        raise _failure(
            "Import source directory or manifest does not exist.", code="not_found", status=404
        )
    count = scanned = 0
    for directory, dirs, filenames in os.walk(path, followlinks=False):
        visible = []
        for name in dirs + filenames:
            scanned += 1
            if scanned > 10000:
                return {"path": str(path), "file_count": count, "truncated": True}
            candidate = Path(directory) / name
            try:
                scope.path(str(candidate))
            except ValueError:
                continue
            if not candidate.is_symlink():
                if name in filenames and candidate.is_file():
                    count += 1
                else:
                    visible.append(name)
        dirs[:] = visible
    return {
        "path": str(path),
        "file_count": count,
        "truncated": False,
        "has_import_manifest": (path / "import.json").is_file(),
        "has_project_document": (path / "project.json").is_file(),
        "has_git_layout": (path / ".git").is_dir(),
    }


def prepare(services: Services, scope: Scope, name: str, arguments: dict[str, Any]) -> Prepared:
    if name not in SCHEMAS or not Draft202012Validator(schema(name)).is_valid(arguments):
        raise _failure("Invalid Grip tool arguments.")
    policy = classify("custom-tool", name, arguments, scope)
    if policy.disposition == "deny":
        raise _failure(policy.summary, code="permission_denied", status=403)
    evidence: dict[str, Any] = {}
    execute: Callable[[], Any]
    command_text, targets = policy.command_text, policy.target_paths
    if name == "grip_manage_service":
        found = _unit_state(arguments["unit"], scope)
        unit, action = found["Id"], arguments["action"]
        targets = sorted(found["sources"])
        evidence = {"definition": found["definition"], "state": found["ActiveState"]}
        command_text = "\n".join(
            [
                f"systemctl --user {action} -- {unit}",
                f"FragmentPath: {found['FragmentPath']}",
                *(
                    f"{directive}: {command}"
                    for directive, commands in found["exec_commands"].items()
                    for command in commands
                ),
            ]
        )

        def manage() -> dict[str, Any]:
            result = _probe("systemctl", "--user", action, "--", unit)
            if result is None or result.returncode:
                raise _failure(
                    "Service command did not report success. Inspect its actual state before retrying.",
                    code="outcome_uncertain",
                    status=503,
                )
            state = _unit_state(unit, scope)
            expected = "inactive" if action == "stop" else "active"
            if (
                state["ActiveState"] != expected
                or state["Id"] != unit
                or state["definition"] != found["definition"]
            ):
                raise _failure(
                    "The requested service state was not observed.",
                    code="outcome_uncertain",
                    status=503,
                )
            return {k: state[k] for k in ("Id", "ActiveState", "SubState")}

        execute = manage
    elif name == "grip_update_config":
        prior, candidate, command_text = _config_plan(scope, arguments["updates"])
        path = scope.config_path.resolve()
        targets, evidence = [str(path)], prior.evidence()
        execute = partial(_replace_config, path, prior, candidate)
    elif name == "grip_write_file":
        path = _real_source(arguments["path"], scope, write=True)
        content = arguments["content"]
        existed = path.exists()
        unit_evidence = _systemd_write_evidence(scope, path, existed=existed, content=content)
        prior = files.snapshot(path)
        if existed != (prior.data is not None):
            raise _failure(
                "The target changed during inspection.", code="revision_conflict", status=409
            )
        expected = arguments.get("expected_sha256")
        if expected is not None and prior.sha256 != expected:
            raise _failure(
                "The target does not match expected_sha256.", code="revision_conflict", status=409
            )
        if (
            len(content.encode()) > files.LIMIT
            or "\x00" in content
            or b"\x00" in (prior.data or b"")
            or credential_text((prior.data or b"").decode("utf-8"))
            or credential_text(content)
        ):
            raise _failure(
                "Expected bounded text without credentials.", code="permission_denied", status=403
            )
        targets, evidence = [str(path)], prior.evidence() | {"expected_sha256": expected}
        evidence.update(unit_evidence)
        command_text = _file_diff(path, prior.data, content)
        if unit_commands := unit_evidence.get("unit_commands"):
            command_text = "\n\n".join(["\n".join(unit_commands), command_text])

        def write_file() -> dict[str, Any]:
            live_path = _real_source(arguments["path"], build_scope(services), write=True)
            if live_path != path:
                raise _failure("The approved target moved.", code="revision_conflict", status=409)
            files.replace(path, prior, content.encode())
            return {"path": str(path), "sha256": hashlib.sha256(content.encode()).hexdigest()}

        execute = write_file
    elif name == "grip_inspect_environment":
        execute = partial(_environment, services)
    elif name == "grip_list_projects":
        execute = partial(_projects, services)
    elif name == "grip_read_config":

        def read_config() -> dict[str, Any]:
            return {
                "configuration": services.configuration_view(),
                "app_root": str(scope.app_root),
                "data_directory": str(scope.data_directory),
                "config_path": str(scope.config_path),
                "rendering": services.settings.rendering,
                "recipe_ids": {
                    key: sorted(value)
                    for key, value in services.settings.provider_options.items()
                    if key.endswith("_recipes") and isinstance(value, dict)
                },
            }

        execute = read_config
    elif name == "grip_inspect_import_source":
        source = _real_source(arguments["source_path"], scope)
        execute = partial(_inspect, source, scope)
    elif name == "grip_import_project":
        source = _real_source(arguments["source_path"], scope)
        target = _real_source(arguments["target_path"], scope)
        if not target.is_dir() or any(
            target.is_relative_to(p) or p.is_relative_to(target)
            for p in (*scope.project_roots, scope.data_directory, scope.app_root)
        ):
            raise _failure(
                "Import target must be an existing, unregistered standalone project folder."
            )
        manifest_path = _real_source(
            arguments.get(
                "manifest_path", str(source / "import.json" if source.is_dir() else source)
            ),
            scope,
        )
        if not manifest_path.is_relative_to(source if source.is_dir() else source.parent):
            raise _failure("Import manifest must belong to the selected source.")
        raw = _bounded_file(manifest_path)
        manifest = json.loads(raw)
        if not isinstance(manifest, dict) or credential_text(raw.decode()):
            raise _failure("Import manifest must be a non-secret JSON object.")
        if services.runtime is not None or "lifecycle" in services.extensions:
            raise _failure(
                "Import requires a stopped Proscenium runtime and a settled target. Run the offline import command as the owner.",
                code="project_busy",
                status=409,
            )
        targets = sorted({str(source), str(target), str(manifest_path)})
        evidence = {"manifest": hashlib.sha256(raw).hexdigest(), "workspace": _identity(target)}

        def import_source() -> dict[str, Any]:
            try:
                return import_project(services, Caller("owner", "owner-grip"), target, manifest)
            except DomainError as exc:
                if exc.code == "project_busy":
                    raise _failure(
                        "Import requires a stopped Proscenium runtime and a settled target. Run the offline import command as the owner.",
                        code="project_busy",
                        status=409,
                    ) from exc
                raise

        execute = import_source
    elif name == "grip_backup_project":
        target = _real_source(arguments["target_path"], scope)
        row = services.registry.get(arguments["project_id"])
        root = Path(row["path"]).resolve()
        if (
            target.exists()
            or not target.parent.is_dir()
            or any(
                target.is_relative_to(p) or p.is_relative_to(target)
                for p in (*scope.project_roots, scope.data_directory)
            )
        ):
            raise _failure(
                "Backup requires a new destination outside all live stores and workspaces."
            )
        if not services.ownership.file.closed:
            raise _failure(
                "Backup requires a stopped Proscenium runtime and settled project work. Run the offline backup command as the owner.",
                code="project_busy",
                status=409,
            )
        targets = [str(root), str(target)]
        evidence = {
            "source_revision": row["state_revision"],
            "destination_parent": _identity(target.parent),
        }

        def backup() -> dict[str, Any]:
            from tools.operations.recovery import backup as offline_backup

            # The existing helper owns the offline lock and verifies settlement.
            offline_backup(services.settings, row["project_id"], target)
            return {"backup_path": str(target), "verified": True}

        execute = backup
    elif name == "grip_verify_backup":
        bundle = _real_source(arguments["backup_path"], scope)
        manifest_file = scope.path(str(bundle / "manifest.json"))
        if manifest_file != bundle / "manifest.json":
            raise _failure("Backup manifest must be canonical.")
        evidence = {
            "manifest": hashlib.sha256(_bounded_file(manifest_file)).hexdigest(),
            "bundle": _identity(bundle),
        }

        def verify() -> dict[str, Any]:
            from tools.operations.recovery import verify as verify_bundle

            verify_bundle(bundle)
            return {"backup_path": str(bundle), "verified": True}

        execute = verify
    else:  # search_web uses the existing async transport in GripService.
        execute = dict
    if any(credential_text(value) for value in (command_text, policy.summary, *targets)):
        raise _failure(
            "Credential-bearing operations are prohibited.", code="permission_denied", status=403
        )
    return Prepared(
        PolicyResult(policy.disposition, command_text, targets, policy.summary), evidence, execute
    )
