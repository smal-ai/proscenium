import pytest
from proscenium.api.errors import DomainError
from proscenium.contracts import validate

VERSION = {"schema_version": "1.0"}
FINGERPRINT = "a" * 64
PERMISSION = {
    **VERSION,
    "decision_id": "decision-1",
    "work_id": "work-1",
    "kind": "permission",
    "state": "pending",
    "state_revision": 1,
    "fingerprint": FINGERPRINT,
    "prompt": "Apply this patch?",
    "options": ["approve_once", "decline"],
    "invocation_id": "invocation-1",
    "native_decision_id": None,
    "response": None,
    "resolved_by": None,
    "tool_name": "edit",
    "command_text": "Replace the heading in the operator guide",
    "target_paths": ["/checkout/docs/operator.md"],
}
ANSWER = {
    **VERSION,
    "operation_id": "op-1",
    "decision_id": "decision-1",
    "expected_revision": 1,
    "fingerprint": FINGERPRINT,
}
REQUEST = {
    **VERSION,
    "request_id": "request-1",
    "submission": {**VERSION, "request_id": "request-1", "text": "Check the services"},
    "receipt": {
        **VERSION,
        "request_id": "request-1",
        "state": "accepted",
        "work_id": None,
        "native_message_id": None,
        "state_revision": 1,
        "replayed": False,
        "detail_code": None,
    },
    "accepted_at": "2026-11-29T14:00:00+02:00",
    "effective_profile_id": "default",
    "effective_model_id": "grip-model-v1",
}
SNAPSHOT = {
    **VERSION,
    "event_sequence": 0,
    "session_start_sequence": 0,
    "session_revision": 0,
    "native_session_id": None,
    "effective_model_id": None,
    "active_work": None,
    "pending_decisions": [],
    "fenced": False,
    "fence_reason": None,
}


def assert_invalid(name, payload):
    with pytest.raises(DomainError, match=f"Invalid {name}") as raised:
        validate(name, payload)
    assert raised.value.code == "invalid_request"


def test_grip_permission_decision_accepts_identified_targets():
    assert validate("GripDecision", PERMISSION) == PERMISSION
    unit = {
        **PERMISSION,
        "tool_name": "grip_manage_service",
        "command_text": "systemctl --user restart lmstudio.service",
        "target_paths": [],
        "summary": "Restart the user unit lmstudio.service",
    }
    assert validate("GripDecision", unit) == unit


@pytest.mark.parametrize("field", ["invocation_id", "tool_name", "command_text", "target_paths"])
def test_grip_permission_decision_rejects_missing_required_field(field):
    decision = {**PERMISSION, "summary": "A valid description of the affected file"}
    del decision[field]
    assert_invalid("GripDecision", decision)


@pytest.mark.parametrize(
    "changes",
    [
        {"invocation_id": None},
        {"tool_name": ""},
        {"command_text": ""},
        {"target_paths": None, "summary": "An otherwise valid target"},
        {"target_paths": []},
        {"target_paths": [], "summary": ""},
    ],
)
def test_grip_permission_decision_rejects_invalid_values(changes):
    assert_invalid("GripDecision", {**PERMISSION, **changes})


def test_grip_user_input_does_not_require_tool_details():
    decision = {
        **{
            k: v
            for k, v in PERMISSION.items()
            if k not in {"tool_name", "command_text", "target_paths"}
        },
        "kind": "user_input",
        "invocation_id": None,
        "prompt": "Which service should I inspect?",
        "options": [],
    }
    assert validate("GripDecision", decision) == decision


@pytest.mark.parametrize(
    ("action", "text"), [("answer", "LM Studio"), ("approve_once", None), ("decline", None)]
)
def test_grip_decision_answer_accepts_action_specific_text(action, text):
    answer = {**ANSWER, "action": action, "text": text}
    assert validate("GripDecisionAnswer", answer) == answer


@pytest.mark.parametrize(
    ("action", "text"),
    [("answer", None), ("answer", ""), ("approve_once", "yes"), ("decline", "no")],
)
def test_grip_decision_answer_rejects_incompatible_text(action, text):
    assert_invalid("GripDecisionAnswer", {**ANSWER, "action": action, "text": text})


@pytest.mark.parametrize("event_type", ["request.accepted", "request.state_changed"])
def test_grip_request_model_is_required_in_history_and_events(event_type):
    event = {
        **VERSION,
        "sequence": 1,
        "occurred_at": REQUEST["accepted_at"],
        "event_type": event_type,
        "request_id": REQUEST["request_id"],
        "work_id": None,
        "actor": {"kind": "system", "id": "grip"},
        "native_session_id": None,
        "native_event_id": None,
        "payload": REQUEST,
    }
    assert validate("GripRequestRecord", REQUEST) == REQUEST
    assert validate("GripEvent", event) == event
    invalid_requests = [
        {k: v for k, v in REQUEST.items() if k != "effective_model_id"},
        *({**REQUEST, "effective_model_id": value} for value in (None, "", "x" * 121)),
    ]
    for request in invalid_requests:
        assert_invalid("GripRequestRecord", request)
        assert_invalid("GripEvent", {**event, "payload": request})


def test_grip_snapshot_requires_start_sequence():
    assert validate("GripSnapshot", SNAPSHOT) == SNAPSHOT
    after_reset = {**SNAPSHOT, "event_sequence": 34, "session_start_sequence": 29}
    assert validate("GripSnapshot", after_reset) == after_reset
    assert_invalid(
        "GripSnapshot", {k: v for k, v in SNAPSHOT.items() if k != "session_start_sequence"}
    )
    assert_invalid("GripSnapshot", {**SNAPSHOT, "session_start_sequence": -1})


@pytest.mark.parametrize(
    "override",
    [{}, {"grip_model_id": "grip-model-v1"}, {"grip_model_id": None}],
    ids=["legacy-omission", "model-override", "null-override"],
)
def test_authoring_profile_contracts_accept_optional_grip_model(override):
    profile = {
        "profile_id": "default",
        "name": "Default",
        "lead_model_id": "lead",
        "worker_model_ids": ["worker"],
        **override,
    }
    upsert = {**VERSION, "operation_id": "op-1", "expected_revision": 0, **profile}
    view = {
        **VERSION,
        "revision": 0,
        "generation_attempt_limit": 3,
        "profiles": [{**profile, "scope_status": "project_scoped"}],
        "services": [],
    }
    assert validate("AuthoringProfileUpsert", upsert) == upsert
    assert validate("ConfigurationView", view) == view
