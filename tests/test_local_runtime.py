"""Cold-start packaging checks with disposable storage and no model/provider execution."""

import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from copy import deepcopy
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pillow_heif
import pytest
from copilot import CopilotClient
from fastapi.testclient import TestClient
from PIL import Image, ImageCms
from proscenium.api.errors import DomainError
from proscenium.app import create_app
from proscenium.auth import Caller
from proscenium.configuration import Settings, _read_dotenv
from proscenium.control import control_request, control_socket_path
from proscenium.copilot.native import (
    BINARY_SHA256,
    SHARED_INSTRUCTIONS,
    Configuration,
    Native,
    is_blender_mcp_configured,
    is_blendswap_mcp_configured,
    resolve_mcp_servers,
    unity_agent,
)
from proscenium.copilot.service import retired_housekeeping
from proscenium.db.ownership import Ownership
from proscenium.db.registry import active_binding_revision
from proscenium.db.store import Transaction
from proscenium.projects import service as project_service
from proscenium.projects.service import Projects
from proscenium.services import Services
from proscenium.sources.common import fingerprint, git

from tools.operations import recovery

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "apps/frontend/dist"
AUTHORING = dict(
    profile_id="authoring",
    name="Project authoring",
    lead_model_id="gpt-6.1-sol",
    worker_model_ids=["gpt-6.1-sol"],
    scope_status="project_scoped",
)


def profile_command(revision=0, profile_id="custom", **changes):
    return dict(
        schema_version="1.0",
        operation_id=str(uuid4()),
        expected_revision=revision,
        profile_id=profile_id,
        name=" Custom authoring ",
        lead_model_id=" claude-sonnet-5.5 ",
        worker_model_ids=[" gpt-5.3-codex ", " gemini-4-carbon "],
        **changes,
    )


def profile_delete(revision, profile_id="custom"):
    return dict(
        schema_version="1.0",
        operation_id=str(uuid4()),
        expected_revision=revision,
        profile_id=profile_id,
    )


def test_effective_profile_order_overrides_and_recipe_view_are_independent(tmp_path):
    settings = Settings(
        data_directory=tmp_path / "machine",
        profiles=(deepcopy(AUTHORING),),
        services=(
            dict(
                provider_id="local-comfy",
                endpoint="http://comfy.invalid",
                capabilities=["image"],
                model_id=None,
                available=None,
            ),
        ),
        provider_options={
            "image_recipes": {
                "local-comfy": {
                    "profile_revision": "comfy-image-1",
                    "unet": "flux-2-klein-4b.safetensors",
                    "clip": "encoder.safetensors",
                    "vae": "vae.safetensors",
                }
            }
        },
    )
    frozen = deepcopy(settings.view())
    services = Services.create(settings)
    owner = Caller("owner", "fixture")
    try:
        assert (
            services.configuration_view()["services"][0]["model_id"]
            == "flux-2-klein-4b.safetensors"
        )
        services.upsert_profile(owner, "authoring", profile_command(profile_id="authoring"))
        services.upsert_profile(owner, "z-profile", profile_command(1, "z-profile"))
        services.upsert_profile(owner, "a-profile", profile_command(2, "a-profile"))
        assert [p["profile_id"] for p in services.effective_profiles()] == [
            "authoring",
            "z-profile",
            "a-profile",
        ]
        assert services.effective_profiles()[0]["name"] == "Custom authoring"
        services.delete_profile(owner, "authoring", profile_delete(3, "authoring"))
        assert [p["profile_id"] for p in services.effective_profiles()] == [
            "z-profile",
            "a-profile",
        ]
        services.upsert_profile(owner, "authoring", profile_command(4, "authoring"))
        assert services.effective_profiles()[0]["profile_id"] == "authoring"
        assert settings.view() == frozen
        with pytest.raises(DomainError) as missing:
            services.delete_profile(owner, "missing", profile_delete(5, "missing"))
        assert missing.value.code == "not_found"
    finally:
        services.close()


def test_private_profiles_survive_recovery_backup_verify_and_restore(tmp_path, monkeypatch):
    settings = Settings(data_directory=tmp_path / "machine", profiles=(deepcopy(AUTHORING),))
    root = tmp_path / "project"
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        project = command(
            browser,
            "/api/v1/projects",
            {"path": str(root), "create": True, "name": "Profile recovery"},
        )
        command(
            browser,
            f"/api/v1/projects/{project['project_id']}/activate",
            {"project_id": project["project_id"], "expected_revision": project["state_revision"]},
        )
        services = browser.app.state.services
        services.upsert_profile(Caller("owner", "fixture"), "custom", profile_command())
        git(
            root,
            "-c",
            "user.name=Offline fixture",
            "-c",
            "user.email=fixture@proscenium.invalid",
            "add",
            "project.json",
            ".gitignore",
            ".gitattributes",
        )
        git(
            root,
            "-c",
            "user.name=Offline fixture",
            "-c",
            "user.email=fixture@proscenium.invalid",
            "commit",
            "-m",
            "Disposable recovery fixture",
        )

    # No native process was started. Keep the fixture independent of unrelated
    # workstation processes while retaining real locks, settlement and backup IO.
    def assert_fixture_stopped(roots):
        assert set(roots) == {root, settings.data_directory}
        assert services.ownership.file.closed

    monkeypatch.setattr(recovery, "assert_stopped", assert_fixture_stopped)
    bundle = tmp_path / "backup"
    recovery.backup(settings, project["project_id"], bundle)
    manifest = recovery.verify(bundle)
    assert "machine/registry.sqlite3" in manifest["files"]
    restored = tmp_path / "restored"
    recovery.restore(bundle, restored, rebind=True)
    restored_services = Services.create(Settings(data_directory=restored / "machine"))
    try:
        assert restored_services.effective_profiles()[0]["profile_id"] == "custom"
        assert restored_services.configuration_view()["revision"] == 1
        with restored_services.registry.store.transaction(write=False) as tx:
            assert {
                r[0]
                for r in tx.connection.execute("SELECT id FROM records WHERE namespace='private'")
            } >= {"configuration.profiles"}
            assert tx.get("private", "owner", required=False) is not None
            assert not tx.all("auth.sessions")
    finally:
        restored_services.close()


def test_owner_profiles_revision_replay_restart_and_preview_configuration(tmp_path):
    settings = Settings(
        data_directory=tmp_path / "machine", profiles=(deepcopy(AUTHORING),), revision=4
    )
    frozen = deepcopy(settings.view())
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        services = browser.app.state.services
        body = profile_command(4)
        path = "/api/v1/configuration/profiles/custom"
        first = browser.put(path, json=body, headers={"Idempotency-Key": body["operation_id"]})
        assert first.status_code == 200
        view = first.json()
        assert view["revision"] == 5
        assert view["profiles"][-1] == dict(
            profile_id="custom",
            name="Custom authoring",
            lead_model_id="claude-sonnet-5.5",
            worker_model_ids=["gpt-5.3-codex", "gemini-4-carbon"],
            scope_status="project_scoped",
        )
        assert (
            browser.put(path, json=body, headers={"Idempotency-Key": body["operation_id"]}).json()
            == view
        )
        stale = profile_command(4)
        conflict = browser.put(path, json=stale, headers={"Idempotency-Key": stale["operation_id"]})
        assert conflict.status_code == 409
        assert conflict.json()["error"]["details"]["current_revision"] == 5
        changed = {**body, "name": "Different"}
        assert (
            browser.put(
                path, json=changed, headers={"Idempotency-Key": body["operation_id"]}
            ).status_code
            == 409
        )
        with pytest.raises(DomainError) as denied:
            services.upsert_profile(Caller("tool", "fixture"), "custom", body)
        assert denied.value.code == "scope_denied"
        for invalid in (
            {**profile_command(5), "name": "   "},
            {**profile_command(5), "worker_model_ids": [" "]},
            {**profile_command(5), "lead_model_id": " "},
            {**profile_command(5), "profile_id": "other"},
        ):
            assert (
                browser.put(
                    path, json=invalid, headers={"Idempotency-Key": invalid["operation_id"]}
                ).status_code
                == 422
            )
        assert settings.view() == frozen
        # Returned copies cannot alter configured or persisted profiles.
        services.effective_profiles()[0]["worker_model_ids"].append("not-persisted")
        assert services.configuration_view() == view
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        assert browser.get("/api/v1/configuration").json() == view
        body = profile_delete(5)
        path = "/api/v1/configuration/profiles/custom/delete"
        first = browser.post(path, json=body, headers={"Idempotency-Key": body["operation_id"]})
        assert first.status_code == 200 and first.json()["revision"] == 6
        assert (
            browser.post(path, json=body, headers={"Idempotency-Key": body["operation_id"]}).json()
            == first.json()
        )
        last = profile_delete(6, "authoring")
        response = browser.post(
            "/api/v1/configuration/profiles/authoring/delete",
            json=last,
            headers={"Idempotency-Key": last["operation_id"]},
        )
        assert response.status_code == 422
        assert settings.view() == frozen


REJECTED_TEARDOWN_EVENTS = [
    ("pending_messages.modified", {}),
    ("session.idle", {"aborted": True}),
    ("session.idle", {"backgroundTasks": [{"id": "task"}]}),
    ("session.shutdown", {"shutdownType": "error"}),
    ("hook.start", {"hookType": "sessionEnd", "success": False}),
    ("hook.start", {"hookType": "sessionEnd", "error": "failed"}),
    ("hook.end", {"hookType": "sessionEnd", "success": False}),
    ("hook.end", {"hookType": "sessionEnd", "error": "fixture failure"}),
    ("session.workspace_file_changed", {}),
    ("session.info", {}),
    ("session.usage_record", {}),
    ("session.model_deselected", {}),
    ("tool.execution_start", {}),
    ("assistant.message", {}),
]


@pytest.mark.parametrize(
    "disconnect_event", [None, *REJECTED_TEARDOWN_EVENTS, "concurrent", "cancelled"]
)
def test_profiles_project_selection_frozen_models_and_native_session_refresh(
    tmp_path, disconnect_event
):
    settings = Settings(data_directory=tmp_path / "machine", profiles=(deepcopy(AUTHORING),))
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        project = command(
            browser,
            "/api/v1/projects",
            {"path": str(tmp_path / "project"), "create": True, "name": "Profiles"},
        )
        project_id = project["project_id"]
        command(
            browser,
            f"/api/v1/projects/{project_id}/activate",
            {"project_id": project_id, "expected_revision": project["state_revision"]},
        )
        services = browser.app.state.services
        owner = Caller("owner", "fixture")
        services.upsert_profile(
            owner, "custom", {**profile_command(), "lead_model_id": "gpt-6.1-sol"}
        )
        projects = services.extension("projects")
        projects.update_settings(
            owner,
            dict(
                schema_version="1.0",
                operation_id=str(uuid4()),
                project_id=project_id,
                expected_revision=0,
                default_profile_id="custom",
                generation_attempt_limit=3,
            ),
        )
        with pytest.raises(DomainError) as busy:
            services.delete_profile(owner, "custom", profile_delete(1))
        assert busy.value.code == "project_busy"
        runtime = services.extension("copilot")
        context_id = "profile-context"
        with services.registry.project_store(project_id).transaction() as tx:
            tx.put(
                "contexts",
                context_id,
                dict(
                    schema_version="1.0",
                    project_id=project_id,
                    context_id=context_id,
                    captured_at="2026-11-15T08:00:00Z",
                    item_id=None,
                    version_id=None,
                    view_mode="none",
                    target=None,
                    camera=None,
                    range=None,
                    selected_objects=[],
                    attachments=[],
                    annotations=[],
                    approved_findings=[],
                ),
                schema="ContextSnapshot",
            )
        runtime.state.submit(
            owner,
            dict(
                schema_version="1.0",
                project_id=project_id,
                request_id="profile-request",
                type="queue",
                text="Discuss profile",
                context_id=context_id,
            ),
        )
        with services.registry.project_store(project_id).transaction(write=False) as tx:
            eff = tx.require("copilot.effective", "profile-request")
        models = ("gpt-6.1-sol", "gpt-5.3-codex", "gemini-4-carbon")
        assert tuple(eff[k] for k in ("lead_model", "worker_model", "unity_worker_model")) == models
        # Editing the profile after admission must not reinterpret this request.
        edited = {
            **profile_command(1),
            "lead_model_id": "gemini-4-neon",
            "worker_model_ids": ["new-worker"],
        }
        services.upsert_profile(owner, "custom", edited)
        # A lexically earlier ID admitted later must not select its models first.
        runtime.state.submit(
            owner,
            dict(
                schema_version="1.0",
                project_id=project_id,
                request_id="aaa-later",
                type="queue",
                text="Later request",
                context_id=context_id,
                profile_id="authoring",
            ),
        )
        opens, disconnected = [], []
        disconnect_started = asyncio.Event()
        finish_disconnect = asyncio.Event()

        async def open_session(project_id, session_id, callbacks, *, models=None):
            opens.append((session_id, models))

            async def disconnect():
                disconnected.append(True)
                events = [
                    ("session.background_tasks_changed", {}),
                    ("session.idle", {}),
                    ("hook.start", {"hookType": "sessionEnd"}),
                    ("hook.end", {"hookType": "sessionEnd", "success": True}),
                    ("session.shutdown", {"shutdownType": "routine"}),
                ]
                if disconnect_event in ("concurrent", "cancelled"):
                    disconnect_started.set()
                    await finish_disconnect.wait()
                    events.append(("assistant.message", {}))
                elif disconnect_event:
                    events.append(disconnect_event)
                for index, (kind, data) in enumerate(events):
                    callbacks["on_event"]({"id": f"disconnect-{index}", "type": kind, "data": data})

            return SimpleNamespace(
                session_id=session_id or "profile-session", disconnect=disconnect
            )

        async def close():
            pass

        runtime.native = SimpleNamespace(open=open_session, close=close)

        async def verify():
            first = await runtime.session(project_id, allow_create=True)
            assert opens == [(None, models)]
            assert await runtime.session(project_id) is first
            with services.registry.project_store(project_id).transaction() as tx:
                for request_id in ("profile-request", "aaa-later"):
                    record = tx.require("requests", request_id)
                    record["receipt"].update(state="cancelled", state_revision=1)
                    tx.put(
                        "requests", request_id, record, expected_revision=0, schema="RequestRecord"
                    )
            waiting = asyncio.create_task(asyncio.Event().wait())
            runtime.sends["other-send"] = waiting
            runtime.send_projects["other-send"] = project_id
            try:
                assert await runtime.session(project_id) is first
            finally:
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
                runtime.sends.clear()
                runtime.send_projects.clear()
            with services.registry.project_store(project_id).transaction() as tx:
                tx.put("invocations", "live-invocation", {"state": "running"})
            assert await runtime.session(project_id) is first
            with services.registry.project_store(project_id).transaction() as tx:
                tx.put(
                    "invocations", "live-invocation", {"state": "completed"}, expected_revision=0
                )
            services.gate.resume(project_id, reconciliation_evidence="fixture idle session")
            previous = runtime.session_callback_owners[id(first)]
            runtime.sends["preparing"] = asyncio.current_task()
            runtime.send_projects["preparing"] = project_id
            try:
                if disconnect_event in ("concurrent", "cancelled"):
                    # Neither caller is the tracked send in this scenario.
                    runtime.sends.clear()
                    observed_failures = []

                    async def attempt_session():
                        try:
                            return await runtime.session(project_id)
                        except DomainError:
                            observed_failures.append(previous.failure)
                            raise

                    first_call = asyncio.create_task(attempt_session())
                    await asyncio.wait_for(disconnect_started.wait(), 1)
                    second_call = asyncio.create_task(attempt_session())
                    await asyncio.sleep(0)
                    assert not second_call.done() and opens == [(None, models)]
                    assert runtime.session_locks[project_id].locked()
                    cancelled = disconnect_event == "cancelled"
                    if cancelled:
                        first_call.cancel()
                    else:
                        finish_disconnect.set()
                    results = await asyncio.wait_for(
                        asyncio.gather(first_call, second_call, return_exceptions=True), 1
                    )
                    code = "provider_unavailable" if cancelled else "attribution_unavailable"
                    if cancelled:
                        assert isinstance(results.pop(0), asyncio.CancelledError)
                    for result in results:
                        assert isinstance(result, DomainError)
                        assert (result.code, result.status) == (code, 409)
                    assert observed_failures == [code] * len(results)
                    assert opens == [(None, models)] and disconnected == [True]
                    return
                if disconnect_event:
                    with pytest.raises(DomainError) as rejected:
                        await runtime.session(project_id)
                    assert rejected.value.code == "attribution_unavailable"
                    assert rejected.value.status == 409
                    assert previous.failure == "attribution_unavailable"
                    assert opens == [(None, models)]
                    assert disconnected == [True]
                    return
                second = await runtime.session(project_id)
            finally:
                runtime.sends.clear()
                runtime.send_projects.clear()
            assert second is not first and disconnected == [True]
            assert opens[-1] == ("profile-session", ("gemini-4-neon", "new-worker", "new-worker"))
            assert previous.settled and previous.failure is None
            services.gate.require(project_id)
            with services.registry.project_store(project_id).transaction(write=False) as tx:
                assert not runtime.state.control(tx)["fenced"]

        browser.portal.call(verify)


def test_retired_housekeeping_does_not_accept_execution_events():
    for kind, data in REJECTED_TEARDOWN_EVENTS:
        assert not retired_housekeeping({"type": kind, "data": data})
    for kind, data in [
        ("session.background_tasks_changed", {}),
        ("session.shutdown", None),
        ("session.shutdown", {"shutdownType": "routine"}),
        ("session.idle", {}),
        ("hook.start", {"hookType": "sessionEnd"}),
        ("hook.end", {"hookType": "sessionEnd", "success": True}),
    ]:
        assert retired_housekeeping({"type": kind, "data": data})
    for event_type in (
        "assistant.message",
        "assistant.message_delta",
        "assistant.turn_start",
        "assistant.turn_end",
        "assistant.streaming_delta",
        "assistant.tool_call_delta",
        "assistant.usage",
        "tool.execution_start",
        "tool.execution_complete",
        "subagent.started",
        "subagent.completed",
        "user.message",
        "permission.requested",
        "permission.completed",
        "user_input.requested",
        "external_tool.requested",
        "session.error",
        "session.task_complete",
        "abort",
        "session.future_event",
    ):
        assert not retired_housekeeping({"type": event_type}), event_type
    for event_type in ("hook.start", "hook.end"):
        assert not retired_housekeeping({"type": event_type, "data": {"hookType": "sessionStart"}})


@pytest.mark.parametrize(
    "servers, expected",
    [
        ({"BLENDSWAP": {}}, True),
        ({"assets": {"type": "http", "url": "https://api.blendswap.com/mcp"}}, True),
        ({"assets": {"type": "sse", "url": "https://blendswap.com/mcp"}}, True),
        ({"assets": {"type": "http", "url": "https://evilblendswap.com/mcp"}}, False),
        ({"assets": {"type": "stdio", "url": "https://blendswap.com/mcp"}}, False),
        ({}, False),
    ],
)
def test_blendswap_mcp_detection(servers, expected):
    assert is_blendswap_mcp_configured(servers) is expected


@pytest.fixture(autouse=True)
def no_external_execution(monkeypatch):
    attempts = []

    def blocked(*args, **kwargs):
        attempts.append("unexpected external execution")
        raise AssertionError("Local runtime smoke checks must remain offline")

    async def blocked_async(*args, **kwargs):
        blocked()

    monkeypatch.setattr(CopilotClient, "start", blocked_async)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked_async)
    yield
    assert attempts == []


def pair(browser):
    operation = str(uuid4())
    response = browser.post(
        "/api/v1/owner/session",
        json={
            "schema_version": "1.0",
            "operation_id": operation,
            "client_nonce": str(uuid4()),
            "pairing_code": browser.app.state.services.auth.issue_pairing(),
        },
        headers={"Origin": str(browser.base_url).rstrip("/"), "Idempotency-Key": operation},
    )
    assert response.status_code == 201
    browser.headers.update(
        {
            "Origin": str(browser.base_url).rstrip("/"),
            "X-CSRF-Token": response.json()["csrf_token"],
        }
    )


def command(browser, path, body):
    payload = {"schema_version": "1.0", "operation_id": str(uuid4()), **body}
    response = browser.post(
        path, json=payload, headers={"Idempotency-Key": payload["operation_id"]}
    )
    response.raise_for_status()
    return response.json()


def test_live_blender_guidance_forbids_factory_reset_and_addon_unloading():
    skill = (ROOT / "agent/skills/blender-authoring/SKILL.md").read_text(encoding="utf-8")
    step_three = skill.split("\n3. ", 1)[1].split("\n4. ", 1)[0]
    for instructions in (SHARED_INSTRUCTIONS, step_three):
        text = " ".join(instructions.replace("`", "").split())
        assert (
            "Never call bpy.ops.wm.read_factory_settings or disable add-ons in "
            "blender-execute_blender_code" in text
        )
        assert "unloads blender_mcp" in text and "127.0.0.1:9876" in text
        assert "in place via bpy.data" in text
    assert "with or without `use_empty=True`" in step_three


def test_configuration_resolves_bundled_native_assets():
    settings = Settings.load(ROOT / "config.example.json")
    config = Configuration.load(settings.runtime)
    assert settings.frontend_directory == FRONTEND
    assert config.cli_path == ROOT / "node_modules/@github/copilot-linux-x64/copilot"
    with config.cli_path.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == BINARY_SHA256
    assert all(Path(path).is_dir() for path in config.skill_directories)
    assert "run_unity_workflow" in unity_agent(config)["tools"]
    for path in (
        "tools/unity/export_blender.py",
        "tools/unity/Editor/UnityWorkflow.cs",
        "tools/unity/Runtime/PauseMenu.cs",
        "tools/unity/Runtime/WalkthroughPlayer.cs",
        "tools/unity/Tests/PlayableTests.cs",
    ):
        assert (ROOT / path).is_file()
    lock = json.loads((ROOT / "docs/implementation/runtime-lock.json").read_text())
    assert lock["released_sdk"]["version"] == version("github-copilot-sdk")
    assert lock["released_cli"]["binary_sha256"] == BINARY_SHA256


def test_secret_env_precedence_and_private_view(tmp_path, monkeypatch):
    app = tmp_path / "app"
    config_dir = tmp_path / "config"
    app.mkdir()
    config_dir.mkdir()
    monkeypatch.setattr("proscenium.configuration.APP_ROOT", app)
    monkeypatch.delenv("BLENDSWAP_KEY", raising=False)
    (app / ".env").write_text('BLENDSWAP_KEY="app-secret"\n')
    (config_dir / ".env").write_text("export BLENDSWAP_KEY = 'config-secret'\n")
    config = config_dir / "config.json"
    config.write_text("{}")
    settings = Settings.load(config)
    environment = dict(os.environ)
    assert settings._config_dir == config_dir.resolve()
    assert settings.secret_env("BLENDSWAP_KEY") == "config-secret"
    monkeypatch.setenv("BLENDSWAP_KEY", "process-secret")
    assert settings.secret_env("BLENDSWAP_KEY") == "process-secret"
    monkeypatch.setenv("BLENDSWAP_KEY", "")
    assert settings.secret_env("BLENDSWAP_KEY") == "config-secret"
    monkeypatch.delenv("BLENDSWAP_KEY")
    (config_dir / ".env").write_text("BLENDSWAP_KEY=\n")
    assert settings.secret_env("BLENDSWAP_KEY") == "app-secret"
    (config_dir / ".env").unlink()
    (config_dir / ".env").symlink_to(app / ".env")
    assert _read_dotenv(config_dir / ".env") == {}
    assert settings.secret_env("BLENDSWAP_KEY") == "app-secret"
    (app / ".env").unlink()
    assert settings.secret_env("BLENDSWAP_KEY") is None
    assert dict(os.environ) == environment
    assert all(
        secret not in json.dumps(settings.view())
        for secret in (
            "process-secret",
            "config-secret",
            "app-secret",
            "BLENDSWAP_KEY",
            "_config_dir",
        )
    )
    assert "_config_dir" not in repr(settings)
    assert Settings(_config_dir=config_dir) == Settings(_config_dir=app)


def test_dotenv_parser_and_bounds(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "\n # comment\nexport KEY = 'single quoted'\nDOUBLE=\"double quoted\"\n"
        "PLAIN = value=with=equals \n_lower=valid\n9INVALID=no\nBAD-KEY=no\n"
        "NO_EQUALS\nEMPTY=\nUNMATCHED='literal\n"
    )
    assert _read_dotenv(path) == {
        "KEY": "single quoted",
        "DOUBLE": "double quoted",
        "PLAIN": "value=with=equals",
        "_lower": "valid",
        "EMPTY": "",
        "UNMATCHED": "'literal",
    }
    path.write_text("KEY=" + "x" * 65536)
    assert _read_dotenv(path) == {}
    assert _read_dotenv(tmp_path) == {}
    assert _read_dotenv(tmp_path / "missing") == {}


def test_synthetic_settings_never_read_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("BLENDSWAP_KEY", raising=False)

    def forbidden(path):
        raise AssertionError("Synthetic settings must not read host dotenv files")

    monkeypatch.setattr("proscenium.configuration._read_dotenv", forbidden)
    assert Settings().secret_env("BLENDSWAP_KEY") is None
    assert Settings.load(tmp_path / "missing.json").secret_env("BLENDSWAP_KEY") is None
    for name in ("lowercase", "BAD-NAME", "9KEY", "", "KEY\n"):
        with pytest.raises(ValueError, match="Invalid environment variable name"):
            Settings().secret_env(name)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"_config_dir": str(tmp_path)}))
    with pytest.raises(ValueError, match="Unknown configuration fields"):
        Settings.load(config)


@pytest.mark.parametrize("transport", ["http", "sse"])
def test_mcp_optional_bearer_wire_copy(transport):
    servers = {
        "blender": {"type": "stdio", "command": "uvx", "args": ["mcp-for-blender==2.3.0"]},
        "blendswap": {
            "type": transport,
            "url": "https://blendswap.com/api/mcp",
            "bearer_token_env": "BLENDSWAP_KEY",
            "headers": {"Accept": "application/json"},
        },
    }
    config = Configuration.load({"worker_model": "fixture", "mcp_servers": servers})
    wire = resolve_mcp_servers(config.mcp_servers, lambda name: "synthetic-token")
    assert wire["blendswap"]["headers"] == {
        "Accept": "application/json",
        "Authorization": "Bearer synthetic-token",
    }
    assert "bearer_token_env" not in wire["blendswap"]
    wire["blender"]["args"].append("wire-only")
    assert config.mcp_servers == servers
    assert config.mcp_servers["blender"]["args"] == ["mcp-for-blender==2.3.0"]
    assert "Authorization" not in config.mcp_servers["blendswap"]["headers"]
    assert "synthetic-token" not in repr(config)
    for token in (None, ""):
        assert resolve_mcp_servers(config.mcp_servers, lambda name: token) == {
            "blender": servers["blender"]
        }


@pytest.mark.parametrize("session_id", [None, "session-one"])
@pytest.mark.parametrize("token", [None, "synthetic-token"])
@pytest.mark.parametrize("models", [None, ("custom-lead", "custom-worker", "custom-unity")])
def test_native_session_uses_resolved_optional_mcp_copy(
    tmp_path, monkeypatch, session_id, token, models
):
    monkeypatch.delenv("BLENDSWAP_KEY", raising=False)
    if token:
        monkeypatch.setenv("BLENDSWAP_KEY", token)
    binary = tmp_path / "copilot"
    binary.write_bytes(b"offline fixture, never executed")
    monkeypatch.setattr(
        "proscenium.copilot.native.BINARY_SHA256", hashlib.sha256(binary.read_bytes()).hexdigest()
    )
    servers = {
        "blender": {"type": "stdio", "command": "uvx", "args": ["mcp-for-blender==2.3.0"]},
        "blendswap": {
            "type": "http",
            "url": "https://blendswap.com/api/mcp",
            "bearer_token_env": "BLENDSWAP_KEY",
        },
    }
    settings = Settings(
        data_directory=tmp_path / "machine",
        runtime={"worker_model": "fixture", "cli_path": str(binary), "mcp_servers": servers},
    )
    native = Native(
        SimpleNamespace(
            settings=settings,
            registry=SimpleNamespace(get=lambda project_id: {"path": str(tmp_path)}),
        )
    )
    calls = []

    async def create_session(**kwargs):
        calls.append(("create", None, kwargs))
        return "offline-session"

    async def resume_session(identity, **kwargs):
        calls.append(("resume", identity, kwargs))
        return "offline-session"

    native.client = SimpleNamespace(create_session=create_session, resume_session=resume_session)
    assert (
        asyncio.run(native.open("project-one", session_id, {}, models=models)) == "offline-session"
    )
    method, identity, wire = calls[0]
    assert wire["model"] == (models[0] if models else "gpt-6.1-sol")
    assert wire["custom_agents"][0]["model"] == (models[1] if models else "fixture")
    assert wire["custom_agents"][1]["model"] == (models[2] if models else "fixture")
    assert (method, identity) == (("resume", session_id) if session_id else ("create", None))
    if token:
        assert wire["mcp_servers"]["blendswap"]["headers"] == {"Authorization": f"Bearer {token}"}
        assert "bearer_token_env" not in wire["mcp_servers"]["blendswap"]
    else:
        assert "blendswap" not in wire["mcp_servers"]
    assert native.config.mcp_servers == servers
    assert "Authorization" not in servers["blendswap"]
    assert "synthetic-token" not in repr(native.config)


@pytest.mark.parametrize(
    "server",
    [
        {"type": "stdio", "bearer_token_env": "BLENDSWAP_KEY"},
        {"type": "local", "bearer_token_env": "BLENDSWAP_KEY"},
        {"type": "http", "bearer_token_env": "bad-name"},
        {"type": "http", "bearer_token_env": "KEY\n"},
        {"type": "http", "bearer_token_env": 42},
        {
            "type": "http",
            "bearer_token_env": "BLENDSWAP_KEY",
            "headers": {"aUtHoRiZaTiOn": "inline"},
        },
        {"type": "http", "headers": {"Authorization": "Bearer inline"}},
        {"type": "http", "headers": None},
        {"type": "http", "headers": []},
        {"type": "http", "headers": {"Accept": 42}},
        {"type": "http", "headers": {42: "value"}},
    ],
)
def test_invalid_mcp_authentication_rejected(server):
    with pytest.raises(ValueError):
        Configuration.load({"worker_model": "fixture", "mcp_servers": {"blendswap": server}})


@pytest.mark.parametrize("servers", [{"": {}}, {" ": {}}, {1: {}}, {"blender": []}, []])
def test_invalid_mcp_entries_rejected(servers):
    with pytest.raises(ValueError):
        Configuration.load({"worker_model": "fixture", "mcp_servers": servers})


@pytest.mark.parametrize(
    ("servers", "expected"),
    [
        ({"blendswap": {"type": "http", "url": "https://blendswap.com/api/mcp"}}, False),
        ({"BLENDER": {}}, True),
        ({"blender-mcp": {}}, True),
        ({"mcp-for-blender": {}}, True),
        ({"authoring": {"type": "stdio", "command": "blender-mcp"}}, True),
        ({"authoring": {"type": "local", "args": ["blender_mcp"]}}, True),
        ({"authoring": {"command": "uvx", "args": ["mcp-for-blender==2.3.0"]}}, True),
        ({"other": {"type": "http", "args": ["mcp-for-blender"]}}, False),
        ({}, False),
    ],
)
def test_blender_mcp_detection(servers, expected):
    assert is_blender_mcp_configured(servers) is expected


def test_compiled_ui_and_owner_boundary(tmp_path):
    assert (FRONTEND / "index.html").is_file(), "Run make build before the smoke tests"
    settings = Settings(data_directory=tmp_path / "machine", frontend_directory=FRONTEND)
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        assert browser.get("/health").status_code == 200
        response = browser.get("/")
        assert response.status_code == 200
        assert 'href="/favicon.svg"' in response.text
        favicon = browser.get("/favicon.svg")
        assert favicon.status_code == 200
        assert favicon.headers["content-type"].startswith("image/svg+xml")
        assert favicon.content == (FRONTEND / "favicon.svg").read_bytes()
        assert browser.get("/favicon.ico").status_code == 200
        assets = re.findall(r'(?:src|href)="(/assets/[^\"]+)"', response.text)
        assert any(path.endswith(".js") for path in assets)
        assert any(path.endswith(".css") for path in assets)
        for path in assets:
            assert browser.get(path).content == (FRONTEND / path.lstrip("/")).read_bytes()
        assert browser.get("/api/v1/configuration").status_code == 401
        assert browser.get("/health", headers={"Host": "untrusted.invalid"}).status_code == 403
        assert (
            browser.get("/health", headers={"Origin": "https://untrusted.invalid"}).status_code
            == 403
        )
        pair(browser)
        assert browser.get("/api/v1/configuration").json() == settings.view()
        status = browser.get("/api/v1/configuration/status")
        assert status.status_code == 200 and status.json()["providers"] == []
        services = browser.app.state.services
        assert services.extension("copilot").native is None
        assert services.extension("lifecycle").errors == {}
    assert services.ownership.file.closed


def test_create_project_under_read_only_parent_rejects_new_and_prepared_commands(tmp_path):
    settings = Settings(data_directory=tmp_path / "machine")
    parent = tmp_path / "read-only"
    parent.mkdir(mode=0o500)
    try:
        if os.access(parent, os.W_OK | os.X_OK):
            pytest.skip("This user can write to a mode-0500 directory")
        workspace = parent / "new" / "project"
        payload = dict(
            schema_version="1.0", operation_id=str(uuid4()), path=str(workspace), create=True
        )
        headers = {"Idempotency-Key": payload["operation_id"]}
        with TestClient(create_app(settings), base_url=settings.origin) as browser:
            pair(browser)
            store = browser.app.state.services.registry.store
            response = browser.post("/api/v1/projects", json=payload, headers=headers)
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "scope_denied"
            assert response.json()["error"]["message"] == (
                f"Cannot create workspace '{workspace}': '{parent}' is not writable"
            )
            intent = dict(fingerprint=fingerprint(payload), state="prepared")
            with store.transaction() as tx:
                assert list(tx.all("project_open_intents")) == []
                tx.put("project_open_intents", payload["operation_id"], intent)

            repeated = browser.post("/api/v1/projects", json=payload, headers=headers)
            assert repeated.status_code == 403
            assert repeated.json() == response.json()
            with store.transaction(write=False) as tx:
                assert list(tx.all("project_open_intents")) == [intent]
            assert list(parent.iterdir()) == []
    finally:
        parent.chmod(0o700)


@pytest.mark.parametrize(
    ("path", "create", "status", "code"),
    [
        ("file/project", True, 400, "invalid_request"),
        ("relative/path", True, 400, "invalid_request"),
        ("  ", True, 400, "invalid_request"),
        ("\x00", True, 400, "invalid_request"),
        ("broken", True, 403, "scope_denied"),
        ("broken/project", True, 403, "scope_denied"),
        ("missing", False, 404, "not_found"),
        ("file", False, 400, "invalid_request"),
        ("file/project", False, 400, "invalid_request"),
        ("x" * 300, True, 400, "invalid_request"),
        ("x" * 300, False, 400, "invalid_request"),
    ],
)
def test_project_open_preflight_rejects_invalid_workspace(tmp_path, path, create, status, code):
    settings = Settings(data_directory=tmp_path / "machine")
    (tmp_path / "file").touch()
    (tmp_path / "broken").symlink_to(tmp_path / "missing")
    payload = dict(
        schema_version="1.0",
        operation_id=str(uuid4()),
        path=path if path in {"relative/path", "  ", "\x00"} else str(tmp_path / path),
        create=create,
    )
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        response = browser.post(
            "/api/v1/projects", json=payload, headers={"Idempotency-Key": payload["operation_id"]}
        )
        assert response.status_code == status
        assert response.json()["error"]["code"] == code
        with browser.app.state.services.registry.store.transaction(write=False) as tx:
            assert list(tx.all("project_open_intents")) == []
        assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize(
    ("entry", "permissions", "required_access"),
    [
        (".", 0, os.X_OK),
        (".", 0o400, os.X_OK),
        (".proscenium", 0, os.X_OK),
        (".proscenium/state.sqlite3", 0, os.R_OK),
    ],
)
def test_open_rejects_unsearchable_workspace_or_unreadable_runtime(
    tmp_path, entry, permissions, required_access
):
    settings = Settings(data_directory=tmp_path / "machine")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = workspace / ".proscenium"
    runtime.mkdir()
    (runtime / "state.sqlite3").touch()
    inaccessible = workspace / entry
    mode = inaccessible.stat().st_mode & 0o777
    inaccessible.chmod(permissions)
    try:
        if os.access(inaccessible, required_access):
            pytest.skip("This user can bypass the restricted entry's permissions")
        with TestClient(create_app(settings), base_url=settings.origin) as browser:
            pair(browser)
            operation_id = str(uuid4())
            response = browser.post(
                "/api/v1/projects",
                json=dict(
                    schema_version="1.0",
                    operation_id=operation_id,
                    path=str(workspace),
                    create=False,
                ),
                headers={"Idempotency-Key": operation_id},
            )
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "scope_denied"
            with browser.app.state.services.registry.store.transaction(write=False) as tx:
                assert list(tx.all("project_open_intents")) == []
    finally:
        inaccessible.chmod(mode)


@pytest.mark.parametrize("entry", ["final", "intermediate", "ancestor"])
def test_create_project_rejects_symlink_swap_after_preflight(tmp_path, monkeypatch, entry):
    settings = Settings(data_directory=tmp_path / "machine")
    parent = tmp_path / "parent"
    parent.mkdir()
    intermediate = parent / "intermediate"
    workspace = intermediate / "project"
    if entry == "final":
        intermediate.mkdir()
    replacement = {"final": workspace, "intermediate": intermediate, "ancestor": parent}[entry]
    outside = tmp_path / "secrets"
    outside.mkdir()
    operation_id = str(uuid4())
    put = Transaction.put
    swaps = []

    def swap_after_preflight(tx, namespace, identity, body, **kwargs):
        result = put(tx, namespace, identity, body, **kwargs)
        if (namespace, identity, body.get("state")) == (
            "project_open_intents",
            operation_id,
            "prepared",
        ):
            if entry == "ancestor":
                replacement.rename(tmp_path / "moved-parent")
            replacement.symlink_to(outside, target_is_directory=True)
            swaps.append(replacement)
        return result

    monkeypatch.setattr(Transaction, "put", swap_after_preflight)
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        response = browser.post(
            "/api/v1/projects",
            json=dict(
                schema_version="1.0", operation_id=operation_id, path=str(workspace), create=True
            ),
            headers={"Idempotency-Key": operation_id},
        )
        assert swaps == [replacement]
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "scope_denied"
        with browser.app.state.services.registry.store.transaction(write=False) as tx:
            assert list(tx.all("projects")) == []
    assert list(outside.iterdir()) == []
    if entry == "ancestor":
        assert list((tmp_path / "moved-parent").iterdir()) == []


def test_bootstrap_standalone_remains_idempotent(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".gitignore").write_text("existing-cache/")
    (workspace / ".gitattributes").write_text("*.blend text\n")
    Projects.bootstrap(workspace, "First name", install_lfs_hooks=False)
    config = Projects.config(workspace)
    assert config["name"] == "First name"
    Projects.bootstrap(workspace, "Second name", install_lfs_hooks=False)
    assert Projects.config(workspace) == config
    assert (workspace / ".gitignore").read_text().startswith("existing-cache/\n")
    assert (workspace / ".gitattributes").read_text().endswith("*.blend text\n")


def test_config_and_open_reject_gitfile_that_points_outside_workspace(tmp_path, monkeypatch):
    settings = Settings(data_directory=tmp_path / "machine")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    Projects.bootstrap(workspace, "Linked metadata", install_lfs_hooks=False)
    metadata = tmp_path / "external-git"
    (workspace / ".git").rename(metadata)
    (workspace / ".git").write_text(f"gitdir: {metadata}\n")
    assert git(workspace, "rev-parse", "--show-toplevel").decode().strip() == str(workspace)

    def unexpected_git(*args, **kwargs):
        pytest.fail("Config must reject a Git file without calling Git")

    monkeypatch.setattr(project_service, "git", unexpected_git)
    with pytest.raises(DomainError) as error:
        Projects.config(workspace)
    assert (error.value.status, error.value.code) == (415, "unsupported_repository")

    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        operation_id = str(uuid4())
        response = browser.post(
            "/api/v1/projects",
            json=dict(
                schema_version="1.0", operation_id=operation_id, path=str(workspace), create=False
            ),
            headers={"Idempotency-Key": operation_id},
        )
        assert response.status_code == 415
        assert response.json()["error"]["code"] == "unsupported_repository"
        with browser.app.state.services.registry.store.transaction(write=False) as tx:
            assert list(tx.all("projects")) == []


@pytest.mark.parametrize("anchored", [False, True])
def test_owner_lock_rejects_symlink_without_touching_target(tmp_path, anchored):
    target = tmp_path / "unrelated"
    target.write_text("leave this file alone\n")
    target.chmod(0o644)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    lock = runtime / "owner.lock"
    owner = Ownership(lock)
    owner.close()
    lock.unlink()
    lock.symlink_to(target)
    runtime_fd = os.open(runtime, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        with pytest.raises(DomainError) as error:
            Ownership(lock, dir_fd=runtime_fd if anchored else None)
        assert (error.value.status, error.value.code) == (403, "scope_denied")
    finally:
        os.close(runtime_fd)
    assert lock.is_symlink()
    assert target.read_text() == "leave this file alone\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


@pytest.mark.parametrize("entry", ["directory", "fifo"])
def test_owner_lock_rejects_nonregular_entry(tmp_path, entry):
    lock = tmp_path / "owner.lock"
    if entry == "directory":
        lock.mkdir()
    else:
        os.mkfifo(lock)
    with pytest.raises(DomainError) as error:
        Ownership(lock)
    assert (error.value.status, error.value.code) == (403, "scope_denied")


def test_project_open_keeps_git_config_portable_and_writes_identity_without_reopening(
    tmp_path, monkeypatch
):
    settings = Settings(data_directory=tmp_path / "machine")
    workspace = tmp_path / "open"
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        registry = browser.app.state.services.registry
        with monkeypatch.context() as patch:

            def unanchored_store(*args, **kwargs):
                pytest.fail("Project open must use the already-anchored store")

            patch.setattr(registry, "project_store", unanchored_store)
            project = command(browser, "/api/v1/projects", {"path": str(workspace), "create": True})
        with registry.project_store(project["project_id"], active=False).transaction(
            write=False
        ) as tx:
            assert tx.require("project_identity", "identity") == {
                "project_id": project["project_id"],
                "repository_id": project["repository_id"],
            }

    assert "/proc/" not in (workspace / ".git/config").read_text()
    assert not git(workspace, "config", "--local", "--get", "core.worktree", required=False)
    assert git(workspace, "rev-parse", "--show-toplevel").decode().strip() == str(workspace)
    assert git(workspace, "status", "--porcelain")
    assert (workspace / ".git/hooks/pre-push").is_file()


@pytest.mark.parametrize("phase", ["init", "lfs"])
def test_project_bootstrap_does_not_redirect_git_when_metadata_path_is_swapped(
    tmp_path, monkeypatch, phase
):
    settings = Settings(data_directory=tmp_path / "machine")
    workspace = tmp_path / "open"
    outside = tmp_path / "other"
    outside.mkdir()
    git(outside, "init", "-b", "main", "--object-format=sha1")
    outside_config = (outside / ".git/config").read_bytes()
    calls = []

    def swap_before_git(root, *args, **kwargs):
        if phase in args:
            (workspace / ".git").rename(workspace / "moved-metadata")
            (workspace / ".git").symlink_to(outside / ".git", target_is_directory=True)
            calls.append(args)
        return git(root, *args, **kwargs)

    monkeypatch.setattr(project_service, "git", swap_before_git)
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        operation_id = str(uuid4())
        response = browser.post(
            "/api/v1/projects",
            json=dict(
                schema_version="1.0", operation_id=operation_id, path=str(workspace), create=True
            ),
            headers={"Idempotency-Key": operation_id},
        )
        assert len(calls) == 1
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "scope_denied"
    assert (outside / ".git/config").read_bytes() == outside_config
    assert not (outside / ".git/hooks/pre-push").exists()
    assert (workspace / "moved-metadata/config").is_file()


def test_project_open_rejects_path_substituted_before_registry_register(tmp_path, monkeypatch):
    settings = Settings(data_directory=tmp_path / "machine")
    workspace = tmp_path / "open"
    moved = tmp_path / "moved"
    other = tmp_path / "other"
    other.mkdir()
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        registry = browser.app.state.services.registry
        register = registry.register

        def swap_before_register(record, *, expected_root=None):
            workspace.rename(moved)
            workspace.symlink_to(other, target_is_directory=True)
            return register(record, expected_root=expected_root)

        monkeypatch.setattr(registry, "register", swap_before_register)
        operation_id = str(uuid4())
        response = browser.post(
            "/api/v1/projects",
            json=dict(
                schema_version="1.0", operation_id=operation_id, path=str(workspace), create=True
            ),
            headers={"Idempotency-Key": operation_id},
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "scope_denied"
        with registry.store.transaction(write=False) as tx:
            assert list(tx.all("projects")) == []
    assert list(other.iterdir()) == []


@pytest.mark.parametrize(
    ("target", "status", "code"),
    [
        ("missing", 404, "not_found"),
        ("overlong", 400, "invalid_request"),
        ("file-parent", 400, "invalid_request"),
        ("runtime", 403, "scope_denied"),
        ("database", 403, "scope_denied"),
    ],
)
def test_project_rebind_rejects_invalid_workspace(tmp_path, target, status, code):
    settings = Settings(data_directory=tmp_path / "machine")
    workspace = tmp_path / "original"
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        project = command(browser, "/api/v1/projects", {"path": str(workspace), "create": True})
        project_id = project["project_id"]
        destination = tmp_path / "missing"
        inaccessible = None
        if target == "overlong":
            destination = tmp_path / ("x" * 300)
        elif target == "file-parent":
            blocker = tmp_path / "file"
            blocker.touch()
            destination = blocker / "child"
        elif target in {"runtime", "database"}:
            destination = tmp_path / "relocated"
            shutil.copytree(workspace, destination)
            inaccessible = destination / (
                ".proscenium" if target == "runtime" else ".proscenium/state.sqlite3"
            )
        payload = dict(
            schema_version="1.0",
            operation_id=str(uuid4()),
            project_id=project_id,
            new_path=str(destination),
            expected_revision=project["state_revision"],
        )
        mode = None
        try:
            if inaccessible is not None:
                mode = inaccessible.stat().st_mode & 0o777
                inaccessible.chmod(0)
                if os.access(inaccessible, os.R_OK):
                    pytest.skip("This user can read a mode-0000 entry")
            response = browser.post(
                f"/api/v1/projects/{project_id}/rebind",
                json=payload,
                headers={"Idempotency-Key": payload["operation_id"]},
            )
            assert response.status_code == status
            assert response.json()["error"]["code"] == code
        finally:
            if inaccessible is not None and mode is not None:
                inaccessible.chmod(mode)
        if target == "missing":
            assert (
                response.json()["error"]["message"] == f"Workspace folder not found: {destination}"
            )
            assert not destination.exists()
        assert browser.app.state.services.registry.get(project_id) == project


def test_project_and_image_survive_quiet_restart(tmp_path):
    settings = Settings(data_directory=tmp_path / "machine", frontend_directory=FRONTEND)
    image = io.BytesIO()
    Image.new("RGB", (16, 16), "blue").save(image, format="PNG")
    data = image.getvalue()
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        project = command(
            browser,
            "/api/v1/projects",
            {"path": str(tmp_path / "project"), "create": True, "name": "Local smoke project"},
        )
        project_id = project["project_id"]
        prefix = f"/api/v1/projects/{project_id}"
        command(
            browser,
            prefix + "/activate",
            {"project_id": project_id, "expected_revision": project["state_revision"]},
        )
        response = browser.put(
            prefix + "/uploads/smoke-image",
            content=data,
            headers={"Content-Type": "image/png", "Idempotency-Key": "smoke-image"},
        )
        assert response.status_code == 201
        artifact = response.json()
        assert artifact["sha256"] == hashlib.sha256(data).hexdigest()
        assert artifact["dimensions"] == {"width": 16, "height": 16}

    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        services = browser.app.state.services
        assert services.registry.active_id() == project_id
        snapshot = browser.get(prefix + "/snapshot").json()
        assert snapshot["project"]["state"] == "awaiting_resume"
        assert snapshot["active_work"] is None and snapshot["jobs"] == []
        with pytest.raises(DomainError, match="explicit Resume"):
            services.gate.require(project_id)
        content = prefix + "/artifacts/smoke-image/content"
        assert browser.get(content).content == data
        partial = browser.get(content, headers={"Range": "bytes=0-7"})
        assert partial.status_code == 206 and partial.content == data[:8]
        assert services.extension("copilot").native is None
        assert services.extension("lifecycle").errors == {}
    assert services.ownership.file.closed


@pytest.mark.parametrize("reason", ["deleted", "empty_recreated", "replaced_with_symlink"])
def test_startup_deactivates_missing_active_project_and_allows_switching(tmp_path, reason):
    settings = Settings(
        data_directory=tmp_path / "machine",
        frontend_directory=FRONTEND,
        profiles=(deepcopy(AUTHORING),),
    )
    root_one = tmp_path / "project-one"
    root_two = tmp_path / "project-two"
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        project_one = command(
            browser,
            "/api/v1/projects",
            {"path": str(root_one), "create": True, "name": "Gone project"},
        )
        project_two = command(
            browser,
            "/api/v1/projects",
            {"path": str(root_two), "create": True, "name": "Surviving project"},
        )
        activation = command(
            browser,
            f"/api/v1/projects/{project_one['project_id']}/activate",
            {
                "project_id": project_one["project_id"],
                "expected_revision": project_one["state_revision"],
            },
        )
        initial_binding_revision = active_binding_revision(
            browser.app.state.services.registry.store
        )
        assert initial_binding_revision == 0

    other = tmp_path / "elsewhere"
    shutil.rmtree(root_one)
    if reason == "empty_recreated":
        root_one.mkdir()
    elif reason == "replaced_with_symlink":
        other.mkdir()
        root_one.symlink_to(other)

    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        services = browser.app.state.services
        assert services.registry.active_id() is None
        assert active_binding_revision(services.registry.store) is None
        assert (
            control_request(control_socket_path(settings), {"action": "status"})[
                "active_project_id"
            ]
            is None
        )
        assert services.resolve_grip_model() == ("authoring", "gpt-6.1-sol")
        assert services.extension("lifecycle").errors == {}
        if reason == "empty_recreated":
            assert not (root_one / ".proscenium").exists()
        elif reason == "replaced_with_symlink":
            assert not (other / ".proscenium").exists()

        listed = {row["project_id"]: row for row in browser.get("/api/v1/projects").json()["items"]}
        unavailable = listed[project_one["project_id"]]
        assert unavailable["state"] == "unavailable"
        assert unavailable["path"] == str(root_one)
        assert unavailable["repository_id"] == project_one["repository_id"]
        assert unavailable["state_revision"] == activation["state_revision"] + 1

        retry_op = str(uuid4())
        retry_missing = browser.post(
            f"/api/v1/projects/{project_one['project_id']}/activate",
            json={
                "schema_version": "1.0",
                "operation_id": retry_op,
                "project_id": project_one["project_id"],
                "expected_revision": unavailable["state_revision"],
            },
            headers={"Idempotency-Key": retry_op},
        )
        assert retry_missing.status_code in {400, 403, 404}

        switched = command(
            browser,
            f"/api/v1/projects/{project_two['project_id']}/activate",
            {
                "project_id": project_two["project_id"],
                "expected_revision": project_two["state_revision"],
            },
        )
        assert switched["state"] == "awaiting_resume"
        assert services.registry.active_id() == project_two["project_id"]
        assert active_binding_revision(services.registry.store) == initial_binding_revision + 2
        snap = browser.get(f"/api/v1/projects/{project_two['project_id']}/snapshot")
        assert snap.status_code == 200
        assert snap.json()["project"]["project_id"] == project_two["project_id"]


def test_startup_marks_moved_active_project_unavailable_for_rebind_and_reactivation(tmp_path):
    settings = Settings(data_directory=tmp_path / "machine", frontend_directory=FRONTEND)
    root = tmp_path / "original"
    moved = tmp_path / "moved"
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        project = command(
            browser,
            "/api/v1/projects",
            {"path": str(root), "create": True, "name": "Relocated project"},
        )
        project_id = project["project_id"]
        command(
            browser,
            f"/api/v1/projects/{project_id}/activate",
            {"project_id": project_id, "expected_revision": project["state_revision"]},
        )
        initial_binding_revision = active_binding_revision(
            browser.app.state.services.registry.store
        )

    root.rename(moved)

    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        services = browser.app.state.services
        assert services.registry.active_id() is None
        listed = browser.get("/api/v1/projects").json()["items"]
        unavailable = next(row for row in listed if row["project_id"] == project_id)
        assert unavailable["state"] == "unavailable"

        rebound = command(
            browser,
            f"/api/v1/projects/{project_id}/rebind",
            {
                "project_id": project_id,
                "expected_revision": unavailable["state_revision"],
                "new_path": str(moved),
            },
        )
        assert rebound["state"] == "rebound"
        after_rebind = services.registry.get(project_id)
        assert after_rebind["path"] == str(moved)
        assert after_rebind["state"] == "inactive"

        reactivated = command(
            browser,
            f"/api/v1/projects/{project_id}/activate",
            {"project_id": project_id, "expected_revision": after_rebind["state_revision"]},
        )
        assert reactivated["state"] == "awaiting_resume"
        assert services.registry.active_id() == project_id
        assert initial_binding_revision is not None
        assert active_binding_revision(services.registry.store) == initial_binding_revision + 2


def test_startup_still_refuses_locked_or_tampered_active_project(tmp_path):
    settings = Settings(data_directory=tmp_path / "machine")
    root = tmp_path / "project"
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        project = command(
            browser,
            "/api/v1/projects",
            {"path": str(root), "create": True, "name": "Protected project"},
        )
        project_id = project["project_id"]
        command(
            browser,
            f"/api/v1/projects/{project_id}/activate",
            {"project_id": project_id, "expected_revision": project["state_revision"]},
        )

    held = Ownership(root / ".proscenium/owner.lock")
    try:
        with pytest.raises(DomainError) as conflict:
            Services.create(settings)
        assert conflict.value.code == "owner_conflict"
    finally:
        held.close()

    # The active binding must remain intact after an ownership refusal.
    recovered = Services.create(settings)
    try:
        assert recovered.registry.active_id() == project_id
    finally:
        recovered.close()

    # A symlinked .proscenium runtime directory must still fail with scope_denied.
    real_runtime = tmp_path / "external-runtime"
    (root / ".proscenium").rename(real_runtime)
    (root / ".proscenium").symlink_to(real_runtime)
    with pytest.raises(DomainError) as denied:
        Services.create(settings)
    assert denied.value.code == "scope_denied"


def test_shutdown_succeeds_if_active_project_deleted_while_running(tmp_path):
    settings = Settings(data_directory=tmp_path / "machine", frontend_directory=FRONTEND)
    root = tmp_path / "vanishing"
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        project = command(
            browser,
            "/api/v1/projects",
            {"path": str(root), "create": True, "name": "Vanishing project"},
        )
        project_id = project["project_id"]
        command(
            browser,
            f"/api/v1/projects/{project_id}/activate",
            {"project_id": project_id, "expected_revision": project["state_revision"]},
        )
        shutil.rmtree(root)
        missing = browser.get(f"/api/v1/projects/{project_id}/snapshot")
        assert missing.status_code == 422
        assert missing.json()["error"]["code"] == "source_unavailable"

    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        services = browser.app.state.services
        assert services.registry.active_id() is None
        assert services.registry.get(project_id)["state"] == "unavailable"


def test_startup_clears_dangling_active_binding_without_project_record(tmp_path):
    settings = Settings(data_directory=tmp_path / "machine")
    initial = Services.create(settings)
    try:
        with initial.registry.store.transaction() as tx:
            tx.put("registry", "active", {"project_id": "project-ghost"})
    finally:
        initial.close()

    restarted = Services.create(settings)
    try:
        assert restarted.registry.active_id() is None
        assert active_binding_revision(restarted.registry.store) is None
    finally:
        restarted.close()


def _heif_bytes(
    image: Image.Image,
    *,
    exif: bytes | None = None,
    icc_profile: bytes | None = None,
    append_images: list[Image.Image] | None = None,
) -> bytes:
    output = io.BytesIO()
    options: dict[str, object] = {"format": "HEIF"}
    if exif is not None:
        options["exif"] = exif
    if icc_profile is not None:
        options["icc_profile"] = icc_profile
    if append_images:
        options["save_all"] = True
        options["append_images"] = append_images
    image.save(output, **options)
    return output.getvalue()


@pytest.mark.parametrize("content_type", ["image/heic", "image/heif"])
def test_heic_and_heif_uploads_normalise_to_png_with_provenance(tmp_path, content_type):
    settings = Settings(data_directory=tmp_path / "machine", frontend_directory=FRONTEND)
    exif = Image.Exif()
    exif[274] = 6  # Rotate 90 CW: 40x20 input becomes 20x40 upright.
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    raw_heic = _heif_bytes(
        Image.new("RGBA", (40, 20), (30, 140, 210, 180)),
        exif=exif.tobytes(),
        icc_profile=icc,
    )
    upload_id = f"upload-{content_type.replace('/', '-')}"

    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        project = command(
            browser,
            "/api/v1/projects",
            {"path": str(tmp_path / "project"), "create": True, "name": "HEIC project"},
        )
        project_id = project["project_id"]
        prefix = f"/api/v1/projects/{project_id}"
        command(
            browser,
            prefix + "/activate",
            {"project_id": project_id, "expected_revision": project["state_revision"]},
        )

        created = browser.put(
            f"{prefix}/uploads/{upload_id}",
            content=raw_heic,
            headers={"Content-Type": content_type, "Idempotency-Key": upload_id},
        )
        assert created.status_code == 201
        artifact = created.json()
        assert artifact["artifact_id"] == upload_id
        assert artifact["media_type"] == "image/png"
        assert artifact["dimensions"] == {"width": 20, "height": 40}
        original_id = "original-" + hashlib.sha256(upload_id.encode()).hexdigest()
        assert [t["kind"] for t in artifact["derived_from"]] == ["orientation", "encode", "encode"]
        assert artifact["derived_from"][0]["parameters"] == {"exif_orientation": 6}
        assert artifact["derived_from"][1]["parameters"] == {"colour_space": "sRGB"}
        assert artifact["derived_from"][2]["parameters"] == {
            "source_media_type": content_type,
            "output_media_type": "image/png",
            "decoder": "pillow-heif",
        }
        assert all(t["input_artifact_ids"] == [original_id] for t in artifact["derived_from"])

        # Replaying the exact same upload is idempotent and returns 200.
        replayed = browser.put(
            f"{prefix}/uploads/{upload_id}",
            content=raw_heic,
            headers={"Content-Type": content_type, "Idempotency-Key": upload_id},
        )
        assert replayed.status_code == 200
        assert replayed.json() == artifact

        # Served content is a valid upright RGBA PNG readable by browsers, VLM and providers.
        served = browser.get(f"{prefix}/artifacts/{upload_id}/content")
        assert served.status_code == 200
        assert served.headers["content-type"] == "image/png"
        decoded = Image.open(io.BytesIO(served.content))
        assert decoded.format == "PNG"
        assert decoded.mode == "RGBA"
        assert decoded.size == (20, 40)

        # Original HEIC/HEIF bytes are preserved intact for provenance.
        original_meta = browser.get(f"{prefix}/artifacts/{original_id}")
        assert original_meta.status_code == 200
        assert original_meta.json()["media_type"] == content_type
        assert original_meta.json()["sha256"] == hashlib.sha256(raw_heic).hexdigest()
        original_content = browser.get(f"{prefix}/artifacts/{original_id}/content")
        assert original_content.status_code == 200
        assert original_content.content == raw_heic

        # Downstream provider image normalisation accepts the uploaded artefact directly.
        providers = browser.app.state.services.extension("providers")
        review_artifact, review_png = providers.image_bytes(project_id, upload_id)
        assert review_artifact["artifact_id"] == upload_id
        assert Image.open(io.BytesIO(review_png)).format == "PNG"


def test_heic_10bit_hdr_and_webp_size_fallback(tmp_path):
    # 10-bit HDR HEIC decodes cleanly to 8-bit PNG.
    heif_hdr = pillow_heif.from_bytes(mode="RGB;16", size=(32, 24), data=bytes(32 * 24 * 6))
    hdr_buf = io.BytesIO()
    heif_hdr.save(hdr_buf)
    hdr_bytes = hdr_buf.getvalue()

    # Build a noisy image whose HEIC and WebP fit under a tight byte cap while lossless PNG exceeds it.
    rng = os.urandom(512 * 512 * 3)
    noisy = Image.frombytes("RGB", (512, 512), rng)
    noisy_heic = _heif_bytes(noisy)
    png_buf = io.BytesIO()
    noisy.save(png_buf, format="PNG")
    webp_buf = io.BytesIO()
    noisy.save(webp_buf, format="WEBP", quality=92)
    largest_compact = max(len(noisy_heic), len(webp_buf.getvalue()))
    assert largest_compact < len(png_buf.getvalue())
    cap = (largest_compact + len(png_buf.getvalue())) // 2

    settings = Settings(
        data_directory=tmp_path / "machine",
        frontend_directory=FRONTEND,
        upload_max_bytes=cap,
    )
    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        project = command(
            browser,
            "/api/v1/projects",
            {"path": str(tmp_path / "project"), "create": True, "name": "HEIC HDR and cap"},
        )
        project_id = project["project_id"]
        prefix = f"/api/v1/projects/{project_id}"
        command(
            browser,
            prefix + "/activate",
            {"project_id": project_id, "expected_revision": project["state_revision"]},
        )

        hdr_reply = browser.put(
            f"{prefix}/uploads/hdr-photo",
            content=hdr_bytes,
            headers={"Content-Type": "image/heic", "Idempotency-Key": "hdr-photo"},
        )
        assert hdr_reply.status_code == 201
        assert hdr_reply.json()["media_type"] == "image/png"
        assert hdr_reply.json()["dimensions"] == {"width": 32, "height": 24}

        capped_reply = browser.put(
            f"{prefix}/uploads/capped-photo",
            content=noisy_heic,
            headers={"Content-Type": "image/heic", "Idempotency-Key": "capped-photo"},
        )
        assert capped_reply.status_code == 201
        capped = capped_reply.json()
        assert capped["media_type"] == "image/webp"
        assert capped["bytes"] <= cap
        assert capped["derived_from"][-1]["parameters"]["output_media_type"] == "image/webp"
        served = browser.get(f"{prefix}/artifacts/capped-photo/content")
        assert served.status_code == 200
        assert Image.open(io.BytesIO(served.content)).format == "WEBP"


def test_heic_upload_rejects_invalid_multiframe_mismatched_oversized_and_direct_promote(tmp_path):
    settings = Settings(
        data_directory=tmp_path / "machine",
        frontend_directory=FRONTEND,
        upload_max_pixels=1000,
    )
    plain_heic = _heif_bytes(Image.new("RGB", (20, 20), "navy"))
    multi_heic = _heif_bytes(
        Image.new("RGB", (16, 16), "red"),
        append_images=[Image.new("RGB", (16, 16), "blue")],
    )
    oversized_heic = _heif_bytes(Image.new("RGB", (64, 32), "green"))
    png_buf = io.BytesIO()
    Image.new("RGB", (16, 16), "blue").save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()
    fake_avif = b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00mif1avif"

    with TestClient(create_app(settings), base_url=settings.origin) as browser:
        pair(browser)
        project = command(
            browser,
            "/api/v1/projects",
            {"path": str(tmp_path / "project"), "create": True, "name": "HEIC validation"},
        )
        project_id = project["project_id"]
        prefix = f"/api/v1/projects/{project_id}"
        command(
            browser,
            prefix + "/activate",
            {"project_id": project_id, "expected_revision": project["state_revision"]},
        )

        cases = [
            ("multi", multi_heic, "image/heic", 415, "unsupported_media_type"),
            ("corrupt", plain_heic[:24], "image/heic", 415, "unsupported_media_type"),
            ("png-as-heic", png_bytes, "image/heic", 415, "unsupported_media_type"),
            ("heic-as-png", plain_heic, "image/png", 415, "unsupported_media_type"),
            ("avif-as-heic", fake_avif, "image/heic", 415, "unsupported_media_type"),
            ("too-many-px", oversized_heic, "image/heic", 413, "image_dimensions_exceeded"),
        ]
        for upload_id, payload, content_type, status, code in cases:
            reply = browser.put(
                f"{prefix}/uploads/{upload_id}",
                content=payload,
                headers={"Content-Type": content_type, "Idempotency-Key": upload_id},
            )
            assert reply.status_code == status, upload_id
            assert reply.json()["error"]["code"] == code, upload_id

        # Non-upload paths (tools, importer, masks) must still refuse raw HEIC promotion.
        artifacts = browser.app.state.services.extension("artifacts")
        with pytest.raises(DomainError) as refused:
            artifacts.promote(
                project_id,
                "direct-heic",
                plain_heic,
                kind="image",
                purpose="concept",
                media_type="image/heic",
            )
        assert refused.value.code == "unsupported_media_type"


@pytest.mark.parametrize(
    ("module", "arguments", "flag"),
    [
        ("proscenium", [], "--config"),
        ("tools.operations.recovery", ["backup"], "--project-id"),
        ("tools.blender", [], "doctor"),
        ("tools.unity.workflow", [], "--project"),
    ],
)
def test_runtime_cli_imports_without_development_history(module, arguments, flag):
    result = subprocess.run(
        [sys.executable, "-m", module, *arguments, "--help"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=10,
        check=True,
    )
    assert flag in result.stdout
