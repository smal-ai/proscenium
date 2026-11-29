import assert from "node:assert/strict";
import { test } from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { ApiClient, type GripDecision, type GripEvent, type GripRequestRecord, type GripSnapshot, type GripWorkRecord } from "../../api";
import { authoringProfileCommand } from "../../app/ConfigurationMenu";
import { GripDecisionCard, gripDecisionAnswer } from "./GripDecisionCard";
import { GripPanel } from "./GripPanel";
import { gripAvailability } from "./useGripCommands";
import { applyGripEvent, readGripHydration, type GripData, type GripProjection } from "./useGripData";

const stamp = "2026-11-29T10:00:00Z";
const asyncNoop = async () => {};
const decision: GripDecision = { schema_version: "1.0", decision_id: "permission", work_id: "grip-work", kind: "permission", state: "pending", state_revision: 3, fingerprint: "a".repeat(64), prompt: "Authorise the service operation?", options: [], tool_name: "grip_manage_service", command_text: "systemctl --user restart fixture.service", target_paths: ["/synthetic/service.conf"], warning: "The active project has unfinished jobs.", invocation_id: "call-2", native_decision_id: null, response: null, resolved_by: null, summary: "Requested restart" };
const snapshot: GripSnapshot = { schema_version: "1.0", session_revision: 0, event_sequence: 0, session_start_sequence: 0, native_session_id: null, active_work: null, pending_decisions: [], effective_model_id: "grip-model", fenced: false, fence_reason: null };
const work: GripWorkRecord = { schema_version: "1.0", work_id: "grip-work", originating_request_id: "grip-request", state: "running", state_revision: 2, native_session_id: "session", model_id: "grip-model" };
const request: GripRequestRecord = { schema_version: "1.0", request_id: "grip-request", accepted_at: stamp, submission: { schema_version: "1.0", request_id: "grip-request", text: "Run the fixture check" }, receipt: { schema_version: "1.0", request_id: "grip-request", state: "accepted", work_id: "grip-work", native_message_id: null, state_revision: 0, replayed: false, detail_code: null }, effective_profile_id: null, effective_model_id: "grip-model" };
const event = (sequence: number, event_type: GripEvent["event_type"], payload: GripEvent["payload"]): GripEvent => ({ schema_version: "1.0", sequence, event_type, payload, occurred_at: stamp, request_id: "grip-request", work_id: "grip-work", actor: { kind: "system", id: "fixture" }, native_session_id: "session", native_event_id: null });
const api = new ApiClient();
const gripData = (projection: Partial<GripProjection> = {}): GripData => ({ snapshot, events: [], requests: [], connection: "connected", error: "", refresh: asyncNoop, refreshModel: asyncNoop, ...projection });

function renderGrip(data: GripData) {
  const availability = gripAvailability(data, false, false, "");
  return renderToStaticMarkup(<GripPanel visible api={api} data={data} commands={{ ...availability, draft: "", error: "", busy: false, pending: null, updateDraft() {}, submit: asyncNoop, stop: asyncNoop, reset: async () => true }} />);
}

test("permission cards expose exact authorisation details and a conspicuous safety warning", () => {
  const markup = renderToStaticMarkup(<GripDecisionCard api={api} decision={decision} onRefresh={asyncNoop} />);
  assert.match(markup, /Approve grip_manage_service\?/);
  assert.match(markup, /<pre class="decision-code"><code>systemctl --user restart fixture\.service<\/code><\/pre>/);
  assert.match(markup, /<code>\/synthetic\/service\.conf<\/code>/);
  assert.match(markup, /role="alert">The active project has unfinished jobs\./);
  assert.match(markup, /Exact revision 3 · Work grip-work · Invocation call-2/);
  assert.ok(markup.includes(decision.fingerprint));
  assert.ok(markup.includes(decision.prompt));
});

test("Grip decisions admit only exact wire answers with null for either permission action", () => {
  const fields = { schema_version: "1.0", operation_id: "operation", decision_id: decision.decision_id, expected_revision: 3, fingerprint: decision.fingerprint };
  assert.deepEqual(gripDecisionAnswer(decision, "approve_once", "ignored", "operation"), { ...fields, action: "approve_once", text: null });
  assert.deepEqual(gripDecisionAnswer(decision, "decline", "ignored", "operation"), { ...fields, action: "decline", text: null });
  const user = { ...decision, kind: "user_input" } as const;
  assert.deepEqual(gripDecisionAnswer(user, "answer", "  local service \n", "operation"), { ...fields, action: "answer", text: "local service" });
  assert.throws(() => gripDecisionAnswer(user, "answer", "  ", "operation"));
  assert.throws(() => gripDecisionAnswer(user, "approve_once", "yes", "operation"));
  assert.throws(() => gripDecisionAnswer({ ...decision, fingerprint: "wrong" }, "decline", "", "operation"));
  assert.throws(() => gripDecisionAnswer({ ...decision, state_revision: -1 }, "decline", "", "operation"));
});

test("Grip renders Markdown and routine tools without any creative controls or links", () => {
  const running = { invocation_id: "call", name: "check_one", state: "running", summary: "Checking", artifact_ids: [], model_id: null };
  const markup = renderGrip(gripData({ snapshot: { ...snapshot, active_work: work }, requests: [request], events: [
    event(1, "request.accepted", request), event(2, "tool.started", running), event(3, "tool.completed", { ...running, state: "completed" }),
    event(4, "tool.started", { ...running, invocation_id: "next", name: "check_two" }),
    event(5, "assistant.delta", { message_id: "reply", text: "**Re", native_agent_id: null }),
    event(6, "assistant.delta", { message_id: "reply", text: "ady** `asset-a`", native_agent_id: null }),
  ] }));
  assert.match(markup, /grip-model · running/);
  assert.match(markup, /<strong>Ready<\/strong> <code>asset-a<\/code>/);
  assert.match(markup, /<details class="activity activity-group"[^>]+>.*2 tool activities/);
  assert.match(markup, /<button[^>]+disabled=""[^>]+>.*?Fresh session<\/button>/);
  assert.match(markup, /Run the fixture check/);
  assert.doesNotMatch(markup, /type="file"|data-entity-kind|>Jobs<|>Agents<|>Target:|>Steer</);
  assert.match(renderGrip(gripData()), /<button[^>]+aria-expanded="false"[^>]*>.*?Fresh session<\/button>/);
  for (const state of ["running", "awaiting_user", "pending", "stop_requested"] as const) {
    const controls = gripAvailability(gripData({ snapshot: { ...snapshot, active_work: { ...work, state } } }), false, false, "  next ");
    assert.equal(controls.canReset, false);
    assert.equal(controls.canStop, state !== "stop_requested");
  }
});

test("Grip fences Queue, but lets the owner start a fresh session once work settles", () => {
  for (const active_work of [null, { ...work, state: "outcome_uncertain" as const }]) {
    const data = gripData({ snapshot: { ...snapshot, active_work, fenced: true, fence_reason: "fixture_fence" } });
    const markup = renderGrip(data);
    assert.match(markup, /role="alert"><strong>Grip is fenced<\/strong><p>fixture_fence<\/p>.*<button type="button" class="subtle" aria-expanded="false">Clear fence &amp; start fresh session<\/button>/);
    const controls = gripAvailability(data, false, false, "next diagnostic");
    assert.equal(controls.canReset, true);
    assert.equal(controls.canQueue, false);
    assert.equal(gripAvailability(data, true, false, "").canReset, false);
    assert.equal(gripAvailability(data, false, true, "").canReset, false);
    assert.equal(gripAvailability({ ...data, connection: "reconnecting" }, false, false, "").canReset, false);
  }
});

test("replays only through the snapshot watermark and leaves work and decisions authoritative", async t => {
  const first = 8;
  const watermark = 110;
  const captured: GripSnapshot = { ...snapshot, session_start_sequence: first, event_sequence: watermark, pending_decisions: [decision] };
  const rows = Array.from({ length: 104 }, (_, i) => event(first + 1 + i, "work.state_changed", work));
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (path: string) => {
    calls.push(path);
    const url = new URL(path, "http://localhost");
    if (url.pathname.endsWith("/snapshot")) return Response.json(captured);
    if (url.pathname.endsWith("/requests")) return Response.json({ items: url.searchParams.has("cursor") ? [request] : [], next_cursor: url.searchParams.has("cursor") ? null : "next" });
    const after = Number(url.searchParams.get("after"));
    const events = rows.filter(entry => entry.sequence > after).slice(0, 100);
    return Response.json({ events, next_after: events.at(-1)?.sequence ?? after, last_available: rows.at(-1)?.sequence });
  });
  const hydrated = await readGripHydration(api, new AbortController().signal);
  assert.deepEqual(hydrated.snapshot, captured);
  assert.deepEqual(hydrated.requests, [request]);
  assert.equal(hydrated.events.length, watermark - first);
  assert.equal(hydrated.events[0].sequence, first + 1);
  assert.equal(hydrated.events.at(-1)?.sequence, watermark);
  assert.deepEqual(calls.map(call => call.slice("/api/v1/grip/".length)), ["snapshot", "requests?limit=100", "requests?cursor=next&limit=100", "events?after=8&limit=100", "events?after=108&limit=100"]);
});

test("Grip journal deduplicates, detects gaps and resets the active view without forgetting requests", () => {
  let data: GripProjection = gripData();
  data = applyGripEvent(data, event(1, "request.accepted", request));
  data = applyGripEvent(data, event(2, "work.state_changed", work));
  assert.equal(data.snapshot?.active_work?.work_id, work.work_id);
  assert.equal(applyGripEvent(data, event(2, "work.state_changed", work)), data);
  assert.throws(() => applyGripEvent(data, event(4, "decision.requested", decision)), /gap/);
  data = applyGripEvent(data, event(3, "decision.requested", decision));
  assert.deepEqual(data.snapshot?.pending_decisions, [decision]);
  data = applyGripEvent(data, event(4, "decision.resolved", { ...decision, state: "declined" }));
  assert.deepEqual(data.snapshot?.pending_decisions, []);
  data = applyGripEvent(data, event(5, "session.reset", { session_revision: 1 }));
  assert.equal(data.snapshot?.session_revision, 1);
  assert.equal(data.snapshot?.session_start_sequence, 5);
  assert.deepEqual(data.events, []);
  assert.deepEqual(data.requests, [request]);
  assert.doesNotMatch(renderGrip(gripData(data)), /Run the fixture check/);
});

test("Grip advances the session revision once when work and request events mark the same fence", () => {
  const uncertainWork = { ...work, state: "outcome_uncertain" as const };
  const uncertainRequest = { ...request, receipt: { ...request.receipt, state: "outcome_uncertain" as const, detail_code: "mutation_outcome_uncertain" } };
  for (const requestFirst of [false, true]) {
    const revision = 7;
    const live = gripData({ snapshot: { ...snapshot, session_revision: revision } });
    const workEvent = event(requestFirst ? 2 : 1, "work.state_changed", uncertainWork);
    const requestEvent = event(requestFirst ? 1 : 2, "request.state_changed", uncertainRequest);
    const fenced = applyGripEvent(live, requestFirst ? requestEvent : workEvent);
    assert.equal(fenced.snapshot?.fenced, true);
    assert.equal(fenced.snapshot?.session_revision, revision + 1);
    const settled = applyGripEvent(fenced, requestFirst ? workEvent : requestEvent);
    assert.equal(settled.snapshot?.session_revision, revision + 1);
    assert.equal(settled.snapshot?.fence_reason, "mutation_outcome_uncertain");
  }
});

test("profile changes trim, replace and explicitly clear the Grip model", () => {
  const form = { profileId: "profile", name: "Profile", lead: "lead", worker: "worker", grip: " grip-a ", unity: null };
  assert.equal(authoringProfileCommand(form, 0, "save").grip_model_id, "grip-a");
  assert.equal(authoringProfileCommand({ ...form, grip: "grip-b" }, 1, "edit").grip_model_id, "grip-b");
  assert.equal(authoringProfileCommand({ ...form, grip: "  " }, 2, "clear").grip_model_id, null);
});
