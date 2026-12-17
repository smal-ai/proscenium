"""Owner workspace lifecycle. Opening a workspace never creates native/model work."""

import json
import os
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from uuid import uuid4

from proscenium.api.errors import DomainError
from proscenium.auth import Caller
from proscenium.contracts import canonical, validate, validate_stored_json
from proscenium.db import Store
from proscenium.db.outbox import has_unsettled_outbox, settled_uncertain_vlm_review
from proscenium.db.ownership import Ownership
from proscenium.db.paths import DENIED_PARTS, project_path
from proscenium.projects.workspace_fs import (
    check_entry,
    create_root,
    fd_path,
    mkdir_child,
    open_child_directory,
    open_regular,
    publish_config,
    read_regular,
    runtime_directory,
    verify_directory,
    workspace_ancestor,
    workspace_errors,
)
from proscenium.services import Services
from proscenium.sources.common import (
    SECRET_NAMES,
    fingerprint,
    git,
    managed,
    replay,
    sha,
)

DIRECTORIES = ("brief", "assets", "scenes", "storyboards", "sequences")
IGNORE = (
    ".proscenium/",
    ".env",
    ".env.*",
    "!.env.example",
    ".envrc",
    ".direnv/",
    "*.blend1",
    "*.blend2",
    "[Ll]ibrary/",
    "[Tt]emp/",
    "[Ll]ogs/",
    "[Bb]uilds/",
    "[Uu]serSettings/",
    "[Mm]emoryCaptures/",
)
FORMATS = (
    "blend fbx glb png jpg jpeg webp exr hdr mp4 tga tif tiff obj mtl abc usd usda usdc usdz zip 7z"
).split()


def owner_only(caller: Caller) -> None:
    if caller.channel != "owner":
        raise DomainError("scope_denied", 403)


def receipt(body: dict[str, Any], resource: str, state: str, revision: int) -> dict[str, Any]:
    return dict(
        schema_version="1.0",
        operation_id=body["operation_id"],
        resource_id=resource,
        state=state,
        state_revision=revision,
        replayed=False,
    )


def _resolve_workspace_input(raw_path: str, *, strict: bool) -> tuple[Path, Path]:
    if not raw_path.strip() or "\x00" in raw_path:
        raise DomainError("invalid_request", 400, "Workspace path is required")
    try:
        expanded = Path(raw_path.strip()).expanduser()
        if not expanded.is_absolute():
            raise DomainError(
                "invalid_request", 400, "Workspace path must be an absolute path or start with ~/"
            )
        if any(len(os.fsencode(part)) > 255 for part in expanded.parts):
            raise DomainError("invalid_request", 400, f"Invalid workspace path: {raw_path}")
        root = expanded.resolve(strict=strict)
    except RuntimeError as exc:
        if "Symlink loop" in str(exc):  # Python 3.12 raises RuntimeError rather than ELOOP.
            raise DomainError(
                "scope_denied", 403, f"Symlink loop in workspace: {raw_path}"
            ) from exc
        raise DomainError("invalid_request", 400, f"Invalid workspace path: {raw_path}") from exc
    except ValueError as exc:
        raise DomainError("invalid_request", 400, f"Invalid workspace path: {raw_path}") from exc
    return expanded, root


class Projects:
    def __init__(self, services: Services):
        self.services = services

    def workspace_boundary(self, root: Path) -> None:
        if any(
            part.lower() in DENIED_PARTS | SECRET_NAMES | {".proscenium"}
            or part.lower().startswith(".env")
            for part in root.parts
        ) or root.is_relative_to(self.services.settings.data_directory.resolve()):
            raise DomainError("scope_denied", 403)

    @staticmethod
    def config(root: Path, *, root_fd: int | None = None) -> dict[str, Any]:
        with workspace_errors(root), ExitStack() as handles:
            if root_fd is None:
                root_fd, _, _ = handles.enter_context(workspace_ancestor(root))
            verify_directory(root_fd, root)
            anchored = fd_path(root_fd)
            try:
                config = json.loads(read_regular(root_fd, "project.json"))
            except (FileNotFoundError, ValueError) as exc:
                raise DomainError(
                    "invalid_request", message="Missing or invalid project.json"
                ) from exc
            validate("ProjectConfig", config)
            for value in config["paths"].values():
                project_path(anchored, value, directory=True)
            verify_directory(root_fd, root)
            entry = check_entry(root_fd, ".git")
            if entry is None or not stat.S_ISDIR(entry.st_mode):
                raise DomainError(
                    "unsupported_repository", 415, "Workspace must be the Git working-tree root"
                )
            git_fd = open_child_directory(root_fd, ".git")
            handles.callback(os.close, git_fd)
            verify_directory(git_fd, root / ".git")
            info = (
                git(
                    anchored,
                    "rev-parse",
                    "--show-toplevel",
                    "--show-object-format",
                    "--is-bare-repository",
                    env={"GIT_DIR": str(fd_path(git_fd))},
                    required=False,
                )
                .decode()
                .splitlines()
            )
            if info != [str(root), "sha1", "false"]:
                raise DomainError(
                    "unsupported_repository", 415, "Workspace must be the Git working-tree root"
                )
            return dict(config)

    @staticmethod
    def bootstrap(
        root: Path,
        name: str,
        *,
        identity: dict[str, str] | None = None,
        install_lfs_hooks: bool = True,
    ) -> None:
        root = Path(os.path.abspath(root))
        with workspace_errors(root), workspace_ancestor(root) as (root_fd, _, _):
            Projects._bootstrap_fd(
                root_fd, root, name, identity=identity, install_lfs_hooks=install_lfs_hooks
            )

    @staticmethod
    def _bootstrap_fd(
        root_fd: int,
        root: Path,
        name: str,
        *,
        identity: dict[str, str] | None,
        install_lfs_hooks: bool,
    ) -> None:
        # Never initialise a nested project in somebody else's repository.
        verify_directory(root_fd, root)
        anchored = fd_path(root_fd)
        git_entry = check_entry(root_fd, ".git")
        with ExitStack() as handles:
            git_env = None
            if git_entry is not None:
                if not stat.S_ISDIR(git_entry.st_mode):
                    raise DomainError(
                        "unsupported_repository",
                        415,
                        "Workspace bootstrap requires a local .git directory",
                    )
                git_fd = open_child_directory(root_fd, ".git")
                handles.callback(os.close, git_fd)
                verify_directory(git_fd, root / ".git")
                git_env = {"GIT_DIR": str(fd_path(git_fd))}
            existing = (
                git(anchored, "rev-parse", "--show-toplevel", env=git_env, required=False)
                .decode()
                .strip()
            )
            if existing != str(root) and (existing or git_entry is not None):
                raise DomainError("unsupported_repository", 415)
            for directory in (*DIRECTORIES, ".proscenium"):
                verify_directory(root_fd, root)
                os.close(mkdir_child(root_fd, directory))
            verify_directory(root_fd, root)
            if git_env is None:
                git_fd = mkdir_child(root_fd, ".git")
                handles.callback(os.close, git_fd)
                verify_directory(git_fd, root / ".git")
                git_env = {"GIT_DIR": str(fd_path(git_fd))}
                git(
                    anchored,
                    f"--work-tree={anchored}",
                    "init",
                    "-b",
                    "main",
                    "--object-format=sha1",
                    env=git_env,
                )
            verify_directory(git_fd, root / ".git")
            # Passing GIT_DIR through the environment also binds the git-lfs
            # subprocess, while preserving the Git wrapper's LFS hook handling.
            git(
                anchored,
                "lfs",
                "install",
                "--local",
                *([] if install_lfs_hooks else ["--skip-repo"]),
                env=git_env,
            )
            verify_directory(git_fd, root / ".git")
        for filename, lines in (
            (".gitignore", list(IGNORE)),
            (
                ".gitattributes",
                [f"*.{extension} filter=lfs diff=lfs merge=lfs -text" for extension in FORMATS],
            ),
        ):
            try:
                previous = (
                    read_regular(root_fd, filename)
                    .decode()
                    .replace("\r\n", "\n")
                    .replace("\r", "\n")
                )
            except FileNotFoundError:
                previous = ""
            missing = [line for line in lines if line not in previous.splitlines()]
            if missing:
                # Git attributes are last-match-wins. Existing authoring rules take
                # precedence over the generic defaults, not the other way round.
                attributes = filename == ".gitattributes"
                verify_directory(root_fd, root)
                flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if attributes else os.O_APPEND)
                with os.fdopen(
                    open_regular(root_fd, filename, flags), "w" if attributes else "a"
                ) as stream:
                    additions = "\n".join(missing) + "\n"
                    stream.write(
                        additions + previous
                        if attributes
                        else (
                            ("\n" if previous and not previous.endswith("\n") else "") + additions
                        )
                    )
                    stream.flush()
                    os.fsync(stream.fileno())
        if check_entry(root_fd, "project.json") is None:
            config = dict(
                schema_version="1.0",
                **(
                    identity
                    or dict(
                        project_id="project-" + str(uuid4()),
                        repository_id="repository-" + str(uuid4()),
                    )
                ),
                name=name,
                paths={directory: directory for directory in DIRECTORIES},
            )
            validate("ProjectConfig", config)
            verify_directory(root_fd, root)
            publish_config(root_fd, canonical(config))

    def open(
        self,
        caller: Caller,
        body: dict[str, Any],
        *,
        identity: dict[str, str] | None = None,
        install_lfs_hooks: bool = True,
    ) -> tuple[dict[str, Any], bool]:
        owner_only(caller)
        validate("ProjectOpen", body)
        registry = self.services.registry
        with self.services.activation_lock, workspace_errors(body["path"]), ExitStack() as handles:
            with registry.store.transaction(write=False) as tx:
                previous = replay(tx, "projects.open", body["operation_id"], body)
                intent = tx.get("project_open_intents", body["operation_id"], required=False)
                if intent and intent["fingerprint"] != fingerprint(body):
                    raise DomainError("idempotency_conflict", 409)
            if previous:
                return previous, True
            create = body["create"]
            expanded, root = _resolve_workspace_input(body["path"], strict=not create)
            self.workspace_boundary(root)
            if create:
                # Non-strict resolution is necessary for missing segments, but must
                # not turn a dangling symlink in the submitted path into a new folder.
                entry = expanded
                while not entry.exists() and entry != entry.parent:
                    if entry.is_symlink():
                        raise DomainError(
                            "scope_denied", 403, f"Broken symlink in workspace path: {entry}"
                        )
                    entry = entry.parent
            ancestor_fd, ancestor, remaining = handles.enter_context(
                workspace_ancestor(root, allow_missing=create)
            )
            self.workspace_boundary(ancestor.joinpath(*remaining))
            if not os.access(".", os.W_OK | os.X_OK, dir_fd=ancestor_fd):
                message = (
                    f"Cannot create workspace '{root}': '{ancestor}' is not writable"
                    if create
                    else f"Workspace directory is not writable: {root}"
                )
                raise DomainError("scope_denied", 403, message)
            if not remaining:
                # Reject inaccessible runtime data before recording a fresh intent.
                with runtime_directory(ancestor_fd, root):
                    pass
            if not intent:
                with registry.store.transaction() as tx:
                    tx.put(
                        "project_open_intents",
                        body["operation_id"],
                        {"fingerprint": fingerprint(body), "state": "prepared"},
                    )
            root_fd = (
                handles.enter_context(create_root(ancestor_fd, ancestor, remaining))
                if remaining
                else ancestor_fd
            )
            self.workspace_boundary(verify_directory(root_fd, root))
            if not os.access(".", os.W_OK | os.X_OK, dir_fd=root_fd):
                raise DomainError(
                    "scope_denied", 403, f"Workspace directory is not writable: {root}"
                )
            if create or check_entry(root_fd, "project.json") is None:
                self._bootstrap_fd(
                    root_fd,
                    root,
                    body.get("name", root.name),
                    identity=identity,
                    install_lfs_hooks=install_lfs_hooks,
                )
            config = self.config(root, root_fd=root_fd)
            record = dict(
                schema_version="1.0",
                project_id=config["project_id"],
                repository_id=config["repository_id"],
                name=config["name"],
                path=str(root),
                native_session_id=None,
                state="inactive",
                state_revision=0,
            )
            verify_directory(root_fd, root)
            runtime_fd = handles.enter_context(runtime_directory(root_fd, root, create=True))
            assert runtime_fd is not None
            verify_directory(runtime_fd, root / ".proscenium")
            project_store = Store(
                fd_path(runtime_fd) / "state.sqlite3",
                record["project_id"],
                write_barrier=registry.store.write_barrier,
            )
            with project_store.transaction(write=False) as tx:
                identity = tx.get("project_identity", "identity", required=False)
                if identity and identity != {
                    "project_id": record["project_id"],
                    "repository_id": record["repository_id"],
                }:
                    raise DomainError("source_conflict", 409)
            registry.register(record, expected_root=verify_directory(root_fd, root))
            # Private defaults are machine-owned, not project.json preferences.
            with registry.store.transaction() as tx:
                key = "settings:" + record["project_id"]
                if not tx.get("private", key, required=False):
                    tx.put(
                        "private",
                        key,
                        dict(
                            generation_attempt_limit=self.services.settings.generation_attempt_limit,
                            default_profile_id=None,
                            state_revision=0,
                        ),
                        schema="ProjectSettingsRecord",
                    )
            verify_directory(runtime_fd, root / ".proscenium")
            with project_store.transaction() as tx:
                identity = {
                    "project_id": record["project_id"],
                    "repository_id": record["repository_id"],
                }
                old = tx.get("project_identity", "identity", required=False)
                if old and old != identity:
                    raise DomainError("source_conflict", 409)
                if not old:
                    tx.put("project_identity", "identity", identity)
            with registry.store.transaction() as tx:
                result, repeated = tx.operation(
                    "projects.open",
                    body["operation_id"],
                    body,
                    lambda: tx.require("projects", record["project_id"]),
                )
                saved = tx.require("project_open_intents", body["operation_id"])
                tx.put(
                    "project_open_intents",
                    body["operation_id"],
                    {**saved, "state": "completed"},
                    expected_revision=tx.revision("project_open_intents", body["operation_id"]),
                )
                return result, repeated

    def settings(self, project_id: str) -> dict[str, Any]:
        with self.services.registry.store.transaction(write=False) as tx:
            result = tx.get("private", "settings:" + project_id, required=False)
        return result or dict(
            generation_attempt_limit=self.services.settings.generation_attempt_limit,
            default_profile_id=None,
            state_revision=0,
        )

    def update_settings(self, caller: Caller, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        owner_only(caller)
        validate("ProjectSettings", body)
        project_id = body["project_id"]
        self.services.registry.get(project_id)
        with self.services.registry.store.transaction() as tx:

            def effect() -> dict[str, Any]:
                if body["default_profile_id"] not in {
                    profile["profile_id"]
                    for profile in getattr(
                        self.services,
                        "effective_profiles",
                        lambda: list(self.services.settings.profiles),
                    )()
                    if profile["scope_status"] == "project_scoped"
                }:
                    raise DomainError("capability_unavailable", 501)
                key = "settings:" + project_id
                current = tx.require("private", key)
                if current["state_revision"] != body["expected_revision"]:
                    raise DomainError(
                        "revision_conflict", 409, current_revision=current["state_revision"]
                    )
                revision = current["state_revision"] + 1
                tx.put(
                    "private",
                    key,
                    {k: body[k] for k in ("generation_attempt_limit", "default_profile_id")}
                    | {"state_revision": revision},
                    expected_revision=tx.revision("private", key),
                    schema="ProjectSettingsRecord",
                )
                return receipt(body, project_id, "updated", revision)

            result, repeated = tx.operation("projects.settings", body["operation_id"], body, effect)
            return {**result, "replayed": repeated}, repeated

    def activate(self, caller: Caller, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        owner_only(caller)
        validate("RevisionCommand", body)
        registry = self.services.registry
        project_id = body["project_id"]
        with self.services.activation_lock:
            with registry.store.transaction(write=False) as tx:
                previous = replay(tx, "projects.activate", body["operation_id"], body)
                pending = tx.get("project_commands", body["operation_id"], required=False)
            if previous:
                self.project_event(project_id, body, caller)
                return {**previous, "replayed": True}, True
            record = registry.get(project_id)
            if (Path(record["path"]) / ".proscenium/owner.lock").is_symlink():
                raise DomainError("scope_denied", 403)
            config = self.config(Path(record["path"]))
            if (config["project_id"], config["repository_id"]) != (
                project_id,
                record["repository_id"],
            ):
                raise DomainError("source_conflict", 409)
            if record["state_revision"] != body["expected_revision"]:
                raise DomainError(
                    "revision_conflict", 409, current_revision=record["state_revision"]
                )
            if (
                not pending
                and registry.active_id() == project_id
                and record["state"] in {"active", "awaiting_resume"}
            ):
                with registry.store.transaction() as tx:
                    result, repeated = tx.operation(
                        "projects.activate",
                        body["operation_id"],
                        body,
                        lambda: receipt(
                            body, project_id, record["state"], record["state_revision"]
                        ),
                    )
                return {**result, "replayed": repeated}, repeated
            if not pending:
                pending = {"body": body, "old": registry.active_id(), "actor_id": caller.subject_id}
                with registry.store.transaction() as tx:
                    tx.put("project_commands", body["operation_id"], pending)
            elif pending["body"] != body:
                raise DomainError("idempotency_conflict", 409)
            self.services.activate_project(project_id)
            self.services.gate.close(project_id)
            # Activation and its event each reconcile by the original owner operation ID.
            with registry.store.transaction() as tx:

                def effect() -> dict[str, Any]:
                    current = tx.require("projects", project_id)
                    revision = current["state_revision"] + 1
                    current.update(state="awaiting_resume", state_revision=revision)
                    tx.put(
                        "projects",
                        project_id,
                        current,
                        expected_revision=tx.revision("projects", project_id),
                        schema="ProjectRecord",
                    )
                    saved = tx.require("project_commands", body["operation_id"])
                    tx.put(
                        "project_commands",
                        body["operation_id"],
                        {**saved, "event_record": current},
                        expected_revision=tx.revision("project_commands", body["operation_id"]),
                    )
                    old_id = pending["old"] if pending else None
                    if old_id and old_id != project_id:
                        old = tx.require("projects", old_id)
                        old.update(state="inactive", state_revision=old["state_revision"] + 1)
                        tx.put(
                            "projects",
                            old_id,
                            old,
                            expected_revision=tx.revision("projects", old_id),
                            schema="ProjectRecord",
                        )
                    return receipt(body, project_id, "awaiting_resume", revision)

                result, repeated = tx.operation(
                    "projects.activate", body["operation_id"], body, effect
                )
            self.project_event(project_id, body, caller)
            return {**result, "replayed": repeated}, repeated

    def project_event(self, project_id: str, body: dict[str, Any], caller: Caller) -> None:
        with self.services.registry.store.transaction(write=False) as machine:
            saved = machine.get("project_commands", body["operation_id"], required=False)
        if not saved:
            return
        record = saved["event_record"]
        with self.services.registry.project_store(project_id, active=False).transaction() as tx:

            def effect() -> dict[str, Any]:
                tx.emit(
                    "project.state_changed", record, actor={"kind": "user", "id": saved["actor_id"]}
                )
                # An activation event may be repaired after W01 durably acquired its
                # native association. Keep its original historical payload, then
                # reassert the current known association in this same atomic replay.
                current = self.services.registry.get(project_id)
                if (
                    current["native_session_id"]
                    and current["native_session_id"] != record["native_session_id"]
                ):
                    tx.emit(
                        "project.state_changed",
                        current,
                        actor={"kind": "system", "id": "project-host"},
                    )
                return {"emitted": True}

            tx.operation("projects.event", body["operation_id"], body, effect)

    def snapshot(self, project_id: str) -> dict[str, Any]:
        from proscenium.catalogue.service import Catalogue
        from proscenium.copilot.eligibility import execution_status
        from proscenium.reviews.store import ReviewStore

        with self.services.activation_lock:
            self.services.reconcile_project_projection(project_id)
            record = self.services.registry.get(project_id)
            settings = self.settings(project_id)
            with self.services.registry.project_store(project_id).transaction(write=False) as tx:
                active = [
                    w
                    for w in tx.all("work")
                    if w["state"] not in {"completed", "failed", "stopped"}
                ]
                if len(active) > 1:
                    raise DomainError("source_conflict", 409, "Multiple active work records")
                selections = Catalogue.selections_by_slot(tx)
                selected_versions = Catalogue.selected_versions(tx, selections)
                jobs = [
                    validate_stored_json("JobRecord", raw, job) for raw, job in tx.all_raw("jobs")
                ]
                items = []
                for raw, item in tx.all_raw("items"):
                    validate_stored_json("ItemRecord", raw, item)
                    view = Catalogue.item_view(
                        tx, item, selections_by_slot=selections, selected_versions=selected_versions
                    )
                    if view["selected_version_id"] != item["selected_version_id"]:
                        validate("NullableId", view["selected_version_id"])
                    items.append(view)
                reviews_ext: ReviewStore | None = self.services.extensions.get("reviews")
                tickets = [
                    json.loads(body)
                    for _, body in tx.connection.execute(
                        "SELECT id, body FROM records WHERE namespace='reviews' ORDER BY rowid DESC"
                    )
                ]
                context = (
                    reviews_ext.preload_ticket_context(tx, jobs=jobs)
                    if reviews_ext is not None and tickets
                    else None
                )
                result = dict(
                    schema_version="1.0",
                    project=record,
                    settings=settings,
                    event_sequence=tx.watermark(),
                    execution=execution_status(tx, self.services.ownership.epoch, record),
                    active_work=active[0] if active else None,
                    held_requests=[
                        validate_stored_json("RequestRecord", raw, r)
                        for raw, r in tx.all_raw("requests")
                        if isinstance(r.get("receipt"), dict)
                        and r["receipt"].get("state") == "held"
                    ],
                    items=items,
                    jobs=jobs,
                    pending_decisions=[
                        validate_stored_json("Decision", raw, d)
                        for raw, d in tx.all_raw("decisions")
                        if d.get("state") == "pending"
                    ],
                    reviews=[
                        reviews_ext.ticket_view(tx, ticket, context=context)
                        if reviews_ext is not None
                        else validate("ReviewTicket", ticket)
                        for ticket in tickets
                    ],
                )
        validate(
            "ProjectSnapshot",
            {
                **result,
                "held_requests": [],
                "items": [],
                "jobs": [],
                "pending_decisions": [],
                "reviews": [],
            },
        )
        return result

    def rebind(self, caller: Caller, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        owner_only(caller)
        validate("ProjectRebind", body)
        registry = self.services.registry
        project_id = body["project_id"]
        with (
            self.services.activation_lock,
            workspace_errors(body["new_path"]),
            ExitStack() as handles,
        ):
            with registry.store.transaction(write=False) as tx:
                previous = replay(tx, "projects.rebind", body["operation_id"], body)
            if previous:
                return {**previous, "replayed": True}, True
            record = registry.get(project_id)
            _, root = _resolve_workspace_input(body["new_path"], strict=True)
            self.workspace_boundary(root)
            root_fd, actual, _ = handles.enter_context(workspace_ancestor(root))
            self.workspace_boundary(actual)
            if not os.access(".", os.W_OK | os.X_OK, dir_fd=root_fd):
                raise DomainError(
                    "scope_denied", 403, f"Workspace directory is not writable: {root}"
                )
            runtime_fd = handles.enter_context(runtime_directory(root_fd, root))
            if runtime_fd is None or check_entry(runtime_fd, "state.sqlite3") is None:
                raise DomainError("source_unavailable", 422, "Relocated project database missing")
            old_root = Path(record["path"])
            if old_root.exists():
                if old_root != root:
                    with (
                        workspace_ancestor(old_root) as (old_fd, _, _),
                        runtime_directory(old_fd, old_root),
                    ):
                        self.services.reconcile_project_projection(project_id)
                else:
                    self.services.reconcile_project_projection(project_id)
            record = registry.get(project_id)
            if record["state_revision"] != body["expected_revision"]:
                raise DomainError(
                    "revision_conflict", 409, current_revision=record["state_revision"]
                )
            config = self.config(root, root_fd=root_fd)
            if (config["project_id"], config["repository_id"]) != (
                project_id,
                record["repository_id"],
            ):
                raise DomainError("source_conflict", 409)
            verify_directory(runtime_fd, root / ".proscenium")
            target = Store(fd_path(runtime_fd) / "state.sqlite3", project_id)
            if old_root != root and old_root.exists():
                registry.assert_settled(project_id)
                original = registry.project_store(project_id, active=False)
                if self.store_digest(original) != self.store_digest(target):
                    raise DomainError(
                        "source_conflict",
                        409,
                        "Relocated database differs from the settled original",
                    )
            with target.transaction(write=False) as tx:
                association = tx.get("copilot.session", "native", required=False)
                if association:
                    if record["native_session_id"] not in {None, association["session_id"]}:
                        raise DomainError("source_conflict", 409, "Native session identity changed")
                    record = {**record, "native_session_id": association["session_id"]}
                if tx.require("project_identity", "identity") != {
                    "project_id": project_id,
                    "repository_id": record["repository_id"],
                }:
                    raise DomainError("source_conflict", 409)
                terminal = {
                    "work": {"completed", "failed", "stopped"},
                    "jobs": {"succeeded", "failed", "cancelled"},
                    "invocations": {"completed", "failed", "cancelled"},
                    "decisions": {"answered", "declined", "cancelled", "expired"},
                }
                for namespace, states in terminal.items():
                    if any(
                        row["state"] not in states
                        and not (namespace == "jobs" and settled_uncertain_vlm_review(tx, row))
                        for row in tx.all(namespace)
                    ):
                        raise DomainError(
                            "project_busy", 409, f"Project {project_id} has unsettled {namespace}"
                        )
                if has_unsettled_outbox(tx):
                    raise DomainError(
                        "project_busy",
                        409,
                        f"Project {project_id} has unsettled background operations",
                    )
                for artifact in tx.all("artifacts"):
                    if artifact["state"] == "ready":
                        path = managed(
                            root,
                            f".proscenium/artefacts/sha256/{artifact['sha256']}/content",
                            exists=True,
                        )
                        if sha(path.read_bytes()) != artifact["sha256"]:
                            raise DomainError("hash_mismatch", 422)
                for retained in tx.all("retained_sources"):
                    path = managed(
                        root, f".proscenium/retained/{retained['sha256']}/content", exists=True
                    )
                    if sha(path.read_bytes()) != retained["sha256"]:
                        raise DomainError("retained_source_missing", 422)
                for version in tx.all("versions"):
                    verify_directory(root_fd, root)
                    check_entry(root_fd, ".git")
                    git(fd_path(root_fd), "cat-file", "-e", version["source_commit"] + "^{commit}")
                    from proscenium.sources.resolver import Resolver

                    for row in version["source"]["files"]:
                        if row["origin"]["kind"] == "git":
                            Resolver(self.services).git_bytes(project_id, row["origin"], root=root)
            if record["native_session_id"]:
                verifier = self.services.extensions.get("native_rebind_verifier")
                if verifier is None:
                    raise DomainError(
                        "native_session_missing",
                        503,
                        "Native history relocation needs runtime verification",
                    )
                verifier(project_id, root, record["native_session_id"])
            held = self.services.project_ownership.get(project_id)
            verify_directory(runtime_fd, root / ".proscenium")
            target_stat = check_entry(runtime_fd, "owner.lock")
            same_lock = False
            if held and target_stat is not None:
                previous_stat = os.fstat(held.file.fileno())
                same_lock = (previous_stat.st_dev, previous_stat.st_ino) == (
                    target_stat.st_dev,
                    target_stat.st_ino,
                )
            new_lock = (
                None if same_lock else Ownership(root / ".proscenium/owner.lock", dir_fd=runtime_fd)
            )
            try:
                verify_directory(runtime_fd, root / ".proscenium")
                with registry.store.transaction() as tx:

                    def effect() -> dict[str, Any]:
                        if any(
                            p["path"] == str(root) and p["project_id"] != project_id
                            for p in tx.all("projects")
                        ):
                            raise DomainError("project_location_conflict", 409)
                        revision = record["state_revision"] + 1
                        active = tx.get("registry", "active", required=False)
                        active_id = active.get("project_id") if active else None
                        state = (
                            "inactive"
                            if record["state"] == "unavailable" and active_id != project_id
                            else record["state"]
                        )
                        tx.put(
                            "projects",
                            project_id,
                            {
                                **record,
                                "path": str(root),
                                "state": state,
                                "state_revision": revision,
                            },
                            expected_revision=body["expected_revision"],
                            schema="ProjectRecord",
                        )
                        return receipt(body, project_id, "rebound", revision)

                    result, repeated = tx.operation(
                        "projects.rebind", body["operation_id"], body, effect
                    )
                if new_lock:
                    if registry.active_id() == project_id:
                        if held:
                            held.close()
                        self.services.project_ownership[project_id] = new_lock
                        new_lock = None
                self.services.gate.close(project_id)
                return {**result, "replayed": repeated}, repeated
            finally:
                if new_lock:
                    new_lock.close()

    @staticmethod
    def store_digest(store: Store) -> str:
        tables = (
            "records",
            "operations",
            "events",
            "outbox",
            "budget_reservations",
            "resource_claims",
        )
        with store.transaction(write=False) as tx:
            result = {}
            for table in tables:
                columns = len(tx.connection.execute(f"PRAGMA table_info({table})").fetchall())
                order = ",".join(str(index + 1) for index in range(columns))
                result[table] = [
                    list(row)
                    for row in tx.connection.execute(f"SELECT * FROM {table} ORDER BY {order}")
                ]
            return fingerprint(result)
