"""One durable Grip turn at a time. Native callbacks never own the session journal."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import socket
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from copilot.generated.rpc import (
    AbortRequest,
    InterruptMainTurnRequest,
    PermissionDecisionApproveOnce,
    PermissionDecisionReject,
    QueueSetDrainPausedRequest,
)
from copilot.tools import ToolHandler, ToolInvocation, ToolResult

from proscenium.api.errors import DomainError
from proscenium.auth import Caller
from proscenium.configuration import APP_ROOT
from proscenium.contracts import canonical, validate, validate_stored_page
from proscenium.copilot.activity import shell_exit_code
from proscenium.copilot.cold_stop import external_empty, queue_empty, tasks_inactive
from proscenium.copilot.native import Native
from proscenium.copilot.service import wire
from proscenium.copilot.web_search import search_web
from proscenium.db.store import Transaction, now
from proscenium.services import Services

from . import files, tools
from .policy import (
    MUTATION_TOOLS,
    NATIVE_TOOLS,
    TASK_COMPLETE_TOOL,
    USER_INPUT_TOOL,
    PolicyResult,
    PolicyViolation,
    Scope,
    classify,
    credential_text,
    deny,
    sanitise_text,
    stream_sensitive_line,
)
from .store import HOST, NATIVE, SIGNAL, GripStore

log = logging.getLogger(__name__)
RUNNING = {"running", "awaiting_user"}
TERMINAL = {"completed", "failed", "stopped", "outcome_uncertain"}
INITIAL = dict(
    session_revision=0,
    session_start_sequence=0,
    native_session_id=None,
    active_work_id=None,
    fence_reason=None,
)


def _owner(caller: Caller) -> dict[str, str]:
    if caller.channel != "owner":
        raise DomainError("scope_denied", 403)
    return {"kind": "user", "id": caller.subject_id}


def _hash(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def _save(
    tx: Transaction, namespace: str, identity: str, body: dict[str, Any], schema: str | None = None
) -> None:
    revision = (
        tx.revision(namespace, identity)
        if tx.get(namespace, identity, required=False) is not None
        else None
    )
    if "state_revision" in body:
        body["state_revision"] = 0 if revision is None else revision + 1
    tx.put(namespace, identity, body, expected_revision=revision, schema=schema)


def _receipt(body: dict[str, Any], identity: str, state: str, revision: int) -> dict[str, Any]:
    result = dict(
        schema_version="1.0",
        operation_id=body["operation_id"],
        resource_id=identity,
        state=state,
        state_revision=revision,
        replayed=False,
    )
    validate("CommandReceipt", result)
    return result


@dataclass
class AssistantText:
    raw: str = ""
    emitted: int = 0
    scanned: int = 0
    held: bool = False  # Once a secret can span lines, sanitise the entire suffix at completion.
    truncated: bool = False

    def append(self, text: str) -> str:
        if self.truncated or len(self.raw) + len(text) > 1024 * 1024:
            self.truncated = True
            return ""
        self.raw += text
        if self.held:
            return ""
        # Use the same header classifier as the final redactor. YAML tags and
        # anchors, pending JSON values, PEM and Bearer can all cross lines.
        frontier = max(0, len(self.raw) - 160)
        cut = self.raw.rfind("\n", self.scanned, frontier) + 1
        self.scanned = frontier
        if cut <= self.emitted:
            return ""
        start = self.emitted
        for line in self.raw[start:cut].split("\n")[:-1]:
            if stream_sensitive_line(line):
                self.held = True
                break
            self.emitted += len(line) + 1
        return sanitise_text(self.raw[start : self.emitted])

    def finish(self, text: str | None) -> tuple[str, str]:
        if self.truncated or (text is not None and len(text) > 1024 * 1024):
            message = "[response exceeded Grip output limit]"
            return message, self.raw[: self.emitted] + message
        if text is not None and not text.startswith(self.raw) and stream_sensitive_line(self.raw):
            # A divergent completion may be only a continuation, without its
            # credential opener. Prefer the accumulated, attributable version.
            text = None
        final = self.raw if text is None else text
        prefix = self.raw[: self.emitted]
        if final.startswith(prefix):
            suffix = sanitise_text(final[self.emitted :])
            return suffix, prefix + suffix
        # A divergent but non-sensitive completion can replace previous text,
        # but cannot safely be appended to it as a delta.
        return "", sanitise_text(final)


@dataclass
class Turn:
    work_id: str
    request_id: str
    session: Any = None
    terminal: asyncio.Future[str] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    sent: asyncio.Event = field(default_factory=asyncio.Event)
    settled: asyncio.Event = field(default_factory=asyncio.Event)
    submitting: bool = False
    stop_requested: bool = False
    current_turn_active: tuple[str, str, str] | None = None
    pre_tool_arguments: dict[str, dict[str, Any]] = field(default_factory=dict)
    effects_uncertain: bool = False
    native_effects: set[str] = field(default_factory=set)
    permission_outcomes: dict[str, tuple[bool, str, str]] = field(default_factory=dict)
    pending_permissions: set[str] = field(default_factory=set)
    completed_calls: set[str] = field(default_factory=set)
    tool_events: dict[str, tuple[str, Any]] = field(default_factory=dict)
    host_handlers: set[asyncio.Task[Any]] = field(default_factory=set)
    decisions: dict[str, asyncio.Future[dict[str, Any] | None]] = field(default_factory=dict)
    assistant_text: dict[str, AssistantText] = field(default_factory=dict)
    assistant_events: set[str] = field(default_factory=set)
    assistant_completed: set[str] = field(default_factory=set)


class GripService:
    def __init__(self, services: Services, *, native: Any = None):
        self.services = services
        self.store = GripStore(
            services.settings.data_directory / "grip.sqlite3",
            lambda: services.event_signals.notify(SIGNAL),
        )
        self.native = native
        self.turn: Turn | None = None
        self.worker: asyncio.Task[None] | None = None
        self.stop_worker: asyncio.Task[None] | None = None
        self.closing = False

    @staticmethod
    def _state(tx: Transaction) -> dict[str, Any]:
        return tx.get("session", "grip", required=False) or INITIAL.copy()

    def _active(self, tx: Transaction) -> dict[str, Any] | None:
        identity = self._state(tx)["active_work_id"]
        return tx.require("work", identity) if identity else None

    def _work(
        self,
        tx: Transaction,
        identity: str,
        state: str,
        *,
        actor: dict[str, str] = HOST,
        **updates: Any,
    ) -> dict[str, Any]:
        work = tx.require("work", identity)
        work.update(state=state, **updates)
        _save(tx, "work", identity, work, "GripWorkRecord")
        self.store.emit(tx, "work.state_changed", work, work=work, actor=actor)
        return work

    def _request(
        self,
        tx: Transaction,
        work: dict[str, Any],
        state: str,
        *,
        detail_code: str | None = None,
        **updates: Any,
    ) -> None:
        identity = work["originating_request_id"]
        record = tx.require("requests", identity)
        receipt = record["receipt"]
        receipt.update(
            state=state,
            state_revision=receipt["state_revision"] + 1,
            detail_code=detail_code,
            **updates,
        )
        _save(tx, "requests", identity, record, "GripRequestRecord")
        self.store.emit(tx, "request.state_changed", record, work=work)

    def _decide(
        self,
        tx: Transaction,
        decision: dict[str, Any],
        state: str,
        actor: dict[str, str],
        response: dict[str, Any] | None = None,
    ) -> None:
        decision.update(state=state, resolved_by=actor, response=response)
        _save(tx, "decisions", decision["decision_id"], decision, "GripDecision")
        self.store.emit(
            tx,
            "decision.resolved",
            decision,
            work=tx.require("work", decision["work_id"]),
            actor=actor,
        )

    def _cancel_decisions(
        self, tx: Transaction, work_id: str, actor: dict[str, str], *, expired: bool = False
    ) -> None:
        for decision in self._pending(tx):
            if decision["work_id"] == work_id:
                self._decide(tx, decision, "expired" if expired else "cancelled", actor)

    @staticmethod
    def _pending(tx: Transaction) -> list[dict[str, Any]]:
        return [r for r in tx.all("decisions") if r["state"] == "pending"]

    def _finish(self, tx: Transaction, work_id: str, state: str, detail: str | None = None) -> None:
        work = tx.require("work", work_id)
        if work["state"] in TERMINAL:
            return
        if self.store.mutation_pending(tx, work_id):
            state, detail = "outcome_uncertain", "mutation_outcome_uncertain"
        self._cancel_decisions(tx, work_id, HOST, expired=state == "outcome_uncertain")
        work = self._work(tx, work_id, state)
        self._request(tx, work, "cancelled" if state == "stopped" else state, detail_code=detail)
        control = self._state(tx)
        if state == "outcome_uncertain":
            if not control["fence_reason"]:
                control["session_revision"] += 1
            control["fence_reason"] = detail or "outcome_uncertain"
        else:
            control["active_work_id"] = None
        _save(tx, "session", "grip", control)

    async def start(self) -> None:
        self.closing = False
        await asyncio.to_thread(self._recover, "backend_restarted")

    def _recover(self, reason: str) -> None:
        with self.store.transaction() as tx:
            work = self._active(tx)
            if work and work["state"] not in TERMINAL:
                record = tx.require("requests", work["originating_request_id"])
                pre_dispatch = record["receipt"]["state"] == "accepted" and work["state"] in {
                    "pending",
                    "stop_requested",
                }
                self._finish(
                    tx,
                    work["work_id"],
                    "stopped" if pre_dispatch else "outcome_uncertain",
                    reason,
                )

    async def close(self) -> None:
        self.closing = True
        if self.turn:
            self._cancel_waits(self.turn)
        if self.stop_worker and not self.stop_worker.done():
            self.stop_worker.cancel()
            await asyncio.gather(self.stop_worker, return_exceptions=True)
        if self.worker and not self.worker.done():
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        await asyncio.to_thread(self._recover, "backend_shutdown")

    def shared_transport_closing(self) -> None:
        # Creative recovery may need to reap a broken shared SDK process. The
        # Grip conversation does not borrow its creative settlement evidence.
        turn = self.turn
        if turn is not None and not turn.terminal.done():
            turn.terminal.set_result("error")
            self._cancel_waits(turn)

    def snapshot(self) -> dict[str, Any]:
        with self.store.transaction(write=False) as tx:
            control, work = self._state(tx), self._active(tx)
            model = work["model_id"] if work else None
            if model is None:
                try:
                    _, model = self.services.resolve_grip_model()
                except DomainError as exc:
                    if exc.code != "capability_unavailable":
                        raise
            snapshot = dict(
                schema_version="1.0",
                event_sequence=tx.watermark(),
                session_start_sequence=control["session_start_sequence"],
                session_revision=control["session_revision"],
                native_session_id=control["native_session_id"],
                effective_model_id=model,
                active_work=work,
                pending_decisions=self._pending(tx),
                fenced=control["fence_reason"] is not None,
                fence_reason=control["fence_reason"],
            )
        validate("GripSnapshot", snapshot)
        return snapshot

    def submit(self, caller: Caller, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        actor = _owner(caller)
        validate("GripRequestSubmit", body)
        identity = body["request_id"]
        with self.store.transaction() as tx:
            previous = tx.get("requests", identity, required=False)
            if previous is not None:
                if previous["submission"] != body:
                    raise DomainError("idempotency_conflict", 409)
                return {**previous["receipt"], "replayed": True}, True
            control = self._state(tx)
            if self.closing or control["fence_reason"]:
                raise DomainError(
                    "outcome_uncertain",
                    409,
                    "Grip is fenced. Reconcile native effects before starting more work.",
                )
            if control["active_work_id"]:
                raise DomainError("work_active", 409)
            if not body["text"].strip() or credential_text(body["text"]):
                raise DomainError(
                    "invalid_request",
                    422,
                    "Supply a non-empty Grip request without credential values or requests for their disclosure.",
                )
            profile, model = self.services.resolve_grip_model(body.get("profile_id"))
            work_id = "grip-work-" + uuid4().hex
            receipt = dict(
                schema_version="1.0",
                request_id=identity,
                state="accepted",
                work_id=work_id,
                native_message_id=None,
                state_revision=0,
                replayed=False,
                detail_code=None,
            )
            record = dict(
                schema_version="1.0",
                request_id=identity,
                submission=body,
                receipt=receipt,
                accepted_at=now(),
                effective_profile_id=profile,
                effective_model_id=model,
            )
            work = dict(
                schema_version="1.0",
                work_id=work_id,
                originating_request_id=identity,
                state="pending",
                state_revision=0,
                native_session_id=control["native_session_id"],
                model_id=model,
            )
            _save(tx, "requests", identity, record, "GripRequestRecord")
            _save(tx, "work", work_id, work, "GripWorkRecord")
            _save(tx, "session", "grip", {**control, "active_work_id": work_id})
            self.store.emit(tx, "request.accepted", record, work=work, actor=actor)
            self.store.emit(tx, "work.state_changed", work, work=work)
        turn = Turn(work_id, identity)
        self.turn = turn
        self.worker = asyncio.create_task(self._run(turn), name="proscenium-grip-turn")
        return receipt, False

    def list_requests(self, cursor: str | None, limit: int) -> dict[str, Any]:
        with self.store.transaction(write=False) as tx:
            page = self.services.cursors.stored_page(
                "grip:request:accepted",
                tx.all_raw("requests"),
                lambda r: f"{r['accepted_at']}:{r['request_id']}",
                "GripRequestRecord",
                cursor=cursor,
                limit=limit,
            )
        return validate_stored_page("GripRequestPage", page)

    def replay_events(self, after: int, limit: int) -> dict[str, Any]:
        return self.store.replay(after, limit)

    def stop(self, caller: Caller, body: dict[str, Any]) -> dict[str, Any]:
        actor = _owner(caller)
        validate("GripStopCommand", body)
        identity = body["target_work_id"]
        with self.store.transaction() as tx:

            def effect() -> dict[str, Any]:
                work = self._active(tx)
                if (
                    not work
                    or work["work_id"] != identity
                    or work["state"] not in RUNNING | {"pending", "stop_requested"}
                ):
                    raise DomainError("work_not_active", 409)
                if work["state"] != "stop_requested":
                    work = self._work(tx, identity, "stop_requested", actor=actor)
                    self._cancel_decisions(tx, identity, actor)
                return _receipt(body, identity, "stop_requested", work["state_revision"])

            result, replayed = tx.operation("stop", body["operation_id"], body, effect)
        turn = self.turn
        if not replayed and turn and turn.work_id == identity and not turn.stop_requested:
            turn.stop_requested = True
            self._cancel_waits(turn)
            self.stop_worker = asyncio.create_task(self._abort(turn), name="proscenium-grip-stop")
        return {**result, "replayed": replayed}

    def reset(self, caller: Caller, body: dict[str, Any]) -> dict[str, Any]:
        actor = _owner(caller)
        validate("GripResetCommand", body)
        with self.store.transaction() as tx:

            def effect() -> dict[str, Any]:
                control = self._state(tx)
                revision = control["session_revision"]
                if body["expected_revision"] != revision:
                    raise DomainError("revision_conflict", 409, current_revision=revision)
                work = self._active(tx)
                if self.turn is not None or (
                    work and work["state"] in RUNNING | {"pending", "stop_requested"}
                ):
                    raise DomainError("work_active", 409, "Grip still has active work.")
                revision += 1
                for decision in self._pending(tx):
                    self._decide(tx, decision, "expired", actor)
                sequence = self.store.emit(
                    tx, "session.reset", {"session_revision": revision}, actor=actor
                )
                self.store.clear_mutations_on_reset(tx, sequence)
                _save(
                    tx,
                    "session",
                    "grip",
                    INITIAL | dict(session_revision=revision, session_start_sequence=sequence),
                )
                return _receipt(body, "grip", "completed", revision)

            result, replayed = tx.operation("reset", body["operation_id"], body, effect)
        return {**result, "replayed": replayed}

    def answer_decision(
        self, caller: Caller, decision_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        actor = _owner(caller)
        validate("GripDecisionAnswer", body)
        if body["decision_id"] != decision_id:
            raise DomainError("invalid_request", 422)
        with self.store.transaction() as tx:

            def effect() -> dict[str, Any]:
                decision = tx.require("decisions", decision_id)
                if decision["state_revision"] != body["expected_revision"]:
                    raise DomainError(
                        "revision_conflict", 409, current_revision=decision["state_revision"]
                    )
                if decision["state"] != "pending" or decision["fingerprint"] != body["fingerprint"]:
                    raise DomainError("stale_decision", 409)
                action, text = body["action"], body["text"]
                allowed_actions = (
                    {"answer", "decline"}
                    if decision["kind"] == "user_input"
                    else {"approve_once", "decline"}
                )
                if action not in allowed_actions or (
                    action == "answer" and (not text.strip() or credential_text(text))
                ):
                    raise DomainError("invalid_request", 422)
                turn = self.turn
                if (
                    not turn
                    or turn.work_id != decision["work_id"]
                    or decision_id not in turn.decisions
                    or self.closing
                ):
                    raise DomainError("stale_decision", 409)
                state = "declined" if action == "decline" else "answered"
                self._decide(tx, decision, state, actor, body)
                if not self._pending(tx):
                    self._work(tx, decision["work_id"], "running", actor=actor)
                return _receipt(body, decision_id, state, decision["state_revision"])

            result, replayed = tx.operation("answer", body["operation_id"], body, effect)
        if not replayed and self.turn:
            future = self.turn.decisions.get(decision_id)
            if future and not future.done():
                future.set_result(body)
        return {**result, "replayed": replayed}

    @staticmethod
    def _cancel_waits(turn: Turn) -> None:
        for future in turn.decisions.values():
            if not future.done():
                future.set_result(None)

    def _current(self, turn: Turn, session_id: Any) -> bool:
        return bool(
            self.turn is turn
            and not self.closing
            and not turn.stop_requested
            and not turn.terminal.done()
            and turn.submitting
            and turn.session
            and turn.session.session_id == session_id
            and turn.current_turn_active == (session_id, turn.work_id, turn.request_id)
            and not turn.effects_uncertain
        )

    def _native_adapter(self) -> Any:
        if self.native is not None:
            return self.native
        creative = self.services.extensions.get("copilot")
        if creative is None:
            raise DomainError("capability_unavailable", 503)
        if creative.native is None:
            creative.native = Native(self.services)
        return creative.native

    async def _run(self, turn: Turn) -> None:
        detail: str | None = "capability_unavailable"
        outcome = "failed"
        try:
            if turn.stop_requested:
                outcome, detail = "stopped", "owner_stop"
                return
            adapter = self._native_adapter()
            with self.store.transaction() as tx:
                work = self._work(tx, turn.work_id, "running")
                self._request(tx, work, "dispatching")
                record = tx.require("requests", turn.request_id)
            outcome, detail = "outcome_uncertain", "native_dispatch_uncertain"
            turn.session = await adapter.open_grip_session(
                model_id=record["effective_model_id"],
                session_id=work["native_session_id"],
                tools=tools.definitions(lambda name: self._handler(turn, name)),
                callbacks=self._callbacks(turn),
            )
            sid = turn.session.session_id
            if (
                not isinstance(sid, str)
                or not sid
                or (work["native_session_id"] and sid != work["native_session_id"])
            ):
                raise DomainError("attribution_unavailable", 409)
            with self.store.transaction() as tx:
                _save(tx, "session", "grip", {**self._state(tx), "native_session_id": sid})
                work = tx.require("work", turn.work_id)
                self._work(tx, turn.work_id, work["state"], native_session_id=sid)
            if turn.stop_requested:
                outcome, detail = "stopped", "owner_stop"
                return
            if work["native_session_id"] is not None and hasattr(turn.session, "rpc"):
                # Resume explicitly declines pending work. Positively check the
                # original queue/request state before admitting another send.
                await self._prove_native_idle(turn.session)
                await turn.session.rpc.queue.set_drain_paused(
                    QueueSetDrainPausedRequest(paused=False), timeout=5
                )
                if turn.stop_requested:
                    outcome, detail = "stopped", "owner_stop"
                    return
            if turn.terminal.done():
                raise DomainError("outcome_uncertain", 503)
            turn.submitting = True
            message_id = await asyncio.wait_for(
                turn.session.send(
                    record["submission"]["text"],
                    mode="enqueue",
                    agent_mode="autopilot",
                    client_turn_id=turn.work_id,
                ),
                30,
            )
            if not isinstance(message_id, str) or not message_id:
                raise DomainError("attribution_unavailable", 409)
            with self.store.transaction() as tx:
                previous = tx.require("requests", turn.request_id)["receipt"]["native_message_id"]
                if previous is not None and previous != message_id:
                    raise DomainError("attribution_unavailable", 409)
                if previous is None:
                    self._request(
                        tx,
                        tx.require("work", turn.work_id),
                        "acknowledged",
                        native_message_id=message_id,
                    )
            turn.sent.set()
            result = await asyncio.shield(turn.terminal)
            if (
                result == "idle"
                and not turn.host_handlers
                and not turn.native_effects
                and not turn.effects_uncertain
            ):
                outcome, detail = "completed", "already_idle" if turn.stop_requested else None
            elif result == "stopped" and not turn.effects_uncertain and not turn.native_effects:
                outcome, detail = "stopped", "owner_stop"
            else:
                outcome, detail = "outcome_uncertain", "native_outcome_uncertain"
        except asyncio.CancelledError:
            if outcome != "failed":
                outcome, detail = "outcome_uncertain", "backend_shutdown"
            raise
        except Exception as exc:
            # Never log provider text, tool arguments or a prompt from an exception.
            if isinstance(exc, DomainError) and exc.code == "grip_native_unavailable":
                outcome, detail = "failed", "capability_unavailable"
            log.warning("Grip turn %s could not settle (%s)", turn.work_id, type(exc).__name__)
        finally:
            turn.current_turn_active = None
            with self.store.transaction() as tx:
                work = tx.require("work", turn.work_id)
                for message_id, text in turn.assistant_text.items():
                    suffix, completed = text.finish(None)
                    self._assistant_event(tx, work, message_id, suffix, completed=completed)
                turn.assistant_text.clear()
            turn.settled.set()
            self._cancel_waits(turn)
            if turn.host_handlers:
                await asyncio.gather(*turn.host_handlers, return_exceptions=True)
            if turn.session is not None and hasattr(turn.session, "disconnect"):
                try:
                    await asyncio.wait_for(turn.session.disconnect(), 10)
                except Exception:
                    outcome, detail = "outcome_uncertain", "native_disconnect_uncertain"
            with self.store.transaction() as tx:
                self._finish(tx, turn.work_id, outcome, detail)
            if self.turn is turn:
                self.turn = None

    @staticmethod
    async def _prove_native_idle(session: Any) -> None:
        if not (
            queue_empty(wire(await session.rpc.queue.pending_items(timeout=5)))
            and tasks_inactive(wire(await session.rpc.tasks.list(timeout=5)))
            and external_empty(wire(await session.rpc.tools.list_pending_requests(timeout=5)))
        ):
            raise DomainError("outcome_uncertain", 503)

    async def _abort(self, turn: Turn) -> None:
        sent = asyncio.create_task(turn.sent.wait())
        settled = asyncio.create_task(turn.settled.wait())
        evidence = "error"
        try:
            await asyncio.wait({sent, settled}, return_when=asyncio.FIRST_COMPLETED)
            if not turn.sent.is_set() or turn.settled.is_set():
                return
            if hasattr(turn.session, "rpc"):
                await turn.session.rpc.queue.set_drain_paused(
                    QueueSetDrainPausedRequest(paused=True), timeout=5
                )
                result = wire(await turn.session.rpc.abort(AbortRequest(), timeout=10))
                if (
                    not isinstance(result, dict)
                    or result.get("success") is not True
                    or result.get("error")
                ):
                    raise DomainError("outcome_uncertain", 503)
                interruption = wire(
                    await turn.session.rpc.interrupt_main_turn(
                        InterruptMainTurnRequest(flush_queued=False), timeout=5
                    )
                )
                if (
                    not isinstance(interruption, dict)
                    or interruption.get("interrupted") is not False
                ):
                    raise DomainError("outcome_uncertain", 503)
                await self._prove_native_idle(turn.session)
            else:  # Test adapter follows SDK abort's return-on-acknowledgement contract.
                await asyncio.wait_for(turn.session.abort(), 10)
            if turn.host_handlers:
                await asyncio.wait_for(
                    asyncio.shield(asyncio.gather(*turn.host_handlers, return_exceptions=True)), 10
                )
            evidence = "stopped"
        except Exception:
            pass
        finally:
            sent.cancel()
            settled.cancel()
            await asyncio.gather(sent, settled, return_exceptions=True)
            if not turn.terminal.done() and turn.sent.is_set():
                turn.terminal.set_result(evidence)

    def _callbacks(self, turn: Turn) -> dict[str, Any]:
        def event(value: Any) -> None:
            try:
                self._event(turn, wire(value))
            except Exception:
                if turn.submitting and not turn.terminal.done():
                    turn.terminal.set_result("error")

        async def permission(value: Any, invocation: dict[str, Any]) -> Any:
            try:
                approved, reason = await self._permission(turn, wire(value), invocation)
                if approved:
                    return PermissionDecisionApproveOnce(
                        approved_interactively=reason == "approved_once"
                    )
                return PermissionDecisionReject(feedback=reason)
            except Exception:
                return PermissionDecisionReject()

        async def user_input(value: Any, invocation: dict[str, Any]) -> dict[str, Any]:
            data = wire(value)
            sid = invocation.get("session_id")
            if not self._current(turn, sid) or not isinstance(data, dict):
                raise DomainError("stale_decision", 409)
            question = tools.safe_value(data.get("question") or "Owner input required")
            choices = tools.safe_value(data.get("choices") or [])
            answer = await self._decision(
                turn,
                kind="user_input",
                native_id=data.get("requestId"),
                invocation_id=None,
                fingerprint=_hash([turn.work_id, data]),
                prompt=question,
                options=choices,
            )
            if not answer or not self._current(turn, sid):
                raise DomainError("stale_decision", 409)
            if answer["action"] == "decline":
                return {"answer": "Declined", "wasFreeform": True}
            return {"answer": answer["text"], "wasFreeform": answer["text"] not in choices}

        def pre_tool(data: dict[str, Any], context: Any) -> dict[str, Any]:
            name, native_id = data.get("toolName"), data.get("toolCallId")
            sid = data.get("sessionId")
            if (
                not self._current(turn, sid)
                or not isinstance(native_id, str)
                or not native_id
                or not isinstance(sid, str)
                or not isinstance(data.get("toolArgs"), dict)
                or data.get("agentId")
                or not isinstance(name, str)
                or name
                not in NATIVE_TOOLS.keys()
                | tools.SCHEMAS.keys()
                | {USER_INPUT_TOOL, TASK_COMPLETE_TOOL}
                or data.get("workingDirectory") != str(APP_ROOT)
            ):
                return {
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "Grip cannot attribute this invocation to the current workstation turn.",
                }
            args = data["toolArgs"]
            record = self._pretool_record(turn, sid, native_id, name, args)
            with self.store.transaction() as tx:
                identity = self._pretool_key(sid, native_id)
                if tx.get("pre_tool", identity, required=False) is not None:
                    return {
                        "permissionDecision": "deny",
                        "permissionDecisionReason": "Grip does not reuse native call IDs.",
                    }
                tx.put("pre_tool", identity, record)
            turn.pre_tool_arguments[native_id] = args
            turn.tool_events[native_id] = (name, None)
            if name in {USER_INPUT_TOOL, TASK_COMPLETE_TOOL}:
                return {"permissionDecision": "allow"}
            # The CLI can skip native read permission inside its working directory.
            # Enforce hard denials here without replacing native permission with a hook request.
            if name == "view":
                kind, target = "read", {"path": args.get("path")}
            elif name == "bash" and isinstance(args.get("command"), str):
                kind, target = "shell", {"fullCommandText": args["command"]}
            else:
                return {}
            policy = classify(kind, name, target, tools.build_scope(self.services))
            if policy.disposition == "deny":
                return {"permissionDecision": "deny", "permissionDecisionReason": policy.summary}
            return {}

        def post_tool(data: dict[str, Any], context: Any) -> dict[str, Any]:
            if not self._current(turn, data.get("sessionId")):
                return {"suppressOutput": True}
            result = data.get("toolResult")
            safe = tools.safe_value(result)
            return {"modifiedResult": safe} if result != safe else {}

        return dict(
            on_event=event,
            on_permission_request=permission,
            on_user_input_request=user_input,
            hooks={"on_pre_tool_use": pre_tool, "on_post_tool_use": post_tool},
        )

    def _assistant_event(
        self,
        tx: Transaction,
        work: dict[str, Any],
        message_id: str,
        suffix: str,
        *,
        completed: str | None = None,
        native_id: str | None = None,
    ) -> None:
        for kind, text, event_id in (
            ("assistant.delta", suffix or None, native_id if completed is None else None),
            ("assistant.completed", completed, native_id),
        ):
            if text is not None:
                self.store.emit(
                    tx,
                    kind,
                    dict(message_id=message_id, text=text, native_agent_id=None),
                    actor=NATIVE,
                    work=work,
                    native_event_id=event_id,
                )

    def _event(self, turn: Turn, event: dict[str, Any]) -> None:
        if (
            self.turn is not turn
            or not turn.submitting
            or turn.terminal.done()
            or event.get("agentId")
        ):
            return
        kind, data, native_id = event["type"], event.get("data", {}), event.get("id")
        if kind == "session.error" or kind == "session.shutdown":
            if not turn.stop_requested:
                turn.terminal.set_result("error")
            return
        if kind == "user.message" and data.get("clientTurnId") == turn.work_id:
            if turn.stop_requested or not turn.session or data.get("isAutopilotContinuation"):
                return
            if not isinstance(data.get("messageId"), str) or not data["messageId"]:
                return
            turn.current_turn_active = (turn.session.session_id, turn.work_id, turn.request_id)
            native_message_id = data.get("messageId")
            if (
                isinstance(native_message_id, str)
                and native_message_id
                and not data.get("isAutopilotContinuation")
            ):
                with self.store.transaction() as tx:
                    receipt = tx.require("requests", turn.request_id)["receipt"]
                    if receipt["state"] == "dispatching":
                        self._request(
                            tx,
                            tx.require("work", turn.work_id),
                            "acknowledged",
                            native_message_id=native_message_id,
                        )
                    elif receipt["native_message_id"] != native_message_id:
                        raise DomainError("attribution_unavailable", 409)
            return
        if kind == "session.idle" and turn.current_turn_active:
            turn.current_turn_active = None
            if not turn.stop_requested:
                turn.terminal.set_result("error" if data.get("aborted") is True else "idle")
            return
        if not turn.current_turn_active:
            return
        with self.store.transaction() as tx:
            work = tx.require("work", turn.work_id)
            if kind in {"assistant.message_delta", "assistant.message"}:
                delta = kind.endswith("_delta")
                text = data.get("deltaContent" if delta else "content")
                message_id = data.get("messageId")
                if not isinstance(message_id, str) or message_id in turn.assistant_completed:
                    return
                if isinstance(native_id, str):
                    if native_id in turn.assistant_events:
                        return
                    turn.assistant_events.add(native_id)
                stream = turn.assistant_text.setdefault(message_id, AssistantText())
                if delta and isinstance(text, str):
                    self._assistant_event(
                        tx, work, message_id, stream.append(text), native_id=native_id
                    )
                elif not delta:
                    suffix, completed = stream.finish(text if isinstance(text, str) else None)
                    self._assistant_event(
                        tx, work, message_id, suffix, completed=completed, native_id=native_id
                    )
                    turn.assistant_completed.add(message_id)
                    del turn.assistant_text[message_id]
            if kind in {"tool.execution_start", "tool.execution_complete"}:
                call_id = data.get("toolCallId")
                if not isinstance(call_id, str) or not call_id:
                    return
                start = kind.endswith("_start")
                success = data.get("success") is True
                if not start:
                    turn.completed_calls.add(call_id)
                if not start and call_id in turn.native_effects:
                    error = data.get("error")
                    denied = isinstance(error, dict) and error.get("code") == "denied"
                    success = success and not error and shell_exit_code(data) == 0
                    if denied or (success and not turn.stop_requested):
                        self.store.settle_mutation(tx, self._invocation(turn, call_id))
                        turn.native_effects.discard(call_id)
                    else:
                        turn.effects_uncertain = True
                        self._finish(
                            tx, turn.work_id, "outcome_uncertain", "mutation_outcome_uncertain"
                        )
                        self._cancel_waits(turn)
                        turn.terminal.set_result("error")
                if start and isinstance(data.get("toolName"), str):
                    turn.tool_events.setdefault(call_id, (data["toolName"], data.get("arguments")))
                name = turn.tool_events.get(call_id, ("Grip tool", None))[0]
                if name == TASK_COMPLETE_TOOL:
                    return
                if name not in NATIVE_TOOLS.keys() | tools.SCHEMAS.keys() | {USER_INPUT_TOOL}:
                    name = "Grip tool"
                summary = "Tool started" if start else "Tool finished"
                if not start and not success:
                    error = data.get("error")
                    message = error.get("message") if isinstance(error, dict) else error
                    summary = (
                        " ".join(sanitise_text(message).split())[:240]
                        if isinstance(message, str)
                        else ""
                    ) or "Tool failed"
                payload = dict(
                    invocation_id=self._invocation(turn, call_id),
                    name=name,
                    state="running" if start else "completed" if success else "failed",
                    summary=summary,
                    artifact_ids=[],
                    model_id=work["model_id"],
                )
                self.store.emit(
                    tx,
                    "tool.started" if start else "tool.completed",
                    payload,
                    actor=NATIVE,
                    work=work,
                    native_event_id=native_id,
                )

    @staticmethod
    def _invocation(turn: Turn, call_id: str) -> str:
        return "grip-tool-" + _hash([turn.work_id, call_id])

    def _warning(self) -> tuple[str | None, dict[str, Any]]:
        active = self.services.registry.active_id()
        if not active:
            return None, {"project": None}
        try:
            counts = tools.activity_counts(self.services, active)
        except (DomainError, OSError):
            return "The active project's work status could not be verified.", {
                "project": active,
                "unverified": True,
            }
        warning = (
            "The active project has live work or unfinished jobs. This action may affect them."
            if any(counts.values())
            else None
        )
        return warning, {"project": active, **counts}

    async def _decision(
        self,
        turn: Turn,
        *,
        kind: str,
        native_id: str | None,
        invocation_id: str | None,
        fingerprint: str,
        prompt: str,
        options: list[str],
        **details: Any,
    ) -> dict[str, Any] | None:
        decision_id = "grip-decision-" + uuid4().hex
        decision = dict(
            schema_version="1.0",
            decision_id=decision_id,
            work_id=turn.work_id,
            kind=kind,
            state="pending",
            state_revision=0,
            fingerprint=fingerprint,
            prompt=prompt,
            options=options,
            invocation_id=invocation_id,
            native_decision_id=native_id,
            response=None,
            resolved_by=None,
            **details,
        )
        future: asyncio.Future[dict[str, Any] | None] = asyncio.get_running_loop().create_future()
        turn.decisions[decision_id] = future
        try:
            with self.store.transaction() as tx:
                work = tx.require("work", turn.work_id)
                if turn.stop_requested or self.closing or work["state"] not in RUNNING:
                    return None
                if work["state"] != "awaiting_user":
                    work = self._work(tx, turn.work_id, "awaiting_user")
                _save(tx, "decisions", decision_id, decision, "GripDecision")
                self.store.emit(tx, "decision.requested", decision, work=work)
            return await future
        finally:
            turn.decisions.pop(decision_id, None)

    async def _approve(
        self,
        turn: Turn,
        name: str,
        call_id: str,
        fingerprint: str,
        policy: PolicyResult,
        warning: str | None,
    ) -> bool:
        if any(
            credential_text(value)
            for value in (policy.command_text, policy.summary, *policy.target_paths)
        ):
            raise DomainError("permission_denied", 403)
        answer = await self._decision(
            turn,
            kind="permission",
            native_id=call_id,
            invocation_id=self._invocation(turn, call_id),
            fingerprint=fingerprint,
            prompt="Approve this exact Grip invocation once?",
            options=["approve_once", "decline"],
            tool_name=name,
            command_text=policy.command_text,
            target_paths=policy.target_paths,
            summary=policy.summary,
            **({"warning": warning} if warning else {}),
        )
        return bool(answer and answer["action"] == "approve_once")

    @staticmethod
    def _pretool_key(session_id: str, call_id: str) -> str:
        return _hash([session_id, call_id])

    @staticmethod
    def _pretool_record(
        turn: Turn, session_id: str, call_id: str, name: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        return {
            "session_id": session_id,
            "tool_call_id": call_id,
            "work_id": turn.work_id,
            "request_id": turn.request_id,
            "tool_name": name,
            "arguments_sha256": _hash(args),
        }

    def _pretool(
        self, turn: Turn, session_id: str, call_id: str
    ) -> tuple[str, dict[str, Any]] | None:
        if not self._current(turn, session_id):
            return None
        arguments = turn.pre_tool_arguments.get(call_id)
        if arguments is None:
            return None
        with self.store.transaction(write=False) as tx:
            record = tx.get("pre_tool", self._pretool_key(session_id, call_id), required=False)
        if not record or record != self._pretool_record(
            turn, session_id, call_id, record["tool_name"], arguments
        ):
            return None
        return record["tool_name"], arguments

    def _dispatch_host(
        self, turn: Turn, invocation_id: str, name: str, execute: Callable[[], Any]
    ) -> Any:
        with self.store.transaction() as tx:
            if (
                not self._current(turn, turn.session.session_id)
                or tx.require("work", turn.work_id)["state"] not in RUNNING
            ):
                raise DomainError("stale_decision", 409)
            self.store.dispatch_mutation(tx, invocation_id, turn.work_id, name)
        try:
            conflict = None
            try:
                result = execute()
            except files.PublicationConflict as exc:
                # The file primitive proves either no publication or a durable
                # restoration. All other failures retain the dispatch marker.
                conflict, result = exc, None
            with self.store.transaction() as tx:
                self.store.settle_mutation(tx, invocation_id)
        except BaseException:
            turn.effects_uncertain = True
            with self.store.transaction() as tx:
                self._finish(tx, turn.work_id, "outcome_uncertain", "mutation_outcome_uncertain")
            raise
        if conflict is not None:
            raise tools.GripToolError("revision_conflict", 409, str(conflict)) from conflict
        return result

    def _claim(
        self, turn: Turn, claim: str, fingerprint: str, *, shell_call: str | None = None
    ) -> bool:
        with self.store.transaction() as tx:
            work = tx.require("work", turn.work_id)
            if (
                work["state"] not in RUNNING
                or self.closing
                or turn.stop_requested
                or turn.terminal.done()
                or tx.get("invocations", claim, required=False)
            ):
                return False
            tx.put("invocations", claim, {"work_id": turn.work_id, "fingerprint": fingerprint})
            if shell_call is not None:
                self.store.dispatch_mutation(
                    tx, self._invocation(turn, shell_call), turn.work_id, "bash"
                )
            return True

    @staticmethod
    def _path_evidence(scope: Scope, paths: list[str]) -> dict[str, Any]:
        return {
            "targets": {path: tools._identity(Path(path)) for path in paths},
            "roots": [str(path) for path in scope.project_roots],
        }

    def _native_policy(
        self, kind: str, name: str, data: dict[str, Any], arguments: Any
    ) -> tuple[PolicyResult, dict[str, Any]]:
        scope = tools.build_scope(self.services)
        if (
            data.get("managedApprovalRequired")
            or data.get("requestSandboxBypass")
            or data.get("sandboxPathGrant")
            or data.get("requestSandboxPermissive")
        ):
            return deny("Managed or sandbox bypass permission is not available in Grip."), {}
        if kind == "shell":
            cwd = data.get("resolvedWorkingDirectory") or str(scope.app_root)
            if cwd != str(scope.app_root) or (
                isinstance(arguments, dict)
                and any(
                    arguments.get(k) not in (None, str(scope.app_root))
                    for k in ("cwd", "working_directory", "workdir", "workingDirectory")
                )
            ):
                return deny("Grip shell commands must run from APP_ROOT."), {}
            if isinstance(arguments, dict) and (
                arguments.get("command") not in (None, data.get("fullCommandText"))
                or any(
                    arguments.get(k) for k in ("async", "background", "detach", "run_in_background")
                )
            ):
                return deny(
                    "Detached shell execution or a different command cannot be approved."
                ), {}
        # Supplemental SDK paths are evidence, not replacements for the original target.
        paths = []
        if kind == "write":
            return deny("Native edits are prohibited. Use grip_write_file."), {}
        if kind == "read":
            if scope.path(arguments["path"]) != scope.path(data["path"]):
                return deny("Native read path does not match the reviewed target."), {}
            if data.get("resolvedPath"):
                paths.append(scope.path(data["resolvedPath"]))
        elif kind == "shell":
            for path in (data.get("resolvedPaths") or {}).values():
                paths.append(scope.path(path))
        policy = classify(kind, name, data, scope)
        if policy.disposition == "deny":
            return policy, {}
        if kind == "url":
            target = urlsplit(data["url"])
            addresses = socket.getaddrinfo(
                target.hostname,
                target.port or (443 if target.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
            if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
                return deny("Web fetch is limited to public destinations."), {}
        if kind == "read" and any(p != Path(policy.target_paths[0]) for p in paths):
            return deny("Native read path does not match the reviewed target."), {}
        targets = sorted(set(policy.target_paths) | {str(p) for p in paths})
        evidence = self._path_evidence(scope, targets) if policy.disposition == "ask" else {}
        return PolicyResult(
            policy.disposition, policy.command_text, targets, policy.summary
        ), evidence

    async def _permission(
        self, turn: Turn, data: dict[str, Any], invocation: dict[str, Any]
    ) -> tuple[bool, str]:
        sid, call_id = invocation.get("session_id"), data.get("toolCallId")
        if not self._current(turn, sid) or not isinstance(call_id, str) or not call_id:
            return False, "Grip cannot verify the current native invocation."
        if call_id in turn.completed_calls:
            return False, "This permission invocation has already settled."
        kind = data.get("kind")
        if kind == "write":
            return False, "Native edits are prohibited. Use grip_write_file."
        if not isinstance(kind, str) or not isinstance(sid, str):
            return False, "Tool is not available in Grip."
        recorded = self._pretool(turn, sid, call_id)
        if recorded is None:
            return False, "Grip cannot verify a matching pre-tool invocation."
        name, arguments = recorded
        if (data.get("toolName") or name) != name or invocation.get("program_tool_call_id"):
            return False, "Grip cannot verify a matching pre-tool invocation."
        if name == TASK_COMPLETE_TOOL:
            return (
                kind in {"custom-tool", TASK_COMPLETE_TOOL}
                and not data.get("managedApprovalRequired")
                and data.get("args", arguments) == arguments,
                "Task completion is allowed.",
            )
        if name == USER_INPUT_TOOL:
            # The input callback owns the only owner decision for this call.
            return (
                kind in {"custom-tool", "user-input", USER_INPUT_TOOL}
                and not data.get("managedApprovalRequired")
                and data.get("args", arguments) == arguments,
                "Owner input is handled separately.",
            )
        if kind == "custom-tool":
            if (
                name in tools.SCHEMAS
                and not data.get("managedApprovalRequired")
                and (data.get("args") or {}) == arguments
            ):
                result = classify(kind, name, arguments, tools.build_scope(self.services))
                return result.disposition != "deny", result.summary
            return False, "Tool is not available in Grip."
        expected_keys = {
            "shell": ("command", "fullCommandText"),
            "url": ("url", "url"),
            "read": ("path", "path"),
        }
        if NATIVE_TOOLS.get(name) != kind or kind not in expected_keys:
            return False, "Tool is not available in Grip."
        claim = _hash([turn.work_id, call_id, kind])
        if claim in turn.pending_permissions:
            return False, "This permission invocation is already being reviewed."
        original_key, permission_key = expected_keys[kind]
        if (
            not isinstance(arguments.get(original_key), str)
            or not isinstance(data.get(permission_key), str)
            or (kind != "read" and arguments[original_key] != data[permission_key])
        ):
            reason = "Permission arguments do not match the pre-tool invocation."
            turn.permission_outcomes[claim] = (False, "", reason)
            return False, reason
        prior = turn.permission_outcomes.get(claim)
        if prior is not None and not prior[0]:
            return False, "This permission invocation was already denied."
        turn.pending_permissions.add(claim)
        try:
            # An interrupted review cannot leave this claim open for a fresh approval.
            turn.permission_outcomes[claim] = (False, "", "Permission review did not complete.")
            approved, fingerprint, reason = await self._review_permission(
                turn, sid, call_id, kind, name, data, arguments, claim, prior
            )
            turn.permission_outcomes[claim] = (approved, fingerprint, reason)
            return approved, reason
        finally:
            turn.pending_permissions.discard(claim)

    async def _review_permission(
        self,
        turn: Turn,
        sid: str,
        call_id: str,
        kind: str,
        name: str,
        data: dict[str, Any],
        arguments: dict[str, Any],
        claim: str,
        prior: tuple[bool, str, str] | None,
    ) -> tuple[bool, str, str]:
        approved: str | None = None
        fingerprint = ""
        for _ in range(8):
            try:
                result, evidence = await asyncio.to_thread(
                    self._native_policy, kind, name, data, arguments
                )
            except DomainError as exc:
                return (
                    False,
                    "",
                    exc.message
                    if isinstance(exc, tools.GripToolError)
                    else "A target could not be verified.",
                )
            except PolicyViolation as exc:
                return False, "", str(exc)
            except (OSError, ValueError, TypeError, RuntimeError):
                # Preserve fixed fence explanations, not exception paths from libc.
                return False, "", "A target crossed a protected boundary or could not be verified."
            if not self._current(turn, sid) or call_id in turn.completed_calls:
                return False, "", "This permission invocation has already settled."
            if result.disposition == "deny":
                return False, "", result.summary
            if self._pretool(turn, sid, call_id) != (name, arguments):
                return False, "", "Grip cannot verify a matching pre-tool invocation."
            warning, busy = self._warning() if result.disposition == "ask" else (None, {})
            fingerprint = _hash(
                [
                    sid,
                    self._invocation(turn, call_id),
                    name,
                    data,
                    arguments,
                    result.disposition,
                    result.target_paths,
                    evidence,
                    busy,
                ]
            )
            if prior is not None:
                # The CLI can check paths and commands separately for one shell call.
                # Neither check may reuse approval for a different operation.
                if prior[1] == fingerprint:
                    return True, fingerprint, prior[2]
                return False, fingerprint, "This permission invocation changed after approval."
            if (result.disposition == "allow" and approved is None) or approved == fingerprint:
                shell_call = call_id if result.disposition == "ask" and kind == "shell" else None
                if not self._claim(turn, claim, fingerprint, shell_call=shell_call):
                    return False, fingerprint, "This permission invocation has already settled."
                if shell_call is not None:
                    turn.native_effects.add(shell_call)
                return True, fingerprint, "approved_once" if approved is not None else "automatic"
            if not await self._approve(turn, name, call_id, fingerprint, result, warning):
                return False, fingerprint, "The owner declined or cancelled this invocation."
            approved = fingerprint
        return False, fingerprint, "The targets did not stay stable. Request a fresh invocation."

    def _handler(self, turn: Turn, name: str) -> ToolHandler:
        async def run(invocation: ToolInvocation) -> ToolResult:
            sid, call_id, args = (
                invocation.session_id,
                invocation.tool_call_id,
                invocation.arguments,
            )
            if not self._current(turn, sid) or not call_id or not isinstance(args, dict):
                return ToolResult(
                    result_type="failure", error="Grip invocation is not bound to current work."
                )
            if self._pretool(turn, sid, call_id) != (name, args):
                return ToolResult(
                    result_type="failure", error="Grip could not verify the pre-tool invocation."
                )
            if not self._claim(
                turn, _hash([turn.work_id, "host", call_id]), _hash([sid, name, args])
            ):
                return ToolResult(
                    result_type="failure", error="Grip invocation already settled or was cancelled."
                )
            try:
                approved = None
                for _ in range(8):
                    prepared = await asyncio.to_thread(
                        tools.prepare, self.services, tools.build_scope(self.services), name, args
                    )
                    policy = prepared.policy
                    warning, busy = self._warning() if policy.disposition == "ask" else (None, {})
                    digest = _hash(
                        [
                            sid,
                            self._invocation(turn, call_id),
                            name,
                            args,
                            policy.command_text,
                            policy.target_paths,
                            prepared.evidence,
                            busy,
                        ]
                    )
                    if not self._current(turn, sid):
                        raise DomainError("stale_decision", 409)
                    if policy.disposition == "ask" and approved != digest:
                        if approved is not None and name in {
                            "grip_write_file",
                            "grip_manage_service",
                        }:
                            raise DomainError("revision_conflict", 409)
                        if not await self._approve(turn, name, call_id, digest, policy, warning):
                            return ToolResult(
                                result_type="failure",
                                error="The owner declined or cancelled this invocation.",
                            )
                        approved = digest
                        continue
                    if name == "search_web":
                        task = asyncio.create_task(search_web(self.services, "grip", **args))
                    else:

                        def execute() -> Any:
                            # Fresh project scope and plan under the same barrier as registration.
                            authorised_mutation = name in MUTATION_TOOLS
                            with (
                                self.services.activation_lock
                                if authorised_mutation
                                else nullcontext()
                            ):
                                current = tools.prepare(
                                    self.services, tools.build_scope(self.services), name, args
                                )
                                if turn.stop_requested or self.closing or turn.terminal.done():
                                    raise DomainError("stale_decision", 409)
                                if (
                                    current.policy != policy
                                    or current.evidence != prepared.evidence
                                    or (policy.disposition == "ask" and self._warning()[1] != busy)
                                ):
                                    raise DomainError("preconditions_changed", 409)
                                if authorised_mutation:
                                    return self._dispatch_host(
                                        turn, self._invocation(turn, call_id), name, current.execute
                                    )
                                return current.execute()

                        task = asyncio.create_task(asyncio.to_thread(execute))
                    turn.host_handlers.add(task)
                    try:
                        result = await asyncio.shield(task)
                    except DomainError as exc:
                        if exc.code != "preconditions_changed":
                            raise
                        if name in {"grip_write_file", "grip_manage_service"}:
                            raise DomainError("revision_conflict", 409) from exc
                        approved = None
                        continue
                    finally:
                        if task.done():
                            turn.host_handlers.discard(task)
                    if isinstance(result, dict) and name == "search_web":
                        result.pop("project_id", None)
                    text = canonical(tools.safe_value(result)).decode()
                    if len(text) > 64 * 1024:
                        return ToolResult(
                            result_type="failure",
                            error="Grip result exceeded the bounded output limit.",
                        )
                    return ToolResult(text_result_for_llm=text)
                raise DomainError("stale_decision", 409)
            except DomainError as exc:
                if turn.effects_uncertain:
                    self._cancel_waits(turn)
                    if not turn.terminal.done():
                        turn.terminal.set_result("error")
                    return ToolResult(
                        result_type="failure",
                        error="Grip is fenced. Inspect the dispatched mutation before retrying.",
                    )
                if exc.code == "outcome_uncertain":
                    turn.effects_uncertain = True
                return ToolResult(
                    result_type="failure",
                    error=exc.message
                    if isinstance(exc, tools.GripToolError)
                    else exc.code.replace("_", " "),
                )
            except Exception as exc:
                if turn.effects_uncertain:
                    self._cancel_waits(turn)
                    if not turn.terminal.done():
                        turn.terminal.set_result("error")
                    return ToolResult(
                        result_type="failure",
                        error="Grip is fenced. Inspect the dispatched mutation before retrying.",
                    )
                log.warning("Grip %s could not settle (%s)", name, type(exc).__name__)
                if name == "grip_backup_project":
                    return ToolResult(
                        result_type="failure",
                        error="Backup requires a stopped Proscenium runtime and settled project work. Run the offline backup command as the owner.",
                    )
                return ToolResult(
                    result_type="failure",
                    error="Grip tool could not verify the operation. Inspect the target before retrying.",
                )

        return run


def install(services: Services, *, native: Any = None) -> GripService:
    existing = services.extensions.get("grip")
    if isinstance(existing, GripService):
        return existing
    service = GripService(services, native=native)
    services.extensions["grip"] = service
    return service
