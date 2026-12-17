import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from proscenium.api.errors import DomainError
from proscenium.contracts import validate
from proscenium.db import Transaction
from proscenium.db.outbox import has_unsettled_outbox, settled_uncertain_vlm_review
from proscenium.db.store import Store


def active_binding_revision(store: Store | None) -> int | None:
    """Read the generation of the active binding, even when it returns to the same project."""
    if store is not None:
        with store.transaction(write=False) as tx:
            state = tx.get("registry", "active", required=False)
            if state is not None and state.get("project_id") is not None:
                return tx.revision("registry", "active")
    return None


class Registry:
    def __init__(self, store: Store):
        self.store = store
        self.project_committed: Callable[[str], None] | None = None
        self.on_project_commit: Callable[[str, set[str], bool], None] | None = None
        self.on_registry_commit: Callable[[set[str]], None] | None = None
        previous = store.before_commit
        previous_after = store.after_commit

        def rebind_guard(tx: Transaction) -> None:
            if previous is not None:
                previous(tx)
            if "projects" not in tx.changed_namespaces:
                return
            # W02 separately validates a moved/copied target even when the original
            # path is gone. Check its private preparation state before publishing
            # the registry relocation too, without relying on installed callbacks.
            with store.transaction(write=False) as old:
                originals = {row["project_id"]: row for row in old.all("projects")}
            for record in tx.all("projects"):
                original = originals.get(record["project_id"])
                if original is None or original["path"] == record["path"]:
                    continue
                path = Path(record["path"]) / ".proscenium/state.sqlite3"
                if not path.is_file():
                    raise DomainError("source_unavailable", 422)
                with Store(path, record["project_id"]).transaction(write=False) as target:
                    self.assert_preparations_settled(target)

        store.before_commit = rebind_guard

        def after_commit(tx: Transaction) -> None:
            if previous_after is not None:
                previous_after(tx)
            if self.on_registry_commit is not None:
                self.on_registry_commit(tx.changed_namespaces)

        store.after_commit = after_commit

    def register(self, record: dict[str, Any], *, expected_root: Path | None = None) -> None:
        validate("ProjectRecord", record)
        with self.store.transaction() as tx:
            resolved = Path(record["path"]).resolve(strict=True)
            if expected_root is not None and resolved != expected_root:
                raise DomainError(
                    "scope_denied", 403, f"Workspace directory changed: {expected_root}"
                )
            record = {**record, "path": str(resolved)}
            existing = tx.get("projects", record["project_id"], required=False)
            if existing:
                if existing["path"] != record["path"]:
                    raise DomainError("project_location_conflict", 409)
                if existing["repository_id"] != record["repository_id"]:
                    raise DomainError("source_conflict", 409)
                return
            if any(p["path"] == record["path"] for p in tx.all("projects")):
                raise DomainError("project_location_conflict", 409)
            tx.put("projects", record["project_id"], record, schema="ProjectRecord")

    def get(self, project_id: str) -> dict[str, Any]:
        with self.store.transaction(write=False) as tx:
            return tx.require("projects", project_id)

    def clear_native_session(
        self, project_id: str, expected_session_id: str | None
    ) -> dict[str, Any]:
        with self.store.transaction() as tx:
            record = tx.require("projects", project_id)
            if record["native_session_id"] is None:
                return record
            if (
                expected_session_id is not None
                and record["native_session_id"] != expected_session_id
            ):
                raise DomainError("source_conflict", 409, "Native session identity changed")
            record = {
                **record,
                "native_session_id": None,
                "state_revision": record["state_revision"] + 1,
            }
            tx.put(
                "projects",
                project_id,
                record,
                expected_revision=tx.revision("projects", project_id),
                schema="ProjectRecord",
            )
            return record

    def active_id(self) -> str | None:
        with self.store.transaction(write=False) as tx:
            state = tx.get("registry", "active", required=False)
            return state["project_id"] if state else None

    def _project_binding(self, project_id: str) -> tuple[str | None, dict[str, Any] | None]:
        with self.store.transaction(write=False) as tx:
            rows = {
                row["namespace"]: json.loads(row["body"])
                for row in tx.connection.execute(
                    "SELECT namespace, id, body FROM records WHERE "
                    "(namespace='registry' AND id='active') OR (namespace='projects' AND id=?)",
                    (project_id,),
                )
            }
        state = rows.get("registry")
        return (state["project_id"] if state else None), rows.get("projects")

    def project_store(self, project_id: str, *, active: bool = True, create: bool = True) -> Store:
        active_id, project = self._project_binding(project_id)
        if active and project_id != active_id:
            raise DomainError("scope_denied", 403)
        if project is None:
            raise DomainError("not_found", 404)
        registered = Path(project["path"])
        try:
            root = registered.resolve(strict=True)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise DomainError(
                "source_unavailable", 422, f"Project workspace not found: {registered}"
            ) from exc
        except PermissionError as exc:
            raise DomainError(
                "scope_denied", 403, f"Permission denied accessing project workspace: {registered}"
            ) from exc
        except RuntimeError as exc:
            if "Symlink loop" in str(exc):
                raise DomainError(
                    "scope_denied", 403, f"Symlink loop in project workspace: {registered}"
                ) from exc
            raise
        if root != registered or not root.is_dir():
            raise DomainError("project_location_conflict", 409)
        runtime = root / ".proscenium"
        state_path = runtime / "state.sqlite3"
        try:
            runtime_info = os.lstat(runtime)
        except FileNotFoundError as exc:
            if not create:
                raise DomainError(
                    "source_unavailable", 422, f"Project runtime directory not found: {runtime}"
                ) from exc
            runtime_info = None
        except PermissionError as exc:
            raise DomainError("scope_denied", 403) from exc
        if runtime_info is not None:
            if stat.S_ISLNK(runtime_info.st_mode):
                raise DomainError("scope_denied", 403)
            if not stat.S_ISDIR(runtime_info.st_mode):
                raise DomainError("project_location_conflict", 409)
            try:
                state_info = os.lstat(state_path)
            except FileNotFoundError as exc:
                if not create:
                    raise DomainError(
                        "source_unavailable",
                        422,
                        f"Project runtime database not found: {state_path}",
                    ) from exc
                state_info = None
            except PermissionError as exc:
                raise DomainError("scope_denied", 403) from exc
            if state_info is not None:
                if stat.S_ISLNK(state_info.st_mode):
                    raise DomainError("scope_denied", 403)
                if not stat.S_ISREG(state_info.st_mode):
                    raise DomainError("project_location_conflict", 409)

        def guard() -> None:
            # A previously obtained handle may outlive rebind/activation while doing
            # filesystem work. It must not mutate the abandoned original afterwards.
            active_id, project = self._project_binding(project_id)
            if project is None:
                raise DomainError("not_found", 404)
            if project["path"] != str(root):
                raise DomainError("source_conflict", 409, "Project location changed")
            if active and active_id != project_id:
                raise DomainError("scope_denied", 403)

        def before(tx) -> None:
            if "copilot.session" in tx.changed_namespaces:
                association = tx.get("copilot.session", "native", required=False)
                known = self.get(project_id)["native_session_id"]
                if association and known and association["session_id"] != known:
                    raise DomainError("source_conflict", 409, "Native session identity changed")

        def after(tx) -> None:
            try:
                if self.project_committed and tx.changed_namespaces & {
                    "copilot.session",
                    "copilot.control",
                }:
                    self.project_committed(project_id)
            finally:
                if self.on_project_commit is not None:
                    self.on_project_commit(project_id, tx.changed_namespaces, tx.emitted_events)

        return Store(
            runtime / "state.sqlite3",
            project_id,
            defer_migrate=True,
            write_barrier=self.store.write_barrier,
            write_guard=guard,
            before_commit=before,
            after_commit=after,
        )

    def activate(self, project_id: str) -> None:
        """W02 verifies project/source identities. This shared guard enforces settlement."""
        self.get(project_id)
        old = self.active_id()
        if old and old != project_id:
            self.assert_settled(old)
        with self.store.transaction() as tx:
            existing = tx.get("registry", "active", required=False)
            revision = tx.revision("registry", "active") if existing is not None else None
            tx.put("registry", "active", {"project_id": project_id}, expected_revision=revision)

    def deactivate_unavailable(self, project_id: str) -> dict[str, Any] | None:
        """Clear an active binding whose workspace cannot be acquired, preserving identity."""
        with self.store.transaction() as tx:
            active = tx.get("registry", "active", required=False)
            if active is None or active.get("project_id") != project_id:
                return None
            tx.put(
                "registry",
                "active",
                {"project_id": None},
                expected_revision=tx.revision("registry", "active"),
            )
            record = tx.get("projects", project_id, required=False)
            if record is None:
                return None
            if record["state"] == "unavailable":
                return record
            updated = {
                **record,
                "state": "unavailable",
                "state_revision": record["state_revision"] + 1,
            }
            tx.put(
                "projects",
                project_id,
                updated,
                expected_revision=tx.revision("projects", project_id),
                schema="ProjectRecord",
            )
            return updated

    def assert_settled(self, project_id: str) -> None:
        with self.project_store(project_id, active=False).transaction(write=False) as tx:
            if tx.get("copilot.control", "reset_in_progress", required=False) is not None:
                raise DomainError("project_busy", 409, "Copilot session reset is in progress")
            self.assert_preparations_settled(tx)
            blockers = {
                "jobs": {"succeeded", "failed", "cancelled"},
                "work": {"completed", "failed", "stopped"},
                "decisions": {"answered", "declined", "cancelled", "expired"},
                "invocations": {"completed", "failed", "cancelled"},
            }
            for namespace, terminal in blockers.items():
                count = sum(
                    record.get("state") not in terminal
                    and not (namespace == "jobs" and settled_uncertain_vlm_review(tx, record))
                    for record in tx.all(namespace)
                )
                if count:
                    raise DomainError(
                        "project_busy",
                        409,
                        f"Project {project_id} has unsettled {namespace} ({count})",
                    )
            if has_unsettled_outbox(tx):
                raise DomainError(
                    "project_busy", 409, f"Project {project_id} has unsettled background operations"
                )

    @staticmethod
    def assert_preparations_settled(tx: Transaction) -> None:
        """Durable pre-admission blockers, including operator-created Registry instances."""
        if any(
            row.get("phase") not in {"failed", "launched"} for row in tx.all("native_workflows")
        ):
            raise DomainError(
                "project_busy", 409, "Native workflow preparation requires reconciliation"
            )
