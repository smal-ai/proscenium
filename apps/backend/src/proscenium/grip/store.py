"""Private machine journal. Reuse Store transactions, not its project event envelope."""

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from proscenium.contracts import canonical, validate
from proscenium.db.store import Store, Transaction, now

SIGNAL = "__grip__"
HOST = {"kind": "system", "id": "grip"}
NATIVE = {"kind": "lead", "id": "grip"}


class GripStore(Store):
    def __init__(self, path: Path, notify: Callable[[], None]):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        fd = os.open(path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise ValueError("Grip requires a private, owner-owned SQLite file")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        super().__init__(path, after_commit=lambda _: notify())

    @staticmethod
    def dispatch_mutation(
        tx: Transaction, invocation_id: str, work_id: str, tool_name: str
    ) -> None:
        tx.put(
            "mutation_dispatched",
            invocation_id,
            {
                "invocation_id": invocation_id,
                "work_id": work_id,
                "tool_name": tool_name,
                "dispatched_at": now(),
            },
        )

    @staticmethod
    def settle_mutation(tx: Transaction, invocation_id: str) -> None:
        tx.connection.execute(
            "DELETE FROM records WHERE namespace='mutation_dispatched' AND id=?", (invocation_id,)
        )

    @classmethod
    def clear_mutations_on_reset(cls, tx: Transaction, reset_sequence: int) -> None:
        # Retain the uncertain dispatch evidence, linked to the explicit owner reset.
        for marker in tx.all("mutation_dispatched"):
            invocation_id = marker["invocation_id"]
            tx.put(
                "mutation_cleared_by_owner_reset",
                invocation_id,
                marker
                | {
                    "reset_sequence": reset_sequence,
                },
            )
            cls.settle_mutation(tx, invocation_id)

    @staticmethod
    def mutation_pending(tx: Transaction, work_id: str) -> bool:
        return (
            tx.connection.execute(
                "SELECT 1 FROM records WHERE namespace='mutation_dispatched' "
                "AND json_extract(body, '$.work_id') = ? LIMIT 1",
                (work_id,),
            ).fetchone()
            is not None
        )

    @staticmethod
    def emit(
        tx: Transaction,
        event_type: str,
        payload: dict[str, Any],
        *,
        actor: dict[str, str] = HOST,
        work: dict[str, Any] | None = None,
        native_event_id: str | None = None,
    ) -> int:
        session_id = work["native_session_id"] if work else None
        if native_event_id and session_id:
            prior = tx.connection.execute(
                "SELECT body FROM events WHERE native_session_id=? AND native_event_id=?",
                (session_id, native_event_id),
            ).fetchone()
            if prior is not None:
                return int(json.loads(prior[0])["sequence"])
        sequence = tx.watermark() + 1
        event = dict(
            schema_version="1.0",
            sequence=sequence,
            occurred_at=now(),
            event_type=event_type,
            request_id=work["originating_request_id"] if work else None,
            work_id=work["work_id"] if work else None,
            actor=actor,
            native_session_id=session_id,
            native_event_id=native_event_id,
            payload=payload,
        )
        validate("GripEvent", event)
        tx.connection.execute(
            "INSERT INTO events VALUES (?,?,?,?)",
            (sequence, session_id, native_event_id, canonical(event).decode()),
        )
        return sequence

    def replay(self, after: int, limit: int) -> dict[str, Any]:
        with self.transaction(write=False) as tx:
            page = tx.events(after, limit)
        validate("GripEventPage", page)
        return page
