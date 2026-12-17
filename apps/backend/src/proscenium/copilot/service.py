"""One host-owned asynchronous delivery service, independent of browser lifetimes."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from copilot.generated.rpc import PermissionDecisionApproveOnce, PermissionDecisionReject

from proscenium.api.errors import DomainError
from proscenium.auth import Caller
from proscenium.contracts import canonical, validate
from proscenium.db import Transaction
from proscenium.db.store import Store, now
from proscenium.services import Services

from . import cold_stop
from .context import Contexts
from .io_policy import file_io
from .launcher import identity as launcher_identity
from .native import Native
from .read_recovery import interrupt as interrupt_read_wait
from .read_recovery import probe as probe_read_wait
from .read_recovery import retired_stage as retired_read_stage
from .state import SYSTEM, TERMINAL, State, key, receipt, save
from .tools import DISCOVERY_READS, READ_TOOLS, TOOLS, Tools
from .workflows import WORKFLOW_TOOLS

CHARGEABLE_MCP_TOOLS = frozenset({"create_generation", "generate_3d", "generate_gaussian_world"})
UNSETTLED_SEND = {"dispatching", "outcome_uncertain"}
ACTIVE_WORK = {"running", "awaiting_user", "stop_requested"}
RESET_BUSY = "Work is actively running; Stop or wait before resetting the session."

CONTINUATION_TEXT = "Continue the previously authorised work from its recorded state. Do not repeat completed operations."


def is_consequential_shell(command_text: str) -> bool:
    """Recognise explicit operations, not authoring prose such as camera push-ins.

    This is the pragmatic owner policy, not a shell/interpreter sandbox. Keep
    command signatures visible inside subprocess/os.system payloads as well.
    """
    return bool(
        re.search(
            r"\bgit\b(?:\s+-\S+(?:\s+\S+)?)*\s+push\b"
            r"|\bgh\s+(?:pr|release|repo|gist)\s+(?:create|edit|merge|upload|delete)\b"
            r"|\b(?:scp|sftp|rsync)\b"
            r"|\b(?:sudo|su|pkexec|systemctl)\b"
            r"|\bservice\s+(?:--status-all|\S+\s+(?:start|stop|restart|reload|force-reload|try-restart|condrestart|status))\b"
            r"|\b(?:pip3?|pipx)\s+(?:install|uninstall)\b"
            r"|\buv\s+(?:pip\s+install|tool\s+install|add|self\s+update)\b"
            r"|\b(?:npm|pnpm|yarn|bun)\s+(?:i|install|add|update|upgrade|publish)\b"
            r"|\b(?:apt|apt-get|dnf|yum|apk|zypper)\s+(?:install|upgrade|dist-upgrade|remove|purge)\b"
            r"|\bpacman\s+-[SU]"
            r"|\b(?:cargo|gem|go)\s+install\b"
            r"|\bbrew\s+(?:install|upgrade|reinstall)\b"
            r"|\bmcp-for-blender\b[^\n;|&]*\b(?:install-addon|setup|update)\b"
            r"|\bgit\b(?:\s+-\S+(?:\s+\S+)?)*\s+(?:reset\s+--hard|clean\s+-[a-zA-Z]*[fd]"
            r"|checkout\s+--\s+\.|restore\s+--worktree)"
            r"|\brm\s+(?:-[a-zA-Z]*[rf]|--recursive\b.*--force\b|--force\b.*--recursive\b)"
            r"|\bcurl\b[^\n;|&]*(?:--upload-file|--data\S*|-[dTF]\b|-X\s*(?:POST|PUT|DELETE|PATCH))"
            r"|\bwget\b[^\n;|&]*--post-(?:data|file)",
            command_text,
        )
    )


@dataclass
class CallbackOwner:
    """One exact SDK callback registration, including cold resumes of the same ID."""

    project_id: str
    session_id: str | None
    generation: str = field(default_factory=lambda: uuid4().hex)
    retired: bool = False
    settled: bool = False
    failure: str | None = None
    failure_handled: bool = False
    progress_at: float = 0
    progress_sequence: int = 0
    activity_sequence: int = 0
    active_handlers: int = 0
    models: tuple[str, str, str] | None = None


RETIRED_BENIGN_METADATA_EVENTS = frozenset(
    {
        "session.background_tasks_changed",
        "session.usage_checkpoint",
        "session.usage_info",
        "session.title_changed",
    }
)


def retired_housekeeping(event: dict[str, Any]) -> bool:
    # Never use a broad session/assistant/tool prefix here. Completion of a model
    # turn is not proof of settlement, and execution/content must not be discarded.
    kind = event.get("type")
    data = event.get("data")
    payload = data if isinstance(data, dict) else {}
    if kind in RETIRED_BENIGN_METADATA_EVENTS:
        return True
    if kind == "session.shutdown":
        return payload.get("shutdownType") != "error"
    if kind in {"session.idle", "assistant.idle"}:
        return payload.get("aborted") is not True and not payload.get("backgroundTasks")
    if kind in {"hook.start", "hook.end"}:
        return (
            payload.get("hookType") == "sessionEnd"
            and payload.get("success") is not False
            and not payload.get("error")
        )
    return False


def wire(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, dict):
        return {k: wire(v) for k, v in value.items()}
    if isinstance(value, list):
        return [wire(v) for v in value]
    if hasattr(value, "value"):
        return value.value
    return value


def empty(pending: dict[str, Any]) -> bool:
    return not (
        pending.get("items")
        or pending.get("steeringMessages")
        or pending.get("inFlightSteeringCount")
    )


def reconciliation_barrier(evidence: dict[str, Any]) -> str | None:
    if evidence["uncertain_stops"]:
        return "uncertain_stop"
    if evidence.get("duplicate_correlations"):
        return "duplicate_native_correlation"
    if (
        not evidence["pending_empty"]
        or evidence["uncertain_request_ids"]
        or evidence["live_invocations"]
        or evidence.get("uncertain_continuations")
        or evidence.get("inactivity_unproven")
    ):
        return "attribution_unavailable"
    return None


def _record_stop_origin(tx: Transaction, stop_id: str, process: dict[str, Any] | None) -> None:
    if (
        cold_stop.valid_process_identity(process)
        and tx.get("copilot.stop_origins", stop_id, required=False) is None
    ):
        assert process is not None
        tx.put("copilot.stop_origins", stop_id, {"pid": process["pid"], "start": process["start"]})


class Copilot:
    def __init__(
        self,
        services: Services,
        *,
        native: Any = None,
        policy_resolver: Callable[[str], dict[str, Any]] | None = None,
    ):
        self.services = services
        self.contexts = Contexts(services)
        self.state = State(services, self.contexts, policy_resolver=policy_resolver)
        # Validation and process creation are deferred until explicit execution authority.
        self.native = native
        self.sessions: dict[str, Any] = {}
        self.session_locks: dict[str, asyncio.Lock] = {}
        self.sends: dict[str, asyncio.Task[None]] = {}
        self.worker: asyncio.Task[None] | None = None
        self.wake = asyncio.Event()
        self.closing = False
        self.callback_owners: dict[str, CallbackOwner] = {}
        self.session_callback_owners: dict[int, CallbackOwner] = {}
        self.send_projects: dict[str, str] = {}
        self.send_callback_owners: dict[str, CallbackOwner] = {}
        self.pause_owner: dict[str, str] = {}
        self.checked_projects: set[str] = set()
        self.read_wait_recovery: dict[str, dict[str, Any]] = {}
        self.last_health_at: float = 0.0

    def restore(self, project_id: str) -> None:
        self._restore(project_id, activation=False)

    def _restore(self, project_id: str, *, activation: bool) -> None:
        if project_id:
            with self.services.registry.project_store(project_id).transaction() as tx:
                if tx.get("copilot.control", "reset_in_progress", required=False) is not None:
                    # The exact reset owns recovery. Do not reconcile or rewrite its old session.
                    self.services.gate.close(project_id)
                    self.checked_projects.add(project_id)
                    return
                has_history = bool(
                    tx.all("requests") or tx.get("copilot.session", "native", required=False)
                )
                if has_history:
                    self.state.fence(tx, "awaiting_resume")
                    for request in tx.all("requests"):
                        if request["receipt"]["state"] == "dispatching":
                            self.state.request_state(
                                tx,
                                request["request_id"],
                                "outcome_uncertain",
                                detail_code="awaiting_resume",
                            )
                        elif request["receipt"]["state"] == "stop_requested":
                            stop = tx.require("copilot.stops", request["request_id"])
                            save(
                                tx,
                                "copilot.stops",
                                request["request_id"],
                                {**stop, "phase": "outcome_uncertain"},
                            )
                            self.state.request_state(
                                tx,
                                request["request_id"],
                                "outcome_uncertain",
                                detail_code="awaiting_resume",
                            )
                            self._pin_stop_origin_before_open(
                                project_id, tx=tx, stop_id=request["request_id"]
                            )
                    self._pin_stop_origin_before_open(project_id, tx=tx)
                    for work in tx.all("work"):
                        if work["state"] not in TERMINAL and work["state"] != "pending":
                            self.state.work_state(
                                tx,
                                work["work_id"],
                                "awaiting_resume",
                                evidence="new backend epoch with closed execution gate",
                            )
                    for decision in tx.all("decisions"):
                        if (
                            decision.get("delivery_state") == "pending"
                            and decision["state"] != "pending"
                        ):
                            decision["delivery_state"] = "outcome_uncertain"
                            self.save_decision(tx, decision)
                    for stage in tx.all("copilot.permissions"):
                        if stage.get("phase") in {"pending", "claimed", "reply_prepared"}:
                            save(
                                tx,
                                "copilot.permissions",
                                key(stage["session_id"], stage["native_id"]),
                                {**stage, "phase": "outcome_uncertain", "interrupted_at": now()},
                            )
                self._restore_resume_operations(tx, project_id, has_history=has_history)
                for auto in tx.all("copilot.auto_releases"):
                    # The lazy activation check is not a backend restart. Keep a Queue
                    # instruction already admitted by this owner after activation.
                    if auto["state"] == "pending" and (
                        not activation or auto.get("owner_epoch") != self.services.ownership.epoch
                    ):
                        save(
                            tx,
                            "copilot.auto_releases",
                            auto["request_id"],
                            {**auto, "state": "superseded"},
                        )
        self.checked_projects.add(project_id)

    def _restore_resume_operations(
        self, tx: Transaction, project_id: str, *, has_history: bool
    ) -> None:
        for operation in tx.all("copilot.resumes"):
            if operation["state"] not in {"pending", "dispatching"}:
                continue
            body = operation["body"]
            operation_id = body["operation_id"]
            if operation["state"] == "pending" and body["mode"] == "reset_session":
                row = tx.connection.execute(
                    "SELECT state FROM outbox WHERE id=?", (operation_id,)
                ).fetchone()
                status = row[0] if row is not None else None
                if status == "pending":
                    try:
                        registry_sid = self.services.registry.get(project_id)["native_session_id"]
                        target = self._reset_target(tx, registry_sid)
                    except DomainError as exc:
                        if exc.code != "source_conflict":
                            raise
                    else:
                        if target == operation.get("admitted_session_id"):
                            # The claim never committed, and the admitted target is unchanged.
                            continue
                    tx.claim_intent(operation_id)
                if status in {"pending", "dispatching", "outcome_uncertain"}:
                    tx.settle_intent(
                        operation_id, "outcome_uncertain", {"detail_code": "source_conflict"}
                    )
                operation = {**operation, "detail_code": "source_conflict"}
            elif not has_history:
                continue
            save(tx, "copilot.resumes", operation_id, {**operation, "state": "outcome_uncertain"})

    async def start(self) -> None:
        if self.worker is not None:
            return
        project_id = self.services.registry.active_id()
        if project_id:
            self.restore(project_id)
        self.worker = asyncio.create_task(self.run(), name="proscenium-copilot-delivery")

    def notify(self) -> None:
        self.wake.set()

    def callback_failure(
        self, owner: CallbackOwner, code: str, event: dict[str, Any] | None = None
    ) -> None:
        """Keep old-project incidents private and scoped. Never write an inactive Store.

        Only this registration's current project may consume its failure. The
        diagnostic retains original identity without native payloads/reasoning.
        """
        if not owner.failure_handled and not self.closing:
            owner.failure = code
        current = self.callback_owners.get(owner.project_id) is owner
        if current:
            self.services.gate.close(owner.project_id)
        event = event or {}
        try:
            digest = hashlib.sha256(canonical(event)).hexdigest()
        except Exception:
            digest = None
        diagnostic = {
            "project_id": owner.project_id,
            "native_session_id": owner.session_id,
            "callback_generation": owner.generation,
            "native_event_id": event.get("id"),
            "event_type": event.get("type"),
            "event_sha256": digest,
            "code": code,
            "retired": owner.retired,
            "settled_before_retirement": owner.settled,
            "observed_at": now(),
        }
        try:
            with self.services.registry.store.transaction() as tx:
                identity = "copilot.callback." + key(
                    owner.project_id,
                    owner.session_id or "unbound",
                    owner.generation,
                    str(event.get("id", code)),
                )
                if tx.get("private", identity, required=False) is None:
                    tx.put("private", identity, diagnostic)
            if current and not owner.retired and not self.closing:
                with self.services.activation_lock:
                    if self.services.registry.active_id() == owner.project_id:
                        with self.services.registry.project_store(
                            owner.project_id
                        ).transaction() as tx:
                            self.state.fence(tx, code)
        except Exception:
            # The in-memory gate/failure still fences its original owner if storage
            # itself fails. Never convert that exception into a different project fault.
            pass
        self.notify()

    def retire_callback(self, project_id: str, session: Any, *, settled: bool) -> None:
        owner = self.session_callback_owners.get(id(session))
        if owner is not None:
            if owner.project_id != project_id or owner.session_id != session.session_id:
                raise DomainError("attribution_unavailable", 409)
            owner.retired = True
            owner.settled = owner.settled or settled

    def retire_open_callbacks(self) -> None:
        # Called before owned client teardown. Already retired registrations keep
        # their settlement proof and any separately scoped unresolved incident.
        for owner in self.callback_owners.values():
            if not owner.retired:
                owner.retired = True
                owner.failure_handled = True

    async def close(self) -> None:
        self.closing = True
        self.wake.set()
        project_id = self.services.registry.active_id()
        try:
            if project_id:
                self.services.gate.close(project_id)
                try:
                    with self.services.registry.project_store(project_id).transaction() as tx:
                        if tx.all("requests"):
                            self.state.fence(tx, "awaiting_resume")
                except DomainError as exc:
                    if exc.code not in {
                        "not_found",
                        "source_unavailable",
                        "project_location_conflict",
                    }:
                        raise
        finally:
            if self.worker:
                self.worker.cancel()
                await asyncio.gather(self.worker, return_exceptions=True)
                self.worker = None
            try:
                if self.native:
                    self.retire_open_callbacks()
                    await self.native.close()  # Fence/reap BEFORE discarding in-flight tasks.
            finally:
                for task in self.sends.values():
                    task.cancel()
                await asyncio.gather(*self.sends.values(), return_exceptions=True)
                self.sends.clear()
                self.send_projects.clear()
                self.send_callback_owners.clear()
                self.sessions.clear()
                self.pause_owner.clear()

    async def failed(self, project_id: str, code: str) -> None:
        owner = self.callback_owners.get(project_id)
        if self.services.registry.active_id() != project_id:
            if owner is not None:
                self.callback_failure(owner, code)
            else:
                self.services.gate.close(project_id)
            return
        if owner is not None:
            owner.failure = None
            owner.failure_handled = True
        self.services.gate.close(project_id)
        try:
            self.persist_failure(project_id, code)
        finally:
            if self.native:
                self.retire_open_callbacks()
                await self.native.close()
            self.sessions.clear()
            self.pause_owner.clear()

    def persist_failure(self, project_id: str, code: str) -> None:
        with self.services.registry.project_store(project_id).transaction() as tx:
            self.state.fence(tx, code)
            for record in tx.all("requests"):
                status = record["receipt"]["state"]
                if status in {
                    "dispatching",
                    "acknowledged",
                    "running",
                    "deferred",
                }:
                    self.state.request_state(
                        tx,
                        record["request_id"],
                        "outcome_uncertain" if status == "dispatching" else status,
                        detail_code=code,
                    )
            for work in tx.all("work"):
                if work["state"] in {"running", "awaiting_user"}:
                    self.state.work_state(tx, work["work_id"], "awaiting_resume")

    async def run(self) -> None:
        while not self.closing:
            self.wake.clear()
            project_id = self.services.registry.active_id()
            if project_id:
                boundary = "tick"
                started = time.monotonic()
                try:
                    await self.tick(project_id)
                    if self.native and self.sessions:
                        boundary, started = "health", time.monotonic()
                        await self.check_health(project_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.runtime_error(project_id, boundary, exc, started)
                    await self.failed(
                        project_id,
                        exc.code
                        if isinstance(exc, DomainError)
                        else "provider_unavailable"
                        if isinstance(exc, (ConnectionError, OSError, TimeoutError))
                        else "outcome_uncertain",
                    )
            try:
                await asyncio.wait_for(self.wake.wait(), 0.1 if self.sessions else 1)
            except TimeoutError:
                pass

    def runtime_error(self, project_id: str, boundary: str, exc: Exception, started: float) -> None:
        # Private structured diagnostics. Never persist exception text, prompts or auth data.
        with self.services.registry.project_store(project_id).transaction() as tx:
            tx.put(
                "copilot.runtime_errors",
                uuid4().hex,
                {
                    "at": now(),
                    "boundary": boundary,
                    "exception_type": type(exc).__qualname__,
                    "exception_module": type(exc).__module__,
                    "elapsed_seconds": time.monotonic() - started,
                    "code": exc.code if isinstance(exc, DomainError) else None,
                },
            )

    async def check_health(self, project_id: str) -> None:
        if (
            hasattr(self.native, "transport_alive")
            and getattr(self.native, "client", None) is not None
            and not self.native.transport_alive()
        ):
            raise ConnectionError("Copilot runtime transport is not alive")
        now_mono = time.monotonic()
        if now_mono - self.last_health_at < 15.0:
            return
        self.last_health_at = now_mono
        owner = self.callback_owners.get(project_id)
        started = now_mono
        try:
            await self.native.health()
        except TimeoutError as exc:
            self.runtime_error(project_id, "health_timeout", exc, started)
            if (
                owner is not None
                and not owner.retired
                and not owner.failure
                and owner is self.callback_owners.get(project_id)
                and hasattr(self.native, "transport_alive")
                and self.native.transport_alive()
            ):
                # Single-threaded CLI stdio can block RPC pings during large turns/assets while the
                # pinned OS process and pipe remain healthy; never kill live work on a busy pipe.
                return
            raise

    async def session(self, project_id: str, *, allow_create: bool = False) -> Any:
        async with self.session_locks.setdefault(project_id, asyncio.Lock()):
            existing_owner = self.callback_owners.get(project_id)
            if existing_owner is not None and existing_owner.failure:
                raise DomainError(existing_owner.failure, 409)
            return await self._open_session_locked(project_id, allow_create=allow_create)

    async def _open_session_locked(self, project_id: str, *, allow_create: bool) -> Any:
        target_models = None
        with self.services.registry.project_store(project_id).transaction(write=False) as tx:
            live_invocations = any(i["state"] not in TERMINAL for i in tx.all("invocations"))
            active_work = [w for w in tx.all("work") if w["state"] not in TERMINAL | {"pending"}]
            request_ids = [w["originating_request_id"] for w in active_work]
            candidates = [
                r
                for r in tx.all("requests")
                if r["submission"]["type"] == "queue"
                and r["receipt"]["state"] in {"dispatching", "running", "acknowledged", "held"}
                and r["request_id"] not in request_ids
            ]
            # Dispatch uses admission FIFO, not random request-ID ordering. Active
            # work above always wins over a later held request or edited profile.
            candidates.sort(
                key=lambda r: (
                    r["receipt"]["state"] == "held",
                    (tx.get("copilot.effective", r["request_id"], required=False) or {}).get(
                        "fifo", 0
                    ),
                )
            )
            request_ids += [r["request_id"] for r in candidates]
            for request_id in request_ids:
                eff = tx.get("copilot.effective", request_id, required=False) or {}
                if eff.get("lead_model") and eff.get("worker_model"):
                    target_models = (
                        eff["lead_model"],
                        eff["worker_model"],
                        eff.get("unity_worker_model") or eff["worker_model"],
                    )
                    break
        if target_models is None:
            with self.services.registry.store.transaction(write=False) as tx:
                policy = tx.get("private", "settings:" + project_id, required=False) or {}
            profiles = getattr(
                self.services, "effective_profiles", lambda: list(self.services.settings.profiles)
            )()
            selected = next(
                (p for p in profiles if p["profile_id"] == policy.get("default_profile_id")), None
            )
            if selected and selected.get("lead_model_id") and selected.get("worker_model_ids"):
                target_models = (
                    selected["lead_model_id"],
                    selected["worker_model_ids"][0],
                    selected["worker_model_ids"][-1],
                )
        if project_id in self.sessions:
            cached = self.sessions[project_id]
            previous = self.session_callback_owners.get(id(cached))
            sending = any(
                not task.done()
                # send() resolves its session before recording native send intent.
                # Its own preparation is not an in-flight native send.
                and task is not asyncio.current_task()
                and self.send_projects.get(identity) == project_id
                for identity, task in self.sends.items()
            )
            if (
                previous is not None
                and not previous.retired
                and target_models is not None
                and previous.models is not None
                and previous.models != target_models
                and not sending
                and not live_invocations
            ):
                self.retire_callback(project_id, cached, settled=True)
            if previous is None or not previous.retired:
                return cached
            del self.sessions[project_id]
            if hasattr(cached, "disconnect"):
                try:
                    await cached.disconnect()
                except BaseException as exc:
                    self.callback_failure(previous, "provider_unavailable")
                    if not isinstance(exc, Exception):
                        raise
            if previous.failure:
                raise DomainError(previous.failure, 409)
            if previous.failure_handled:
                # The delivery loop may have consumed the callback failure while disconnect awaited.
                raise DomainError("attribution_unavailable", 409)
        with self.services.registry.project_store(project_id).transaction(write=False) as tx:
            association = tx.get("copilot.session", "native", required=False)
        if not association and not allow_create:
            raise DomainError("native_session_missing", 503)
        if self.native is None:
            self.native = Native(self.services)
        session_id = association["session_id"] if association else None
        owner = CallbackOwner(project_id, session_id, models=target_models)
        self.callback_owners[project_id] = owner
        tools = Tools(self.services, self.state, project_id)
        # Native session events can precede create/resume ACK. Session ID is bound by the SDK
        # callback context below once known, or by its event's sessionId on session.start.
        holder: dict[str, str] = {"session_id": session_id} if session_id else {}

        def on_event(event: Any) -> None:
            owner.activity_sequence += 1
            value = wire(event)
            sid = holder.get("session_id") or value.get("data", {}).get("sessionId")
            if sid:
                holder["session_id"] = sid
                owner.session_id = sid
            if self.closing:
                owner.retired = True
                owner.failure_handled = True
            if not owner.retired and self.services.registry.active_id() != project_id:
                # Activation may precede the delivery task's disconnect pass. Read
                # settlement only; this does not relax the reducer's inactive guard.
                owner.retired = True
                try:
                    self.services.registry.assert_settled(project_id)
                    owner.settled = True
                except DomainError:
                    pass
            if owner.retired:
                if owner.settled and retired_housekeeping(value):
                    return
                self.callback_failure(owner, "attribution_unavailable", value)
                return
            if not sid:
                # session.start is emitted before create returns; execution must not occur yet.
                if value.get("type", "").startswith(("assistant.", "tool.", "user.", "subagent.")):
                    self.callback_failure(owner, "attribution_unavailable", value)
                return
            holder["session_id"] = sid
            try:
                progress_candidate = (
                    value["type"]
                    in {
                        "assistant.message_delta",
                        "assistant.message",
                        "tool.execution_start",
                        "tool.execution_complete",
                        "subagent.started",
                        "subagent.completed",
                        "subagent.failed",
                        "assistant.usage",
                    }
                    and time.monotonic() - owner.progress_at >= 0.25
                )
                previous = None
                if progress_candidate:
                    with self.services.registry.project_store(project_id).transaction(
                        write=False
                    ) as tx:
                        previous = tx.get("copilot.native", key(sid, value["id"]), required=False)
                self.state.reduce(project_id, sid, value)
                self.state.drain_pending(project_id, sid)
                if progress_candidate and previous is None:
                    with self.services.registry.project_store(project_id).transaction(
                        write=False
                    ) as tx:
                        reduced = tx.get("copilot.native", key(sid, value["id"]), required=False)
                    if reduced and reduced["attributed"]:
                        owner.progress_at = time.monotonic()
                        owner.progress_sequence += 1
                if value["type"] == "session.error":
                    self.callback_failure(owner, "provider_unavailable", value)
            except Exception:
                self.callback_failure(owner, "attribution_unavailable", value)
            self.notify()

        async def permission(request: Any, invocation: Any) -> Any:
            owner.activity_sequence += 1
            if owner.retired or self.closing:
                return PermissionDecisionReject()
            return await self.permission(project_id, wire(request), invocation)

        async def user_input(request: Any, invocation: Any) -> Any:
            owner.activity_sequence += 1
            if owner.retired or self.closing:
                raise DomainError("stale_decision", 409)
            return await self.user_input(project_id, wire(request), invocation)

        def prompt_hook(data: dict[str, Any], context: Any) -> dict[str, str]:
            owner.activity_sequence += 1
            if owner.retired or self.closing:
                raise DomainError("permission_denied", 403)
            agent = data.get("agentId")
            if not agent:
                return {}  # Root uses immutable per-message extension_context. No global prompt.
            sid = holder.get("session_id")
            with self.services.registry.project_store(project_id).transaction() as tx:
                if self.state.control(tx)["fenced"]:
                    raise DomainError("permission_denied", 403)
                binding = self.state.binding(tx, str(sid), "agent", agent)
                if binding is None:
                    raise DomainError("attribution_unavailable", 409)
                record = tx.require(
                    "requests", binding.get("context_request_id") or binding["request_id"]
                )
                payload = tx.require("copilot.payloads", record["request_id"])
                save(
                    tx,
                    "copilot.hooks",
                    key(str(sid), agent),
                    {
                        **binding,
                        "agent_id": agent,
                        "context_id": payload["context_id"],
                        "payload_sha256": hashlib.sha256(canonical(payload)).hexdigest(),
                    },
                )
            return {"additionalContext": canonical(payload).decode()}

        native_tools = []
        for tool in tools.definitions():

            async def observed_handler(invocation: Any, handler: Any = tool.handler) -> Any:
                owner.activity_sequence += 1
                if owner.retired or self.closing:
                    raise DomainError("permission_denied", 403)
                owner.active_handlers += 1
                try:
                    return await handler(invocation)
                finally:
                    owner.active_handlers -= 1

            native_tools.append(replace(tool, handler=observed_handler))
        session = await self.native.open(
            project_id,
            session_id,
            dict(
                on_event=on_event,
                on_permission_request=permission,
                on_user_input_request=user_input,
                hooks={"on_user_prompt_submitted": prompt_hook},
                tools=native_tools,
            ),
            **(
                {"models": target_models}
                if "models" in inspect.signature(self.native.open).parameters
                else {}
            ),
        )
        holder["session_id"] = session.session_id
        owner.session_id = session.session_id
        self.session_callback_owners[id(session)] = owner
        with self.services.registry.project_store(project_id).transaction() as tx:
            save(
                tx,
                "copilot.session",
                "native",
                {
                    "session_id": session.session_id,
                    "owner_epoch": self.services.ownership.epoch,
                    "created_at": (association or {}).get("created_at", now()),
                },
            )
        self.sessions[project_id] = session
        return session

    async def tick(self, project_id: str) -> None:
        if project_id not in self.checked_projects:
            with self.services.registry.project_store(project_id).transaction(write=False) as tx:
                previous = self.state.control(tx)
            if previous.get("reason") == "awaiting_resume":
                self._restore(project_id, activation=True)
            self.checked_projects.add(project_id)
        for old_project, old_session in list(self.sessions.items()):
            if old_project != project_id:
                self.services.registry.assert_settled(old_project)
                self.retire_callback(old_project, old_session, settled=True)
                del self.sessions[old_project]
                if hasattr(old_session, "disconnect"):
                    try:
                        await old_session.disconnect()
                    except Exception:
                        owner = self.session_callback_owners.get(id(old_session))
                        if owner is not None:
                            self.callback_failure(owner, "provider_unavailable")
        owner = self.callback_owners.get(project_id)
        if owner is not None and owner.failure:
            # Do not consume the fault or close the client while a session transition
            # is still unwinding or another caller is queued behind it.
            lock = self.session_locks.setdefault(project_id, asyncio.Lock())
            if lock.locked():
                return
            async with lock:
                await self.failed(project_id, owner.failure)
                return
        for identity, task in list(self.sends.items()):
            if task.done():
                # send() persists all uncertainty itself.
                with suppress(asyncio.CancelledError):
                    try:
                        task.result()
                    except Exception as exc:
                        original_project = self.send_projects.get(identity)
                        original_owner = self.send_callback_owners.get(identity)
                        if original_owner is not None:
                            self.callback_failure(
                                original_owner,
                                exc.code
                                if isinstance(exc, DomainError)
                                else "provider_unavailable",
                            )
                        elif original_project == project_id:
                            raise
                        elif original_project is not None:
                            self.callback_failure(
                                CallbackOwner(
                                    original_project, None, generation=key("send", identity)
                                ),
                                exc.code
                                if isinstance(exc, DomainError)
                                else "provider_unavailable",
                            )
                del self.sends[identity]
                self.send_projects.pop(identity, None)
                self.send_callback_owners.pop(identity, None)
        with self.services.registry.project_store(project_id).transaction(write=False) as tx:
            marker = tx.get("copilot.control", "reset_in_progress", required=False)
            recovering_reset = (
                marker["operation_id"]
                if marker is not None
                and tx.require("copilot.resumes", marker["operation_id"])["state"] != "completed"
                else None
            )
            stops = [
                (r["request_id"], tx.require("copilot.stops", r["request_id"]))
                for r in tx.all("requests")
                if r["submission"]["type"] == "stop" and r["receipt"]["state"] == "stop_requested"
            ]
            resumes = [r for r in tx.all("copilot.resumes") if r["state"] == "pending"]
            auto_releases = [a for a in tx.all("copilot.auto_releases") if a["state"] == "pending"]
        reset = next((r for r in resumes if r["body"]["mode"] == "reset_session"), None)
        if recovering_reset is not None:
            await self.resume(project_id, recovering_reset)
            return
        if reset is not None:
            await self.resume(project_id, reset["body"]["operation_id"])
            return
        if stops:
            await self.stop(project_id, stops[0][1]["work_id"], stops[0][0])
            return
        if resumes:
            await self.resume(project_id, resumes[0]["body"]["operation_id"])
            return
        if auto_releases:
            await self.auto_release_idle_queue(project_id, auto_releases[0]["request_id"])
            return
        with self.services.registry.project_store(project_id).transaction(write=False) as tx:
            if self.state.control(tx)["fenced"]:
                return
            records = tx.all("requests")
            active = [w for w in tx.all("work") if w["state"] not in TERMINAL | {"pending"}]
            steers = [
                r
                for r in records
                if r["submission"]["type"] == "steer" and r["receipt"]["state"] == "accepted"
            ]
            queued = sorted(
                [
                    r
                    for r in records
                    if r["submission"]["type"] == "queue" and r["receipt"]["state"] == "held"
                ],
                key=lambda r: tx.require("copilot.effective", r["request_id"])["fifo"],
            )
            queue_released = self.state.control(tx).get("queue_released", True)
        if steers:
            for record in steers:
                self.launch_send(project_id, record["request_id"])
        elif not active and not self.sends and queued and queue_released:
            self.launch_send(project_id, queued[0]["request_id"])
        elif active and not self.sends and project_id in self.sessions:
            await self.settle(project_id, self.sessions[project_id])

    def launch_send(self, project_id: str, request_id: str) -> None:
        if request_id not in self.sends:
            self.send_projects[request_id] = project_id
            self.sends[request_id] = asyncio.create_task(
                self.send(project_id, request_id), name=f"copilot-send:{request_id}"
            )

    def _auto_release_eligible(self, tx: Transaction, request_id: str, watermark: int) -> bool:
        def benign_projection(event: dict[str, Any]) -> bool:
            return (
                event["event_type"] == "project.state_changed"
                and event.get("actor", {}).get("kind") == "system"
                and event.get("payload", {}).get("state") in {"active", "awaiting_resume"}
            )

        return (
            self.state.idle_restart_hold(tx, self.state.control(tx))
            and [
                r["request_id"] for r in tx.all("requests") if r["receipt"]["state"] not in TERMINAL
            ]
            == [request_id]
            and tx.require("requests", request_id)["receipt"]["state"] == "held"
            and not self._uncertain_stops(tx)
            and all(
                benign_projection(json.loads(row[0]))
                for row in tx.connection.execute(
                    "SELECT body FROM events WHERE sequence > ?", (watermark,)
                )
            )
        )

    async def auto_release_idle_queue(self, project_id: str, request_id: str) -> None:
        store = self.services.registry.project_store(project_id)
        namespace = "copilot.auto_releases"

        def pending_and_eligible(tx: Transaction) -> dict[str, Any] | None:
            auto = tx.require(namespace, request_id)
            if auto["state"] != "pending":
                return None
            if (
                auto.get("owner_epoch") != self.services.ownership.epoch
                or self.state.active_binding_revision() != auto.get("active_binding_revision")
                or not self._auto_release_eligible(tx, request_id, auto["watermark"])
            ):
                save(tx, namespace, request_id, {**auto, "state": "superseded"})
                return None
            return auto

        with store.transaction() as tx:
            if pending_and_eligible(tx) is None:
                return
        try:
            evidence = await self._reconcile_for_release(project_id)
            if barrier := reconciliation_barrier(evidence):
                raise DomainError(barrier, 409)
            gate_evidence = canonical(evidence).decode()
            with store.transaction() as tx:
                if pending_and_eligible(tx) is None:
                    return
            await self._release_owned_pause(project_id, request_id)
            # Authorise release of this exact admission in the same commit that opens the gate.
            with store.transaction() as tx:
                if (auto := pending_and_eligible(tx)) is None:
                    return
                self._open_gate(tx, project_id, queue_released=True)
                save(tx, namespace, request_id, {**auto, "state": "completed"})
            self.services.gate.resume(project_id, reconciliation_evidence=gate_evidence)
        except Exception as exc:
            with store.transaction() as tx:
                auto = tx.require(namespace, request_id)
                if auto["state"] == "pending":
                    code = exc.code if isinstance(exc, DomainError) else "provider_unavailable"
                    self.state.fence(tx, code)
                    save(
                        tx, namespace, request_id, {**auto, "state": "blocked", "detail_code": code}
                    )
            await self._close_recovery_session()
        finally:
            self.notify()

    async def send(self, project_id: str, request_id: str) -> None:
        try:
            session = await self.session(project_id, allow_create=True)
            owner = self.session_callback_owners.get(id(session))
            if owner is not None:
                self.send_callback_owners[request_id] = owner
            with self.services.registry.project_store(project_id).transaction() as tx:
                if self.state.control(tx)["fenced"]:
                    return
                record = tx.require("requests", request_id)
                if record["receipt"]["state"] not in {"held", "accepted"}:
                    return
                payload = self.contexts.payload(tx, record)
                tx.put("copilot.payloads", request_id, payload)
                tx.claim_intent(request_id)
                self.state.request_state(tx, request_id, "dispatching")
                work = tx.get("work", record["receipt"]["work_id"], required=False)
                if work is None:
                    work = dict(
                        schema_version="1.0",
                        work_id=record["receipt"]["work_id"],
                        project_id=project_id,
                        originating_request_id=request_id,
                        directive_request_ids=[],
                        state="pending",
                        state_revision=0,
                        native_session_id=session.session_id,
                        job_ids=[],
                        generation_task_id=record["generation_task_id"],
                    )
                    tx.put("work", work["work_id"], work, schema="WorkRecord")
                if record["submission"]["type"] == "queue":
                    self.state.work_state(
                        tx, work["work_id"], "running", native_session_id=session.session_id
                    )
                elif record["submission"]["type"] == "steer":
                    self.state.invalidate_work_completions(tx, work)
                save(
                    tx,
                    "copilot.sends",
                    request_id,
                    {"state": "dispatching", "session_id": session.session_id},
                )
                save(tx, "copilot.idle", session.session_id, {"idle": False})
                save(tx, "copilot.last_delivery", work["work_id"], {"delivery_id": request_id})
            self.services.gate.resume(
                project_id, reconciliation_evidence="explicit owner request in fresh live project"
            )
            project = Path(self.services.registry.get(project_id)["path"])
            attachments: list[dict[str, Any]] = [
                {"type": "file", "path": str(project / f["path"])}
                for f in payload["attached_files"]
            ]
            context = self.contexts.get(project_id, record["submission"]["context_id"])
            attachments.append(
                {
                    "type": "extension_context",
                    "extensionId": "proscenium",
                    "title": "Turn context",
                    "capturedAt": context["captured_at"],
                    "payload": payload,
                }
            )
            text = record["submission"]["text"]
            message_id = await asyncio.wait_for(
                session.send(
                    text,
                    display_prompt=text,
                    mode="immediate" if record["submission"]["type"] == "steer" else "enqueue",
                    client_turn_id=request_id,
                    attachments=attachments,
                ),
                30,
            )
            with self.services.registry.project_store(project_id).transaction() as tx:
                self.state.bind(
                    tx,
                    session.session_id,
                    "message",
                    message_id,
                    {
                        "request_id": request_id,
                        "work_id": record["receipt"]["work_id"],
                        "delivery_id": request_id,
                    },
                )
                current = tx.require("requests", request_id)["receipt"]
                if current["native_message_id"] not in (None, message_id):
                    raise DomainError("attribution_unavailable", 409)
                self.state.request_state(
                    tx,
                    request_id,
                    "acknowledged" if current["state"] == "dispatching" else current["state"],
                    native_message_id=message_id,
                )
                save(
                    tx,
                    "copilot.sends",
                    request_id,
                    {
                        "state": "acknowledged",
                        "session_id": session.session_id,
                        "message_id": message_id,
                    },
                )
                tx.settle_intent(request_id, "acknowledged", {"native_message_id": message_id})
            self.state.drain_pending(project_id, session.session_id)
        except BaseException as exc:
            with self.services.registry.project_store(project_id).transaction() as tx:
                record = tx.require("requests", request_id)
                code = exc.code if isinstance(exc, DomainError) else "provider_unavailable"
                send = tx.get("copilot.sends", request_id, required=False)
                outbox = tx.connection.execute(
                    "SELECT state FROM outbox WHERE id=?", (request_id,)
                ).fetchone()
                unattempted = (
                    send is None
                    and record["receipt"]["state"] in {"held", "accepted"}
                    and record["receipt"].get("native_message_id") is None
                    and outbox is not None
                    and outbox[0] == "pending"
                )
                if unattempted:
                    self.state.request_state(
                        tx, request_id, record["receipt"]["state"], detail_code=code
                    )
                    self.state.fence(tx, code)
                else:
                    if record["receipt"]["state"] not in TERMINAL:
                        self.state.request_state(
                            tx, request_id, "outcome_uncertain", detail_code=code
                        )
                    self.state.fence(tx, "outcome_uncertain")
                    if send:
                        save(
                            tx, "copilot.sends", request_id, {**send, "state": "outcome_uncertain"}
                        )
                        tx.settle_intent(
                            request_id,
                            "outcome_uncertain",
                            {"detail": "send outcome requires reconciliation"},
                        )
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            self.notify()

    async def settle(self, project_id: str, session: Any) -> None:
        store = self.services.registry.project_store(project_id)
        with store.transaction() as tx:
            if any(
                not e["resolved"] and e["session_id"] == session.session_id
                for e in tx.all("copilot.pending_events")
            ):
                self.state.fence(tx, "attribution_unavailable")
                return
        states = {"running", "awaiting_user"}
        with store.transaction(write=False) as tx:
            if self.completion_candidate(tx, session.session_id, states) is None:
                return
        if not empty(await self.native.pending(session)):
            return
        with store.transaction() as tx:
            if self.state.control(tx)["fenced"]:
                return
            if candidate := self.completion_candidate(tx, session.session_id, states):
                self.complete_turn(tx, *candidate)
        self.notify()

    def completion_candidate(
        self, tx: Transaction, session_id: str, states: set[str]
    ) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        if any(
            not e["resolved"] and e["session_id"] == session_id
            for e in tx.all("copilot.pending_events")
        ):
            return None
        idle = tx.get("copilot.idle", session_id, required=False)
        if not idle or not idle.get("idle") or not idle.get("work_id"):
            return None
        work = tx.require("work", idle["work_id"])
        if work["state"] not in states or work["native_session_id"] != session_id:
            return None
        requests = [
            tx.require("requests", r)
            for r in [work["originating_request_id"], *work["directive_request_ids"]]
        ]
        non_terminal = [r for r in requests if r["receipt"]["state"] not in TERMINAL]
        last_delivery = tx.get("copilot.last_delivery", work["work_id"], required=False)
        continuation = (
            tx.get("copilot.continuations", last_delivery["delivery_id"], required=False)
            if last_delivery
            else None
        )
        delivery_id = idle.get("delivery_id")
        if continuation is not None:
            if (
                continuation.get("work_id") != work["work_id"]
                or delivery_id != continuation["delivery_id"]
            ):
                return None
            completion_id = continuation["request_id"]
        else:
            non_terminal_ids = {r["request_id"] for r in non_terminal}
            if (
                delivery_id not in non_terminal_ids
                or (last_delivery and last_delivery.get("delivery_id") not in non_terminal_ids)
                or any(
                    r["receipt"]["state"] != "acknowledged"
                    or (tx.get("copilot.sends", r["request_id"], required=False) or {}).get("state")
                    != "acknowledged"
                    or (
                        r["submission"]["type"] == "steer"
                        and tx.get("copilot.admitted_messages", r["request_id"], required=False)
                        is None
                    )
                    for r in non_terminal
                )
            ):
                return None
            completion_id = str(delivery_id)
        completion = tx.get("copilot.completion", completion_id, required=False)
        if (
            not completion
            or not completion.get("candidate")
            or completion.get("delivery_id") != delivery_id
            or any(
                i["work_id"] == work["work_id"] and i["state"] not in TERMINAL
                for i in tx.all("invocations")
            )
            or any(
                d["work_id"] == work["work_id"] and d["state"] == "pending"
                for d in tx.all("decisions")
            )
        ):
            return None
        return work, non_terminal

    def complete_turn(
        self, tx: Transaction, work: dict[str, Any], requests: list[dict[str, Any]]
    ) -> None:
        for record in requests:
            self.state.request_state(tx, record["request_id"], "completed")
        if work["state"] == "awaiting_user":
            self.state.work_state(tx, work["work_id"], "running")
        self.state.work_state(tx, work["work_id"], "completed")

    async def stop(self, project_id: str, work_id: str, operation_id: str) -> None:
        store = self.services.registry.project_store(project_id)
        cold_session = project_id not in self.sessions
        try:
            with store.transaction() as tx:
                prior_invocations = [
                    i["invocation_id"]
                    for i in tx.all("invocations")
                    if i["state"] not in TERMINAL and i.get("invocation_id")
                ]
                phase = tx.require("copilot.stops", operation_id)
                was_terminal = tx.require("work", work_id)["state"] in TERMINAL
                if phase["phase"] in {"confirmed", "outcome_uncertain"}:
                    return
                self.state.fence(tx, "stop")
                if phase["phase"] != "admitted":
                    raise DomainError("invalid_state_transition", 409)
                tx.claim_intent(operation_id)
                phase.update(phase="pausing", pause="dispatching")
                save(tx, "copilot.stops", operation_id, phase)
            session = await self.session(project_id)
            process = self._native_process_record()
            with store.transaction() as tx:
                _record_stop_origin(tx, operation_id, process)
            # Exclusive, non-idempotent: NEVER retry a pause whose ACK is uncertain.
            await self.native.pause(session, True)
            self.pause_owner[project_id] = operation_id
            with store.transaction() as tx:
                phase.update(phase="settling_sends", pause="acknowledged")
                save(tx, "copilot.stops", operation_id, phase)
            # A send must not reach the immediate lane AFTER our one Abort. Settle admitted
            # transport calls while holding the queued lane, then cancel exactly once.
            if self.sends:
                await asyncio.wait_for(asyncio.gather(*list(self.sends.values())), 35)
            with store.transaction() as tx:
                phase.update(phase="aborting", abort="dispatching")
                save(tx, "copilot.stops", operation_id, phase)
                if not was_terminal:
                    save(tx, "copilot.idle", session.session_id, {"idle": False})
            await asyncio.wait_for(session.abort(), 10)
            with store.transaction() as tx:
                phase = tx.require("copilot.stops", operation_id)
                phase.update(phase="reconciling", abort="acknowledged")
                save(tx, "copilot.stops", operation_id, phase)
            history: list[dict[str, Any]] = []
            if cold_session and hasattr(session, "get_events"):
                history = [wire(event) for event in await session.get_events()]
                for event in history:
                    self.state.replay_event(project_id, session.session_id, event)
                self.state.drain_pending(project_id, session.session_id)
            pending = await self.native.pending(session)
            with store.transaction(write=False) as tx:
                records = [
                    r
                    for r in tx.all("requests")
                    if r["receipt"]["work_id"] == work_id and r["submission"]["type"] != "stop"
                ]
                sends = {
                    r["request_id"]: tx.get("copilot.sends", r["request_id"], required=False) or {}
                    for r in records
                }
            if any(
                s.get("state") in {"outcome_uncertain", "abandoned_on_departure"}
                and not cold_stop.proven_departed_abandonment(s)
                for s in sends.values()
            ):
                raise DomainError("attribution_unavailable", 409)
            with store.transaction(write=False) as tx:
                if any(
                    not e["resolved"] and e["session_id"] == session.session_id
                    for e in tx.all("copilot.pending_events")
                ):
                    raise DomainError("attribution_unavailable", 409)
            owned = {
                r["receipt"]["native_message_id"]: r["submission"]["text"]
                for r in records
                if r["receipt"]["native_message_id"]
                and not cold_stop.proven_departed_abandonment(sends[r["request_id"]])
            }
            with store.transaction(write=False) as tx:
                for continuation in tx.all("copilot.continuation_sends"):
                    sid = continuation.get("session_id")
                    if (
                        cold_stop.proven_departed_abandonment(continuation)
                        or sid not in (None, session.session_id)
                        or (
                            continuation["state"] == "abandoned_on_reset"
                            and sid != session.session_id
                        )
                    ):
                        continue
                    binding = tx.require("copilot.continuations", continuation["operation_id"])
                    if binding["work_id"] == work_id:
                        if continuation["state"] != "acknowledged":
                            raise DomainError("attribution_unavailable", 409)
                        owned[continuation["message_id"]] = continuation.get(
                            "prompt", CONTINUATION_TEXT
                        )
            for item in pending.get("items", []):
                native_id = item.get("messageId")
                if native_id not in owned:
                    raise DomainError("attribution_unavailable", 409)
                result = await self.native.withdraw(session, owned[native_id], native_id)
                with store.transaction() as tx:
                    save(tx, "copilot.withdrawals", key(operation_id, native_id), result)
                # removed=False is NOT a successful withdrawal. Re-observe the actual queue.
            departed_recovered = False
            for _ in range(50):
                pending = await self.native.pending(session)
                departed = getattr(self.native, "departed_process", None)
                if cold_session and not departed_recovered and departed and empty(pending):
                    departed_recovered = True
                    await self._recover_departed_session(
                        project_id, session, history, prior_invocations, pending, departed
                    )
                recovery = self.read_wait_recovery.get(project_id)
                owner = self.callback_owners.get(project_id)
                if (
                    empty(pending)
                    and recovery
                    and owner
                    and not owner.retired
                    and recovery["session_id"] == session.session_id
                    and recovery["callback_generation"] == owner.generation
                ):
                    with store.transaction() as tx:
                        interrupt_read_wait(
                            tx,
                            session.session_id,
                            operation_id,
                            recovery["proofs"],
                            self.services.ownership.epoch,
                            pending,
                        )
                with store.transaction(write=False) as tx:
                    live = [
                        i
                        for i in tx.all("invocations")
                        if i["work_id"] == work_id and i["state"] not in TERMINAL
                    ]
                    idle = tx.get("copilot.idle", session.session_id, required=False) or {}
                if (
                    empty(pending)
                    and not live
                    and (
                        was_terminal
                        or idle.get("idle")
                        or (
                            hasattr(self.native, "inactive") and await self.native.inactive(session)
                        )
                    )
                ):
                    break
                await asyncio.sleep(0.1)
            else:
                raise DomainError("provider_unavailable", 503)
            with store.transaction() as tx:
                phase = tx.require("copilot.stops", operation_id)
                for record in records:
                    current = tx.require("requests", record["request_id"])
                    if current["receipt"]["state"] not in TERMINAL:
                        self.state.request_state(tx, record["request_id"], "stopped")
                work = tx.require("work", work_id)
                if work["state"] not in TERMINAL:
                    self.state.work_state(
                        tx,
                        work_id,
                        "stopped",
                        evidence="Verified Stop barrier: pause and Abort acknowledged, sends and invocations settled, native queue empty",
                    )
                self.state.request_state(
                    tx,
                    operation_id,
                    "completed",
                    detail_code="already_idle" if work["state"] == "completed" else None,
                )
                phase.update(
                    phase="confirmed", barrier_at=now(), pending_empty=True, hold_released=False
                )
                save(tx, "copilot.stops", operation_id, phase)
                tx.settle_intent(operation_id, "acknowledged", {"barrier": phase["barrier_at"]})
        except Exception as exc:
            process = self._native_process_record()
            with store.transaction() as tx:
                _record_stop_origin(tx, operation_id, process)
                phase = tx.require("copilot.stops", operation_id)
                phase["phase"] = "outcome_uncertain"
                save(tx, "copilot.stops", operation_id, phase)
                detail_code = exc.code if isinstance(exc, DomainError) else "provider_unavailable"
                self.state.request_state(
                    tx,
                    operation_id,
                    "outcome_uncertain",
                    detail_code=detail_code,
                )
                if tx.connection.execute(
                    "SELECT 1 FROM outbox WHERE id=? AND state IN ('dispatching','outcome_uncertain')",
                    (operation_id,),
                ).fetchone():
                    tx.settle_intent(
                        operation_id, "outcome_uncertain", {"detail_code": detail_code}
                    )
                self.state.fence(tx, "outcome_uncertain")
            # Terminating the owned runtime is an execution fence, not invented cancellation evidence.
            if self.native:
                self.retire_open_callbacks()
                await self.native.close()
            self.sessions.clear()

    def _native_process_record(self) -> dict[str, Any] | None:
        directory = getattr(self.services.settings, "data_directory", None)
        if directory is not None:
            with suppress(OSError, ValueError):
                record = json.loads((directory / "copilot-runtime/process.json").read_text())
                if isinstance(record, dict):
                    return record
        return None

    def _pin_stop_origin_before_open(
        self, project_id: str, *, tx: Transaction | None = None, stop_id: str | None = None
    ) -> None:
        if tx is None:
            with self.services.registry.project_store(project_id).transaction() as writer:
                self._pin_stop_origin_before_open(project_id, tx=writer, stop_id=stop_id)
            return
        stop_id = stop_id or self._sole_uncertain_stop(tx)
        if not stop_id or tx.get("copilot.stop_origins", stop_id, required=False) is not None:
            return
        departed = getattr(self.native, "departed_process", None)
        if departed is None:
            record = self._native_process_record()
            if record is not None and cold_stop.valid_process_identity(record):
                with suppress(OSError):
                    observed = launcher_identity(record["pid"])
                    if observed != record["start"]:
                        departed = {**record, "observed_identity": observed}
        association = tx.get("copilot.session", "native", required=False)
        work = tx.require("work", tx.require("copilot.stops", stop_id)["work_id"])
        session_id = work["native_session_id"]
        if (
            cold_stop.valid_process_identity(departed)
            and "observed_identity" in departed
            and departed["observed_identity"] != departed["start"]
            and departed.get("session_id") in (None, session_id)
            and (not association or association["session_id"] == session_id)
        ):
            _record_stop_origin(tx, stop_id, departed)
        else:
            # Never mistake a later recovery client's process for the original Stop's process.
            tx.put("copilot.stop_origins", stop_id, {"unknown": True})

    def admit_resume(self, caller: Caller, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        if caller.channel != "owner":
            raise DomainError("owner_session_required", 401)
        validate("ResumeCommand", body)
        project_id = body["project_id"]
        store = self.services.registry.project_store(project_id)
        if body["mode"] != "reset_session":
            return self._admit_resume(store, body)
        with self.services.activation_lock:
            try:
                return self._admit_resume(store, body)
            except DomainError as exc:
                if exc.code != "source_conflict":
                    raise
                # The admission rolled back. Fence separately without admitting a reset.
                self.services.gate.close(project_id)
                committed = False
                try:
                    with store.transaction() as tx:
                        self.state.fence(tx, "source_conflict")
                        committed = True
                except DomainError as projection_error:
                    if not committed or projection_error.code != "source_conflict":
                        raise
                raise

    def _admit_resume(self, store: Store, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        with store.transaction() as tx:

            def effect() -> dict[str, Any]:
                resetting = body["mode"] == "reset_session"
                if resetting and body["work_id"] is not None:
                    raise DomainError("invalid_request", 422, "Session reset does not target work")
                if resetting and (
                    self._has_live_runtime_activity(body["project_id"])
                    or tx.get("copilot.control", "reset_in_progress", required=False) is not None
                ):
                    raise DomainError("project_busy", 409, RESET_BUSY)
                resource = (
                    tx.require("work", body["work_id"])
                    if body["work_id"]
                    else self.services.registry.get(body["project_id"])
                )
                if resource["state_revision"] != body["expected_revision"]:
                    raise DomainError(
                        "revision_conflict", 409, current_revision=resource["state_revision"]
                    )
                operation: dict[str, Any] = {"body": body, "state": "pending"}
                if resetting:
                    self._guard_session_reset(tx)
                    operation["admitted_session_id"] = self._reset_target(
                        tx, resource["native_session_id"]
                    )
                unresolved_stop_work_ids = {
                    r["receipt"]["work_id"]
                    for r in tx.all("requests")
                    if r["submission"]["type"] == "stop"
                    and r["receipt"]["state"] not in {"completed", "failed", "cancelled"}
                } | {s["work_id"] for s in tx.all("copilot.stops") if s.get("phase") != "confirmed"}
                if (
                    not resetting
                    and not self.state.control(tx)["fenced"]
                    and not unresolved_stop_work_ids
                    and any(w["state"] in ACTIVE_WORK for w in tx.all("work"))
                ):
                    raise DomainError(
                        "project_busy",
                        409,
                        "Work is actively running; Stop or wait before resuming.",
                    )
                if body["mode"] == "continue_work":
                    if not body["work_id"] or resource["state"] not in {
                        "stopped",
                        "failed",
                        "awaiting_resume",
                    }:
                        raise DomainError("invalid_state_transition", 409)
                    if any(
                        r["retired_session_id"] == resource["native_session_id"]
                        for r in tx.all("copilot.retired_sessions")
                    ):
                        raise DomainError(
                            "invalid_state_transition", 409, "Work belongs to a retired session"
                        )
                    if unresolved_stop_work_ids or any(
                        w["work_id"] != body["work_id"] and w["state"] not in TERMINAL | {"pending"}
                        for w in tx.all("work")
                    ):
                        raise DomainError(
                            "project_busy",
                            409,
                            "Reconcile or finish the active work before continuing.",
                        )
                if body["mode"] == "release_held_queue" and (
                    unresolved_stop_work_ids
                    or any(w["state"] not in TERMINAL | {"pending"} for w in tx.all("work"))
                ):
                    raise DomainError(
                        "project_busy",
                        409,
                        "Reconcile, continue or stop the unsettled work before releasing the queue.",
                    )
                tx.put("copilot.resumes", body["operation_id"], operation)
                tx.enqueue(body["operation_id"], "copilot.resume", body)
                return receipt(
                    body["operation_id"],
                    body["work_id"] or body["project_id"],
                    "accepted",
                    body["expected_revision"],
                )

            result, replayed = tx.operation("copilot.resume", body["operation_id"], body, effect)
            current = tx.require("copilot.resumes", body["operation_id"])
            return {
                **result,
                "state": "accepted"
                if current["state"] in {"pending", "dispatching"}
                else current["state"],
                "replayed": replayed,
            }, replayed

    async def reconcile(self, project_id: str) -> dict[str, Any]:
        cached_session = self.sessions.get(project_id)
        cold_resume = cached_session is None
        if cold_resume:
            self._pin_stop_origin_before_open(project_id)
        store = self.services.registry.project_store(project_id)
        with store.transaction(write=False) as tx:
            prior_invocations = [
                i["invocation_id"]
                for i in tx.all("invocations")
                if i["state"] not in TERMINAL and i.get("invocation_id")
            ]
        session = await self.session(project_id)
        departed = getattr(self.native, "departed_process", None)
        history: list[dict[str, Any]] = []
        owner = self.callback_owners.get(project_id)
        warm_settled = False
        if (
            cached_session is not None
            and cached_session is session
            and owner is not None
            and not owner.retired
            and not owner.failure
            and self.session_callback_owners.get(id(session)) is owner
        ):
            with store.transaction(write=False) as tx:
                warm_settled = (
                    not any(
                        not e["resolved"] and e["session_id"] == session.session_id
                        for e in tx.all("copilot.pending_events")
                    )
                    and not any(
                        not self._departed_request_recoverable(tx, r)
                        for r in self._unsettled_requests(tx)
                    )
                    and not any(
                        not cold_stop.settled_send_record(c)
                        for c in tx.all("copilot.continuation_sends")
                    )
                    and not self._uncertain_stops(tx)
                )
        if not warm_settled and hasattr(session, "get_events"):
            history = [wire(event) for event in await session.get_events()]
            for event in history:
                self.state.replay_event(project_id, session.session_id, event)
            self.state.drain_pending(project_id, session.session_id)
            # Exactly one persisted native correlation proves admission, not successful execution.
            with store.transaction() as tx:
                for record in tx.all("requests"):
                    if (
                        record["receipt"]["state"] not in {"dispatching", "outcome_uncertain"}
                        or record["submission"]["type"] == "stop"
                    ):
                        continue
                    matches = [
                        e
                        for e in history
                        if e["type"] == "user.message"
                        and not e.get("data", {}).get("isAutopilotContinuation")
                        and e.get("data", {}).get("clientTurnId") == record["request_id"]
                    ]
                    if len(matches) == 1:
                        send = tx.get("copilot.sends", record["request_id"], required=False)
                        if send is None:
                            # Native admission contradicts the missing host intent. Leave it fenced.
                            continue
                        native_id = matches[0]["data"]["messageId"]
                        self.state.request_state(
                            tx, record["request_id"], "acknowledged", native_message_id=native_id
                        )
                        save(
                            tx,
                            "copilot.sends",
                            record["request_id"],
                            {**send, "state": "acknowledged", "message_id": native_id},
                        )
                        intent = tx.connection.execute(
                            "SELECT state FROM outbox WHERE id=?", (record["request_id"],)
                        ).fetchone()
                        if intent and intent[0] in {"dispatching", "outcome_uncertain"}:
                            tx.settle_intent(
                                record["request_id"],
                                "acknowledged",
                                {"history_message_id": native_id},
                            )
                for continuation in tx.all("copilot.continuation_sends"):
                    if continuation["state"] not in {"dispatching", "outcome_uncertain"}:
                        continue
                    matches = [
                        e
                        for e in history
                        if e["type"] == "user.message"
                        and not e.get("data", {}).get("isAutopilotContinuation")
                        and e.get("data", {}).get("clientTurnId") == continuation["operation_id"]
                    ]
                    if len(matches) == 1:
                        save(
                            tx,
                            "copilot.continuation_sends",
                            continuation["operation_id"],
                            {
                                **continuation,
                                "state": "acknowledged",
                                "message_id": matches[0]["data"]["messageId"],
                            },
                        )
        pending = await self.native.pending(session)
        if cold_resume and departed and empty(pending):
            uncertain_stop_id = await self._recover_departed_session(
                project_id, session, history, prior_invocations, pending, departed
            )
            if uncertain_stop_id:
                await self.reconcile_cold_stop(project_id, session, uncertain_stop_id)
        inactivity_unproven = False
        if empty(pending):
            inactivity_unproven = await self._reconcile_non_stop(
                project_id,
                session,
                history,
                prior_invocations,
                departed if cold_resume else None,
                history_checked=hasattr(session, "get_events") and not warm_settled,
            )
        with store.transaction(write=False) as tx:
            return self._reconciliation_evidence(
                tx, pending_empty=empty(pending), inactivity_unproven=inactivity_unproven
            )

    def _reconciliation_evidence(
        self, tx: Transaction, *, pending_empty: bool, inactivity_unproven: bool = False
    ) -> dict[str, Any]:
        return {
            "pending_empty": pending_empty,
            "uncertain_request_ids": [
                r["request_id"]
                for r in tx.all("requests")
                if r["receipt"]["state"] in {"dispatching", "outcome_uncertain"}
                and not self._departed_request_recoverable(tx, r)
            ],
            "live_invocations": sum(i["state"] not in TERMINAL for i in tx.all("invocations")),
            "uncertain_stops": len(self._uncertain_stops(tx)),
            "uncertain_continuations": sum(
                not cold_stop.settled_send_record(c) for c in tx.all("copilot.continuation_sends")
            ),
            "duplicate_correlations": sum(
                not d.get("reset_operation_id") for d in tx.all("copilot.duplicates")
            ),
            "inactivity_unproven": inactivity_unproven,
        }

    @staticmethod
    def _departed_request_recoverable(tx: Transaction, record: dict[str, Any]) -> bool:
        if record["submission"]["type"] == "stop":
            return False
        send = tx.get("copilot.sends", record["request_id"], required=False) or {}
        if not cold_stop.proven_departed_abandonment(send):
            return False
        work_id = record["receipt"]["work_id"]
        work = tx.get("work", work_id, required=False) if work_id else None
        return work is not None and work["state"] in {
            "awaiting_resume",
            "stopped",
            "failed",
            "completed",
        }

    @staticmethod
    def _sole_uncertain_stop(tx: Transaction) -> str | None:
        ids = [
            r["request_id"]
            for r in tx.all("requests")
            if r["submission"]["type"] == "stop"
            and r["receipt"]["state"] == "outcome_uncertain"
            and tx.require("copilot.stops", r["request_id"])["phase"] == "outcome_uncertain"
        ]
        return ids[0] if len(ids) == 1 else None

    @staticmethod
    def _uncertain_stops(tx: Transaction) -> set[str]:
        return {
            r["request_id"]
            for r in tx.all("requests")
            if r["submission"]["type"] == "stop" and r["receipt"]["state"] == "outcome_uncertain"
        } | {
            row[0]
            for row in tx.connection.execute(
                "SELECT id FROM records WHERE namespace='copilot.stops' "
                "AND json_extract(body, '$.phase')='outcome_uncertain'"
            )
        }

    @staticmethod
    def _unsettled_requests(tx: Transaction) -> list[dict[str, Any]]:
        return [
            r
            for r in tx.all("requests")
            if r["submission"]["type"] != "stop" and r["receipt"]["state"] in UNSETTLED_SEND
        ]

    def _acknowledge_recovered_send(
        self, tx: Transaction, request_id: str, message_id: str | None, evidence: dict[str, Any]
    ) -> None:
        self.state.request_state(tx, request_id, "acknowledged", native_message_id=message_id)
        intent = tx.connection.execute(
            "SELECT state FROM outbox WHERE id=?", (request_id,)
        ).fetchone()
        if intent and intent[0] in UNSETTLED_SEND:
            tx.settle_intent(request_id, "acknowledged", evidence)

    def _unrecorded_sends(
        self, tx: Transaction, session_id: str, recorded_turns: set[str]
    ) -> tuple[list[tuple[str, dict[str, Any]]], list[dict[str, Any]]]:
        def unrecorded(identity: str, send: dict[str, Any]) -> bool:
            return (
                identity not in recorded_turns
                and send.get("session_id") == session_id
                and send.get("state") in UNSETTLED_SEND
            )

        sends = [
            (r["request_id"], send)
            for r in self._unsettled_requests(tx)
            if (send := tx.get("copilot.sends", r["request_id"], required=False))
            and unrecorded(r["request_id"], send)
        ]
        continuations = [
            c for c in tx.all("copilot.continuation_sends") if unrecorded(c["operation_id"], c)
        ]
        return sends, continuations

    def _heal_unattempted_requests(self, tx: Transaction, recorded_turns: set[str] | None) -> None:
        """A pending host intent is retryable only with no contradictory native evidence.

        None denotes a project that never opened a native session, not unavailable history.
        """
        invocation_requests = {i.get("request_id") for i in tx.all("invocations")}
        for record in self._unsettled_requests(tx):
            request_id = record["request_id"]
            receipt = record["receipt"]
            if (
                receipt["state"] != "outcome_uncertain"
                or receipt.get("native_message_id") is not None
                or (recorded_turns is not None and request_id in recorded_turns)
                or tx.get("copilot.sends", request_id, required=False) is not None
                or tx.get("copilot.admitted_messages", request_id, required=False) is not None
                or request_id in invocation_requests
            ):
                continue
            intent = tx.connection.execute(
                "SELECT state FROM outbox WHERE id=?", (request_id,)
            ).fetchone()
            work_id = receipt.get("work_id")
            work = tx.get("work", work_id, required=False) if work_id else None
            if intent and intent[0] == "pending" and (work is None or work["state"] == "pending"):
                target = "held" if record["submission"]["type"] == "queue" else "accepted"
                self.state.request_state(tx, request_id, target)

    async def _reconcile_non_stop(
        self,
        project_id: str,
        session: Any,
        history: list[dict[str, Any]],
        prior_invocations: list[str],
        departed: dict[str, Any] | None,
        *,
        history_checked: bool,
    ) -> bool:
        """Return whether required native inactivity remains unproven."""
        store = self.services.registry.project_store(project_id)
        session_id = session.session_id
        recorded_turns = {
            e["data"]["clientTurnId"]
            for e in history
            if e["type"] == "user.message"
            and not e.get("data", {}).get("isAutopilotContinuation")
            and isinstance(e.get("data", {}).get("clientTurnId"), str)
        }
        with store.transaction() as tx:
            if self._uncertain_stops(tx):
                return False
            for record in self._unsettled_requests(tx):
                request_id = record["request_id"]
                send = tx.get("copilot.sends", request_id, required=False)
                if (
                    send
                    and send.get("state") == "acknowledged"
                    and isinstance(message_id := send.get("message_id"), str)
                    and message_id
                    and record["receipt"].get("native_message_id") in (None, message_id)
                ):
                    self._acknowledge_recovered_send(
                        tx, request_id, message_id, {"acknowledged_message_id": message_id}
                    )
            if history_checked:
                self._heal_unattempted_requests(tx, recorded_turns)

        if departed is not None and "session_id" not in departed:
            departed = {**departed, "session_id": session_id}
        recover_departed = cold_stop.process_departure_proven(departed, session_id)
        recover_sends = recover_departed and history_checked
        states = {"awaiting_resume"}
        prior = set(prior_invocations)
        with store.transaction(write=False) as tx:
            needs_inactivity = (
                recover_departed
                and any(
                    i.get("invocation_id") in prior
                    and i.get("session_id") == session_id
                    and i["state"] not in TERMINAL
                    for i in tx.all("invocations")
                )
                or recover_sends
                and any(self._unrecorded_sends(tx, session_id, recorded_turns))
                or self.completion_candidate(tx, session_id, states) is not None
            )
        if not needs_inactivity:
            return False
        if not hasattr(self.native, "inactive") or not await self.native.inactive(session):
            return True
        with store.transaction() as tx:
            if self._uncertain_stops(tx):
                return False
            if recover_departed and departed is not None:
                self.state.interrupt_departed_invocations(
                    tx, session_id, prior_invocations, departed
                )
            if recover_sends:
                sends, continuations = self._unrecorded_sends(tx, session_id, recorded_turns)
                abandonment = {
                    "state": "abandoned_on_departure",
                    "departed_process": departed,
                    "history_matches": 0,
                    "at": now(),
                }
                for continuation in continuations:
                    save(
                        tx,
                        "copilot.continuation_sends",
                        continuation["operation_id"],
                        {**continuation, **abandonment},
                    )
                for request_id, send in sends:
                    save(
                        tx,
                        "copilot.sends",
                        request_id,
                        {**send, **abandonment},
                    )
                    receipt = tx.require("requests", request_id)["receipt"]
                    if receipt["state"] == "dispatching":
                        self.state.request_state(
                            tx,
                            request_id,
                            "outcome_uncertain",
                            detail_code=receipt.get("detail_code") or "awaiting_resume",
                        )
                    intent = tx.connection.execute(
                        "SELECT state FROM outbox WHERE id=?", (request_id,)
                    ).fetchone()
                    if intent and intent[0] == "dispatching":
                        tx.settle_intent(request_id, "outcome_uncertain", abandonment)
            if candidate := self.completion_candidate(tx, session_id, states):
                self.complete_turn(tx, *candidate)
        return False

    async def _recover_departed_session(
        self,
        project_id: str,
        session: Any,
        history: list[dict[str, Any]],
        prior_invocations: list[str],
        pending: dict[str, Any],
        departed: dict[str, Any],
    ) -> str | None:
        raw_history = (
            [wire(e) for e in await session.get_raw_events()]
            if hasattr(session, "get_raw_events")
            else []
        )
        validated_targets: dict[str, str] = {}
        root = Path(self.services.registry.get(project_id)["path"])
        for event in raw_history:
            permission = event.get("data", {}).get("permissionRequest", {})
            if event["type"] != "permission.requested" or permission.get("kind") != "read":
                continue
            starts = [
                e
                for e in raw_history
                if e["type"] == "tool.execution_start"
                and e.get("data", {}).get("toolCallId") == permission.get("toolCallId")
            ]
            if len(starts) != 1 or starts[0]["data"].get("toolName") != "rg":
                continue
            try:
                targets, special = file_io(root, permission)
                args = starts[0]["data"].get("arguments", {})
                declared = {**permission, "path": args.get("paths")}
                declared.pop("resolvedPath", None)
                argument_targets, _ = file_io(root, declared)
                if (
                    not special
                    and targets == argument_targets
                    and len(targets) == 1
                    and not targets[0].is_dir()
                ):
                    validated_targets[event["id"]] = str(targets[0])
            except DomainError:
                pass
        checkpoint_head: dict[str, Any] = {"verified": False}
        for event in raw_history:
            request = event.get("data", {}).get("permissionRequest", {})
            if (
                event["type"] == "permission.requested"
                and request.get("kind") == "custom-tool"
                and request.get("toolName") == "checkpoint_sources"
            ):
                try:
                    self.custom_tool_arguments(project_id, request)
                    # Recovery evidence still requires a well-formed checkpoint request.
                    validate(TOOLS["checkpoint_sources"][2], request["args"])
                    from proscenium.sources.common import git

                    head = (
                        git(
                            Path(self.services.registry.get(project_id)["path"]),
                            "rev-parse",
                            "--verify",
                            "HEAD",
                            required=False,
                        )
                        .decode()
                        .strip()
                        or None
                    )
                    checkpoint_head = {"verified": True, "head": head}
                except DomainError:
                    pass
                break
        permission_fingerprints = {
            e["id"]: hashlib.sha256(canonical(e["data"]["permissionRequest"])).hexdigest()
            for e in history
            if e["type"] == "permission.requested"
        }
        with self.services.registry.project_store(project_id).transaction() as tx:
            current_send = any(not task.done() for task in self.sends.values()) or any(
                s.get("state") in {"dispatching", "outcome_uncertain"}
                for s in tx.all("copilot.sends") + tx.all("copilot.continuation_sends")
            )
            uncertain_stop_id = self._sole_uncertain_stop(tx)
            if uncertain_stop_id:
                _record_stop_origin(tx, uncertain_stop_id, departed)
            owner = self.callback_owners.get(project_id)
            if owner and not owner.retired:
                self.read_wait_recovery[project_id] = {
                    "session_id": session.session_id,
                    "departed_process": departed,
                    "callback_generation": owner.generation,
                    "activity_sequence": owner.activity_sequence,
                    "proofs": probe_read_wait(
                        self.state,
                        tx,
                        session.session_id,
                        raw_history,
                        {
                            "departed": departed,
                            "prior_invocations": prior_invocations,
                            "current_send": current_send,
                            "uncertain_stop_id": uncertain_stop_id,
                            "validated_targets": validated_targets,
                            "pending_empty": {
                                "items",
                                "steeringMessages",
                                "inFlightSteeringCount",
                            }
                            <= pending.keys()
                            and empty(pending),
                            "permission_fingerprints": permission_fingerprints,
                        },
                    ),
                }
            departed_context = {
                **departed,
                "invocation_ids": prior_invocations,
                "pending_empty": True,
                "current_send": current_send,
                "permission_fingerprints": permission_fingerprints,
            }
            self.state.observe_native_denials(tx, session.session_id, raw_history, departed_context)
            self.state.interrupt_uninvoked_checkpoint(
                tx,
                session.session_id,
                raw_history,
                {**departed_context, "checkpoint_head": checkpoint_head},
            )
            self.state.interrupt_departed_custom_tools(
                tx, session.session_id, raw_history, departed_context
            )
            self.state.interrupt_coordinators(
                tx,
                session.session_id,
                history,
                {**departed, "invocation_ids": prior_invocations},
            )
        return uncertain_stop_id

    async def reconcile_cold_stop(self, project_id: str, session: Any, stop_id: str) -> None:
        sid = session.session_id
        recovery = self.read_wait_recovery.get(project_id)
        owner = self.callback_owners.get(project_id)
        if (
            not recovery
            or not owner
            or recovery["session_id"] != sid
            or len(recovery["proofs"]) > 1
            or any(p.get("existing_stop_request_id") != stop_id for p in recovery["proofs"])
            or not hasattr(self.native, "cold_stop_snapshot")
            or getattr(self.native, "non_continuing_session_id", None) != session.session_id
        ):
            return
        epoch = self.services.ownership.epoch
        observation_id = key(epoch, stop_id)
        store = self.services.registry.project_store(project_id)
        with store.transaction() as tx:
            existing = tx.get("copilot.cold_stop_observations", observation_id, required=False)
            if existing and (
                existing.get("status") == "applied"
                or bool((existing.get("snapshot") or {}).get("rpc"))
            ):
                return  # Non-idempotent pause is never retried in this owner epoch.
            phase = tx.require("copilot.stops", stop_id)
            stop = tx.require("requests", stop_id)
            work = tx.require("work", phase["work_id"])
            outbox = tx.connection.execute(
                "SELECT state,evidence FROM outbox WHERE id=?", (stop_id,)
            ).fetchone()
            observation = {
                "id": observation_id,
                "epoch": epoch,
                "session_id": session.session_id,
                "departed_process": recovery["departed_process"],
                "stop_origin": tx.get("copilot.stop_origins", stop_id, required=False)
                or recovery["departed_process"],
                "callback_generation": owner.generation,
                "activity_sequence": recovery["activity_sequence"],
                "status": "collecting",
                "started_at": now(),
                "previous_stop_phase": phase,
                "previous_stop_receipt": stop["receipt"],
                "stop_payload": stop["submission"],
                "previous_work": work,
                "previous_outbox": dict(state=outbox[0], evidence=outbox[1]) if outbox else None,
            }
            observation["candidate_records"] = [
                {
                    "namespace": namespace,
                    "id": identity,
                    "sha256": hashlib.sha256(
                        canonical(tx.require(namespace, identity))
                    ).hexdigest(),
                }
                for proof in recovery["proofs"]
                for namespace, identity in (
                    ("invocations", proof["invocation_id"]),
                    ("decisions", proof["decision_id"]),
                    ("copilot.permissions", key(session.session_id, proof["native_id"])),
                )
            ]
            save(tx, "copilot.cold_stop_observations", observation_id, observation)

        def owned() -> bool:
            if (
                self.closing
                or self.services.registry.active_id() != project_id
                or self.services.ownership.epoch != epoch
                or owner.retired
                or owner.failure
                or self.callback_owners.get(project_id) is not owner
                or self.sessions.get(project_id) is not session
                or self.session_callback_owners.get(id(session)) is not owner
                or owner.generation != recovery["callback_generation"]
                or owner.activity_sequence != recovery["activity_sequence"]
                or any(not task.done() for task in self.sends.values())
                or getattr(self.native, "non_continuing_session_id", None) != sid
                or getattr(session, "session_id", None) != sid
                or not self.native.transport_alive()
            ):
                return False
            return True

        def stable() -> bool:
            if not owned():
                return False
            with store.transaction(write=False) as tx:
                allowed = {p["invocation_id"] for p in recovery["proofs"]}
                stop_origin = (
                    tx.get("copilot.stop_origins", stop_id, required=False)
                    or observation["departed_process"]
                )
                return (
                    self.state.control(tx)["fenced"]
                    and stop_origin == observation["stop_origin"]
                    and tx.require("copilot.stops", stop_id) == observation["previous_stop_phase"]
                    and tx.require("requests", stop_id)["receipt"]
                    == observation["previous_stop_receipt"]
                    and tx.require("work", work["work_id"]) == observation["previous_work"]
                    and all(
                        hashlib.sha256(canonical(tx.require(r["namespace"], r["id"]))).hexdigest()
                        == r["sha256"]
                        for r in observation["candidate_records"]
                    )
                    and {
                        i.get("invocation_id")
                        for i in tx.all("invocations")
                        if i["state"] not in TERMINAL
                    }
                    == allowed
                    and not any(
                        w["work_id"] != work["work_id"] and w["state"] not in TERMINAL | {"pending"}
                        for w in tx.all("work")
                    )
                    and not any(
                        not cold_stop.send_settled_before_stop(
                            s, stop_origin, session_id=observation["session_id"]
                        )
                        for s in tx.all("copilot.sends") + tx.all("copilot.continuation_sends")
                    )
                    and cold_stop.steer_requests_settled(tx, work, stop_origin)
                    and not any(d["state"] == "pending" for d in tx.all("decisions"))
                )

        try:
            cold_stop.require(stable(), "wrong_owner_or_live_work")
            snapshot = await asyncio.wait_for(self.native.cold_stop_snapshot(session, stable), 30)
            cold_stop.require(stable(), "callback_or_owner_changed")
            observation["snapshot"] = snapshot
            with store.transaction() as tx:
                cold_stop.require(owned(), "callback_or_owner_changed")
                cold_stop.apply(self.state, tx, stop_id, recovery["proofs"], observation)
                observation.update(status="applied", finished_at=now())
                save(tx, "copilot.cold_stop_observations", observation_id, observation)
                cold_stop.require(owned(), "callback_or_owner_changed")
            self.pause_owner[project_id] = stop_id
        except Exception as exc:
            observation.update(
                status="uncertain",
                finished_at=now(),
                error_type=type(exc).__qualname__,
                error_reason=exc.details.get("reason") if isinstance(exc, DomainError) else None,
                snapshot=getattr(self.native, "latest_cold_stop_snapshot", {}),
            )
            with store.transaction() as tx:
                save(tx, "copilot.cold_stop_observations", observation_id, observation)

    async def _reconcile_for_release(
        self, project_id: str, *, require_session: bool = False
    ) -> dict[str, Any]:
        with self.services.registry.project_store(project_id).transaction() as tx:
            association = tx.get("copilot.session", "native", required=False)
            attempted = any(
                tx.all(namespace)
                for namespace in (
                    "copilot.sends",
                    "copilot.admitted_messages",
                    "copilot.native",
                    "copilot.continuation_sends",
                    "invocations",
                )
            )
            if not association and not require_session:
                # Retained history is not evidence that a detached session needs resuming.
                detached = (
                    any(
                        r.get("body", {}).get("mode") == "reset_session"
                        and r["state"] == "completed"
                        for r in tx.all("copilot.resumes")
                    )
                    and self.services.registry.get(project_id)["native_session_id"] is None
                )
                if not attempted or detached:
                    if not self._uncertain_stops(tx):
                        self._heal_unattempted_requests(tx, recorded_turns=None)
                    return self._reconciliation_evidence(tx, pending_empty=True)
        return await self.reconcile(project_id)

    async def _release_owned_pause(self, project_id: str, operation_id: str) -> None:
        session = self.sessions.get(project_id)
        stop_id = self.pause_owner.get(project_id)
        if session is None or stop_id is None:
            return
        store = self.services.registry.project_store(project_id)
        with store.transaction() as tx:
            stop = tx.get("copilot.stops", stop_id, required=False)
            if not stop or stop["pause"] != "acknowledged" or stop["phase"] != "confirmed":
                return
            save(tx, "copilot.pause_release", operation_id, {"state": "dispatching"})
        await self.native.pause(session, False)
        self.pause_owner.pop(project_id, None)
        with store.transaction() as tx:
            save(tx, "copilot.pause_release", operation_id, {"state": "acknowledged"})
            stop = tx.require("copilot.stops", stop_id)
            save(tx, "copilot.stops", stop_id, {**stop, "pause": "released"})

    def _open_gate(
        self, tx: Transaction, project_id: str, *, queue_released: bool, clear_reason: bool = False
    ) -> None:
        control = self.state.control(tx)
        save(
            tx,
            "copilot.control",
            "gate",
            {
                **control,
                **({"reason": None} if clear_reason else {}),
                "fenced": False,
                "epoch": self.services.ownership.epoch,
                "reconciled_epoch": self.services.ownership.epoch,
                "activation_revision": self.services.registry.get(project_id)["state_revision"],
                "revision": control["revision"] + 1,
                "queue_released": queue_released,
            },
        )

    async def _close_recovery_session(self) -> None:
        try:
            if self.native:
                self.retire_open_callbacks()
                await self.native.close()
        finally:
            self.sessions.clear()
            self.pause_owner.clear()

    def _guard_session_reset(self, tx: Transaction) -> None:
        if not self.state.control(tx)["fenced"] and any(
            work["state"] in ACTIVE_WORK for work in tx.all("work")
        ):
            raise DomainError("project_busy", 409, RESET_BUSY)

    @staticmethod
    def _reset_target(tx: Transaction, registry_sid: str | None) -> str | None:
        association = tx.get("copilot.session", "native", required=False)
        session_id: str | None = association["session_id"] if association else registry_sid
        if registry_sid is not None and registry_sid != session_id:
            raise DomainError("source_conflict", 409, "Native session identity changed")
        return session_id

    def _has_live_runtime_activity(self, project_id: str) -> bool:
        return any(
            not task.done() and self.send_projects.get(identity) == project_id
            for identity, task in self.sends.items()
        ) or any(
            owner is not None and owner.project_id == project_id and owner.active_handlers > 0
            for owner in (
                self.callback_owners.get(project_id),
                *self.session_callback_owners.values(),
                *self.send_callback_owners.values(),
            )
        )

    async def _reset_session(self, project_id: str, operation_id: str) -> None:
        registry = self.services.registry
        store = self.services.registry.project_store(project_id)
        async with self.session_locks.setdefault(project_id, asyncio.Lock()):
            # Claim and persist the exact reset together. A process loss before
            # this commit leaves a pending operation, never an unowned claim.
            with self.services.activation_lock, store.transaction() as tx:
                operation = tx.require("copilot.resumes", operation_id)
                marker = tx.get("copilot.control", "reset_in_progress", required=False)
                pending = operation["state"] == "pending"
                recovering = (
                    operation["state"] in {"dispatching", "outcome_uncertain"}
                    and marker is not None
                    and marker["operation_id"] == operation_id
                )
                if not pending and not recovering:
                    return
                if marker is not None and marker["operation_id"] != operation_id:
                    raise DomainError("project_busy", 409, RESET_BUSY)
                if self._has_live_runtime_activity(project_id):
                    raise DomainError("project_busy", 409, RESET_BUSY)
                if marker is None:
                    self._guard_session_reset(tx)
                    registry_sid = registry.get(project_id)["native_session_id"]
                    old_session_id = self._reset_target(tx, registry_sid)
                    if (
                        "admitted_session_id" in operation
                        and old_session_id != operation["admitted_session_id"]
                    ):
                        raise DomainError("source_conflict", 409, "Native session identity changed")
                    at = now()
                    tx.put(
                        "copilot.control",
                        "reset_in_progress",
                        dict(
                            operation_id=operation_id,
                            retired_session_id=old_session_id,
                            started_at=at,
                        ),
                    )
                    if (
                        old_session_id is not None
                        and tx.get("copilot.retired_sessions", operation_id, required=False) is None
                    ):
                        tx.put(
                            "copilot.retired_sessions",
                            operation_id,
                            dict(
                                operation_id=operation_id,
                                retired_session_id=old_session_id,
                                retired_at=at,
                                reason="owner_reset_session",
                            ),
                        )
                else:
                    old_session_id = marker["retired_session_id"]
                if pending:
                    tx.claim_intent(operation_id)
                operation.update(state="dispatching", detail_code=None)
                save(tx, "copilot.resumes", operation_id, operation)
                self.services.gate.close(project_id)

            if self._has_live_runtime_activity(project_id):
                raise DomainError("project_busy", 409, RESET_BUSY)
            sends = [i for i in self.sends if self.send_projects.get(i) == project_id]
            for identity in sends:
                with suppress(Exception, asyncio.CancelledError):
                    self.sends[identity].result()
                del self.sends[identity]
                self.send_projects.pop(identity, None)
                self.send_callback_owners.pop(identity, None)

            # Unregister before disconnect: late callbacks must not fence the replacement.
            cached = self.sessions.pop(project_id, None)
            for owner in (
                self.callback_owners.pop(project_id, None),
                self.session_callback_owners.pop(id(cached), None) if cached is not None else None,
            ):
                if owner is not None:
                    owner.retired = owner.failure_handled = True
            self.read_wait_recovery.pop(project_id, None)
            self.pause_owner.pop(project_id, None)
            if cached is not None and hasattr(cached, "disconnect"):
                with suppress(Exception):
                    await cached.disconnect()

            with self.services.activation_lock:
                with store.transaction(write=False) as tx:
                    association = tx.get("copilot.session", "native", required=False)
                if (
                    association is not None
                    and association["session_id"] != old_session_id
                    or registry.get(project_id)["native_session_id"] not in (None, old_session_id)
                ):
                    raise DomainError("source_conflict", 409, "Native session identity changed")
                registry.clear_native_session(project_id, old_session_id)
                evidence = {"mode": "reset_session", "retired_session_id": old_session_id}
                with store.transaction() as tx:
                    if association is not None:
                        tx.connection.execute(
                            "DELETE FROM records WHERE namespace='copilot.session' AND id='native'"
                        )
                        tx.changed_namespaces.add("copilot.session")
                    tx.connection.execute(
                        "DELETE FROM records WHERE namespace='copilot.control' AND id='reset_in_progress'"
                    )
                    tx.changed_namespaces.add("copilot.control")
                    self._seal_reset_state(tx, operation_id, retired_session_id=old_session_id)
                    self._open_gate(tx, project_id, queue_released=True, clear_reason=True)
                    save(
                        tx,
                        "copilot.resumes",
                        operation_id,
                        dict(body=operation["body"], state="completed", detail_code=None),
                    )
                    tx.settle_intent(operation_id, "acknowledged", evidence)
                self.services.gate.resume(
                    project_id, reconciliation_evidence=canonical(evidence).decode()
                )
                self.notify()

    def _seal_reset_state(
        self, tx: Transaction, operation_id: str, *, retired_session_id: str | None
    ) -> None:
        actor = {"kind": "user", "id": "owner"}
        reset_evidence = {"reason": "owner_reset_session", "operation_id": operation_id}
        at = now()
        for work in tx.all("work"):
            if work["state"] in TERMINAL:
                continue
            identity = work["work_id"]
            revision = tx.revision("work", identity)
            # An owner detach seals local work, without claiming native Stop/Abort evidence.
            work.update(state="stopped", state_revision=work["state_revision"] + 1)
            tx.put("work", identity, work, expected_revision=revision, schema="WorkRecord")
            tx.emit(
                "work.state_changed",
                work,
                actor=actor,
                work_id=identity,
                request_id=work["originating_request_id"],
            )
        for invocation in tx.all("invocations"):
            if invocation["state"] not in {"completed", "failed", "cancelled"}:
                save(
                    tx,
                    "invocations",
                    invocation["invocation_id"],
                    {**invocation, "state": "cancelled", "updated_at": at},
                )
        for decision in tx.all("decisions"):
            if decision["state"] == "pending":
                decision.update(state="cancelled", resolved_by=actor)
                self.save_decision(tx, decision, actor=actor)

        for identity, encoded in tx.connection.execute(
            "SELECT id, body FROM records WHERE namespace='copilot.stops'"
        ).fetchall():
            stop = json.loads(encoded)
            if stop["phase"] != "confirmed" or stop.get("hold_released") is not True:
                save(
                    tx,
                    "copilot.stops",
                    identity,
                    {
                        **stop,
                        "phase": "confirmed",
                        "hold_released": True,
                        "reset_operation_id": operation_id,
                    },
                )

        for namespace in ("copilot.sends", "copilot.continuation_sends", "copilot.duplicates"):
            for identity, encoded in tx.connection.execute(
                "SELECT id, body FROM records WHERE namespace=?", (namespace,)
            ).fetchall():
                record = json.loads(encoded)
                if namespace == "copilot.duplicates":
                    if not record.get("reset_operation_id"):
                        save(
                            tx, namespace, identity, {**record, "reset_operation_id": operation_id}
                        )
                elif record["state"] in UNSETTLED_SEND:
                    if record.get("session_id") is None and retired_session_id is not None:
                        record["session_id"] = retired_session_id
                    save(
                        tx,
                        namespace,
                        identity,
                        {
                            **record,
                            "state": "abandoned_on_reset",
                            "abandoned_at": at,
                            "reset_operation_id": operation_id,
                        },
                    )

        if retired_session_id is not None:
            for identity, encoded in tx.connection.execute(
                "SELECT id, body FROM records WHERE namespace='copilot.pending_events' "
                "AND json_extract(body, '$.session_id')=?",
                (retired_session_id,),
            ).fetchall():
                event = json.loads(encoded)
                if not event["resolved"]:
                    save(
                        tx,
                        "copilot.pending_events",
                        identity,
                        {
                            **event,
                            "resolved": True,
                            "reset_operation_id": operation_id,
                        },
                    )

        held_request_ids = set()
        for request in tx.all("requests"):
            identity, receipt = request["request_id"], request["receipt"]
            if receipt["state"] == "held":
                held_request_ids.add(identity)
                if tx.get("work", receipt["work_id"], required=False) is not None:
                    # Delivery needs a reserved work ID. Do not bind a fresh turn to old work.
                    self.state.request_state(
                        tx, identity, "held", actor=actor, work_id="work-" + uuid4().hex
                    )
                continue
            if receipt["state"] not in TERMINAL:
                stop = request["submission"]["type"] == "stop"
                self.state.request_state(
                    tx,
                    identity,
                    "cancelled" if stop else "stopped",
                    actor=actor,
                    detail_code="session_reset",
                )

        for identity, kind, status in tx.connection.execute(
            "SELECT id, kind, state FROM outbox WHERE kind LIKE 'copilot.%' AND id<>? "
            "AND state IN ('pending', 'dispatching', 'outcome_uncertain')",
            (operation_id,),
        ).fetchall():
            if status == "pending":
                if kind == "copilot.send" and identity in held_request_ids:
                    continue
                tx.claim_intent(identity)
            if kind == "copilot.resume":
                resume = tx.get("copilot.resumes", identity, required=False)
                if resume and resume["state"] != "completed":
                    save(
                        tx,
                        "copilot.resumes",
                        identity,
                        {**resume, "state": "outcome_uncertain", "detail_code": "session_reset"},
                    )
            tx.settle_intent(identity, "failed", reset_evidence)

    def _record_resume_failure(self, store: Store, operation_id: str, failure: Exception) -> None:
        detail = failure.code if isinstance(failure, DomainError) else "provider_unavailable"
        committed = False
        try:
            with store.transaction() as tx:
                operation = tx.require("copilot.resumes", operation_id)
                if operation["state"] == "completed":
                    raise failure
                if operation["state"] == "pending":
                    tx.claim_intent(operation_id)
                operation.update(state="outcome_uncertain", detail_code=detail)
                save(tx, "copilot.resumes", operation_id, operation)
                body = operation["body"]
                if body["mode"] != "reset_session" or detail != "project_busy":
                    self.state.fence(tx, detail)
                if body["work_id"]:
                    work = tx.require("work", body["work_id"])
                    original = tx.require("requests", work["originating_request_id"])
                    if not original["receipt"].get("detail_code"):
                        self.state.request_state(
                            tx,
                            original["request_id"],
                            original["receipt"]["state"],
                            detail_code=detail,
                        )
                    continuation = tx.get(
                        "copilot.continuation_sends", operation_id, required=False
                    )
                    if continuation and continuation["state"] == "dispatching":
                        save(
                            tx,
                            "copilot.continuation_sends",
                            operation_id,
                            {
                                **continuation,
                                "state": "outcome_uncertain",
                            },
                        )
                        if work["state"] == "running":
                            self.state.work_state(tx, work["work_id"], "awaiting_resume")
                tx.settle_intent(operation_id, "outcome_uncertain", {"detail_code": detail})
                committed = True
        except DomainError as projection_error:
            # Projection can report the same identity dispute after the fence
            # and failed status are durable. Do not lose the delivery worker.
            if not committed or projection_error.code != "source_conflict":
                raise

    async def resume(self, project_id: str, operation_id: str) -> None:
        store = self.services.registry.project_store(project_id)
        with store.transaction(write=False) as tx:
            reset = tx.require("copilot.resumes", operation_id)["body"]["mode"] == "reset_session"
        if reset:
            try:
                await self._reset_session(project_id, operation_id)
            except Exception as exc:
                self._record_resume_failure(store, operation_id, exc)
            return
        with store.transaction() as tx:
            operation = tx.require("copilot.resumes", operation_id)
            if operation["state"] != "pending":
                return
            body = operation["body"]
            operation["state"] = "dispatching"
            save(tx, "copilot.resumes", operation_id, operation)
            tx.claim_intent(operation_id)
        try:
            evidence = await self._reconcile_for_release(
                project_id, require_session=body["mode"] == "continue_work"
            )
            if barrier := reconciliation_barrier(evidence):
                raise DomainError(barrier, 409)
            if body["mode"] != "reconcile_only":
                binding = None
                await self._release_owned_pause(project_id, operation_id)
                with store.transaction() as tx:
                    if body["mode"] == "release_held_queue" and any(
                        w["state"] not in TERMINAL | {"pending"} for w in tx.all("work")
                    ):
                        raise DomainError("project_busy", 409)
                    has_held = any(r["receipt"]["state"] == "held" for r in tx.all("requests"))
                    self._open_gate(
                        tx,
                        project_id,
                        queue_released=body["mode"] == "release_held_queue" or not has_held,
                    )
                    confirmed_stops = tx.connection.execute(
                        "SELECT id FROM records WHERE namespace='copilot.stops' "
                        "AND json_extract(body, '$.phase')='confirmed'"
                    ).fetchall()
                    for (stop_id,) in confirmed_stops:
                        stop = tx.require("copilot.stops", stop_id)
                        if stop.get("hold_released") is not True:
                            save(tx, "copilot.stops", stop_id, {**stop, "hold_released": True})
                    work = (
                        tx.require("work", body["work_id"])
                        if body["mode"] == "continue_work"
                        else None
                    )
                    if work is not None and work["state"] != "completed":
                        request_ids = [
                            work["originating_request_id"],
                            *work["directive_request_ids"],
                        ]
                        active_payload = next(
                            (
                                (req_id, saved)
                                for req_id in reversed(request_ids)
                                if tx.require("requests", req_id)["receipt"]["state"]
                                not in {"cancelled", "failed"}
                                and (saved := tx.get("copilot.payloads", req_id, required=False))
                                is not None
                            ),
                            None,
                        )
                        if active_payload is None:
                            raise DomainError("attribution_unavailable", 409)
                        context_request_id, _ = active_payload
                        self.state.work_state(
                            tx,
                            work["work_id"],
                            "running",
                            explicit_resume=True,
                            evidence="explicit owner Resume after native reconciliation",
                        )
                        self.state.request_state(
                            tx, work["originating_request_id"], "running", continuing=True
                        )
                        save(
                            tx,
                            "copilot.completion",
                            work["originating_request_id"],
                            {"candidate": False},
                        )
                        binding = {
                            "request_id": work["originating_request_id"],
                            "context_request_id": context_request_id,
                            "work_id": work["work_id"],
                            "delivery_id": operation_id,
                        }
                        tx.put("copilot.continuations", operation_id, binding)
                        save(
                            tx,
                            "copilot.last_delivery",
                            work["work_id"],
                            {"delivery_id": operation_id},
                        )
                        save(tx, "copilot.idle", work["native_session_id"], {"idle": False})
                self.services.gate.resume(
                    project_id, reconciliation_evidence=canonical(evidence).decode()
                )
                if binding is not None:
                    session = await self.session(project_id)
                    # Preserve the task and supply its original context if the native turn was not recorded.
                    with store.transaction() as tx:
                        context_request_id = binding["context_request_id"]
                        payload = tx.require("copilot.payloads", context_request_id)
                        snapshot = tx.require("contexts", payload["context_id"])
                        self.contexts.validate_references(tx, snapshot)
                        unrecorded_turn = (
                            hasattr(session, "get_events")
                            and tx.get(
                                "copilot.admitted_messages", context_request_id, required=False
                            )
                            is None
                        )
                        context_record = tx.require("requests", context_request_id)
                        continuation_prompt = CONTINUATION_TEXT
                        attachments = [
                            {
                                "type": "extension_context",
                                "extensionId": "proscenium",
                                "title": "Turn context",
                                "capturedAt": snapshot["captured_at"],
                                "payload": payload,
                            }
                        ]
                        if unrecorded_turn:
                            continuation_prompt += (
                                f"\n\nOriginal request:\n{context_record['submission']['text']}"
                            )
                            project = Path(self.services.registry.get(project_id)["path"])
                            attachments.extend(
                                {"type": "file", "path": str(project / f["path"])}
                                for f in payload.get("attached_files", [])
                            )
                        tx.put(
                            "copilot.continuation_sends",
                            operation_id,
                            {
                                "operation_id": operation_id,
                                "state": "dispatching",
                                "session_id": session.session_id,
                                "prompt": continuation_prompt,
                            },
                        )
                    message_id = await asyncio.wait_for(
                        session.send(
                            continuation_prompt,
                            mode="enqueue",
                            client_turn_id=operation_id,
                            attachments=attachments,
                        ),
                        30,
                    )
                    with store.transaction() as tx:
                        self.state.bind(tx, session.session_id, "message", message_id, binding)
                        save(
                            tx,
                            "copilot.continuation_sends",
                            operation_id,
                            {
                                "operation_id": operation_id,
                                "state": "acknowledged",
                                "session_id": session.session_id,
                                "message_id": message_id,
                                "prompt": continuation_prompt,
                            },
                        )
            with store.transaction() as tx:
                operation["state"] = "completed"
                save(tx, "copilot.resumes", operation_id, operation)
                tx.settle_intent(operation_id, "acknowledged", evidence)
        except Exception as exc:
            self._record_resume_failure(store, operation_id, exc)
            await self._close_recovery_session()
        self.notify()

    def save_decision(
        self, tx: Any, decision: dict[str, Any], *, actor: dict[str, str] = SYSTEM
    ) -> None:
        revision = tx.revision("decisions", decision["decision_id"])
        decision["state_revision"] = revision + 1
        tx.put(
            "decisions",
            decision["decision_id"],
            decision,
            expected_revision=revision,
            schema="Decision",
        )
        tx.emit("decision.resolved", decision, actor=actor, work_id=decision["work_id"])

    async def decision(
        self,
        project_id: str,
        session_id: str,
        native_id: str,
        binding: dict[str, Any],
        kind: str,
        prompt: str,
        options: list[str],
    ) -> dict[str, Any] | None:
        decision_id = "decision-" + key(session_id, native_id)
        store = self.services.registry.project_store(project_id)
        fingerprint = hashlib.sha256(
            canonical(
                {
                    "kind": kind,
                    "prompt": prompt,
                    "options": options,
                    "native_id": native_id,
                    "binding": binding,
                }
            )
        ).hexdigest()
        with store.transaction() as tx:
            old = tx.get("decisions", decision_id, required=False)
            if self.state.control(tx)["fenced"]:
                return None
            if old:
                if old["fingerprint"] != fingerprint or old["delivery_state"] != "not_sent":
                    self.state.fence(tx, "outcome_uncertain")
                    return None
            else:
                decision = dict(
                    schema_version="1.0",
                    decision_id=decision_id,
                    project_id=project_id,
                    work_id=binding["work_id"],
                    kind=kind,
                    state="pending",
                    state_revision=0,
                    fingerprint=fingerprint,
                    prompt=prompt,
                    options=options,
                    invocation_id=binding.get("invocation_id"),
                    native_decision_id=native_id,
                    response=None,
                    resolved_by=None,
                    delivery_state="not_sent",
                )
                tx.put("decisions", decision_id, decision, schema="Decision")
                tx.emit(
                    "decision.requested",
                    decision,
                    actor=SYSTEM,
                    work_id=binding["work_id"],
                    request_id=binding["request_id"],
                )
                self.state.work_state(tx, binding["work_id"], "awaiting_user")
        while not self.closing:
            with store.transaction() as tx:
                decision = tx.require("decisions", decision_id)
                if kind == "permission" and self.state.control(tx)["fenced"]:
                    return None
                if decision["state"] != "pending":
                    if decision["state"] not in {"answered", "declined"}:
                        return None
                    if decision["delivery_state"] != "pending":
                        self.state.fence(tx, "outcome_uncertain")
                        return None
                    # Callback reply has no delivery acknowledgement. Do not claim acknowledged.
                    decision["delivery_state"] = "outcome_uncertain"
                    self.save_decision(tx, decision)
                    return decision["response"]
            await asyncio.sleep(0.05)
        return None

    def custom_tool_arguments(self, project_id: str, request: dict[str, Any]) -> bool:
        """Check project scope for known host tools, leaving schema validation to the handler."""
        name, arguments = request.get("toolName"), request.get("args")
        if not isinstance(name, str) or not isinstance(arguments, dict):
            raise DomainError("invalid_request")
        if name in TOOLS or name in READ_TOOLS or name in DISCOVERY_READS or name in WORKFLOW_TOOLS:
            if "project_id" in arguments and arguments["project_id"] != project_id:
                raise DomainError("scope_denied", 403)
            document = arguments.get("document")
            if (
                name == "validate_authored_document"
                and isinstance(document, dict)
                and "project_id" in document
                and document["project_id"] != project_id
            ):
                raise DomainError("scope_denied", 403)
            return True
        return False

    async def permission(self, project_id: str, request: dict[str, Any], invocation: Any) -> Any:
        try:
            self.services.gate.require(project_id)
        except DomainError:
            return PermissionDecisionReject()
        sid = invocation.get("session_id")
        tool_id = request.get("toolCallId")
        try:
            fingerprint = hashlib.sha256(canonical(request)).hexdigest()
        except ValueError:
            return PermissionDecisionReject()
        claim_id = uuid4().hex
        needs_invocation = request.get("kind") in {"custom-tool", "read", "write"}
        claimed = False
        stage_id = ""
        binding: dict[str, Any] | None = None
        for attempt in range(41):
            if attempt > 0:
                if self.closing:
                    return PermissionDecisionReject()
                try:
                    self.services.gate.require(project_id)
                except DomainError:
                    return PermissionDecisionReject()
                await asyncio.sleep(0.05)
            with self.services.registry.project_store(project_id).transaction() as tx:
                fenced = self.state.control(tx)["fenced"]
                binding = self.state.binding(tx, str(sid), "tool", tool_id)
                matches = [
                    s
                    for s in tx.all("copilot.permissions")
                    if s.get("session_id") == sid
                    and s.get("tool_call_id") == tool_id
                    and s.get("fingerprint") == fingerprint
                    and s.get("phase") != "completed"
                    and not self.state.native_denied_stage(tx, s)
                    and not self.state.interrupted_custom_stage(tx, s)
                    and not retired_read_stage(tx, s)
                ]
                work_ok = bool(
                    binding
                    and tx.require("work", binding["work_id"])["state"]
                    in {"running", "awaiting_user"}
                )
                inv_id = key(str(sid), "tool", str(tool_id))
                inv_ready = not needs_invocation or (
                    tx.get("invocations", inv_id, required=False) is not None
                )
                ready = bool(
                    not fenced
                    and binding
                    and work_ok
                    and len(matches) == 1
                    and matches[0].get("phase") == "pending"
                    and all(matches[0].get(k) == v for k, v in binding.items())
                    and inv_ready
                )
                if ready:
                    assert binding is not None
                    binding = {**binding, "invocation_id": inv_id}
                    stage = matches[0]
                    native_id = stage["native_id"]
                    stage_id = key(str(sid), native_id)
                    stage = {**stage, "phase": "claimed", "claim_id": claim_id, "claimed_at": now()}
                    save(tx, "copilot.permissions", stage_id, stage)
                    save(
                        tx,
                        "copilot.permission_callbacks",
                        claim_id,
                        {
                            **stage,
                            "state": "claimed",
                            "authority": None,
                        },
                    )
                    claimed = True
                    break
                definite_conflict = (
                    fenced
                    or not sid
                    or not tool_id
                    or (binding is not None and not work_ok)
                    or len(matches) > 1
                    or (
                        len(matches) == 1
                        and (
                            matches[0].get("phase") != "pending"
                            or (
                                binding is not None
                                and any(matches[0].get(k) != v for k, v in binding.items())
                            )
                        )
                    )
                )
                if definite_conflict or attempt == 40:
                    save(
                        tx,
                        "copilot.permission_callbacks",
                        claim_id,
                        {
                            "session_id": sid,
                            "tool_call_id": tool_id,
                            "fingerprint": fingerprint,
                            "state": "rejected_correlation",
                            "authority": "host",
                        },
                    )
                    self.state.fence(tx, "attribution_unavailable")
                    return PermissionDecisionReject()
        if not claimed or binding is None:
            return PermissionDecisionReject()

        def reply(approve: bool, authority: str, denial_reason: str | None = None) -> Any:
            # Commit the exact claim/result before handing control back to the SDK.
            # Completion, not callback return, acknowledges native delivery.
            with self.services.registry.project_store(project_id).transaction() as tx:
                current = tx.require("copilot.permissions", stage_id)
                if (
                    current.get("claim_id") != claim_id
                    or current["phase"] != "claimed"
                    or self.state.control(tx)["fenced"]
                ):
                    approve, authority = False, "host"
                    denial_reason = (
                        "Execution is paused or the original invocation is no longer current."
                    )
                prepared = {
                    **current,
                    "phase": "reply_prepared",
                    "authority": authority,
                    "reply": "approve" if approve else "reject",
                    "reply_prepared_at": now(),
                    "delivery_state": "outcome_uncertain",
                    "denial_reason": denial_reason if not approve else None,
                }
                save(tx, "copilot.permissions", stage_id, prepared)
                save(
                    tx,
                    "copilot.permission_callbacks",
                    claim_id,
                    {**prepared, "state": "reply_prepared"},
                )
            return PermissionDecisionApproveOnce() if approve else PermissionDecisionReject()

        known_custom = False
        if request.get("kind") == "custom-tool":
            try:
                known_custom = self.custom_tool_arguments(project_id, request)
                if known_custom:
                    with self.services.registry.project_store(project_id).transaction(
                        write=False
                    ) as tx:
                        original = tx.require("invocations", binding["invocation_id"])
                        work = tx.require("work", original["work_id"])
                        if (
                            original.get("name") != request.get("toolName")
                            or original.get("native_id") != tool_id
                            or original.get("session_id") != sid
                            or original.get("owner_epoch") != self.services.ownership.epoch
                            or original.get("state") not in {"admitted", "running"}
                            or work["native_session_id"] != sid
                            or any(
                                original.get(k) != binding.get(k)
                                for k in ("work_id", "request_id", "delivery_id")
                            )
                            or original.get("arguments_sha256")
                            != hashlib.sha256(canonical(request["args"])).hexdigest()
                        ):
                            raise DomainError("attribution_unavailable", 409)
            except (DomainError, ValueError):
                return reply(False, "host")
            if known_custom:
                # This grants entry only. The handler retains path/source/job/budget/caller guards.
                return reply(True, "automatic_policy")

        is_io = request.get("kind") in {"read", "write"}
        if is_io:
            try:
                _, special_approval = file_io(
                    Path(self.services.registry.get(project_id)["path"]), request
                )
                with self.services.registry.project_store(project_id).transaction(
                    write=False
                ) as tx:
                    original = tx.require("invocations", binding["invocation_id"])
                    work = tx.require("work", original["work_id"])
                    record = tx.require("requests", binding["request_id"])
                    if (
                        original.get("session_id") != sid
                        or original.get("native_id") != tool_id
                        or original.get("owner_epoch") != self.services.ownership.epoch
                        or original.get("state") not in {"admitted", "running"}
                        or work["native_session_id"] != sid
                        or record["receipt"]["work_id"] != work["work_id"]
                        or any(
                            original.get(k) != binding.get(k)
                            for k in ("work_id", "request_id", "delivery_id")
                        )
                    ):
                        raise DomainError("attribution_unavailable", 409)
            except DomainError as error:
                reason = (
                    "The requested path is outside the allowed project files or inside protected runtime storage."
                    if error.code == "scope_denied"
                    else "The file permission request could not be validated against the current work."
                )
                return reply(False, "automatic_policy", reason)
            if not special_approval:
                return reply(True, "automatic_policy")

        if request.get("kind") == "shell" and (
            not isinstance(request.get("fullCommandText"), str)
            or not request["fullCommandText"].strip()
        ):
            return reply(False, "host")

        shell_commands = []
        if request.get("kind") == "shell":
            shell_commands.append(request["fullCommandText"])
            segments = request.get("commandSegments")
            if isinstance(segments, list):
                shell_commands.extend(
                    segment["fullCommandText"]
                    for segment in segments
                    if isinstance(segment, dict) and isinstance(segment.get("fullCommandText"), str)
                )

        text = canonical(request).decode()
        # This is the owner's pragmatic tool policy, not an OS/network sandbox. Shell remains enabled.
        denied = (
            None
            if is_io
            else re.search(
                r"(?i)(\.env(?:\W|$)|\.ssh|credentials|credential[_ -]?store|github_token|/etc/shadow)",
                text,
            )
        )
        consequential = (
            is_io
            or (request.get("kind") == "mcp" and request.get("toolName") in CHARGEABLE_MCP_TOOLS)
            or any(is_consequential_shell(command) for command in shell_commands)
            or (request.get("kind") in {"url", "mcp"} and re.search(r"(?i)\bpurchase\b", text))
        )
        if denied:
            return reply(
                False,
                "automatic_policy",
                "The request matched a protected credential or environment-file rule. Review its paths and filters before continuing.",
            )
        if not consequential and request.get("kind") in {
            "shell",
            "mcp",
            "url",
        }:
            return reply(True, "automatic_policy")
        answer = await self.decision(
            project_id,
            str(sid),
            native_id,
            binding,
            "permission",
            text,
            ["approve_once", "decline"],
        )
        return reply(
            bool(answer and answer["action"] == "approve_once"), "owner" if answer else "host"
        )

    async def user_input(self, project_id: str, request: dict[str, Any], invocation: Any) -> Any:
        sid, native_id = invocation.get("session_id"), request.get("requestId")
        binding: dict[str, Any] | None = None
        for attempt in range(41):
            if attempt > 0:
                if self.closing:
                    raise DomainError("stale_decision", 409)
                await asyncio.sleep(0.05)
            with self.services.registry.project_store(project_id).transaction() as tx:
                if self.state.control(tx)["fenced"]:
                    break
                binding = self.state.binding(tx, str(sid), "decision", native_id)
                if binding and binding.get("invocation_id"):
                    break
                if not sid or not native_id or attempt == 40:
                    self.state.fence(tx, "attribution_unavailable")
                    break
        if not binding or not binding.get("invocation_id"):
            self.notify()
            raise DomainError("attribution_unavailable", 409)
        answer = await self.decision(
            project_id,
            str(sid),
            str(native_id),
            binding,
            "user_input",
            request.get("question", "Owner input required"),
            request.get("choices", []),
        )
        return {
            "answer": answer.get("answer", "Declined") if answer else "Cancelled by owner control",
            "wasFreeform": True,
        }


def install(
    services: Services,
    *,
    native: Any = None,
    policy_resolver: Callable[[str], dict[str, Any]] | None = None,
) -> Copilot:
    if services.runtime is not None or "contexts" in services.extensions:
        raise ValueError("Copilot/context services are already installed")
    runtime = Copilot(services, native=native, policy_resolver=policy_resolver)
    services.runtime = runtime
    services.extensions.update(contexts=runtime.contexts, copilot=runtime, execution=runtime)
    return runtime
