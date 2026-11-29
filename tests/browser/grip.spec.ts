import { expect, test, type Page, type Route, type WebSocketRoute } from "@playwright/test";
import type { ActivityEventData, GripDecision, GripDecisionAnswer, GripEvent, GripRequestRecord, GripRequestSubmit, GripResetCommand, GripSnapshot, GripStopCommand, GripSubscription, ProjectRecord } from "../../apps/frontend/src/api";
import { gripBase, idleGrip, type MockRoute } from "./fixtures";
import { base, deferred, pageOf, project, projectId, stamp, StudioFixture } from "./studio-fixture";

const permission = (id: string): GripDecision => ({
  schema_version: "1.0", decision_id: id, work_id: "grip-work", kind: "permission", state: "pending", state_revision: 7,
  fingerprint: "b".repeat(64), prompt: "Does Grip have permission?", options: [], summary: "Restart the fixture service",
  tool_name: "grip_manage_service", command_text: "systemctl --user restart fixture.service", target_paths: ["/synthetic/fixture.service"],
  warning: "The active project has unfinished jobs.", invocation_id: "tool-call", native_decision_id: null, response: null, resolved_by: null,
});
const running = { schema_version: "1.0" as const, work_id: "grip-work", originating_request_id: "", state: "running" as const, state_revision: 1, native_session_id: "fixture-session", model_id: idleGrip.effective_model_id };

class GripFixture {
  snapshot: GripSnapshot = { ...idleGrip };
  events: GripEvent[] = [];
  requests: GripRequestRecord[] = [];
  sockets: WebSocketRoute[] = [];
  subscriptions: GripSubscription[] = [];
  submissions: GripRequestSubmit[] = [];
  answers: GripDecisionAnswer[] = [];
  stops: GripStopCommand[] = [];
  resets: GripResetCommand[] = [];
  loseNextSubmit = false;
  loseNextReset = false;
  expireReplay = false;
  snapshotsRead = 0;
  readonly studio: StudioFixture;
  constructor(readonly page: Page, origin: string) { this.studio = new StudioFixture(page, origin); }
  panel() { return this.page.getByRole("region", { name: "Grip", exact: true }); }
  tab() { return this.page.getByRole("navigation", { name: "Assistant tabs" }).getByRole("button", { name: "Grip", exact: true }); }
  emit(event_type: GripEvent["event_type"], payload: GripEvent["payload"], send = true) {
    const event: GripEvent = { schema_version: "1.0", sequence: this.events.length + 1, occurred_at: stamp, event_type, actor: { kind: "system", id: "fixture" }, request_id: this.requests.at(-1)?.request_id ?? null, work_id: running.work_id, native_session_id: running.native_session_id, native_event_id: null, payload };
    this.events.push(event);
    this.snapshot.event_sequence = event.sequence;
    if (send) this.sockets.at(-1)?.send(JSON.stringify(event));
    return event;
  }
  decide(decision: GripDecision) {
    this.snapshot.pending_decisions = [...this.snapshot.pending_decisions, decision];
    this.emit("decision.requested", decision);
  }
  async install(routes: MockRoute[] = [], { additionalProjectIds, paired }: { additionalProjectIds?: string[]; paired?: boolean } = {}) {
    const accepted = (route: Route, body: { operation_id: string }, resource_id: string, state: string, state_revision: number) => route.fulfill({ json: { schema_version: "1.0", operation_id: body.operation_id, resource_id, state, state_revision, replayed: false } });
    await this.studio.install({ additionalProjectIds, paired, routes: [
      ...routes,
      { path: `${gripBase}/snapshot`, handler: route => { this.snapshotsRead++; return route.fulfill({ json: this.snapshot }); } },
      { method: "GET", path: `${gripBase}/requests`, handler: route => route.fulfill({ json: pageOf(this.requests) }) },
      { method: "GET", path: `${gripBase}/events`, handler: route => {
        expect(new URL(route.request().url()).searchParams.get("limit")).toBe("100");
        if (this.expireReplay) {
          this.expireReplay = false;
          return route.fulfill({ status: 410, json: { schema_version: "1.0", error: { code: "cursor_expired", message: "Fixture cursor expired", details: {} } } });
        }
        const after = Number(new URL(route.request().url()).searchParams.get("after"));
        const events = this.events.filter(event => event.sequence > after).slice(0, 100);
        return route.fulfill({ json: { schema_version: "1.0", events, next_after: events.at(-1)?.sequence ?? after, last_available: this.events.length } });
      } },
      { method: "POST", path: `${gripBase}/requests`, handler: route => {
        const submission: GripRequestSubmit = route.request().postDataJSON();
        expect(route.request().headers()["idempotency-key"]).toBe(submission.request_id);
        this.submissions.push(submission);
        if (this.loseNextSubmit) { this.loseNextSubmit = false; return route.abort("failed"); }
        const record: GripRequestRecord = { schema_version: "1.0", request_id: submission.request_id, submission, accepted_at: stamp, effective_profile_id: null, effective_model_id: idleGrip.effective_model_id,
          receipt: { schema_version: "1.0", request_id: submission.request_id, state: "accepted", work_id: running.work_id, native_message_id: null, state_revision: 0, replayed: false, detail_code: null } };
        this.requests.push(record);
        this.emit("request.accepted", record);
        this.snapshot.active_work = { ...running, originating_request_id: submission.request_id };
        this.emit("work.state_changed", this.snapshot.active_work);
        return route.fulfill({ status: 202, json: record.receipt });
      } },
      { method: "POST", path: /\/api\/v1\/grip\/decisions\/[^/]+\/answer$/, handler: route => {
        const body: GripDecisionAnswer = route.request().postDataJSON();
        expect(route.request().headers()["idempotency-key"]).toBe(body.operation_id);
        expect(new URL(route.request().url()).pathname).toBe(`${gripBase}/decisions/${body.decision_id}/answer`);
        this.answers.push(body);
        const decision = this.snapshot.pending_decisions.find(value => value.decision_id === body.decision_id)!;
        this.snapshot.pending_decisions = this.snapshot.pending_decisions.filter(value => value !== decision);
        this.emit("decision.resolved", { ...decision, state: body.action === "decline" ? "declined" : "answered", response: body });
        return accepted(route, body, decision.decision_id, "answered", decision.state_revision);
      } },
      { method: "POST", path: `${gripBase}/stop`, handler: route => {
        const body: GripStopCommand = route.request().postDataJSON();
        expect(route.request().headers()["idempotency-key"]).toBe(body.operation_id);
        this.stops.push(body);
        this.snapshot.active_work = { ...this.snapshot.active_work!, state: "stop_requested", state_revision: 2 };
        this.emit("work.state_changed", this.snapshot.active_work);
        return accepted(route, body, body.target_work_id, "stop_requested", 2);
      } },
      { method: "POST", path: `${gripBase}/reset`, handler: route => {
        const body: GripResetCommand = route.request().postDataJSON();
        expect(route.request().headers()["idempotency-key"]).toBe(body.operation_id);
        expect(body.expected_revision).toBe(this.snapshot.session_revision);
        this.resets.push(body);
        this.snapshot.active_work = null;
        this.snapshot.native_session_id = null;
        this.snapshot.fenced = false;
        this.snapshot.fence_reason = null;
        this.snapshot.pending_decisions = [];
        this.snapshot.session_revision++;
        this.snapshot.session_start_sequence = this.emit("session.reset", { session_revision: this.snapshot.session_revision }).sequence;
        if (this.loseNextReset) { this.loseNextReset = false; return route.abort("failed"); }
        return accepted(route, body, "grip", "completed", this.snapshot.session_revision);
      } },
    ] });
    await this.page.routeWebSocket(`**${gripBase}/events/ws`, socket => {
      this.sockets.push(socket);
      socket.onMessage(message => {
        const subscription: GripSubscription = JSON.parse(String(message));
        this.subscriptions.push(subscription);
        expect(subscription).toEqual({ schema_version: "1.0", after_sequence: expect.any(Number) });
        socket.send(JSON.stringify({ schema_version: "1.0", type: "welcome", earliest_sequence: this.events.length ? 1 : 0, last_sequence: this.events.length }));
        for (const event of this.events.filter(entry => entry.sequence > subscription.after_sequence)) socket.send(JSON.stringify(event));
        socket.send(JSON.stringify({ schema_version: "1.0", type: "caught_up", through_sequence: this.events.length }));
      });
    });
  }
  async openGrip() {
    await this.tab().click();
    await expect(this.panel().getByRole("status", { name: "" }).filter({ hasText: /^Ready$/ })).toBeVisible();
  }
}

test("pairs cold with no project and streams machine-only Grip conversation", async ({ page, baseURL }) => {
  const fixture = new GripFixture(page, baseURL!);
  await fixture.install([
    { path: "/api/v1/projects", body: pageOf([]) },
    { method: "POST", path: "/api/v1/owner/session", body: { schema_version: "1.0", owner_session_id: "synthetic", csrf_token: "synthetic-only", expires_at: "2027-01-01T00:00:00Z" } },
  ], { paired: false });
  await page.goto("/#pair=" + "a".repeat(32));
  await page.getByRole("button", { name: "Connect this browser" }).click();
  await expect(page.getByRole("heading", { name: "No active project", exact: true })).toBeVisible();
  await fixture.openGrip();
  const panel = fixture.panel();
  await expect(panel.getByText("synthetic-grip", { exact: true })).toBeVisible();
  const draft = panel.getByRole("textbox", { name: "Message Grip" });
  await draft.fill("Check local services");
  await draft.press("Shift+Enter");
  await draft.press("Enter");
  await expect(panel.locator(".user-message").getByText("Check local services", { exact: true })).toBeVisible();
  expect(fixture.submissions).toEqual([{ schema_version: "1.0", request_id: expect.any(String), text: "Check local services" }]);
  const activity: ActivityEventData = { invocation_id: "tool-a", name: "status_one", state: "running", summary: "Checking", artifact_ids: [], model_id: null };
  fixture.emit("tool.started", activity);
  fixture.emit("tool.completed", { ...activity, state: "completed", summary: "Responded" });
  fixture.emit("tool.started", { ...activity, invocation_id: "tool-b", name: "status_two" });
  const delta = fixture.emit("assistant.delta", { message_id: "msg", text: "**Service", native_agent_id: null });
  fixture.sockets[0].send(JSON.stringify(delta));
  fixture.emit("assistant.delta", { message_id: "msg", text: " healthy**", native_agent_id: null });
  await expect(panel.locator(".assistant-message strong").getByText("Service healthy")).toBeVisible();
  fixture.emit("assistant.completed", { message_id: "msg", text: "**Service healthy**\n\n`asset-a`", native_agent_id: null });
  await expect(panel.locator(".assistant-message code")).toHaveText("asset-a");
  await expect(panel.locator(".activity-group").getByText("2 tool activities")).toBeVisible();
  await panel.getByText("2 tool activities").click();
  await expect(panel.getByText("Tool: status_one")).toBeVisible();
  await expect(panel.getByText("Tool: status_two")).toBeVisible();
  await expect(panel.getByRole("button", { name: /target|jobs|agents|attach|steer/i })).toHaveCount(0);
  await expect(panel.locator("input[type=file], [data-entity-kind]")).toHaveCount(0);
  await expect(page.locator(".assistant-footer")).toHaveCount(0);
  fixture.studio.assertHermetic();
});

test("shows the hidden Grip badge and binds approve once, decline and answer to the exact decision", async ({ page, baseURL }) => {
  const fixture = new GripFixture(page, baseURL!);
  await fixture.install();
  await fixture.studio.open();
  await expect.poll(() => fixture.subscriptions.length).toBe(1);
  const decision = permission("approve");
  fixture.decide(decision);
  await expect(fixture.tab()).toHaveAttribute("data-pending-grip-decisions", "1");
  await expect(fixture.tab().locator(".tab-count")).toHaveText("1");
  await expect(page.getByRole("button", { name: "Copilot", exact: true })).toHaveAttribute("aria-selected", "true");
  await fixture.tab().click();
  const panel = fixture.panel();
  await expect(panel.getByRole("heading", { name: "Approve grip_manage_service?" })).toBeVisible();
  await expect(panel.locator("pre.decision-code").first()).toHaveText(decision.command_text!);
  await expect(panel.getByRole("list", { name: "Target paths" })).toContainText(decision.target_paths![0]);
  await expect(panel.getByRole("alert")).toHaveText(decision.warning!);
  await panel.getByText("Technical details & fingerprint").click();
  await expect(panel.getByText(decision.fingerprint)).toBeVisible();
  await panel.getByRole("button", { name: "Approve once" }).click();
  await expect(fixture.tab()).toHaveAttribute("data-pending-grip-decisions", "0");
  fixture.decide(permission("decline"));
  await panel.getByRole("button", { name: "Decline", exact: true }).click();
  await expect(fixture.tab()).toHaveAttribute("data-pending-grip-decisions", "0");
  fixture.decide({ ...permission("ask"), kind: "user_input", tool_name: "Select service" });
  await panel.getByRole("textbox", { name: "Decision answer" }).fill("  fixture  ");
  await panel.getByRole("button", { name: "Send answer" }).click();
  await expect(fixture.tab()).toHaveAttribute("data-pending-grip-decisions", "0");
  const answer = { schema_version: "1.0", operation_id: expect.any(String), expected_revision: 7, fingerprint: decision.fingerprint };
  expect(fixture.answers).toEqual([
    { ...answer, decision_id: "approve", action: "approve_once", text: null },
    { ...answer, decision_id: "decline", action: "decline", text: null },
    { ...answer, decision_id: "ask", action: "answer", text: "fixture" },
  ]);
  fixture.studio.assertHermetic();
});

test("preserves machine events, decisions and the draft across project activation, then stops and resets", async ({ page, baseURL }) => {
  const fixture = new GripFixture(page, baseURL!);
  const other: ProjectRecord = { ...project, project_id: "other", name: "Other fixture project", path: "/synthetic/other", state: "inactive" };
  let active = projectId;
  await fixture.install([
    { path: "/api/v1/projects", handler: route => route.fulfill({ json: pageOf([project, other].map(record => ({ ...record, state: active === record.project_id ? "active" : "inactive" }))) }) },
    { method: "POST", path: `/api/v1/projects/${other.project_id}/activate`, handler: route => { active = other.project_id; return route.fulfill({ json: { ...other, state: "active" } }); } },
    { method: "GET", path: `/api/v1/projects/${other.project_id}/snapshot`, handler: route => route.fulfill({ json: { ...fixture.studio.snapshot, project: { ...other, state: "active" } } }) },
    { method: "GET", path: `/api/v1/projects/${other.project_id}/events`, body: { schema_version: "1.0", project_id: "other", events: [], last_available: 0 } },
    { method: "GET", path: new RegExp(`^${base.replace(projectId, other.project_id)}/(requests|items|jobs|reviews|artifacts|selections|annotations)$`), body: pageOf([]) },
  ], { additionalProjectIds: [other.project_id] });
  await fixture.studio.open();
  await fixture.openGrip();
  const panel = fixture.panel();
  await panel.getByRole("textbox", { name: "Message Grip" }).fill("Find the service state");
  await panel.getByRole("button", { name: "Queue" }).click();
  await expect(panel.locator(".user-message").getByText("Find the service state", { exact: true })).toBeVisible();
  await expect(panel.getByRole("button", { name: "Fresh session" })).toBeDisabled();
  await panel.getByRole("textbox", { name: "Message Grip" }).fill("Keep this follow-up");
  fixture.decide(permission("keep"));
  await expect(panel.getByRole("heading", { name: "Approve grip_manage_service?" })).toBeVisible();
  await page.getByRole("button", { name: project.name, exact: true }).click();
  await page.getByLabel("Saved project").selectOption(other.project_id);
  await page.getByRole("button", { name: "Activate selected project" }).click();
  await expect(page.getByRole("button", { name: other.name, exact: true })).toBeVisible();
  await expect(panel.locator(".user-message").getByText("Find the service state", { exact: true })).toBeVisible();
  await expect(panel.getByRole("heading", { name: "Approve grip_manage_service?" })).toBeVisible();
  await expect(panel.getByRole("textbox", { name: "Message Grip" })).toHaveValue("Keep this follow-up");
  expect(fixture.subscriptions).toEqual([{ schema_version: "1.0", after_sequence: 0 }]);
  await panel.getByRole("button", { name: "Stop", exact: true }).click();
  await expect(panel.getByText("Stopping…", { exact: true })).toBeVisible();
  await expect(panel.getByRole("button", { name: "Stop", exact: true })).toBeDisabled();
  expect(fixture.stops).toEqual([{ schema_version: "1.0", operation_id: expect.any(String), target_work_id: "grip-work" }]);
  fixture.snapshot.pending_decisions = [];
  fixture.emit("decision.resolved", { ...permission("keep"), state: "cancelled" });
  fixture.emit("work.state_changed", { ...fixture.snapshot.active_work!, state: "stopped", state_revision: 3 });
  fixture.snapshot.active_work = null;
  await panel.getByRole("button", { name: "Fresh session" }).click();
  await expect(panel.getByRole("button", { name: "Start fresh session", exact: true })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(panel.getByRole("button", { name: "Fresh session" })).toBeFocused();
  await panel.getByRole("button", { name: "Fresh session" }).click();
  await panel.getByRole("button", { name: "Start fresh session", exact: true }).click();
  await expect(panel.locator(".user-message").getByText("Find the service state", { exact: true })).toHaveCount(0);
  await expect(panel.getByRole("heading", { name: "Workstation technician" })).toBeVisible();
  expect(fixture.resets).toEqual([{ schema_version: "1.0", operation_id: expect.any(String), expected_revision: 0 }]);
  expect(fixture.requests).toHaveLength(1);
  expect(fixture.subscriptions).toHaveLength(1);
  fixture.studio.assertHermetic();
});

test("sets, edits and explicitly clears a profile's Grip model", async ({ page, baseURL }) => {
  const fixture = new GripFixture(page, baseURL!);
  await fixture.install();
  await fixture.studio.open();
  await page.getByTitle("Services & models", { exact: true }).click();
  const edit = page.getByRole("button", { name: "Edit profile Project authoring" });
  const model = page.getByLabel("Grip model", { exact: true });
  const save = page.getByRole("button", { name: "Save profile" });
  const row = page.locator(".profile-row").filter({ hasText: "Project authoring" });
  for (const [field, expected] of [["  fixture-grip  ", "fixture-grip"], ["next-grip", "next-grip"], ["", null]] as const) {
    await edit.click();
    if (expected !== "fixture-grip") {
      await expect(model).toHaveValue(expected === null ? "next-grip" : "fixture-grip");
      await expect(page.locator(`#copilot-model-suggestions option[value="${expected === null ? "next-grip" : "fixture-grip"}"]`)).toHaveCount(1);
    }
    await model.fill(field);
    const request = page.waitForRequest(req => req.method() === "PUT" && req.url().endsWith("/configuration/profiles/authoring"));
    await save.click();
    expect((await request).postDataJSON().grip_model_id).toBe(expected);
    await expect(row).toContainText(`Grip: ${expected ?? "Lead model"}`);
  }
  fixture.studio.assertHermetic();
});

test("reuses a lost submission ID, resumes ordinary disconnects and fully resyncs an expired cursor", async ({ page, baseURL }) => {
  const fixture = new GripFixture(page, baseURL!);
  fixture.emit("assistant.completed", { message_id: "old", text: "Replayed message", native_agent_id: null }, false);
  fixture.expireReplay = true;
  await fixture.install();
  await fixture.studio.open();
  await fixture.openGrip();
  const requestReads = () => fixture.studio.guard!.calls.filter(call => call.method === "GET" && call.url.startsWith(`${gripBase}/requests?`)).length;
  expect(requestReads()).toBe(2);
  expect(fixture.subscriptions).toEqual([{ schema_version: "1.0", after_sequence: 1 }]);
  await expect(fixture.panel().getByText("Replayed message")).toBeVisible();
  fixture.sockets[0].close({ code: 1012 });
  await expect.poll(() => fixture.subscriptions.length).toBe(2);
  expect(fixture.subscriptions[1].after_sequence).toBe(1);
  expect(requestReads()).toBe(2);
  fixture.sockets[1].send(JSON.stringify({ schema_version: "1.0", type: "resync_required", reason: "cursor_expired" }));
  const reset = fixture.emit("session.reset", { session_revision: 1 }, false);
  fixture.snapshot.session_revision = 1;
  fixture.snapshot.session_start_sequence = reset.sequence;
  await expect(fixture.panel().getByText("Replayed message")).toHaveCount(0);
  await expect.poll(() => fixture.subscriptions.length).toBe(3);
  expect(fixture.subscriptions[2].after_sequence).toBe(reset.sequence);
  expect(requestReads()).toBe(3);
  fixture.loseNextSubmit = true;
  await fixture.panel().getByRole("textbox", { name: "Message Grip" }).fill("Retain this exact request");
  await fixture.panel().getByRole("button", { name: "Queue" }).click();
  await expect(fixture.panel().getByRole("button", { name: "Queue" })).toBeDisabled();
  await fixture.panel().getByRole("button", { name: "Reconcile original request / retry same ID" }).click();
  await expect(fixture.panel().locator(".user-message").getByText("Retain this exact request", { exact: true })).toBeVisible();
  expect(fixture.submissions).toEqual([fixture.submissions[0], fixture.submissions[0]]);
  fixture.studio.assertHermetic();
});

for (const reason of ["subscription_timeout", "cursor_expired"]) {
  test(`recovers from a Grip policy close (${reason}) without unpairing Studio`, async ({ page, baseURL }) => {
    const fixture = new GripFixture(page, baseURL!);
    await fixture.install();
    await fixture.studio.open();
    await fixture.studio.ready();
    await expect.poll(() => fixture.subscriptions.length).toBe(1);
    const readsBeforeClose = fixture.snapshotsRead;
    fixture.sockets[0].close({ code: 1008, reason });
    await expect.poll(() => fixture.subscriptions.length).toBe(2);
    expect(fixture.snapshotsRead).toBeGreaterThan(readsBeforeClose);
    await expect(page.getByRole("heading", { name: "Your workstation. Your studio." })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Copilot", exact: true })).toHaveAttribute("aria-selected", "true");
    await fixture.openGrip();
    fixture.studio.assertHermetic();
  });
}

test("waits for the durable request ID returned when another tab has retained the same submission", async ({ page, baseURL }) => {
  const fixture = new GripFixture(page, baseURL!);
  await fixture.install();
  await fixture.studio.open();
  await fixture.openGrip();
  const panel = fixture.panel();
  const draft = panel.getByRole("textbox", { name: "Message Grip" });
  const queue = panel.getByRole("button", { name: "Queue", exact: true });
  const retained: GripRequestSubmit = { schema_version: "1.0", request_id: "original-id", text: "Check the service" };
  await draft.fill(retained.text);
  // Simulate another tab writing the durable command after this tab has already mounted.
  await page.evaluate(command => localStorage.setItem("proscenium.owner.command.grip.request", JSON.stringify(command)), retained);
  await queue.click();
  await expect(panel.locator(".user-message")).toContainText(retained.text);
  expect(fixture.submissions).toEqual([retained]);
  expect(fixture.requests[0].receipt.request_id).toBe(retained.request_id);
  const settled: GripRequestRecord = { ...fixture.requests[0], receipt: { ...fixture.requests[0].receipt, state: "completed", state_revision: 1 } };
  fixture.snapshot.active_work = null;
  fixture.requests[0] = settled;
  fixture.emit("work.state_changed", { ...running, originating_request_id: retained.request_id, state: "completed", state_revision: 2 });
  fixture.emit("request.state_changed", settled);
  await expect(panel.getByRole("button", { name: "Fresh session" })).toBeEnabled();
  await draft.fill("Follow-up check");
  await expect(queue).toBeEnabled();
  fixture.studio.assertHermetic();
});

test("a live fence invalidates the old Fresh session card and requires a new confirmation", async ({ page, baseURL }) => {
  const fixture = new GripFixture(page, baseURL!);
  const prefenceRevision = 7;
  fixture.snapshot.session_revision = prefenceRevision;
  await fixture.install();
  await fixture.studio.open();
  await fixture.openGrip();
  const panel = fixture.panel();
  const alert = panel.getByRole("alert").filter({ hasText: "Grip is fenced" });
  const recover = alert.getByRole("button", { name: "Clear fence & start fresh session" });
  const confirm = panel.getByRole("region", { name: "Confirm fresh Grip session" });
  const draft = panel.getByRole("textbox", { name: "Message Grip" });
  const queue = panel.getByRole("button", { name: "Queue", exact: true });
  await draft.fill("Inspect the service state");
  await panel.getByRole("button", { name: "Fresh session", exact: true }).click();
  await expect(confirm).toBeVisible();
  const uncertain = { ...running, originating_request_id: "other-tab", state: "outcome_uncertain" as const };
  fixture.snapshot.active_work = uncertain;
  fixture.snapshot.fenced = true;
  fixture.snapshot.fence_reason = "outcome_uncertain";
  fixture.snapshot.session_revision = prefenceRevision + 1;
  fixture.emit("work.state_changed", uncertain);
  await expect(alert).toBeVisible();
  await expect(confirm).toHaveCount(0);
  expect(fixture.resets).toHaveLength(0);
  await expect(queue).toBeDisabled();
  await expect(recover).toBeEnabled();
  await recover.click();
  await expect(confirm.getByText("Starting a fresh session clears the fence and starts a new conversation without undoing or replaying previous workstation effects.", { exact: false })).toBeVisible();
  await confirm.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(recover).toBeFocused();
  expect(fixture.resets).toHaveLength(0);
  await recover.click();
  await confirm.getByRole("button", { name: "Start fresh session", exact: true }).click();
  await expect(alert).toHaveCount(0);
  await expect(confirm).toHaveCount(0);
  await expect(queue).toBeEnabled();
  expect(fixture.resets).toEqual([{ schema_version: "1.0", operation_id: expect.any(String), expected_revision: prefenceRevision + 1 }]);
  expect(fixture.submissions).toHaveLength(0);
  await queue.click();
  await expect(panel.locator(".user-message")).toContainText("Inspect the service state");
  expect(fixture.submissions).toHaveLength(1);
  fixture.studio.assertHermetic();
});

test("a reset confirmed by the journal dismisses a stale Fresh session card even when its HTTP response is lost", async ({ page, baseURL }) => {
  const fixture = new GripFixture(page, baseURL!);
  fixture.snapshot.session_revision = 7;
  fixture.loseNextReset = true;
  await fixture.install();
  await fixture.studio.open();
  await fixture.openGrip();
  const panel = fixture.panel();
  const trigger = panel.getByRole("button", { name: "Fresh session", exact: true });
  const confirm = panel.getByRole("button", { name: "Start fresh session", exact: true });
  await trigger.click();
  await expect(confirm).toBeVisible();
  await confirm.click();
  await expect(confirm).toHaveCount(0);
  await expect(trigger).toHaveAttribute("aria-expanded", "false");
  await expect(trigger).toBeEnabled();
  expect(fixture.snapshot.session_revision).toBe(8);
  expect(fixture.resets).toEqual([{ schema_version: "1.0", operation_id: expect.any(String), expected_revision: 7 }]);
  fixture.studio.assertHermetic();
});

test("selecting another active-project profile updates Grip's idle model without reopening its socket", async ({ page, baseURL }) => {
  const fixture = new GripFixture(page, baseURL!);
  fixture.studio.configuration.profiles = ["a", "b"].map(name => ({ profile_id: `profile-${name}`, name: `Profile ${name.toUpperCase()}`, lead_model_id: "lead", grip_model_id: `model-${name}`, worker_model_ids: ["worker"], scope_status: "project_scoped" }));
  fixture.studio.snapshot.settings.default_profile_id = "profile-a";
  await fixture.install([{ path: `${gripBase}/snapshot`, handler: route => {
    const active = fixture.studio.configuration.profiles.find(profile => profile.profile_id === fixture.studio.snapshot.settings.default_profile_id);
    return route.fulfill({ json: { ...fixture.snapshot, effective_model_id: active?.grip_model_id } });
  } }]);
  await fixture.studio.open();
  await fixture.openGrip();
  await expect(fixture.panel().getByText("model-a", { exact: true })).toBeVisible();
  await page.getByTitle("Services & models", { exact: true }).click();
  const profile = page.getByRole("combobox", { name: "Copilot profile" });
  await expect(profile).toHaveValue("profile-a");
  await profile.selectOption("profile-b");
  await expect(fixture.panel().getByText("model-b", { exact: true })).toBeVisible();
  await profile.selectOption("profile-a");
  await expect(fixture.panel().getByText("model-a", { exact: true })).toBeVisible();
  expect(fixture.sockets).toHaveLength(1);
  expect(fixture.subscriptions).toEqual([{ schema_version: "1.0", after_sequence: 0 }]);
  fixture.studio.assertHermetic();
});

test("a profile change during Grip hydration refreshes the captured model without a second subscription", async ({ page, baseURL }) => {
  const fixture = new GripFixture(page, baseURL!);
  fixture.studio.configuration.profiles = ["a", "b"].map(name => ({ profile_id: `profile-${name}`, name: `Profile ${name.toUpperCase()}`, lead_model_id: "lead", grip_model_id: `model-${name}`, worker_model_ids: ["worker"], scope_status: "project_scoped" }));
  fixture.studio.snapshot.settings.default_profile_id = "profile-a";
  const requestsStarted = deferred();
  const releaseRequests = deferred();
  const modelReads: Array<string | null | undefined> = [];
  await fixture.install([
    { path: `${gripBase}/snapshot`, handler: route => {
      const active = fixture.studio.configuration.profiles.find(profile => profile.profile_id === fixture.studio.snapshot.settings.default_profile_id);
      const model = active?.grip_model_id;
      modelReads.push(model);
      return route.fulfill({ json: { ...fixture.snapshot, effective_model_id: model } });
    } },
    { method: "GET", path: `${gripBase}/requests`, handler: async route => {
      requestsStarted.release();
      await releaseRequests.promise;
      return route.fulfill({ json: pageOf([]) });
    } },
  ]);
  try {
    await fixture.studio.open();
    await requestsStarted.promise;
    await fixture.studio.ready();
    await page.getByTitle("Services & models", { exact: true }).click();
    const profile = page.getByRole("combobox", { name: "Copilot profile" });
    await expect(profile).toHaveValue("profile-a");
    await profile.selectOption("profile-b");
    await expect(profile).toHaveValue("profile-b");
    await expect(profile).toBeEnabled();
    expect(modelReads).toEqual(["model-a"]);
    expect(fixture.subscriptions).toEqual([]);

    await page.getByRole("button", { name: "Close services and models" }).click();
    releaseRequests.release();
    await fixture.openGrip();
    await expect(fixture.panel().getByText("model-b", { exact: true })).toBeVisible();
    expect(modelReads).toEqual(["model-a", "model-b"]);
    expect(fixture.subscriptions).toEqual([{ schema_version: "1.0", after_sequence: 0 }]);
    fixture.studio.assertHermetic();
  } finally { releaseRequests.release(); }
});
