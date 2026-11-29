"""Grip's owner protocol and permission boundary, with no live SDK or providers."""

import asyncio
import errno
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx
import proscenium.configuration as configuration
import pytest
from copilot import CopilotClient
from copilot.tools import ToolInvocation
from fastapi.testclient import TestClient
from proscenium.api.errors import DomainError
from proscenium.app import create_app
from proscenium.auth import Caller
from proscenium.configuration import APP_ROOT, Settings
from proscenium.contracts import validate
from proscenium.copilot import native as copilot_native
from proscenium.copilot.native import Configuration, Native
from proscenium.grip import files as grip_files
from proscenium.grip import install
from proscenium.grip import policy as grip_policy
from proscenium.grip import tools as grip_tools
from proscenium.grip.policy import Scope, classify
from proscenium.grip.service import AssistantText
from proscenium.services import Services
from starlette.websockets import WebSocketDisconnect

V = {"schema_version": "1.0"}
BASE = "/api/v1/grip"
ORIGIN = "http://127.0.0.1:8765"
OWNER = Caller("owner", "owner-test")
NATIVE_GIT_GREP = "/usr/bin/git grep -n -i -E 'corrupt provider output|scanline' -- docs agent | /usr/bin/head -45"


def profile(identity, **changes):
    return (
        dict(
            profile_id=identity,
            name=identity,
            lead_model_id="lead-" + identity,
            worker_model_ids=["worker"],
            scope_status="project_scoped",
        )
        | changes
    )


def register(services, root, identity, active=False):
    root.mkdir()
    services.registry.register(
        V
        | dict(
            project_id=identity,
            repository_id="repo-" + identity,
            name=identity,
            path=str(root),
            state="inactive",
            state_revision=0,
            native_session_id=None,
        )
    )
    if active:
        services.activate_project(identity)


@pytest.fixture(autouse=True)
def block_live(monkeypatch, tmp_path):
    def blocked(*args, **kwargs):
        pytest.fail("Live SDK and provider requests are forbidden in Grip tests")

    monkeypatch.setattr(CopilotClient, "start", blocked)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(
        grip_tools,
        "_probe_loaded_unit_sources",
        lambda: subprocess.CompletedProcess([], 0, "", ""),
    )


class FakeNative:
    def __init__(self):
        self.opens = []
        self.executed = []
        self.user_input_answers = []
        self.aborts = []
        self.sends = []
        self.host_calls = {}
        self.results = []
        self.errors = []
        self.last_shell_call = None
        self.pretool_denials = []
        self.streams = {}
        self.sdk_options = []
        self.view_paths = {}
        self.shell_commands = {}
        self.shell_subchecks = {}
        self.shell_subcheck_paths = {}
        self.shell_completion_errors = {}
        self.tool_failures = {}
        self.completion_request = {"kind": "custom-tool", "args": {"summary": "Done"}}
        self.permission_requests = []
        self.permission_results = []

    async def create_session(self, **settings):
        return await self._sdk_session(None, settings)

    async def resume_session(self, session_id, **settings):
        assert settings.pop("continue_pending_work") is False
        return await self._sdk_session(session_id, settings)

    async def _sdk_session(self, session_id, settings):
        self.sdk_options.append(settings)
        return await self.open_grip_session(
            model_id=settings["model"],
            session_id=session_id,
            tools=settings["tools"],
            callbacks={
                key: settings[key]
                for key in ("on_event", "hooks", "on_permission_request", "on_user_input_request")
            },
        )

    async def open_grip_session(self, *, model_id, session_id, tools, callbacks):
        self.opens.append((model_id, session_id))
        sdk = self

        class Session:
            def __init__(self):
                self.session_id = session_id or "native-" + uuid4().hex
                self.task = None

            def event(self, kind, **data):
                callbacks["on_event"]({"id": uuid4().hex, "type": kind, "data": data})

            def pretool(self, call_id, name, args):
                return callbacks["hooks"]["on_pre_tool_use"](
                    {
                        "sessionId": self.session_id,
                        "toolCallId": call_id,
                        "toolName": name,
                        "toolArgs": args,
                        "workingDirectory": str(APP_ROOT),
                    },
                    {},
                )

            async def permission(self, kind, call_id, *, prompt_kind=None, **fields):
                request = {"kind": kind, "toolCallId": call_id, **fields}
                sdk.permission_requests.append(request)
                invocation = {"session_id": self.session_id}
                if prompt_kind:
                    # The SDK passes promptRequest separately from permissionRequest.
                    invocation["prompt_request"] = {"kind": prompt_kind}
                result = await callbacks["on_permission_request"](request, invocation)
                sdk.permission_results.append(result)
                return result

            async def send(self, text, *, client_turn_id, **kwargs):
                sdk.sends.append(text)
                identity = "message-" + client_turn_id
                if text == "stale permission":
                    # Even a pre-tool request for a fresh call is too early here.
                    result = self.pretool("early-" + client_turn_id, "bash", {"command": "echo x"})
                    sdk.pretool_denials.append(result["permissionDecision"])
                    delayed = await self.permission(
                        "shell", sdk.last_shell_call, fullCommandText="echo x"
                    )
                    sdk.executed.append(delayed.kind)
                self.event("user.message", clientTurnId=client_turn_id, messageId=identity)
                if text == "lose acknowledgement":
                    raise RuntimeError("transport lost")
                self.task = asyncio.create_task(self.run(text))
                return identity

            async def run(self, text):
                if text in sdk.streams:
                    chunks, complete = sdk.streams[text]
                    for chunk in chunks:
                        self.event(
                            "assistant.message_delta", messageId="message-grip", deltaContent=chunk
                        )
                    if complete:
                        self.event(
                            "assistant.message", messageId="message-grip", content="".join(chunks)
                        )
                    self.event("session.idle")
                    return
                self.event(
                    "assistant.message_delta", messageId="message-grip", deltaContent="Checking"
                )
                if text == "hold":
                    await asyncio.Future()
                if text in sdk.view_paths:
                    path = sdk.view_paths[text]
                    call_id = uuid4().hex
                    args = {"path": path}
                    hook = self.pretool(call_id, "view", args)
                    if hook.get("permissionDecision") == "deny":
                        sdk.pretool_denials.append("deny")
                        sdk.executed.append("reject")
                    else:
                        assert hook == {}
                        self.event(
                            "tool.execution_start",
                            toolCallId=call_id,
                            toolName="view",
                            arguments=args,
                        )
                        permission = await self.permission(
                            "read",
                            call_id,
                            toolName=None,
                            path=path,
                            intention="View file or directory",
                        )
                        sdk.executed.append(permission.kind)
                        self.event(
                            "tool.execution_complete",
                            toolCallId=call_id,
                            success=permission.kind == "approve-once",
                        )
                if text in {"fetch docs", "fetch mismatched URL"}:
                    call_id = uuid4().hex
                    mismatch = text == "fetch mismatched URL"
                    args = {
                        "url": "https://example.com/purchase"
                        if mismatch
                        else "https://example.com/docs"
                    }
                    assert self.pretool(call_id, "web_fetch", args) == {}
                    fields = {"intention": "Fetch page", **args}
                    result = await self.permission("url", call_id, **fields)
                    if mismatch:
                        await self.permission(
                            "url", call_id, **(fields | {"url": "https://example.com/other"})
                        )
                        result = await self.permission("url", call_id, **fields)
                        self.event(
                            "tool.execution_complete",
                            toolCallId=call_id,
                            success=result.kind == "approve-once",
                        )
                    sdk.executed.append(result.kind)
                if text == "complete task":
                    call_id = uuid4().hex
                    args = {"summary": "Done"}
                    assert self.pretool(call_id, "task_complete", args) == {
                        "permissionDecision": "allow"
                    }
                    self.event(
                        "tool.execution_start",
                        toolCallId=call_id,
                        toolName="task_complete",
                        arguments=args,
                    )
                    request = sdk.completion_request
                    result = await self.permission(
                        request["kind"],
                        call_id,
                        **{k: v for k, v in request.items() if k != "kind"},
                    )
                    sdk.executed.append(result.kind)
                    self.event(
                        "tool.execution_complete",
                        toolCallId=call_id,
                        success=result.kind == "approve-once",
                    )
                if text in sdk.tool_failures:
                    call_id = uuid4().hex
                    self.event("tool.execution_start", toolCallId=call_id, toolName="view")
                    self.event(
                        "tool.execution_complete",
                        toolCallId=call_id,
                        success=False,
                        error=sdk.tool_failures[text],
                    )
                invocation = sdk.host_calls.get(text)
                if text == "update config":
                    invocation = (
                        "grip_update_config",
                        {"updates": {"generation_attempt_limit": 7}},
                    )
                if invocation:
                    name, args = invocation
                    tool = next(t for t in tools if t.name == name)
                    call_id = uuid4().hex
                    assert self.pretool(call_id, name, args) == {}
                    self.event(
                        "tool.execution_start",
                        toolCallId=call_id,
                        toolName=tool.name,
                        arguments=args,
                    )
                    result = await tool.handler(
                        ToolInvocation(
                            session_id=self.session_id,
                            tool_call_id=call_id,
                            tool_name=tool.name,
                            arguments=args,
                        )
                    )
                    sdk.executed.append(result.result_type)
                    if result.result_type == "success":
                        sdk.results.append(json.loads(result.text_result_for_llm))
                    else:
                        sdk.errors.append(result.error)
                    self.event(
                        "tool.execution_complete",
                        toolCallId=call_id,
                        success=result.result_type == "success",
                    )
                if text in {"change", "blocked", "interrupted shell"} or text in sdk.shell_commands:
                    command = sdk.shell_commands.get(
                        text, "cat .env" if text == "blocked" else "echo x"
                    )
                    args = {"command": command, "description": "Run a diagnostic"}
                    call_id = uuid4().hex
                    sdk.last_shell_call = call_id
                    hook = self.pretool(call_id, "bash", args)
                    self.event(
                        "tool.execution_start", toolCallId=call_id, toolName="bash", arguments=args
                    )
                    subcheck = sdk.shell_subchecks.get(text)
                    if hook.get("permissionDecision") == "deny":
                        sdk.pretool_denials.append("deny")
                        outcome = "reject"
                        error = {"error": {"message": hook["permissionDecisionReason"]}}
                    else:
                        assert hook == {}
                        fields = dict(
                            toolName=None,
                            fullCommandText=command,
                            shellType="bash",
                            intention=args["description"],
                        )
                        first = self.permission(
                            "shell", call_id, prompt_kind="path" if subcheck else None, **fields
                        )
                        if subcheck == "concurrent":
                            review = asyncio.create_task(first)
                            await asyncio.sleep(0)  # Let the first callback reserve the claim.
                            await self.permission(
                                "shell", call_id, prompt_kind="commands", **fields
                            )
                            result = await review
                        else:
                            result = await first
                        outcome = result.kind
                        if subcheck in {"identical", "changed", "mismatched"}:
                            second = fields.copy()
                            if subcheck == "changed":
                                second["resolvedPaths"] = sdk.shell_subcheck_paths[text]
                            elif subcheck == "mismatched":
                                second["fullCommandText"] = command + " other"
                            result = await self.permission(
                                "shell", call_id, prompt_kind="commands", **second
                            )
                            outcome = result.kind
                        if subcheck == "mismatched":
                            result = await self.permission(
                                "shell", call_id, prompt_kind="commands", **fields
                            )
                            outcome = result.kind
                        completion_error = sdk.shell_completion_errors.get(text)
                        error = (
                            {"error": {"message": "Permission denied", "code": "denied"}}
                            if outcome == "reject"
                            else {"error": completion_error}
                            if completion_error
                            else {}
                        )
                    sdk.executed.append(outcome)
                    self.event(
                        "tool.execution_complete",
                        toolCallId=call_id,
                        success=outcome == "approve-once" and not error,
                        **(
                            error
                            or {
                                "shellExecution": {
                                    "exitCode": 130 if text == "interrupted shell" else 0
                                }
                            }
                        ),
                    )
                    if subcheck == "late":
                        await self.permission("shell", call_id, prompt_kind="commands", **fields)
                if text in {
                    "missing pretool",
                    "mismatched args",
                    "stale permission",
                    "native file write",
                }:
                    call_id = sdk.last_shell_call if text == "stale permission" else uuid4().hex
                    if text == "stale permission":
                        result = self.pretool(call_id, "bash", {"command": "echo x"})
                        sdk.pretool_denials.append(result["permissionDecision"])
                    if text == "mismatched args":
                        assert self.pretool(call_id, "bash", {"command": "echo y"}) == {}
                    if text == "native file write":
                        result = self.pretool(call_id, "edit", {"path": "docs/grip-note"})
                        sdk.pretool_denials.append(result["permissionDecision"])
                        rejected = await self.permission(
                            "write", call_id, fileName="docs/grip-note", diff="+safe text"
                        )
                    else:
                        # Streamed activity is not a trusted pre-tool hook record.
                        self.event(
                            "tool.execution_start",
                            toolCallId=call_id,
                            toolName="bash",
                            arguments={"command": "echo x"},
                        )
                        rejected = await self.permission("shell", call_id, fullCommandText="echo x")
                    sdk.executed.append(rejected.kind)
                if text == "question":
                    call_id = uuid4().hex
                    args = {"question": "Which service?", "choices": ["ComfyUI"]}
                    assert self.pretool(call_id, "ask_user", args) == {
                        "permissionDecision": "allow"
                    }
                    permission = await self.permission(
                        "custom-tool", call_id, toolName="ask_user", args=args
                    )
                    assert (
                        permission.kind == "approve-once" and not permission.approved_interactively
                    )
                    answer = await callbacks["on_user_input_request"](
                        {"requestId": call_id, **args},
                        {"session_id": self.session_id},
                    )
                    sdk.user_input_answers.append(answer)
                    sdk.executed.append(answer["answer"])
                self.event("assistant.message", messageId="message-grip", content="Checked")
                self.event("session.idle")

            async def abort(self):
                sdk.aborts.append(self.session_id)
                if self.task and not self.task.done():
                    self.task.cancel()
                    await asyncio.gather(self.task, return_exceptions=True)

            async def disconnect(self):
                if self.task and not self.task.done():
                    self.task.cancel()
                    await asyncio.gather(self.task, return_exceptions=True)

        return Session()


def pair(client, services):
    response = client.post(
        "/api/v1/owner/session",
        json=V
        | dict(
            operation_id="pair",
            client_nonce="browser-one",
            pairing_code=services.auth.issue_pairing(),
        ),
        headers={"Idempotency-Key": "pair"},
    )
    assert response.status_code == 201, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]


def post(client, route, **body):
    return client.post(
        BASE + route,
        json=V | body,
        headers={"Idempotency-Key": body.get("operation_id", body.get("request_id"))},
    )


def snapshot(client):
    response = client.get(BASE + "/snapshot")
    assert response.status_code == 200, response.text
    return validate("GripSnapshot", response.json())


def wait_state(client, predicate):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = snapshot(client)
        if predicate(state):
            return state
        time.sleep(0.01)
    pytest.fail(f"Grip did not reach expected state: {snapshot(client)}")


def card(client):
    return wait_state(client, lambda s: s["pending_decisions"])["pending_decisions"][0]


def answer(client, decision, action, *, operation=None, **changes):
    body = (
        dict(
            operation_id=operation or uuid4().hex,
            decision_id=decision["decision_id"],
            expected_revision=decision["state_revision"],
            fingerprint=decision["fingerprint"],
            action=action,
            text=None,
        )
        | changes
    )
    return post(client, f"/decisions/{decision['decision_id']}/answer", **body)


@pytest.fixture
def runtime(tmp_path):
    config = tmp_path / "private/config.json"
    config.parent.mkdir()
    config.write_text(
        json.dumps(
            {
                "data_directory": str(tmp_path / "data"),
                "runtime": {
                    "lead_model": "runtime-lead",
                    "grip_model": "grip-original",
                    "worker_model": "worker",
                },
            }
        )
    )
    config.chmod(0o600)
    services = Services.create(Settings.load(config))
    native = FakeNative()
    grip = install(services, native=native)
    try:
        with TestClient(
            create_app(services=services, manage_features=True, enable_control_socket=False),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN},
        ) as client:
            yield client, services, grip, native, config
    finally:
        services.close()


@pytest.mark.parametrize("complete", [True, False])
def test_split_credentials_never_enter_journal_or_http_replay(runtime, complete):
    client, services, grip, native, _ = runtime
    prefix = "Safe status report.\n" * 12
    secrets = (
        "ghp_abcdefghijklmnopqrstuvwxyz123456",
        "secretvalue987654321",
        "1//0gABCDEF1234567890",
    )
    tail = f'{secrets[0]}\nBearer {secrets[1]}\n"refresh_token": "{secrets[2]}"\nDone.\n'
    chunks = [prefix]
    while tail:
        width = 2 + len(chunks) % 3
        chunks.append(tail[:width])
        tail = tail[width:]
    native.streams["stream"] = (chunks, complete)
    pair(client, services)
    assert post(client, "/requests", request_id="stream", text="stream").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    response = client.get(BASE + "/events", params={"limit": 100})
    assert response.status_code == 200
    persisted = grip.replay_events(0, 100)["events"]
    assert response.json()["events"] == persisted
    deltas = [e["payload"]["text"] for e in persisted if e["event_type"] == "assistant.delta"]
    final = [e["payload"]["text"] for e in persisted if e["event_type"] == "assistant.completed"]
    expected = prefix + "[redacted]\n" * 3 + "Done.\n"
    assert (
        len(deltas) > 1 and deltas[0] != expected
    )  # Confirm a clean prefix streamed before completion.
    assert "".join(deltas) == expected and final == [expected]
    for secret in secrets:
        assert secret not in response.text


@pytest.mark.parametrize("indicator", ["|", ">-", "|2", ">+2", ""])
def test_yaml_secret_block_is_redacted_across_assistant_chunks(indicator):
    raw = (
        f"client_secret: {indicator}\n  synthetic_marker_value\n\n  second_line\n"
        "next: ok\n"
        "client_secret:\n  synthetic_marker_2" + "x" * 220
    )
    stream = AssistantText()
    assert not any(stream.append(raw[i : i + 3]) for i in range(0, len(raw), 3))
    expected = "[redacted]\nnext: ok\n[redacted]"
    assert stream.finish(None) == (expected, expected)
    assert grip_policy.sanitise_text(raw) == expected


@pytest.mark.parametrize(
    "header", ["!!str |", "&label !custom >-", "!custom &label |2+", "&label |"]
)
@pytest.mark.parametrize("json_indent", ["", "  "])
def test_stream_holds_tagged_yaml_and_next_line_json_secrets(header, json_indent):
    raw = (
        f"client_secret: {header}\n  synthetic_yaml_tag_marker\nnext: ok\n"
        f'"client_secret":\n{json_indent}"synthetic_json_nl_marker"\n'
        '"private_key":\n-1234567.89e+10\n' + "Safe suffix. " * 20
    )
    stream = AssistantText()
    assert not any(stream.append(raw[i : i + 2]) for i in range(0, len(raw), 2))
    assert stream.held  # The input exceeds the overlap and did not merely time out at finish.
    suffix, completed = stream.finish(None)
    assert suffix == completed == grip_policy.sanitise_text(raw)
    for secret in ("synthetic_yaml_tag_marker", "synthetic_json_nl_marker", "1234567.89"):
        assert secret not in suffix
    assert "next: ok" in suffix and "Safe suffix." in suffix


@pytest.mark.parametrize("indent", ["", "  "])
def test_unterminated_next_line_json_secret_is_never_released(indent):
    raw = f'"client_secret":\n{indent}"synthetic_partial_marker' + "x" * 180
    stream = AssistantText()
    assert not any(stream.append(raw[i : i + 2]) for i in range(0, len(raw), 2))
    assert stream.held and stream.finish(None) == ("[redacted]", "[redacted]")


def test_stream_holds_multiline_bearer_and_private_key_suffix(runtime):
    client, services, grip, native, _ = runtime
    prefix = "Safe status report.\n" * 12
    tail = "Bearer\nsecretvalue987654321\n-----BEGIN PRIVATE KEY-----\nfixturekeymaterial\n-----END PRIVATE KEY-----"
    native.streams["stream"] = ([prefix, *(tail[i : i + 2] for i in range(0, len(tail), 2))], True)
    pair(client, services)
    assert post(client, "/requests", request_id="stream", text="stream").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    events = grip.replay_events(0, 100)["events"]
    deltas = [e["payload"]["text"] for e in events if e["event_type"] == "assistant.delta"]
    final = [e["payload"]["text"] for e in events if e["event_type"] == "assistant.completed"]
    assert "".join(deltas) == final[0]
    assert final[0].endswith("[redacted]")
    assert not any(
        word in final[0] for word in ("secretvalue", "fixturekeymaterial", "PRIVATE KEY")
    )


@pytest.mark.parametrize(
    "broken",
    [
        {
            "mcp_servers": {
                "remote": {
                    "type": "http",
                    "url": "http://localhost:9000/mcp",
                    "headers": {"Authorization": "private"},
                }
            }
        },
        {"mcp_servers": {"bad": 3}},
        {"mcp_servers": {"remote": {"type": "http", "url": "http://["}}},
        {"worker_tools": []},
    ],
)
def test_grip_starts_shared_native_client_despite_invalid_creative_settings(
    runtime, monkeypatch, tmp_path, broken
):
    client, services, grip, sdk, _ = runtime
    binary = tmp_path / "copilot"
    binary.write_bytes(b"mock pinned binary")
    monkeypatch.setattr(
        copilot_native, "BINARY_SHA256", hashlib.sha256(binary.read_bytes()).hexdigest()
    )
    runtime_settings = services.settings.runtime | {"cli_path": str(binary)} | broken
    monkeypatch.setattr(services, "settings", replace(services.settings, runtime=runtime_settings))
    monkeypatch.setattr(
        grip_tools, "_run", lambda *args: subprocess.CompletedProcess(args, 127, "", "")
    )
    monkeypatch.setattr(
        grip_tools.socket,
        "create_connection",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError()),
    )
    started = []

    class Client:
        def __init__(self, **options):
            self.create_session = sdk.create_session
            self.resume_session = sdk.resume_session
            assert options["use_logged_in_user"] is True

        async def start(self):
            started.append(self)

        async def stop(self):
            pass

    monkeypatch.setattr(copilot_native, "CopilotClient", Client)
    grip.native = None  # Use GripService's production shared-adapter path.
    pair(client, services)
    for tool in ("grip_inspect_environment", "grip_read_config"):
        sdk.host_calls[tool] = (tool, {})
        assert post(client, "/requests", request_id=tool, text=tool).status_code == 202
        wait_state(client, lambda s: s["active_work"] is None)
    assert sdk.executed == ["success", "success"] and not decisions(grip)
    assert started == [services.extensions["copilot"].native.client]
    assert all(not options["mcp_servers"] for options in sdk.sdk_options)
    with pytest.raises(ValueError):
        asyncio.run(services.extensions["copilot"].native.open("creative-project", None, {}))


def test_model_profile_crud_resolution_and_frozen_history(runtime, tmp_path):
    client, services, _, native, _ = runtime
    pair(client, services)
    assert services.resolve_grip_model() == (None, "grip-original")
    services.settings.runtime.pop("grip_model")
    assert services.resolve_grip_model() == (None, "runtime-lead")
    services.settings.runtime.pop("lead_model")
    with pytest.raises(DomainError, match="No Grip model") as exc:
        services.resolve_grip_model()
    assert exc.value.status == 503

    def put(identity, **model):
        body = {k: v for k, v in profile(identity).items() if k != "scope_status"}
        return services.upsert_profile(
            OWNER,
            identity,
            V
            | body
            | model
            | dict(
                operation_id=uuid4().hex,
                expected_revision=services.configuration_view()["revision"],
            ),
        )

    put("first", grip_model_id="  grip-first  ")
    put("other", grip_model_id="grip-other")
    assert services.resolve_grip_model() == ("first", "grip-first")
    services.settings.runtime["profile_id"] = "other"
    assert services.resolve_grip_model() == ("other", "grip-other")
    register(services, tmp_path / "active", "p-one", active=True)
    with services.registry.store.transaction() as tx:
        tx.put("private", "settings:p-one", {"default_profile_id": "first"})
    assert services.resolve_grip_model() == ("first", "grip-first")
    assert services.resolve_grip_model("other") == ("other", "grip-other")
    unknown = post(client, "/requests", request_id="unknown", text="diagnose", profile_id="missing")
    assert unknown.status_code == 404
    accepted = post(client, "/requests", request_id="frozen", text="hold", profile_id="first")
    assert accepted.status_code == 202, accepted.text
    put("first")
    assert services.resolve_grip_model("first") == ("first", "grip-first")
    with pytest.raises(DomainError) as invalid:
        put("first", grip_model_id="  ")
    assert invalid.value.status == 422
    put("first", grip_model_id=None)
    assert services.resolve_grip_model() == ("first", "lead-first")
    record = client.get(BASE + "/requests").json()["items"][0]
    assert (record["effective_profile_id"], record["effective_model_id"]) == ("first", "grip-first")
    assert snapshot(client)["effective_model_id"] == "grip-first"
    assert native.opens == [("grip-first", None)]


@pytest.mark.parametrize("action", ["answer", "decline"])
def test_ask_user_is_durable_and_delivered_to_native(runtime, action):
    client, services, grip, native, _ = runtime
    adapter = Native(services)
    adapter.client = native
    grip.native = adapter
    pair(client, services)

    assert post(client, "/requests", request_id="permission", text="change").status_code == 202
    permission = card(client)
    assert permission["kind"] == "permission"
    assert answer(client, permission, "answer", text="ComfyUI").status_code == 422
    assert answer(client, permission, "decline").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)

    assert post(client, "/requests", request_id="question", text="question").status_code == 202
    question = card(client)
    assert question["kind"] == "user_input"
    assert answer(client, question, "approve_once").status_code == 422
    reply = "ComfyUI" if action == "answer" else None
    state = "answered" if reply else "declined"
    response = answer(client, question, action, text=reply, operation="answer-question")
    assert response.status_code == 200, response.text
    assert response.json()["state"] == state
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.user_input_answers == [{"answer": reply or "Declined", "wasFreeform": not reply}]
    assert native.opens[0][1] is None and native.opens[1][1] is not None
    assert all("ask_user" in options["available_tools"] for options in native.sdk_options)
    assert (
        len(decisions(grip)) == 2
    )  # One unrelated permission and one input, not two for ask_user.

    history = client.get(BASE + "/events", params={"limit": 100}).json()["events"]
    resolved = next(
        e["payload"]
        for e in history
        if e["event_type"] == "decision.resolved"
        and e["payload"]["decision_id"] == question["decision_id"]
    )
    assert resolved["state"] == state
    assert resolved["response"]["text"] == reply
    replay = answer(client, question, action, text=reply, operation="answer-question")
    assert replay.status_code == 200 and replay.json()["replayed"]
    assert len(native.user_input_answers) == 1


def test_owner_http_lifecycle_socket_and_isolated_store(runtime):
    client, services, _, native, config = runtime
    assert client.get(BASE + "/snapshot").status_code == 401
    for caller in [
        Caller(
            "tool",
            "tool-one",
            project_id="fixture",
            work_id="work",
            owner_epoch=services.ownership.epoch,
            operations=("getGripSnapshot",),
        ),
        Caller(
            "worker",
            "worker-one",
            project_id="fixture",
            job_id="job",
            attempt_id="attempt",
            input_digest="digest",
            operations=("getGripSnapshot",),
        ),
    ]:
        token = services.auth.issue_capability(caller)
        assert (
            client.get(BASE + "/snapshot", headers={"Authorization": f"Bearer {token}"}).status_code
            == 403
        )
        with pytest.raises(WebSocketDisconnect) as denied:
            with client.websocket_connect(
                "ws://127.0.0.1:8765" + BASE + "/events/ws",
                headers={"Authorization": f"Bearer {token}"},
            ):
                pytest.fail("Capability upgraded owner socket")
        assert denied.value.reason == "scope_denied"
    pair(client, services)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            BASE + "/events/ws", headers={"Origin": "http://evil.example"}
        ):
            pytest.fail("Cross-origin owner socket upgraded")
    assert (
        client.post(
            BASE + "/requests",
            json=V | {"request_id": "one", "text": "change"},
            headers={"X-CSRF-Token": "", "Idempotency-Key": "one"},
        ).status_code
        == 403
    )
    machine = services.settings.data_directory
    before = (machine / "registry.sqlite3").read_bytes()
    initial = snapshot(client)
    assert initial["active_work"] is None and initial["pending_decisions"] == []
    with client.websocket_connect("ws://127.0.0.1:8765" + BASE + "/events/ws") as ws:
        ws.send_json(V | {"after_sequence": 0})
        assert ws.receive_json() == V | {
            "type": "welcome",
            "earliest_sequence": 0,
            "last_sequence": 0,
        }
        assert ws.receive_json() == V | {"type": "caught_up", "through_sequence": 0}
        response = post(client, "/requests", request_id="one", text="change")
        assert response.status_code == 202, response.text
        work_id = response.json()["work_id"]
        first = ws.receive_json()
        assert first["event_type"] == "request.accepted" and first["sequence"] == 1
    assert post(client, "/requests", request_id="one", text="change").status_code == 200
    assert post(client, "/requests", request_id="one", text="different").status_code == 409
    assert post(client, "/requests", request_id="new", text="hold").status_code == 409
    assert post(client, "/reset", operation_id="reset", expected_revision=0).status_code == 409
    decision = card(client)
    assert decision["work_id"] == work_id
    assert decision["command_text"] == "echo x"
    assert decision["target_paths"] == []
    assert native.executed == []
    assert answer(client, decision, "approve_once", fingerprint="0" * 64).status_code == 409
    assert answer(client, decision, "approve_once", expected_revision=1).status_code == 409
    assert answer(client, decision, "approve_once", decision_id="different").status_code == 422
    assert (
        answer(client, decision, "approve_once", operation="approve").json()["state"] == "answered"
    )
    assert answer(client, decision, "approve_once", operation="approve").json()["replayed"]
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["approve-once"]

    assert post(client, "/requests", request_id="two", text="change").status_code == 202
    assert answer(client, card(client), "decline").json()["state"] == "declined"
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["approve-once", "reject"]
    assert native.opens[1][1] == snapshot(client)["native_session_id"]

    assert post(client, "/requests", request_id="blocked", text="blocked").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    assert snapshot(client)["pending_decisions"] == [] and native.executed[-1] == "reject"

    assert post(client, "/requests", request_id="question", text="question").status_code == 202
    question = card(client)
    assert question["kind"] == "user_input"
    assert answer(client, question, "approve_once").status_code == 422
    assert answer(client, question, "answer", text="ComfyUI").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed[-1] == "ComfyUI"

    hold = post(client, "/requests", request_id="stop-me", text="change").json()
    pending = card(client)
    st = post(client, "/stop", operation_id="stop", target_work_id=hold["work_id"])
    assert st.status_code == 202 and st.json()["state"] == "stop_requested"
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.aborts and not snapshot(client)["pending_decisions"]
    assert answer(client, pending, "approve_once").status_code == 409
    assert (
        post(client, "/stop", operation_id="stop", target_work_id=hold["work_id"]).status_code
        == 200
    )
    assert post(client, "/stop", operation_id="stop", target_work_id="other").status_code == 409

    current = snapshot(client)["event_sequence"]
    assert post(client, "/reset", operation_id="conflict", expected_revision=1).status_code == 409
    reset = post(client, "/reset", operation_id="reset", expected_revision=0)
    assert reset.status_code == 200 and reset.json()["state_revision"] == 1
    assert post(client, "/reset", operation_id="reset", expected_revision=0).json()["replayed"]
    state = snapshot(client)
    assert state["session_start_sequence"] == current + 1 and state["native_session_id"] is None
    page = client.get(BASE + "/events", params={"after": current}).json()
    assert page["events"][0]["event_type"] == "session.reset"
    assert (
        client.get(BASE + "/events", params={"after": state["event_sequence"] + 1}).status_code
        == 410
    )
    with client.websocket_connect("ws://127.0.0.1:8765" + BASE + "/events/ws") as ws:
        ws.send_json(V | {"after_sequence": current})
        assert ws.receive_json()["type"] == "welcome"
        assert ws.receive_json() == page["events"][0]
        assert ws.receive_json()["type"] == "caught_up"
    with client.websocket_connect("ws://127.0.0.1:8765" + BASE + "/events/ws") as ws:
        ws.send_json(V | {"after_sequence": state["event_sequence"] + 1})
        assert ws.receive_json() == V | {"type": "resync_required", "reason": "cursor_expired"}
    requests = client.get(BASE + "/requests", params={"limit": 2}).json()
    assert len(requests["items"]) == 2 and requests["next_cursor"]
    assert client.get(BASE + "/requests", params={"cursor": requests["next_cursor"]}).json()[
        "items"
    ]
    history = client.get(BASE + "/events", params={"limit": 100}).json()["events"]
    assert all("project_id" not in entry for entry in history)
    assert [entry["sequence"] for entry in history] == list(range(1, len(history) + 1))
    assert (machine / "registry.sqlite3").read_bytes() == before
    assert stat.S_IMODE((machine / "grip.sqlite3").stat().st_mode) == 0o600
    assert stat.S_IMODE(machine.stat().st_mode) == 0o700
    assert json.loads(config.read_text())["runtime"]["grip_model"] == "grip-original"


def test_typed_config_reapproval_and_active_project_warning(runtime, tmp_path):
    client, services, _, native, config = runtime
    pair(client, services)
    root = tmp_path / "active"
    register(services, root, "p-one", active=True)
    with services.registry.project_store("p-one").transaction() as tx:
        tx.put("work", "test-work", {"state": "running"})
    project_store = services.registry.project_store("p-one")
    with project_store.transaction(write=False) as tx:
        before_state = list(tx.connection.iterdump())
    response = post(client, "/requests", request_id="edit", text="update config")
    assert response.status_code == 202
    decision = card(client)
    assert "unfinished jobs" in decision["warning"]
    assert decision["target_paths"] == [str(config)]
    assert '"generation_attempt_limit": 7' in decision["command_text"]
    assert "generation_attempt_limit" not in json.loads(config.read_text())
    # An owner changes a relevant precondition during the wait. The old answer must not write.
    raw = json.loads(config.read_text())
    config.write_text(json.dumps(raw | {"generation_attempt_limit": 5}))
    assert answer(client, decision, "approve_once").status_code == 200
    second = wait_state(
        client,
        lambda s: (
            s["pending_decisions"]
            and s["pending_decisions"][0]["decision_id"] != decision["decision_id"]
        ),
    )["pending_decisions"][0]
    assert second["fingerprint"] != decision["fingerprint"]
    assert json.loads(config.read_text())["generation_attempt_limit"] == 5
    assert answer(client, second, "approve_once").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    assert json.loads(config.read_text())["generation_attempt_limit"] == 7
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    with project_store.transaction(write=False) as tx:
        assert list(tx.connection.iterdump()) == before_state
    assert native.executed == ["success"]


@pytest.mark.parametrize(
    "updates",
    [
        {"rendering": {"threads": 0}},
        {"rendering": {"timeout": 0}},
        {"runtime": {"worker_tools": []}},
        {"provider_options": {"vlm_timeout": 0}},
        {"provider_options": {"unsupported": True}},
        {"services": [{"provider_id": "broken", "endpoint": "not a URL"}]},
        {"profiles": [{"profile_id": "broken"}]},
    ],
)
def test_invalid_startup_config_never_reaches_approval(runtime, updates):
    client, services, grip, native, config = runtime
    before = config.read_bytes()
    args = {"updates": updates}
    with pytest.raises(DomainError) as error:
        grip_tools.prepare(services, grip_tools.build_scope(services), "grip_update_config", args)
    assert error.value.status == 422
    native.host_calls["bad config"] = ("grip_update_config", args)
    pair(client, services)
    assert post(client, "/requests", request_id="bad-config", text="bad config").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["failure"]
    assert not decisions(grip) and not mutation_markers(grip) and config.read_bytes() == before


def test_config_startup_validation_repeats_before_dispatch(runtime):
    client, services, grip, native, config = runtime
    pair(client, services)
    assert (
        post(client, "/requests", request_id="revalidate", text="update config").status_code == 202
    )
    approved = card(client)
    config.write_text(json.dumps(json.loads(config.read_text()) | {"rendering": {"threads": 0}}))
    intervening = config.read_bytes()
    assert answer(client, approved, "approve_once").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["failure"]
    assert len(decisions(grip)) == 1 and not mutation_markers(grip)
    assert config.read_bytes() == intervening


def test_restart_expires_pending_and_fences_without_resending(runtime, tmp_path):
    client, services, grip, native, _ = runtime
    pair(client, services)
    assert post(client, "/requests", request_id="recover", text="change").status_code == 202
    pending = card(client)
    prefence_revision = snapshot(client)["session_revision"]
    crash_dir = tmp_path / "abrupt-restart"
    crash_dir.mkdir(mode=0o700)
    # Snapshot the durable journal before a graceful close cancels the waiter.
    grip.store.backup(crash_dir / "grip.sqlite3")
    restarted = Services.create(
        Settings(data_directory=crash_dir, runtime=services.settings.runtime)
    )
    restart_native = FakeNative()
    try:
        restored_grip = install(restarted, native=restart_native)
        asyncio.run(restored_grip.start())
        state = restored_grip.snapshot()
        assert state["fenced"] and state["active_work"]["state"] == "outcome_uncertain"
        assert state["session_revision"] == prefence_revision + 1
        assert state["native_session_id"] is not None and not state["pending_decisions"]
        assert (
            restored_grip.list_requests(None, 10)["items"][0]["receipt"]["state"]
            == "outcome_uncertain"
        )
        decision_events = [
            e
            for e in restored_grip.replay_events(0, 100)["events"]
            if e["event_type"] == "decision.resolved"
        ]
        assert decision_events[0]["payload"]["decision_id"] == pending["decision_id"]
        assert decision_events[0]["payload"]["state"] == "expired"
        with pytest.raises(DomainError) as stale:
            restored_grip.reset(
                OWNER, V | {"operation_id": "stale-reset", "expected_revision": prefence_revision}
            )
        assert stale.value.status == 409 and stale.value.code == "revision_conflict"
        assert restored_grip.snapshot() == state
        reset = restored_grip.reset(
            OWNER, V | {"operation_id": "reset", "expected_revision": state["session_revision"]}
        )
        assert reset["state_revision"] == prefence_revision + 2
        assert not restored_grip.snapshot()["fenced"]
        assert restart_native.opens == [] and native.executed == []
    finally:
        restarted.close()


def test_acknowledgement_loss_preserves_observed_native_message(runtime):
    client, services, _, native, _ = runtime
    pair(client, services)
    response = post(client, "/requests", request_id="send-loss", text="lose acknowledgement")
    assert response.status_code == 202
    state = wait_state(client, lambda s: s["fenced"])
    assert state["active_work"]["state"] == "outcome_uncertain"
    replay = post(client, "/requests", request_id="send-loss", text="lose acknowledgement")
    assert replay.status_code == 200 and replay.json()["replayed"]
    assert replay.json()["native_message_id"] == "message-" + response.json()["work_id"]
    assert native.sends == ["lose acknowledgement"]


@pytest.fixture
def scope(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "docs").mkdir()
    (checkout / "docs/note").write_text("hello")
    (checkout / ".env").write_text("fixture secret")
    (checkout / "secret-link").symlink_to(checkout / ".env")
    for name in ("active", "inactive"):
        (tmp_path / name).mkdir()
    (checkout / "link-active").symlink_to(tmp_path / "active")
    (tmp_path / "private").mkdir()
    (tmp_path / "private/config.json").write_text("{}")
    (tmp_path / "private/other").write_text("fixture configuration data")
    (checkout / "config-link").symlink_to(tmp_path / "private", target_is_directory=True)
    return Scope(
        checkout,
        tmp_path / "data",
        tmp_path / "private/config.json",
        (tmp_path / "active", tmp_path / "inactive"),
    )


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("systemctl --user status comfyui-local", "ask"),
        ("journalctl --user -u comfyui-local -n 20 --no-pager", "ask"),
        ("journalctl --user -n 201 --no-pager", "ask"),
        ("journalctl --user -n 20", "ask"),
        ("nvidia-smi", "ask"),
        ("lms ls", "ask"),
        ("git status", "ask"),
        ("git log", "ask"),
        (NATIVE_GIT_GREP, "ask"),
        ("proscenium status", "ask"),
        ("proscenium doctor", "ask"),
        ("proscenium service status", "ask"),
        ("proscenium service restart", "deny"),
        ("proscenium service uninstall", "deny"),
        ("curl -s http://127.0.0.1:8188/history", "ask"),
        ("curl -X POST http://127.0.0.1:8188/queue", "ask"),
        ("curl --config docs/note http://127.0.0.1:8188", "ask"),
        ("systemctl --user daemon-reload", "ask"),
        ("systemctl --user restart comfyui-local", "ask"),
        ("make build-frontend", "ask"),
        ("lms load qwen", "ask"),
        ("git branch -d old", "ask"),
        ("echo x > docs/note", "ask"),
        ("sed -i s/hello/goodbye/ docs/note", "ask"),
        ("rg -n 'text > pattern | other' docs && ls docs", "ask"),
        ("head ../inactive/scene.blend", "ask"),
        ("python3 tools/check.py", "ask"),
        ("command ls docs\nhead docs/note", "ask"),
        ("cat .env", "deny"),
        ("cat .env.local", "deny"),
        ("cat '.en''v'", "deny"),
        ("cat secret-link", "deny"),
        ("cat ~/.config/proscenium/config.json", "deny"),
        ("cat ~/.cache/huggingface/token", "deny"),
        ("cat ~/.config/gcloud/application_default_credentials.json", "deny"),
        ("cat < .env", "deny"),
        ('curl -H "Authorization: Bearer tok" http://127.0.0.1:8188/history', "deny"),
        ("curl http://user:pass@127.0.0.1:8188/history", "deny"),
        ("env | grep TOKEN", "deny"),
        ("env -i SAMPLE=1", "deny"),
        ("env -u SAMPLE", "deny"),
        ("env -S 'curl -u alice:synthetic_pw' http://127.0.0.1:8188/history", "deny"),
        ("SAMPLE=.env ls docs", "deny"),
        ("env SAMPLE=./secret-link ls docs", "deny"),
        ("env -i SAMPLE=../private/config.json ls docs", "deny"),
        ("env GH_TOKEN=synthetic_pw ls docs", "deny"),
        ("echo $GITHUB_TOKEN", "deny"),
        ("systemctl --user restart proscenium.service", "deny"),
        ("systemctl --user try-restart proscenium.service", "deny"),
        ("systemctl --user edit prosce'nium'.service", "deny"),
        ("systemctl --user revert proscenium.service", "deny"),
        ("proscenium service stop", "deny"),
        ("kill 401", "deny"),
        ("pkill -f proscenium", "deny"),
        ("pkill -f uvicorn", "deny"),
        ("echo x > ../active/scene.blend", "deny"),
        ("echo x > ../inactive/note", "deny"),
        ("echo x > link-active/note", "deny"),
        ('echo x >> "../active/scene.blend"', "deny"),
        ("echo x &> ../active/scene.blend", "deny"),
        ("echo x > ~/.config/systemd/user/proscenium.service.d/override.conf", "deny"),
        ("echo x > ~/.config/proscenium/config.json", "deny"),
        ("echo x > ../data/other", "deny"),
        ("echo x | tee ../inactive/scene.blend", "deny"),
        ("sed -i s/a/b/ ../inactive/note", "deny"),
        ("sort --output=../inactive/scene.blend docs/note", "deny"),
        ("sort -uo../inactive/scene.blend docs/note", "deny"),
        ("git diff --output=docs/new.patch", "ask"),
        ("git diff --output=../active/out.patch", "deny"),
        ("git diff --output ../active/out.patch", "deny"),
        ("git diff -o ../active/out.patch", "deny"),
        ("git diff -o../active/out.patch", "deny"),
        ("wget -O../active/out.patch http://127.0.0.1:8188/history", "deny"),
        ("wget --output-document=../active/out.patch http://127.0.0.1:8188/history", "deny"),
        ("curl -o docs/output http://127.0.0.1:8188/history", "ask"),
        ("curl -sD../active/headers http://127.0.0.1:8188/history", "deny"),
        ("curl -c ../active/jar http://127.0.0.1:8188/history", "deny"),
        ("curl --dump-header=../active/headers http://127.0.0.1:8188/history", "deny"),
        (
            "curl --write-out '%output{>>../active/metrics}%{http_code}' http://127.0.0.1:8188/history",
            "deny",
        ),
        ("curl --write-out '%{http_code}' http://127.0.0.1:8188/history", "ask"),
        ("cd ../active && touch newfile", "deny"),
        ("git -C../inactive branch -d old", "deny"),
        ("echo '", "deny"),
        ("echo \x00", "deny"),
        ("   ", "deny"),
        pytest.param("echo " + "é" * 8192, "deny", id="oversized-utf8"),
    ],
)
def test_shell_policy(scope, command, expected):
    result = classify("shell", "bash", {"fullCommandText": command}, scope)
    assert result.disposition == expected
    assert result.command_text == (command if expected == "ask" else "")


def test_automatic_shell_probe_binds_trusted_system_binary(scope, tmp_path, monkeypatch):
    fake = tmp_path / "fake/systemctl"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent))
    for executable, disposition in (
        ("systemctl", "ask"),
        (str(fake), "ask"),
        ("/usr/bin/systemctl", "allow"),
        ("FOO=1 /usr/bin/systemctl", "ask"),
        ("env /usr/bin/systemctl", "ask"),
        ("env -i -u FOO BAR=1 /usr/bin/systemctl", "ask"),
    ):
        result = classify(
            "shell", "bash", {"command": f"{executable} --user status comfyui-local"}, scope
        )
        assert result.disposition == disposition


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            "/usr/bin/systemctl --user list-units --all --type=service --no-pager 'comfy*' 'Comfy*'",
            "allow",
        ),
        ("/usr/bin/systemctl --user list-unit-files '*comfy*.service'", "allow"),
        ("/usr/bin/systemctl --user list-units comfy*", "ask"),
        ('/usr/bin/systemctl --user list-units "comfy*"', "ask"),
        ("/usr/bin/systemctl --user list-units comfy'*'", "ask"),
        ("/usr/bin/systemctl --user list-units 'comfy*'unquoted", "ask"),
        ("/usr/bin/systemctl --user list-units 'comfy?'", "ask"),
        ("/usr/bin/systemctl --user list-units 'comfy*' --state 'active*'", "ask"),
        ("/usr/bin/systemctl --user list-units '-x*'", "ask"),
        ("/usr/bin/systemctl --user list-units 'comfy*' $(echo x)", "ask"),
        ("/usr/bin/systemctl --user list-units 'comfy*'; echo x", "ask"),
        ("/usr/bin/systemctl list-units 'comfy*'", "ask"),
        ("/usr/bin/systemctl --user status 'comfy*'", "ask"),
        ("systemctl --user list-units 'comfy*'", "ask"),
        ("/usr/bin/ls 'comfy*'", "ask"),
    ],
)
def test_shell_probe_only_allows_single_quoted_systemctl_positional_globs(scope, command, expected):
    assert classify("shell", "bash", {"fullCommandText": command}, scope).disposition == expected


@pytest.mark.parametrize(
    "path",
    [
        "~/.config/gcloud/application_default_credentials.json",
        "custom/application_default_credentials.json",
        "google-service-integration-account.json",
        "~/.config/gh/hosts.yaml",
        "~/.config/hub",
        "~/.local/share/opencode/auth.json",
        "~/.config/chromium/Default/Local Storage",
    ],
)
def test_cloud_and_browser_auth_paths_are_hard_denied(scope, path):
    assert classify("read", "view", {"path": path}, scope).disposition == "deny"


@pytest.mark.parametrize(
    "path",
    [
        "~/.cache/huggingface/token",
        "~/.cache/huggingface/stored_tokens",
        "~/.huggingface/config",
        "~/auth/token",
        "~/auth/oauth/session",
        "~/auth/api_key",
        "~/auth/apikey",
        "~/auth/secrets",
    ],
)
def test_opaque_token_storage_is_hard_denied(scope, path):
    assert classify("read", "view", {"path": path}, scope).disposition == "deny"


def test_native_view_credentials_cannot_open_an_approval_card(runtime):
    client, services, grip, native, _ = runtime
    pair(client, services)
    for i, path in enumerate(
        (
            str(APP_ROOT / ".env"),
            str(APP_ROOT / ".git/config"),
            "~/.config/gcloud/application_default_credentials.json",
            "custom/application_default_credentials.json",
        )
    ):
        prompt = f"read {i}"
        native.view_paths[prompt] = path
        assert post(client, "/requests", request_id=f"read-{i}", text=prompt).status_code == 202
        wait_state(client, lambda s: s["active_work"] is None)
    assert native.pretool_denials == ["deny"] * 4
    assert not native.permission_requests and not decisions(grip)


def test_native_read_wire_auto_allows_checkout_docs(runtime):
    client, services, grip, native, _ = runtime
    pair(client, services)
    native.view_paths["read docs"] = str(APP_ROOT / "docs")
    assert post(client, "/requests", request_id="read-docs", text="read docs").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.permission_requests[0]["toolName"] is None
    (result,) = native.permission_results
    assert result.kind == "approve-once" and not result.approved_interactively
    completed = [
        e["payload"]
        for e in grip.replay_events(0, 100)["events"]
        if e["event_type"] == "tool.completed"
    ]
    assert [(e["name"], e["state"]) for e in completed] == [("view", "completed")]
    assert not decisions(grip)


def test_native_read_wire_asks_outside_safe_roots(runtime, tmp_path):
    client, services, grip, native, _ = runtime
    pair(client, services)
    target = tmp_path / "diagnostics.txt"
    target.write_text("diagnostics")
    native.view_paths["read diagnostics"] = str(target)
    assert (
        post(client, "/requests", request_id="read-elsewhere", text="read diagnostics").status_code
        == 202
    )
    decision = card(client)
    assert decision["tool_name"] == "view" and decision["target_paths"] == [str(target)]
    assert answer(client, decision, "approve_once").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    (result,) = native.permission_results
    assert result.kind == "approve-once" and result.approved_interactively


def test_native_shell_wire_without_tool_name_or_resolved_cwd_asks_once(runtime):
    client, services, grip, native, _ = runtime
    pair(client, services)
    native.shell_commands["search checkout"] = NATIVE_GIT_GREP
    assert post(client, "/requests", request_id="search", text="search checkout").status_code == 202
    decision = card(client)
    assert decision["tool_name"] == "bash" and decision["command_text"] == NATIVE_GIT_GREP
    (request,) = native.permission_requests
    assert request["toolName"] is None and "resolvedWorkingDirectory" not in request
    assert not native.executed
    assert answer(client, decision, "approve_once").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    (result,) = native.permission_results
    assert result.kind == "approve-once" and result.approved_interactively
    assert native.executed == ["approve-once"] and not mutation_markers(grip)


@pytest.mark.parametrize(
    ("subcheck", "action", "kinds", "feedback"),
    [
        ("identical", "approve_once", ["approve-once", "approve-once"], None),
        ("identical", "decline", ["reject", "reject"], "already denied"),
        ("late", "approve_once", ["approve-once", "reject"], "already settled"),
        ("changed", "approve_once", ["approve-once", "reject"], "changed after approval"),
        ("concurrent", "approve_once", ["reject", "approve-once"], "already being reviewed"),
        ("identical", None, ["approve-once", "approve-once"], None),
    ],
)
def test_native_shell_permission_subchecks(
    runtime, tmp_path, monkeypatch, subcheck, action, kinds, feedback
):
    client, services, grip, native, _ = runtime
    native.shell_commands["dual shell"] = (
        "/usr/bin/systemctl --user list-units 'comfy*'"
        if action is None
        else "/usr/bin/systemctl --user status comfy*"
    )
    native.shell_subchecks["dual shell"] = subcheck
    native.shell_subcheck_paths["dual shell"] = {"diagnostic": str(tmp_path / "other.txt")}
    dispatches = []
    dispatch = grip.store.dispatch_mutation

    def record_dispatch(tx, invocation_id, work_id, tool_name):
        dispatches.append(invocation_id)
        dispatch(tx, invocation_id, work_id, tool_name)

    monkeypatch.setattr(grip.store, "dispatch_mutation", record_dispatch)
    pair(client, services)
    assert post(client, "/requests", request_id="dual", text="dual shell").status_code == 202
    if action:
        decision = card(client)
        assert decision["tool_name"] == "bash"
        assert answer(client, decision, action).status_code == 200
    assert not wait_state(client, lambda s: s["active_work"] is None)["fenced"]
    first, second = native.permission_requests
    assert first["toolCallId"] == second["toolCallId"]
    assert first == {k: v for k, v in second.items() if k != "resolvedPaths"}
    assert [r.kind for r in native.permission_results] == kinds
    for result in native.permission_results:
        if result.kind == "approve-once":
            assert result.approved_interactively is (action == "approve_once")
    if feedback:
        assert (
            feedback
            in native.permission_results[
                kinds.index("reject") if subcheck != "identical" else -1
            ].feedback
        )
    assert len(decisions(grip)) == int(action is not None)
    with grip.store.transaction(write=False) as tx:
        assert len(tx.all("invocations")) == int("approve-once" in kinds)
    assert dispatches == ([decision["invocation_id"]] if action == "approve_once" else [])
    assert not mutation_markers(grip)
    (completed,) = [
        e for e in grip.replay_events(0, 100)["events"] if e["event_type"] == "tool.completed"
    ]
    assert completed["payload"]["state"] == (
        "failed" if subcheck == "changed" or action == "decline" else "completed"
    )


def test_shell_argument_mismatch_invalidates_prior_approval(runtime):
    client, services, grip, native, _ = runtime
    native.shell_commands["mismatched callback"] = "echo x"
    native.shell_subchecks["mismatched callback"] = "mismatched"
    pair(client, services)
    assert (
        post(client, "/requests", request_id="mismatch", text="mismatched callback").status_code
        == 202
    )
    assert answer(client, card(client), "approve_once").status_code == 200
    assert not wait_state(client, lambda s: s["active_work"] is None)["fenced"]
    first, mismatch, retry = native.permission_requests
    assert first == retry
    assert mismatch == first | {"fullCommandText": "echo x other"}
    approved, rejected, rejected_retry = native.permission_results
    assert approved.kind == "approve-once" and approved.approved_interactively
    assert rejected.kind == "reject" and "do not match" in rejected.feedback
    assert rejected_retry.kind == "reject" and "already denied" in rejected_retry.feedback
    assert len(decisions(grip)) == 1 and not mutation_markers(grip)


def test_url_argument_mismatch_invalidates_prior_approval(runtime, monkeypatch):
    client, services, grip, native, _ = runtime
    monkeypatch.setattr(
        grip_tools.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(0, 0, 0, "", ("93.184.216.34", 443))],
    )
    pair(client, services)
    assert (
        post(
            client, "/requests", request_id="url-mismatch", text="fetch mismatched URL"
        ).status_code
        == 202
    )
    decision = card(client)
    assert decision["tool_name"] == "web_fetch"
    assert answer(client, decision, "approve_once").status_code == 200
    assert not wait_state(client, lambda s: s["active_work"] is None)["fenced"]
    first, mismatch, retry = native.permission_requests
    assert first == retry
    assert mismatch == first | {"url": "https://example.com/other"}
    approved, rejected, rejected_retry = native.permission_results
    assert approved.kind == "approve-once" and approved.approved_interactively
    assert rejected.kind == "reject" and "do not match" in rejected.feedback
    assert rejected_retry.kind == "reject" and "already denied" in rejected_retry.feedback
    assert len(decisions(grip)) == 1 and not mutation_markers(grip)


def test_approved_shell_permission_denial_settles_dispatch(runtime):
    client, services, grip, native, _ = runtime
    native.shell_commands["denied shell"] = "echo x"
    native.shell_completion_errors["denied shell"] = {
        "message": "Permission denied",
        "code": "denied",
    }
    pair(client, services)
    assert post(client, "/requests", request_id="denied", text="denied shell").status_code == 202
    assert answer(client, card(client), "approve_once").status_code == 200
    assert not wait_state(client, lambda s: s["active_work"] is None)["fenced"]
    assert native.executed == ["approve-once"] and not mutation_markers(grip)


@pytest.mark.parametrize(
    "command",
    [
        "cat .env",
        "cat ~/.config/proscenium/config.json",
        "cat ~/.cache/huggingface/token",
        "cat ~/.config/gcloud/application_default_credentials.json",
        'curl -H "Authorization: Bearer tok" http://127.0.0.1:8188/history',
        "systemctl --user restart proscenium.service",
        "proscenium service restart",
        "pkill -f proscenium",
        "echo x > ~/.config/systemd/user/proscenium.service.d/override.conf",
        "echo x > ~/.config/proscenium/config.json",
        "echo x > {project}/scene.blend",
        "git diff --output={project}/out.patch",
        "git diff --output {project}/out.patch",
        "curl -u alice:synthetic_pw http://127.0.0.1:8188/history",
        "FOO=1 curl -u alice:synthetic_pw http://127.0.0.1:8188/history",
        "env FOO=1 curl -u alice:synthetic_pw http://127.0.0.1:8188/history",
        "env -i -u FOO BAR=1 /usr/bin/curl -u alice:synthetic_pw http://127.0.0.1:8188/history",
        "env --unset=FOO -- BAR=1 curl -u alice:synthetic_pw http://127.0.0.1:8188/history",
        "curl -sualice:synthetic_pw http://127.0.0.1:8188/history",
        "curl --user alice:synthetic_pw http://127.0.0.1:8188/history",
        "curl --user=alice:synthetic_pw http://127.0.0.1:8188/history",
        "curl -U proxy:synthetic_pw http://127.0.0.1:8188/history",
        "curl --proxy-user=proxy:synthetic_pw http://127.0.0.1:8188/history",
        "curl --oauth2-bearer synthetic_pw http://127.0.0.1:8188/history",
        "curl --netrc-file synthetic_pw http://127.0.0.1:8188/history",
        "curl --key synthetic_pw http://127.0.0.1:8188/history",
        "curl --pass=synthetic_pw http://127.0.0.1:8188/history",
        "curl --proxy-pass=synthetic_pw http://127.0.0.1:8188/history",
        "curl --proxy-key=synthetic_pw http://127.0.0.1:8188/history",
    ],
)
def test_denied_native_shell_stops_before_permission(runtime, command):
    client, services, grip, native, config = runtime
    if "{project}" in command:
        project = config.parent.parent / "project"
        register(services, project, "shell-deny-project")
        command = command.format(project=project)
    result = classify(
        "shell", "bash", {"fullCommandText": command}, grip_tools.build_scope(services)
    )
    assert result.disposition == "deny" and not result.command_text
    assert "synthetic_pw" not in result.summary
    pair(client, services)
    native.shell_commands["blocked diagnostic"] = command
    assert (
        post(client, "/requests", request_id="blocked", text="blocked diagnostic").status_code
        == 202
    )
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.pretool_denials == ["deny"]
    assert not native.permission_requests and not decisions(grip)
    assert "synthetic_pw" not in json.dumps(grip.replay_events(0, 100))


def test_native_url_wire_uses_native_permission(runtime, monkeypatch):
    client, services, grip, native, _ = runtime
    monkeypatch.setattr(
        grip_tools.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(0, 0, 0, "", ("93.184.216.34", 443))],
    )
    pair(client, services)
    assert post(client, "/requests", request_id="fetch", text="fetch docs").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    (request,) = native.permission_requests
    (result,) = native.permission_results
    assert request["kind"] == "url" and "toolName" not in request
    assert result.kind == "approve-once" and not result.approved_interactively
    assert not decisions(grip)


def test_native_task_complete_needs_no_owner_decision_or_activity_row(runtime):
    client, services, grip, native, _ = runtime
    pair(client, services)
    assert post(client, "/requests", request_id="complete", text="complete task").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    (result,) = native.permission_results
    assert result.kind == "approve-once" and not result.approved_interactively
    assert not decisions(grip)
    assert not any(
        e["event_type"].startswith("tool.") for e in grip.replay_events(0, 100)["events"]
    )


@pytest.mark.parametrize(
    ("permission", "expected"),
    [
        ({"kind": "task_complete", "args": {"summary": "Done"}}, "approve-once"),
        ({"kind": "shell", "fullCommandText": "echo x"}, "reject"),
        ({"kind": "read", "path": "docs"}, "reject"),
        ({"kind": "custom-tool", "managedApprovalRequired": True}, "reject"),
        ({"kind": "custom-tool", "args": {"summary": "Different call"}}, "reject"),
    ],
)
def test_native_task_complete_permission_binds_kind_and_arguments(runtime, permission, expected):
    client, services, grip, native, _ = runtime
    pair(client, services)
    native.completion_request = permission
    assert post(client, "/requests", request_id="complete", text="complete task").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    (request,) = native.permission_requests
    (result,) = native.permission_results
    assert "toolName" not in request and result.kind == expected
    assert not decisions(grip)


@pytest.mark.parametrize(
    ("error", "summary"),
    [
        ({"message": "Permission declined by owner"}, "Permission declined by owner"),
        (
            {"message": "Permission  declined\tby owner\naccess_token=ghp_synthetic_marker"},
            "Permission declined by owner [redacted]",
        ),
        ("x" * 260, "x" * 240),
        ({"message": " \n\t"}, "Tool failed"),
    ],
)
def test_failed_native_tool_activity_reports_sanitised_error(runtime, error, summary):
    client, services, _, native, _ = runtime
    pair(client, services)
    native.tool_failures["fail view"] = error
    assert post(client, "/requests", request_id="failed-view", text="fail view").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    response = client.get(BASE + "/events", params={"limit": 100})
    assert response.status_code == 200 and "ghp_synthetic_marker" not in response.text
    (completed,) = [
        e["payload"] for e in response.json()["events"] if e["event_type"] == "tool.completed"
    ]
    assert completed["state"] == "failed" and completed["summary"] == summary


@pytest.mark.parametrize(
    "key",
    [
        "refresh_token",
        "access_token",
        "id_token",
        "client_secret",
        "private_key",
        "api_key",
        "password",
        "token",
        "cookie",
        "authorization",
    ],
)
def test_json_credential_values_are_not_returned_to_model(key):
    value = "fixture-value-to-redact"
    for separator in (": ", ":\n  "):
        output = f'{{"{key}"{separator}"{value}"}}'
        assert grip_policy.credential_text(output)
        assert value not in grip_tools.safe_value(output)
    assert grip_tools.safe_value({key: value, "safe": 1}) == {"safe": 1}


@pytest.mark.parametrize(
    ("kind", "name", "args", "expected"),
    [
        ("custom-tool", "grip_inspect_environment", {}, "allow"),
        ("custom-tool", "grip_list_projects", {}, "allow"),
        ("custom-tool", "grip_read_config", {}, "allow"),
        ("custom-tool", "grip_inspect_import_source", {"source_path": "docs"}, "allow"),
        ("custom-tool", "search_web", {"query": "vendor docs"}, "allow"),
        ("read", "view", {"path": "docs/note"}, "allow"),
        ("read", "view", {"path": "agent/skills/skill"}, "allow"),
        ("read", "view", {"path": "../private/config.json"}, "deny"),
        ("read", "view", {"path": "../private/other"}, "deny"),
        ("read", "view", {"path": "config-link/other"}, "deny"),
        ("read", "view", {"path": "../private"}, "deny"),
        ("read", "view", {"path": ".."}, "deny"),
        ("read", "view", {"path": "~/.config/systemd/user/comfyui.service"}, "allow"),
        ("url", "web_fetch", {"url": "https://example.com/docs"}, "allow"),
        ("url", "web_fetch", {"url": "https://example.com/purchase"}, "ask"),
        ("url", "web_fetch", {"url": "https://user:pass@example.com/docs"}, "deny"),
        ("url", "web_fetch", {"url": "https://127.0.0.1/docs"}, "deny"),
        ("url", "web_fetch", {"url": "https://example.com/docs?access_token=secret"}, "deny"),
        ("custom-tool", "grip_manage_service", {"unit": "comfyui.service"}, "ask"),
        ("custom-tool", "grip_update_config", {}, "ask"),
        ("custom-tool", "grip_import_project", {}, "ask"),
        ("custom-tool", "grip_backup_project", {}, "ask"),
        ("custom-tool", "grip_verify_backup", {}, "ask"),
        ("write", "write", {"path": "docs/note"}, "deny"),
        ("custom-tool", "grip_write_file", {"path": "docs/note", "content": "ok"}, "ask"),
        ("write", "edit", {"path": "../inactive/note"}, "deny"),
        ("write", "edit", {"path": "link-active/note"}, "deny"),
        ("write", "edit", {"path": "../config.json"}, "deny"),
        ("write", "edit", {"path": "~/.config/systemd/user/proscenium.service"}, "deny"),
        ("read", "view", {"path": ".env"}, "deny"),
        ("read", "view", {"path": ".env.example"}, "deny"),
        ("read", "view", {"path": ".envfoo"}, "deny"),
        ("read", "view", {"path": ".env.example"}, "deny"),
        ("read", "view", {"path": ".envfoo"}, "deny"),
        ("read", "view", {"path": ".env.example"}, "deny"),
        ("read", "view", {"path": ".envfoo"}, "deny"),
        ("read", "view", {"path": ".env.example"}, "deny"),
        ("read", "view", {"path": ".envfoo"}, "deny"),
        ("read", "view", {"path": ".env.example"}, "deny"),
        ("read", "view", {"path": ".envfoo"}, "deny"),
        ("read", "view", {"path": ".env.example"}, "deny"),
        ("read", "view", {"path": ".envfoo"}, "deny"),
        ("read", "view", {"path": ".env.example"}, "deny"),
        ("read", "view", {"path": ".envfoo"}, "deny"),
        ("read", "view", {"path": ".env.local"}, "deny"),
        ("read", "view", {"path": "secret-link"}, "deny"),
        ("read", "view", {"path": "~/.ssh/id_ed25519"}, "deny"),
        ("read", "view", {"path": "~/.config/mixamo/auth.json"}, "deny"),
        (
            "custom-tool",
            "grip_manage_service",
            {"unit": "proscenium.service", "action": "restart"},
            "deny",
        ),
    ],
)
def test_option_a_policy(scope, kind, name, args, expected):
    assert classify(kind, name, args, scope).disposition == expected


def test_native_sdk_options_and_shared_client(tmp_path):
    services = Services.create(
        Settings(
            data_directory=tmp_path / "data",
            runtime={"worker_model": "worker", "grip_model": " grip "},
        )
    )
    try:
        native = Native(services)
        assert native.config.grip_model == "grip"
        for bad in (None, "", "  ", 3):
            with pytest.raises(ValueError, match="grip_model"):
                Configuration.load({"worker_model": "worker", "grip_model": bad})

        class Client:
            async def create_session(self, **settings):
                return settings

            async def resume_session(self, session_id, **settings):
                return {"resumed_session": session_id, **settings}

        client = Client()
        native.client = client
        settings = asyncio.run(
            native.open_grip_session(model_id="grip", session_id=None, tools=[], callbacks={})
        )
        resumed = asyncio.run(
            native.open_grip_session(model_id="grip", session_id="saved", tools=[], callbacks={})
        )
        assert native.client is client
        assert settings["working_directory"] == str(APP_ROOT)
        assert settings["memory"] == {"enabled": False} and not settings["enable_session_store"]
        assert not settings["enable_config_discovery"] and settings["skip_custom_instructions"]
        assert (
            settings["mcp_servers"] == {}
            and settings["custom_agents"] == []
            and not settings["enable_skills"]
        )
        assert set(settings["available_tools"]) == {
            "view",
            "bash",
            "web_fetch",
            "ask_user",
            "task_complete",
        }
        assert resumed["available_tools"] == settings["available_tools"]
        assert resumed["resumed_session"] == "saved" and not resumed["continue_pending_work"]
        assert (
            stat.S_IMODE(Path(settings["large_output"]["output_directory"]).stat().st_mode) == 0o700
        )
    finally:
        services.close()


def decisions(grip):
    with grip.store.transaction(write=False) as tx:
        return tx.all("decisions")


def mutation_markers(grip):
    with grip.store.transaction(write=False) as tx:
        return tx.all("mutation_dispatched")


@pytest.mark.parametrize("prompt", ["missing pretool", "mismatched args", "native file write"])
def test_native_permission_requires_current_matching_pretool(runtime, prompt):
    client, services, grip, native, _ = runtime
    pair(client, services)
    assert post(client, "/requests", request_id="rejected", text=prompt).status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["reject"]
    assert decisions(grip) == [] and mutation_markers(grip) == []
    if prompt == "native file write":
        assert native.pretool_denials == ["deny"]


def test_old_permission_refused_before_and_after_resumed_turn_start(runtime):
    client, services, grip, native, _ = runtime
    pair(client, services)
    assert post(client, "/requests", request_id="original", text="change").status_code == 202
    assert answer(client, card(client), "decline").status_code == 200
    session = wait_state(client, lambda s: s["active_work"] is None)["native_session_id"]
    original_cards = decisions(grip)
    assert (
        post(client, "/requests", request_id="resumed", text="stale permission").status_code == 202
    )
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.opens[-1][1] == session
    assert native.pretool_denials == ["deny", "deny"]
    assert native.executed == ["reject", "reject", "reject"]
    assert decisions(grip) == original_cards
    assert mutation_markers(grip) == []


@pytest.mark.parametrize(
    "path",
    [
        "~/.config/systemd/user/proscenium.service.d/override.conf",
        "~/.config/systemd/user/default.target.wants/proscenium.service",
        "~/.config/systemd/user/proscenium-custom.socket.d/listen.conf",
        "~/.config/systemd/user/proscenium-custom.timer.d/override.conf",
        "~/.config/systemd/user/proscenium-custom.target.d/override.conf",
        "~/.config/systemd/user/proscenium-custom.path.d/override.conf",
        "~/.config/systemd/user/proscenium-custom.slice.d/override.conf",
    ],
)
def test_systemd_unit_tree_is_fenced_for_typed_file_and_shell(scope, path):
    result = classify("custom-tool", "grip_write_file", {"path": path, "content": "ok"}, scope)
    assert result.disposition == "deny" and "proscenium service restart" in result.summary
    result = classify("shell", "bash", {"fullCommandText": f"echo x > {path}"}, scope)
    assert result.disposition == "deny" and "proscenium service restart" in result.summary


def test_systemd_alias_into_protected_directory(scope):
    protected = scope.app_root / "systemd/proscenium.service.d"
    protected.mkdir(parents=True)
    (scope.app_root / "alias").symlink_to(protected, target_is_directory=True)
    result = classify(
        "custom-tool",
        "grip_write_file",
        {"path": "alias/override.conf", "content": "nothing"},
        scope,
    )
    assert result.disposition == "deny" and "proscenium service restart" in result.summary


def unit_fields(fragment):
    return dict.fromkeys(grip_tools._UNIT_PROPERTIES, "") | {
        "Id": "external.service",
        "Names": "external.service",
        "LoadState": "loaded",
        "FragmentPath": str(fragment),
        "ActiveState": "inactive",
        "SubState": "dead",
        "ExecStart": "{ path=/usr/bin/sleep ; argv[]=/usr/bin/sleep 600 ; ignore_errors=no ; }",
    }


def unit_output(fields):
    return subprocess.CompletedProcess(
        [], 0, "".join(f"{key}={value}\n" for key, value in fields.items()), ""
    )


def comfy_unit(command, directory):
    return (
        "[Unit]\nDescription=ComfyUI workstation service\nAfter=default.target\n"
        f"[Service]\nType=simple\nWorkingDirectory={directory}\n"
        f"Environment=PYTHONUNBUFFERED=1\nExecStart={command}\n"
        "Restart=on-failure\nStandardOutput=journal\nCPUQuota=80%\n"
        "[Install]\nWantedBy=default.target\n"
    )


@pytest.fixture
def comfy(tmp_path):
    directory = tmp_path / "comfy"
    executable = directory / ".venv/bin/python"
    executable.parent.mkdir(parents=True)
    executable.symlink_to("/usr/bin/python3")
    script = directory / "main.py"
    script.write_text("print('local fixture')\n")
    return directory, executable, script


def comfy_fields(fragment, command, directory):
    return unit_fields(fragment) | {
        "Id": "comfyui-local.service",
        "Names": "comfyui-local.service",
        "Conflicts": "shutdown.target",
        "Requires": "basic.target",
        "WorkingDirectory": str(directory),
        "ExecStart": f"{{ path={command.split()[0]} ; argv[]={command} ; ignore_errors=no ; }}",
    }


def test_realistic_external_service_restart_and_write_require_exact_approval(
    runtime, monkeypatch, comfy
):
    client, services, grip, native, _ = runtime
    unit_dir = Path.home() / ".config/systemd/user"
    unit_dir.mkdir(parents=True)
    fragment = unit_dir / "comfyui-local.service"
    directory, executable, script = comfy
    command = f"{executable} main.py --listen 127.0.0.1 --port 8188"
    updated = command + " --disable-dynamic-vram"
    original = comfy_unit(command, directory)
    proposed = comfy_unit(updated, directory)
    fragment.write_text(original)
    restarted = []

    def probe(*args):
        if args[2] == "restart":
            assert args == ("systemctl", "--user", "restart", "--", "comfyui-local.service")
            assert mutation_markers(grip)[0]["tool_name"] == "grip_manage_service"
            restarted.append(True)
            return subprocess.CompletedProcess(args, 0, "", "")
        assert args[2] == "show"
        state = {"ActiveState": "active", "SubState": "running"} if restarted else {}
        loaded = updated if fragment.read_text() == proposed else command
        return unit_output(comfy_fields(fragment, loaded, directory) | state)

    monkeypatch.setattr(grip_tools, "_probe", probe)
    native.host_calls["restart comfy"] = (
        "grip_manage_service",
        {"unit": fragment.name, "action": "restart"},
    )
    native.host_calls["edit comfy"] = (
        "grip_write_file",
        {"path": str(fragment), "content": proposed},
    )
    pair(client, services)
    assert post(client, "/requests", request_id="comfy-edit", text="edit comfy").status_code == 202
    edit = card(client)
    assert fragment.read_text() == original
    assert f"FragmentPath: {fragment}" in edit["command_text"]
    assert f"Proposed ExecStart: {updated}" in edit["command_text"]
    assert answer(client, edit, "approve_once").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    assert fragment.read_text() == proposed
    # The mock manager observes the edit as if the owner reloaded the unit.
    assert (
        post(client, "/requests", request_id="comfy-restart", text="restart comfy").status_code
        == 202
    )
    restart = card(client)
    assert not restarted and set(restart["target_paths"]) == {
        str(fragment),
        str(script),
        str(executable.resolve()),
    }
    assert f"FragmentPath: {fragment}" in restart["command_text"]
    assert f"ExecStart: {updated}" in restart["command_text"]
    assert answer(client, restart, "approve_once").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    assert restarted == [True]
    assert native.executed == ["success", "success"] and not mutation_markers(grip)
    assert fragment.read_text() == proposed


@pytest.mark.parametrize(
    "flag",
    [
        "client-secret",
        "api-key",
        "access-token",
        "refresh-token",
        "id-token",
        "auth-token",
        "secret-key",
        "private-key",
        "password",
        "passwd",
        "token",
        "cookie",
        "secret",
    ],
)
@pytest.mark.parametrize("separator", [" ", "="])
def test_credential_flags_are_detected_and_redacted(flag, separator):
    for spelling in {flag, flag.replace("-", "_")}:
        line = f"/usr/bin/python3 app.py --{spelling}{separator}synthetic_secret_99"
        assert grip_policy.credential_text(line)
        assert grip_policy.sanitise_text(line) == "[redacted]"


def test_service_credentials_never_reach_a_card_or_journal(runtime, monkeypatch, comfy):
    client, services, grip, native, _ = runtime
    directory, _, script = comfy
    fragment = directory / "systemd/user/comfyui-local.service"
    fragment.parent.mkdir(parents=True)
    script.rename(directory / "app.py")
    command = "/usr/bin/python3 app.py"
    secret = "synthetic_secret_99"
    hazardous = f"{command} --client-secret {secret}"
    fragment.write_text(comfy_unit(command, directory))
    loaded = comfy_fields(fragment, hazardous, directory)

    def show(*args):
        assert args[2] == "show"
        return unit_output(loaded)

    monkeypatch.setattr(grip_tools, "_probe", show)
    native.host_calls["manage"] = (
        "grip_manage_service",
        {"unit": fragment.name, "action": "restart"},
    )
    native.host_calls["edit"] = (
        "grip_write_file",
        {"path": str(fragment), "content": comfy_unit(hazardous, directory)},
    )
    pair(client, services)
    for prompt in ("manage", "edit"):
        assert post(client, "/requests", request_id=prompt, text=prompt).status_code == 202
        wait_state(client, lambda s: s["active_work"] is None)
        loaded.update(comfy_fields(fragment, command, directory))
    assert native.executed == ["failure", "failure"] and not decisions(grip)
    assert secret not in json.dumps(native.errors)
    assert secret not in client.get(BASE + "/events", params={"limit": 100}).text
    assert secret not in client.get(BASE + "/snapshot").text
    assert secret not in fragment.read_text() and not mutation_markers(grip)


@pytest.mark.parametrize(
    "source", ["opaque shell executable", "opaque python executable", "python entrypoint"]
)
def test_executable_and_entrypoint_text_is_checked_before_service_approval(
    runtime, monkeypatch, comfy, source
):
    client, services, grip, native, _ = runtime
    directory, executable, script = comfy
    fragment = directory / "external.service"
    if source == "python entrypoint":
        script.write_text("# systemctl --user stop proscenium.service\n")
        command = f"{executable} main.py"
    else:
        wrapper = directory / "helper"
        header = "/bin/sh" if source == "opaque shell executable" else "/usr/bin/env python3"
        wrapper.write_text(f"#!{header}\nsystemctl --user stop proscenium.service\n")
        wrapper.chmod(0o700)
        command = str(wrapper)
    fragment.write_text(comfy_unit(command, directory))

    def show(*args):
        assert args[2] == "show"
        return unit_output(comfy_fields(fragment, command, directory))

    monkeypatch.setattr(grip_tools, "_probe", show)
    native.host_calls["manage"] = (
        "grip_manage_service",
        {"unit": "comfyui-local.service", "action": "restart"},
    )
    pair(client, services)
    assert post(client, "/requests", request_id="manage", text="manage").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["failure"] and not decisions(grip) and not mutation_markers(grip)


@pytest.mark.parametrize("swap", ["entrypoint", "executable"])
def test_service_source_swap_after_approval_refuses_dispatch(runtime, monkeypatch, comfy, swap):
    client, services, grip, native, _ = runtime
    directory, executable, script = comfy
    fragment = directory / "external.service"
    command = f"{executable} main.py"
    fragment.write_text(comfy_unit(command, directory))
    effects = []

    def show(*args):
        if args[2] != "show":
            effects.append(args)
        return unit_output(comfy_fields(fragment, command, directory))

    monkeypatch.setattr(grip_tools, "_probe", show)
    real_prepare = grip_tools.prepare
    prepared = 0

    def prepare(*args):
        nonlocal prepared
        prepared += 1
        if prepared == 3:  # After approval, under the final dispatch barrier.
            target = script if swap == "entrypoint" else executable
            replacement = target.with_name("replacement")
            if swap == "entrypoint":
                replacement.write_bytes(
                    target.read_bytes()
                )  # Identity mismatch even with equal content.
            else:
                replacement.write_text("#!/bin/sh\nexit 0\n")
                replacement.chmod(0o700)
            replacement.replace(target)
        return real_prepare(*args)

    monkeypatch.setattr(grip_tools, "prepare", prepare)
    native.host_calls["manage"] = (
        "grip_manage_service",
        {"unit": "comfyui-local.service", "action": "restart"},
    )
    pair(client, services)
    assert post(client, "/requests", request_id="manage", text="manage").status_code == 202
    decision = card(client)
    assert answer(client, decision, "approve_once").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    assert prepared == 3 and not effects and not mutation_markers(grip)
    assert native.executed == ["failure"] and len(decisions(grip)) == 1


@pytest.mark.parametrize(
    ("interpreter", "option"),
    [
        ("perl", "-e"),
        ("perlv5.40", "-E"),
        ("ruby", "-e"),
        ("php", "-r"),
        ("lua5.4", "-e"),
        ("node22", "--eval"),
        ("rscript", "-e"),
        ("zsh", "-c"),
        ("php82", "-x"),
        ("tclsh9", "-"),
        ("awk", ""),
        ("pwsh", ""),
        ("unnamed-language", "--exec="),
        ("unnamed-language", "-e"),
        ("unnamed-language", "-c"),
    ],
)
def test_inline_language_commands_cannot_open_service_approval(
    runtime, tmp_path, monkeypatch, interpreter, option
):
    client, services, grip, native, _ = runtime
    # Keep executable paths present even when the workstation lacks an optional
    # interpreter. We inspect these fixtures but never execute them.
    executable = Path("/usr/bin/perl") if interpreter == "perl" else tmp_path / interpreter
    if interpreter != "perl":
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o700)
    command = f"{executable} {option}{'' if option.endswith('=') else ' '}'print 1'"
    fragment = tmp_path / "external.service"
    fragment.write_text(comfy_unit(command, tmp_path))

    def show(*args):
        assert args[2] == "show"
        return unit_output(comfy_fields(fragment, command, tmp_path))

    monkeypatch.setattr(grip_tools, "_probe", show)
    native.host_calls["manage"] = (
        "grip_manage_service",
        {"unit": "comfyui-local.service", "action": "restart"},
    )
    pair(client, services)
    assert post(client, "/requests", request_id="manage", text="manage").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["failure"] and not decisions(grip) and not mutation_markers(grip)


@pytest.mark.parametrize("unsafe_home", [False, True])
def test_replacing_fragment_without_working_directory_binds_home_script(
    runtime, monkeypatch, comfy, unsafe_home
):
    client, services, grip, native, _ = runtime
    old_dir, _, old_script = comfy
    home_script = Path.home() / "main.py"
    fragment = Path.home() / ".config/systemd/user/comfyui-local.service"
    fragment.parent.mkdir(parents=True)
    home_script.write_text(
        "# systemctl --user stop proscenium.service\n" if unsafe_home else "print('home fixture')\n"
    )
    command = "/usr/bin/python3 main.py"
    original = comfy_unit(command, old_dir)
    content = original.replace(f"WorkingDirectory={old_dir}\n", "")
    fragment.write_text(original)
    fields = comfy_fields(fragment, command, old_dir)
    monkeypatch.setattr(grip_tools, "_probe", lambda *args: unit_output(fields))
    args = {"path": str(fragment), "content": content}
    if not unsafe_home:
        real_prepare = grip_tools.prepare
        initial = real_prepare(services, grip_tools.build_scope(services), "grip_write_file", args)
        _, paths = initial.evidence["proposed_sources"][fragment.name]
        assert paths[str(home_script)] == str(home_script)
        assert str(old_script) not in paths
        prepared = 0

        def prepare(*call):
            nonlocal prepared
            prepared += 1
            if prepared == 3:  # Approval received, immediately before dispatch.
                home_script.write_text("print('changed after approval')\n")
            return real_prepare(*call)

        monkeypatch.setattr(grip_tools, "prepare", prepare)
    native.host_calls["edit"] = ("grip_write_file", args)
    pair(client, services)
    assert post(client, "/requests", request_id="edit", text="edit").status_code == 202
    if not unsafe_home:
        assert answer(client, card(client), "approve_once").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["failure"] and not mutation_markers(grip)
    assert len(decisions(grip)) == (0 if unsafe_home else 1)
    assert fragment.read_text() == original


@pytest.mark.parametrize("edit", ["fragment", "drop-in omit", "drop-in clear"])
def test_edited_unit_inherits_only_surviving_working_directory(
    runtime, monkeypatch, comfy, tmp_path, edit
):
    _, services, _, _, _ = runtime
    base_dir, _, base_script = comfy
    override_dir = tmp_path / "override"
    override_dir.mkdir()
    override_script = override_dir / "main.py"
    home_script = Path.home() / "main.py"
    fragment = Path.home() / ".config/systemd/user/comfyui-local.service"
    dropin = fragment.with_name(fragment.name + ".d") / "10-working-directory.conf"
    dropin.parent.mkdir(parents=True)
    command = "/usr/bin/python3 main.py"
    original = comfy_unit(command, base_dir)
    fragment.write_text(original)
    dropin.write_text(f"[Service]\nWorkingDirectory={override_dir}\n")
    for script in (override_script, home_script):
        script.write_text("print('fixture')\n")
    fields = comfy_fields(fragment, command, override_dir) | {"DropInPaths": str(dropin)}
    monkeypatch.setattr(grip_tools, "_probe", lambda *args: unit_output(fields))
    if edit == "fragment":
        path, content, expected = (
            fragment,
            original.replace(f"WorkingDirectory={base_dir}\n", ""),
            override_script,
        )
    elif edit == "drop-in omit":
        path, content, expected = dropin, "[Service]\nRestartSec=10\n", base_script
    else:
        path, content, expected = dropin, "[Service]\nWorkingDirectory=\n", home_script
    prepared = grip_tools.prepare(
        services,
        grip_tools.build_scope(services),
        "grip_write_file",
        {"path": str(path), "content": content},
    )
    _, paths = prepared.evidence["proposed_sources"][fragment.name]
    assert set(paths) & set(map(str, (base_script, override_script, home_script))) == {
        str(expected)
    }


@pytest.mark.parametrize(
    "bad",
    [
        "Description=mentions proscenium",
        "Conflicts=proscenium.service",
        "ExecStartPre=/usr/bin/systemctl --user status other.service",
        "ExecStartPre=/usr/bin/pkill other",
        "ExecStartPre=/usr/bin/kill 12",
        "ExecStartPre=/usr/bin/killall other",
        "ExecStartPre=/usr/bin/echo safe; /usr/bin/true",
        "ExecStartPre=/usr/bin/echo $(whoami)",
        "Environment=GOOGLE_REFRESH_TOKEN=fixture-credential",
    ],
)
def test_unsafe_real_external_unit_cannot_be_managed_or_written(runtime, monkeypatch, bad, comfy):
    client, services, grip, native, _ = runtime
    unit_dir = Path.home() / ".config/systemd/user"
    unit_dir.mkdir(parents=True)
    fragment = unit_dir / "comfyui-local.service"
    directory, executable, _ = comfy
    command = f"{executable} main.py"
    original = comfy_unit(command, directory)
    section = "[Unit]" if bad.startswith(("Description", "Conflicts")) else "[Service]"
    unsafe = original.replace(section, f"{section}\n{bad}")
    fragment.write_text(unsafe)

    def probe(*args):
        assert args[2] == "show", "No service effect should be attempted"
        return unit_output(comfy_fields(fragment, command, directory))

    monkeypatch.setattr(grip_tools, "_probe", probe)
    native.host_calls["manage unsafe"] = (
        "grip_manage_service",
        {"unit": fragment.name, "action": "restart"},
    )
    native.host_calls["write unsafe"] = (
        "grip_write_file",
        {"path": str(fragment), "content": unsafe},
    )
    pair(client, services)
    assert post(client, "/requests", request_id="manage", text="manage unsafe").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    fragment.write_text(original)
    assert post(client, "/requests", request_id="write", text="write unsafe").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["failure", "failure"]
    assert not decisions(grip) and not mutation_markers(grip) and fragment.read_text() == original


@pytest.mark.parametrize(
    "case",
    [
        "RequiredBy",
        "Conflicts",
        "PartOf",
        "BindsTo",
        "Wants",
        "unloaded",
        "no fragment",
        "no properties",
        "unreachable",
        "shell wrapper",
        "dropin",
        "unsafe exec",
    ],
)
def test_external_service_independence_is_required_before_approval(
    runtime, tmp_path, monkeypatch, case
):
    client, services, grip, native, _ = runtime
    fragment = tmp_path / "external.service"
    fragment.write_text("[Service]\nExecStart=/usr/bin/sleep 600\n")
    fields = unit_fields(fragment)
    if case in grip_tools._UNIT_DEPENDENCIES:
        fields[case] = "proscenium.service"
    elif case == "unloaded":
        fields["LoadState"] = "not-found"
    elif case == "no fragment":
        fields["FragmentPath"] = ""
    elif case == "no properties":
        fields.pop("RequiredBy")
    elif case == "shell wrapper":
        fields["ExecStart"] = (
            "{ path=/usr/bin/bash ; argv[]=/usr/bin/bash /home/user/external ; ignore_errors=no ; }"
        )
    elif case == "dropin":
        dropin = tmp_path / "override.conf"
        dropin.write_text("[Unit]\nConflicts=proscenium.service\n")
        fields["DropInPaths"] = str(dropin)
    elif case == "unsafe exec":
        fragment.write_text(
            "[Service]\nExecStart=/usr/bin/systemctl --user stop proscenium.service\n"
        )
    calls = []

    def probe(*args):
        calls.append(args)
        assert args[2] == "show"
        assert set(grip_tools._UNIT_PROPERTIES) == set(args[args.index("-p") + 1].split(","))
        return None if case == "unreachable" else unit_output(fields)

    monkeypatch.setattr(grip_tools, "_probe", probe)
    native.host_calls["manage unit"] = (
        "grip_manage_service",
        {"unit": "external.service", "action": "start"},
    )
    pair(client, services)
    assert post(client, "/requests", request_id="unit", text="manage unit").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    assert calls and native.executed == ["failure"]
    assert decisions(grip) == [] and mutation_markers(grip) == []


@pytest.mark.parametrize("change", [None, "content", "new inode", "symlink", "new project"])
def test_approved_host_file_write_is_bound_to_inode_and_live_registration(
    runtime, tmp_path, change
):
    client, services, grip, native, _ = runtime
    parent = tmp_path / "write-targets"
    parent.mkdir()
    target = parent / "note"
    target.write_text("before\n")
    expected = hashlib.sha256(target.read_bytes()).hexdigest()
    args = {"path": str(target), "content": "after\n"}
    if change != "content":  # Also bind the digest/inode when the caller omits it.
        args["expected_sha256"] = expected
    native.host_calls["write text"] = ("grip_write_file", args)
    pair(client, services)
    assert post(client, "/requests", request_id="write", text="write text").status_code == 202
    pending = card(client)
    assert pending["target_paths"] == [str(target)]
    assert "-before\n+after\n" in pending["command_text"]
    assert target.read_text() == "before\n"
    if change == "content":
        target.write_text("human change\n")
    elif change == "new inode":
        original = parent / "other-inode"
        original.write_text("before\n")
        original.replace(target)
    elif change == "symlink":
        other = parent / "other"
        other.write_text("untouched\n")
        target.unlink()
        target.symlink_to(other)
    elif change == "new project":
        services.registry.register(
            V
            | dict(
                project_id="new",
                repository_id="new-repo",
                name="New",
                path=str(parent),
                state="inactive",
                state_revision=0,
                native_session_id=None,
            )
        )
    assert answer(client, pending, "approve_once").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["success" if change is None else "failure"]
    assert (
        target.read_text()
        == {
            None: "after\n",
            "content": "human change\n",
            "new inode": "before\n",
            "symlink": "untouched\n",
            "new project": "before\n",
        }[change]
    )
    assert mutation_markers(grip) == []
    if change == "symlink":
        assert target.is_symlink()


def assert_mutation_fenced(client, grip, name, decision):
    state = wait_state(client, lambda s: s["fenced"])
    assert state["fence_reason"] == "mutation_outcome_uncertain"
    assert state["active_work"]["state"] == "outcome_uncertain"
    (marker,) = mutation_markers(grip)
    assert marker["tool_name"] == name and marker["work_id"] == decision["work_id"]
    assert marker["invocation_id"] == decision["invocation_id"] and marker["dispatched_at"]
    history = grip.replay_events(0, 100)["events"]
    assert [
        event["payload"]["state"]
        for event in history
        if event["event_type"] == "work.state_changed"
    ][-1] == "outcome_uncertain"


@pytest.mark.parametrize("name", ["grip_update_config", "grip_write_file"])
def test_directory_fsync_failure_after_replace_fences(runtime, tmp_path, monkeypatch, name):
    client, services, grip, native, config = runtime
    target = config if name == "grip_update_config" else tmp_path / "file"
    fsync = os.fsync
    if name == "grip_write_file":
        target.write_text("before\n")
        native.host_calls["write text"] = (name, {"path": str(target), "content": "after\n"})
    observed = []

    def fail_directory(fd):
        if (
            stat.S_ISDIR(os.fstat(fd).st_mode)
            and Path(os.readlink(f"/proc/self/fd/{fd}")) == target.parent
        ):
            if name == "grip_update_config":
                assert json.loads(target.read_text())["generation_attempt_limit"] == 7
            else:
                assert target.read_text() == "after\n"
            observed.append(mutation_markers(grip)[0]["tool_name"])
            raise OSError("simulated directory fsync loss")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    pair(client, services)
    assert (
        post(
            client,
            "/requests",
            request_id="disk-error",
            text="update config" if name == "grip_update_config" else "write text",
        ).status_code
        == 202
    )
    decision = card(client)
    assert mutation_markers(grip) == []
    assert answer(client, decision, "approve_once").status_code == 200
    assert_mutation_fenced(client, grip, name, decision)
    assert observed == [name]


@pytest.mark.parametrize("verification", ["lost", "observed", "dependency changed"])
def test_systemd_start_requires_revalidation_and_positive_final_observation(
    runtime, tmp_path, monkeypatch, verification
):
    client, services, grip, native, _ = runtime
    fragment = tmp_path / "external.service"
    fragment.write_text("[Service]\nExecStart=/usr/bin/sleep 600\n")
    started = []
    fields = unit_fields(fragment)

    def probe(*args):
        if args[2] == "start":
            started.append(mutation_markers(grip)[0]["tool_name"])
            return subprocess.CompletedProcess(args, 0, "", "")
        if started and verification == "lost":
            return None
        return unit_output(
            fields | ({"ActiveState": "active", "SubState": "running"} if started else {})
        )

    monkeypatch.setattr(grip_tools, "_probe", probe)
    native.host_calls["manage unit"] = (
        "grip_manage_service",
        {"unit": "external.service", "action": "start"},
    )
    pair(client, services)
    assert post(client, "/requests", request_id="unit", text="manage unit").status_code == 202
    decision = card(client)
    assert started == []
    if verification == "dependency changed":
        fields["PartOf"] = "proscenium.service"
    assert answer(client, decision, "approve_once").status_code == 200
    if verification == "lost":
        assert_mutation_fenced(client, grip, "grip_manage_service", decision)
        assert started == ["grip_manage_service"]
    else:
        wait_state(client, lambda s: s["active_work"] is None)
        assert not mutation_markers(grip)
        assert started == (["grip_manage_service"] if verification == "observed" else [])
        assert native.executed == (["success"] if verification == "observed" else ["failure"])


def test_interrupted_approved_shell_retains_dispatch_marker(runtime):
    client, services, grip, _, _ = runtime
    pair(client, services)
    assert (
        post(client, "/requests", request_id="shell", text="interrupted shell").status_code == 202
    )
    decision = card(client)
    assert answer(client, decision, "approve_once").status_code == 200
    assert_mutation_fenced(client, grip, "bash", decision)


def test_owner_reset_clears_idle_fence_without_replaying_work(runtime):
    client, services, grip, native, _ = runtime
    pair(client, services)
    prefence_revision = snapshot(client)["session_revision"]
    response = post(client, "/requests", request_id="shell", text="interrupted shell")
    assert response.status_code == 202
    decision = card(client)
    active_reset = post(
        client, "/reset", operation_id="active-reset", expected_revision=prefence_revision
    )
    assert active_reset.status_code == 409 and active_reset.json()["error"]["code"] == "work_active"
    assert answer(client, decision, "approve_once").status_code == 200
    assert_mutation_fenced(client, grip, "bash", decision)
    before = wait_state(client, lambda s: s["fenced"] and grip.turn is None)
    fence_revision = before["session_revision"]
    assert fence_revision == prefence_revision + 1
    markers = mutation_markers(grip)
    stale_reset = post(
        client, "/reset", operation_id="stale-reset", expected_revision=prefence_revision
    )
    assert (
        stale_reset.status_code == 409
        and stale_reset.json()["error"]["code"] == "revision_conflict"
    )
    assert snapshot(client) == before and mutation_markers(grip) == markers
    reset = post(client, "/reset", operation_id="owner-reset", expected_revision=fence_revision)
    assert reset.status_code == 200 and reset.json()["state_revision"] == fence_revision + 1
    state = snapshot(client)
    assert not state["fenced"] and state["fence_reason"] is None
    assert state["active_work"] is None and state["native_session_id"] is None
    assert state["session_start_sequence"] == before["event_sequence"] + 1
    assert state["event_sequence"] == state["session_start_sequence"]
    assert not mutation_markers(grip)
    with grip.store.transaction(write=False) as tx:
        assert tx.all("mutation_cleared_by_owner_reset") == [
            markers[0] | {"reset_sequence": state["session_start_sequence"]}
        ]
        assert tx.require("work", response.json()["work_id"])["state"] == "outcome_uncertain"
        assert tx.require("requests", "shell")["receipt"]["state"] == "outcome_uncertain"
    history = grip.replay_events(0, 100)["events"]
    assert history[0]["event_type"] == "request.accepted"
    assert history[-1]["event_type"] == "session.reset" and history[-1]["actor"]["kind"] == "user"
    assert post(
        client, "/reset", operation_id="owner-reset", expected_revision=fence_revision
    ).json()["replayed"]
    assert post(client, "/requests", request_id="new", text="next diagnostic").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.sends == ["interrupted shell", "next diagnostic"]
    assert native.opens[-1][1] is None


def test_environment_uses_fixed_host_probes_and_never_resolves_secrets(runtime, monkeypatch):
    from dataclasses import replace

    client, services, grip, native, _ = runtime
    services.settings = replace(
        services.settings,
        runtime=services.settings.runtime
        | {
            "mcp_servers": {
                "blender": {"type": "stdio", "command": "mcp-for-blender"},
                "blendswap": {
                    "type": "http",
                    "url": "https://blendswap.com/api/mcp",
                    "bearer_token_env": "BLENDSWAP_KEY",
                },
            }
        },
        services=(
            dict(
                provider_id="local-comfy",
                endpoint="http://127.0.0.1:8188/sensitive-route",
                capabilities=["image"],
                model_id=None,
                available=None,
            ),
            dict(
                provider_id="lmstudio",
                endpoint="http://127.0.0.1:1234/v1",
                capabilities=["vlm"],
                model_id=None,
                available=None,
            ),
            dict(
                provider_id="remote-comfy",
                endpoint="https://example.com",
                capabilities=["image"],
                model_id=None,
                available=None,
            ),
        ),
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("must not read secrets")

    monkeypatch.setattr(Settings, "secret_env", forbidden)
    monkeypatch.setattr(configuration, "_read_dotenv", forbidden)
    real_client = httpx.Client
    urls = []
    commands = []

    def respond(request):
        assert request.method == "GET" and "authorization" not in request.headers
        urls.append(str(request.url))
        return httpx.Response(200, text="body-is-not-a-diagnostic-field")

    monkeypatch.setattr(
        grip_tools.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw),
    )

    def run(args, **kw):
        commands.append(args)
        if Path(args[0]).name == "git":
            assert args[:5] == (
                "/usr/bin/git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
            )
            assert kw["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
            stdout = {
                "status": "# branch.head feature\0# branch.upstream https://example.com/hidden\0? secret-filename\0",
                "for-each-ref": "feature\nmain\n",
                "worktree": "worktree /checkout\0HEAD 12345\0branch refs/heads/feature\0\0",
            }[args[5]]
        else:
            stdout = ""
        return subprocess.CompletedProcess(args, 0, stdout, "")

    monkeypatch.setattr(grip_tools.subprocess, "run", run)

    def doctor(config, *, runner, probe, which, check_github_auth):
        assert not check_github_auth
        assert probe("http://127.0.0.1:8188/system_stats") == 200
        with pytest.raises(ValueError):
            probe("http://127.0.0.1:8188/sensitive-route/system_stats")
        return []

    monkeypatch.setattr(grip_tools, "doctor_checks", doctor)

    def no_socket(*args, **kwargs):
        raise OSError("fixture unavailable")

    monkeypatch.setattr(grip_tools.socket, "create_connection", no_socket)
    native.host_calls["diagnostics"] = ("grip_inspect_environment", {})
    pair(client, services)
    assert (
        post(client, "/requests", request_id="diagnostics", text="diagnostics").status_code == 202
    )
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["success"]
    assert decisions(grip) == [] and mutation_markers(grip) == []
    assert urls == ["http://127.0.0.1:8188/system_stats", "http://127.0.0.1:1234/v1/models"]
    assert len([args for args in commands if Path(args[0]).name == "git"]) == 3
    (result,) = native.results
    assert result["configuration_status"]["blendswap_mcp_declared"] is True
    assert result["configuration_status"]["blender_mcp_configured"] is True
    assert "BLENDSWAP_KEY" not in json.dumps(result)
    assert result["git"] == {
        "branch": "feature",
        "clean": False,
        "changed_count": 0,
        "untracked_count": 1,
        "local_branches": ["feature", "main"],
        "worktree_paths": ["/checkout"],
    }
    assert not any(
        value in json.dumps(result)
        for value in ("body-is-not-a-diagnostic-field", "example.com/hidden", "secret-filename")
    )


@pytest.mark.parametrize("git_available", [True, False])
def test_environment_diagnostics_never_execute_path_wrappers(
    runtime, tmp_path, monkeypatch, git_available
):
    client, services, grip, native, _ = runtime
    fake = tmp_path / "fake-bin"
    fake.mkdir()
    for name in ("git", "nvidia-smi"):
        wrapper = fake / name
        wrapper.write_text(f"#!/bin/sh\ntouch '{tmp_path / (name + '.ran')}'\n")
        wrapper.chmod(0o700)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    verify = grip_policy.trusted_system_binary
    # Do not allocate a real GPU, even on a workstation with a trusted probe.
    unavailable = {"nvidia-smi"} if git_available else {"git", "nvidia-smi"}
    monkeypatch.setattr(
        grip_policy,
        "trusted_system_binary",
        lambda path: None if path.name in unavailable else verify(path),
    )

    def offline(*args, **kwargs):
        raise OSError("fixture offline")

    monkeypatch.setattr(grip_tools.socket, "create_connection", offline)
    native.host_calls["diagnostics"] = ("grip_inspect_environment", {})
    pair(client, services)
    assert (
        post(client, "/requests", request_id="diagnostics", text="diagnostics").status_code == 202
    )
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["success"] and not decisions(grip)
    assert native.results[0]["gpu_name_total_free_mib"] == []
    assert native.results[0]["gpu_probe_status"] == "unavailable"
    if not git_available:
        assert native.results[0]["git"] == {"status": "unavailable"}
    assert not (tmp_path / "git.ran").exists() and not (tmp_path / "nvidia-smi.ran").exists()


@pytest.mark.parametrize(
    "relative",
    [
        *[
            f"systemd/user/{kind}.d/override.conf"
            for kind in (
                "service",
                "unit",
                "socket",
                "timer",
                "target",
                "slice",
                "scope",
                "path",
                "mount",
                "automount",
                "swap",
            )
        ],
        "systemd/user/user.conf.d/override.conf",
        "systemd/user.conf",
        "systemd/system.conf",
        "systemd/system.conf.d/override.conf",
        "systemd/user/default.target.wants/foo.service",
        "systemd/user/default.target.requires/foo.service",
        "systemd/user/default.target.upholds/foo.service",
        "systemd/user-generators/probe",
        "systemd/user-environment-generators/probe",
        "environment.d/99-test.conf",
        "systemd/user/nondescript.conf",
    ],
)
def test_shared_systemd_writes_never_create_a_decision(runtime, tmp_path, monkeypatch, relative):
    client, services, grip, native, _ = runtime
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    target = home / ".config" / relative
    target.parent.mkdir(parents=True)

    def forbidden(*args):
        pytest.fail("A shared configuration target cannot reach unit verification")

    monkeypatch.setattr(grip_tools, "_unit_state", forbidden)
    native.host_calls["write shared"] = (
        "grip_write_file",
        {"path": "~/.config/" + relative, "content": "fixture text"},
    )
    pair(client, services)
    assert post(client, "/requests", request_id="shared", text="write shared").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    assert not target.exists()
    assert native.executed == ["failure"]
    assert decisions(grip) == [] and mutation_markers(grip) == []


def test_shared_systemd_location_is_denied_through_a_directory_alias(scope):
    shared = scope.app_root / "environment.d"
    shared.mkdir()
    (scope.app_root / "shortcut").symlink_to(shared, target_is_directory=True)
    assert (
        classify(
            "custom-tool",
            "grip_write_file",
            {"path": "shortcut/99-test.conf", "content": "fixture"},
            scope,
        ).disposition
        == "deny"
    )


@pytest.mark.parametrize("case", ["safe", "unsafe exec", "unsafe drop-in", "unknown independence"])
def test_named_systemd_write_requires_safe_loaded_unit_and_new_content(
    runtime, tmp_path, monkeypatch, case
):
    client, services, grip, native, _ = runtime
    user_units = tmp_path / "systemd/user"
    user_units.mkdir(parents=True)
    fragment = user_units / "external.service"
    previous = "[Service]\nExecStart=/usr/bin/sleep 600\n"
    fragment.write_text(previous)
    target = fragment
    content = "[Service]\nExecStart=/usr/bin/sleep 900\n"
    if case == "unsafe exec":
        content = "[Service]\nExecStart=/usr/bin/systemctl --user stop proscenium.service\n"
    elif case == "unsafe drop-in":
        target = user_units / "external.service.d/override.conf"
        target.parent.mkdir()
        content = "[Unit]\nRequires=opaque.service\n"
    fields = unit_fields(fragment)
    if case == "unknown independence":
        fields["PartOf"] = "proscenium.service"
    monkeypatch.setattr(grip_tools, "_probe", lambda *args: unit_output(fields))
    native.host_calls["write unit"] = ("grip_write_file", {"path": str(target), "content": content})
    pair(client, services)
    assert post(client, "/requests", request_id="write-unit", text="write unit").status_code == 202
    if case == "safe":
        pending = card(client)
        assert pending["target_paths"] == [str(target)]
        assert answer(client, pending, "approve_once").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["success" if case == "safe" else "failure"]
    assert fragment.read_text() == (content if case == "safe" else previous)
    if case != "safe":
        assert decisions(grip) == []
        if target != fragment:
            assert not target.exists()
    assert mutation_markers(grip) == []


def submit_file_write(runtime, target, content="replacement\n"):
    client, services, _, native, _ = runtime
    native.host_calls["publish file"] = (
        "grip_write_file",
        {"path": str(target), "content": content},
    )
    pair(client, services)
    assert post(client, "/requests", request_id="publish", text="publish file").status_code == 202
    return card(client)


@pytest.mark.parametrize("competing_kind", [None, "file", "symlink"])
def test_absent_target_is_published_without_replace(runtime, tmp_path, monkeypatch, competing_kind):
    client, _, grip, native, _ = runtime
    target = tmp_path / "output"
    referent = tmp_path / "other"
    original_link = os.link
    decision = submit_file_write(runtime, target)
    observed = []

    def compete(src, dst, **kwargs):
        assert kwargs["src_dir_fd"] == kwargs["dst_dir_fd"] and not kwargs["follow_symlinks"]
        observed.append(dst)
        if competing_kind == "file":
            target.write_text("competing bytes\n")
        elif competing_kind == "symlink":
            referent.write_text("untouched referent\n")
            target.symlink_to(referent)
        original_link(src, dst, **kwargs)

    monkeypatch.setattr(grip_files.os, "link", compete)
    assert answer(client, decision, "approve_once").status_code == 200
    state = wait_state(client, lambda s: s["active_work"] is None)
    assert observed == [target.name]
    assert native.executed == ["failure" if competing_kind else "success"]
    assert (
        target.read_text()
        == {None: "replacement\n", "file": "competing bytes\n", "symlink": "untouched referent\n"}[
            competing_kind
        ]
    )
    assert target.is_symlink() == (competing_kind == "symlink")
    assert not state["fenced"] and not mutation_markers(grip) and not list(tmp_path.glob(".grip-*"))


def test_competing_flock_rejects_before_publication(runtime, tmp_path, monkeypatch):
    client, _, grip, native, _ = runtime
    target = tmp_path / "output"
    target.write_text("original\n")
    original_inode = target.stat().st_ino
    decision = submit_file_write(runtime, target)

    def forbidden(*args):
        pytest.fail("A locked target cannot reach the exchange")

    monkeypatch.setattr(grip_files, "_rename_exchange", forbidden)
    with target.open("rb") as locked:
        fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert answer(client, decision, "approve_once").status_code == 200
        state = wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["failure"]
    assert target.read_text() == "original\n" and target.stat().st_ino == original_inode
    assert not state["fenced"] and not mutation_markers(grip) and not list(tmp_path.glob(".grip-*"))


@pytest.mark.parametrize("restore", [True, False])
@pytest.mark.parametrize("write_config", [False, True])
def test_exchange_detects_competing_inode_at_publication_boundary(
    runtime, tmp_path, monkeypatch, restore, write_config
):
    client, services, grip, native, config = runtime
    target = config if write_config else tmp_path / "output"
    if write_config:
        pair(client, services)
        assert (
            post(
                client, "/requests", request_id="config-exchange", text="update config"
            ).status_code
            == 202
        )
        decision = card(client)
    else:
        target.write_text("original\n")
        decision = submit_file_write(runtime, target)
    competitor = target.parent / "competitor"
    competitor.write_text("competing bytes\n")
    competing_inode = competitor.stat().st_ino
    exchanges = []
    exchange = grip_files._rename_exchange

    def compete(directory, source, destination):
        exchanges.append(destination)
        if len(exchanges) == 1:
            competitor.replace(target)
        elif not restore:
            raise OSError(errno.EIO, "simulated rollback loss")
        exchange(directory, source, destination)

    monkeypatch.setattr(grip_files, "_rename_exchange", compete)
    assert answer(client, decision, "approve_once").status_code == 200
    if restore:
        state = wait_state(client, lambda s: s["active_work"] is None)
        assert not state["fenced"] and not mutation_markers(grip)
        assert target.read_text() == "competing bytes\n" and target.stat().st_ino == competing_inode
        assert not list(target.parent.glob(".grip-*"))
        assert native.executed == ["failure"]
    else:
        assert_mutation_fenced(
            client, grip, "grip_update_config" if write_config else "grip_write_file", decision
        )
        (retained,) = list(target.parent.glob(".grip-*"))
        assert (
            retained.read_text() == "competing bytes\n"
            and retained.stat().st_ino == competing_inode
        )
        assert "success" not in native.executed
    assert exchanges == [target.name, target.name]


def test_unsupported_atomic_exchange_has_no_blind_replace_fallback(runtime, tmp_path, monkeypatch):
    client, _, grip, native, _ = runtime
    target = tmp_path / "output"
    target.write_text("original\n")
    decision = submit_file_write(runtime, target)

    def unsupported(*args):
        raise OSError(errno.EOPNOTSUPP, "no exchange")

    monkeypatch.setattr(grip_files, "_rename_exchange", unsupported)
    assert answer(client, decision, "approve_once").status_code == 200
    assert not wait_state(client, lambda s: s["active_work"] is None)["fenced"]
    assert native.executed == ["failure"]
    assert (
        target.read_text() == "original\n"
        and not mutation_markers(grip)
        and not list(tmp_path.glob(".grip-*"))
    )


@pytest.mark.parametrize(
    "relative",
    [
        ".config/systemd/user/service.d/override.conf",
        ".config/systemd/user/default.target.wants/external.service",
        ".config/systemd/user.conf",
        ".config/systemd/user.conf.d/override.conf",
        ".config/systemd/system.conf",
        ".config/systemd/system.conf.d/override.conf",
        ".config/systemd/user-generators/gen",
        ".config/systemd/user-environment-generators/envgen",
        ".local/share/systemd/user/proscenium.service",
        ".local/share/systemd/user.conf.d/override.conf",
        ".local/share/systemd/user-generators/gen",
        ".local/share/systemd/user-environment-generators/envgen",
        ".config/environment.d/99-local.conf",
        "etc/systemd/user.conf.d/override.conf",
        "etc/systemd/user.conf",
        "etc/systemd/user/service.d/override.conf",
        "etc/systemd/user-generators/gen",
        "etc/systemd/user-environment-generators/envgen",
        "etc/environment.d/99-test.conf",
    ],
)
def test_protected_systemd_symlink_backing_file_is_denied_before_approval(
    runtime, monkeypatch, relative
):
    client, services, grip, native, _ = runtime
    home = Path.home()
    monkeypatch.setattr(grip_policy, "_SYSTEMD_SYSTEM_ROOT", home / "etc/systemd")
    backing = home / "dotfiles/override.conf"
    backing.parent.mkdir(parents=True)
    backing.write_text("original\n")
    alias = home / relative
    alias.parent.mkdir(parents=True)
    alias.symlink_to(backing)
    native.host_calls["write backing file"] = (
        "grip_write_file",
        {"path": str(backing), "content": "changed\n"},
    )
    pair(client, services)
    assert (
        post(client, "/requests", request_id="backing", text="write backing file").status_code
        == 202
    )
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["failure"]
    assert decisions(grip) == [] and mutation_markers(grip) == []
    assert backing.read_text() == "original\n" and alias.resolve() == backing


@pytest.mark.parametrize("relative", ["systemd/user.conf", "environment.d/99-dangling.conf"])
def test_system_manager_dangling_symlink_blocks_backing_file_creation(
    runtime, tmp_path, monkeypatch, relative
):
    client, services, grip, native, _ = runtime
    etc = tmp_path / "etc"
    monkeypatch.setattr(grip_policy, "_SYSTEMD_SYSTEM_ROOT", etc / "systemd")
    target = tmp_path / "not-yet-created.conf"
    alias = etc / relative
    alias.parent.mkdir(parents=True)
    alias.symlink_to(target)
    assert alias.is_symlink() and not alias.exists()
    native.host_calls["create backing"] = (
        "grip_write_file",
        {"path": str(target), "content": "fixture\n"},
    )
    pair(client, services)
    assert (
        post(client, "/requests", request_id="dangling", text="create backing").status_code == 202
    )
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["failure"] and not decisions(grip) and not mutation_markers(grip)
    assert not target.exists() and alias.is_symlink() and alias.resolve() == target


@pytest.mark.parametrize("case", ["independent", "conflict", "unsafe exec"])
@pytest.mark.parametrize("drop_in", [False, True])
def test_external_unit_symlink_backing_file_requires_same_independence_checks(
    runtime, monkeypatch, case, drop_in
):
    client, services, grip, native, _ = runtime
    home = Path.home()
    unit_dir = home / ".config/systemd/user"
    fragment = unit_dir / "comfyui-local.service"
    backing = home / "dotfiles" / ("override.conf" if drop_in else fragment.name)
    backing.parent.mkdir(parents=True)
    original = "[Service]\nExecStart=/usr/bin/sleep 600\n"
    backing.write_text(original)
    alias = unit_dir / "comfyui-local.service.d/override.conf" if drop_in else fragment
    alias.parent.mkdir(parents=True)
    alias.symlink_to(backing)
    if drop_in:
        fragment.write_text(original)
    fields = unit_fields(fragment) | {"Id": fragment.name, "Names": fragment.name}
    if drop_in:
        fields["DropInPaths"] = str(alias)
    proposed = "[Service]\nExecStart=/usr/bin/sleep 900\n"
    if case == "conflict":
        fields["Conflicts"] = "proscenium.service"
    elif case == "unsafe exec":
        proposed = "[Service]\nExecStart=/usr/bin/proscenium service stop\n"
    probes = []

    def probe(*args):
        assert args[2] == "show" and args[-1] == "comfyui-local.service"
        probes.append(args)
        return unit_output(fields)

    monkeypatch.setattr(grip_tools, "_probe", probe)
    native.host_calls["write backing file"] = (
        "grip_write_file",
        {"path": str(backing), "content": proposed},
    )
    pair(client, services)
    assert (
        post(client, "/requests", request_id="backing", text="write backing file").status_code
        == 202
    )
    if case == "independent":
        decision = card(client)
        assert decision["target_paths"] == [str(backing)]
        assert backing.read_text() == original
        assert answer(client, decision, "approve_once").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    if case == "independent":
        assert len(probes) >= 2 and native.executed == ["success"]
        assert backing.read_text() == proposed
    else:
        assert len(probes) == (1 if case == "conflict" else 0)
        assert native.executed == ["failure"] and decisions(grip) == []
        assert backing.read_text() == original
    assert alias.is_symlink() and alias.resolve() == backing and mutation_markers(grip) == []


@pytest.mark.parametrize("field", ["FragmentPath", "DropInPaths"])
def test_loaded_manager_references_protect_backing_files_outside_scan_roots(
    runtime, tmp_path, monkeypatch, field
):
    client, services, grip, native, _ = runtime
    target = tmp_path / "other-checkout" / "unit-contents"
    target.parent.mkdir()
    target.write_text("existing\n")
    metadata = {
        "Id": "studio.service",
        "Names": "studio.service proscenium.service",
        "FragmentPath": "",
        "DropInPaths": "",
    } | {field: str(target)}
    monkeypatch.setattr(grip_tools, "_probe_loaded_unit_sources", lambda: unit_output(metadata))
    native.host_calls["write loaded"] = (
        "grip_write_file",
        {"path": str(target), "content": "different\n"},
    )
    pair(client, services)
    assert post(client, "/requests", request_id="loaded", text="write loaded").status_code == 202
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["failure"] and decisions(grip) == [] and mutation_markers(grip) == []
    assert target.read_text() == "existing\n"


def test_protected_reverse_alias_added_after_review_blocks_dispatch(runtime, tmp_path):
    client, _, grip, native, _ = runtime
    target = tmp_path / "backing"
    target.write_text("existing\n")
    decision = submit_file_write(runtime, target)
    alias = Path.home() / ".config/systemd/user/service.d/override.conf"
    alias.parent.mkdir(parents=True)
    alias.symlink_to(target)
    assert answer(client, decision, "approve_once").status_code == 200
    wait_state(client, lambda s: s["active_work"] is None)
    assert native.executed == ["failure"] and len(decisions(grip)) == 1
    assert mutation_markers(grip) == [] and target.read_text() == "existing\n"
