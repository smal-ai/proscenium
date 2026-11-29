"""Owner-only Grip HTTP and same-origin journal subscription."""

import asyncio
from contextlib import suppress
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from proscenium.api.dependencies import command, owner, owner_websocket
from proscenium.api.errors import DomainError
from proscenium.auth import Caller
from proscenium.contracts import validate
from proscenium.services import Services, get_services

from .service import GripService
from .store import SIGNAL


def reject_capability(request: Request) -> None:
    if request.headers.get("Authorization", "").lower().startswith("bearer "):
        raise DomainError("scope_denied", 403)
    # Grip reads the owner session but does not refresh it in the registry.
    request.state.refresh_owner_session = False


router = APIRouter(prefix="/api/v1/grip")
Owner = Annotated[Caller, Depends(owner)]
HTTP = [Depends(reject_capability)]


def runtime(request: Request) -> GripService:
    return cast(GripService, get_services(request).extension("grip"))


@router.get("/snapshot", operation_id="getGripSnapshot", dependencies=HTTP)
def snapshot(request: Request, caller: Owner) -> dict[str, Any]:
    return runtime(request).snapshot()


@router.post("/requests", operation_id="submitGripRequest", dependencies=HTTP)
async def submit(request: Request, caller: Owner) -> JSONResponse:
    result, replayed = runtime(request).submit(caller, await command(request, "GripRequestSubmit"))
    return JSONResponse(result, status_code=200 if replayed else 202)


@router.get("/requests", operation_id="listGripRequests", dependencies=HTTP)
def requests(
    request: Request, caller: Owner, cursor: str | None = None, limit: int = Query(50, ge=1, le=100)
) -> dict[str, Any]:
    return runtime(request).list_requests(cursor, limit)


@router.post("/stop", operation_id="stopGripWork", dependencies=HTTP)
async def stop(request: Request, caller: Owner) -> JSONResponse:
    result = runtime(request).stop(caller, await command(request, "GripStopCommand"))
    return JSONResponse(result, status_code=200 if result["replayed"] else 202)


@router.post("/reset", operation_id="resetGripSession", dependencies=HTTP)
async def reset(request: Request, caller: Owner) -> dict[str, Any]:
    return runtime(request).reset(caller, await command(request, "GripResetCommand"))


@router.post(
    "/decisions/{decision_id}/answer", operation_id="answerGripDecision", dependencies=HTTP
)
async def answer_decision(request: Request, decision_id: str, caller: Owner) -> dict[str, Any]:
    return runtime(request).answer_decision(
        caller, decision_id, await command(request, "GripDecisionAnswer")
    )


@router.get("/events", operation_id="replayGripEvents", dependencies=HTTP)
def events(
    request: Request,
    caller: Owner,
    after: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
) -> dict[str, Any]:
    return runtime(request).replay_events(after, limit)


@router.websocket("/events/ws", name="connectGripEvents")
async def events_socket(socket: WebSocket) -> None:
    if socket.headers.get("Authorization", "").lower().startswith("bearer "):
        await socket.close(code=1008, reason="scope_denied")
        return
    await asyncio.to_thread(owner_websocket, socket, refresh=False)
    await socket.accept()
    services: Services = socket.app.state.services
    service: GripService = services.extension("grip")
    receive: asyncio.Task[Any] | None = None

    async def control(kind: str, **fields: Any) -> None:
        await send(validate("GripSocketControl", dict(schema_version="1.0", type=kind, **fields)))

    async def send(value: dict[str, Any]) -> None:
        await asyncio.wait_for(socket.send_json(value), timeout=5)

    try:
        subscription = validate(
            "GripSubscription", await asyncio.wait_for(socket.receive_json(), 10)
        )
        after = subscription["after_sequence"]
        with services.event_signals.subscribe(SIGNAL) as wakeup:
            first = await asyncio.to_thread(service.replay_events, after, 1)
            watermark = first["last_available"]
            await control(
                "welcome", earliest_sequence=1 if watermark else 0, last_sequence=watermark
            )
            caught_up = False
            receive = asyncio.create_task(socket.receive_json())
            while not receive.done():
                wakeup.clear()
                page = await asyncio.to_thread(service.replay_events, after, 100)
                for event in page["events"]:
                    if event["sequence"] != after + 1:
                        raise DomainError("cursor_expired", 410)
                    if not caught_up and event["sequence"] > watermark:
                        await control("caught_up", through_sequence=watermark)
                        caught_up = True
                    await send(event)
                    after = event["sequence"]
                if not caught_up and after >= watermark:
                    await control("caught_up", through_sequence=watermark)
                    caught_up = True
                if after < page["last_available"] or receive.done():
                    continue
                notified = asyncio.create_task(wakeup.wait())
                try:
                    await asyncio.wait(
                        {receive, notified}, timeout=2, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    notified.cancel()
                    await asyncio.gather(notified, return_exceptions=True)
            receive.result()  # A subscription is fixed for the life of this socket.
            await socket.close(code=1008, reason="unexpected_message")
    except DomainError as exc:
        if exc.code == "cursor_expired":
            await control("resync_required", reason="cursor_expired")
        await socket.close(code=1008, reason=exc.code)
    except (TimeoutError, ValueError):
        with suppress(RuntimeError, WebSocketDisconnect):
            await socket.close(code=1008)
    except WebSocketDisconnect:
        pass
    finally:
        if receive is not None:
            receive.cancel()
            await asyncio.gather(receive, return_exceptions=True)
