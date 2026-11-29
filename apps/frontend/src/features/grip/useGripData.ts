import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, type ApiClient, type GripDecision, type GripEvent, type GripRequestRecord, type GripSessionResetData, type GripSnapshot, type GripSocketControl, type GripSubscription, type GripWorkRecord } from "../../api";
import { routes } from "../../api/generated/operations";
import { describeError } from "../../app/storage";
import { allPages } from "../../app/useProjectData";

export interface GripProjection {
  snapshot: GripSnapshot | null;
  requests: GripRequestRecord[];
  events: GripEvent[];
}

export interface GripData extends GripProjection {
  connection: "loading" | "connected" | "reconnecting";
  error: string;
  refresh: () => Promise<void>;
  refreshModel: () => Promise<void>;
}

const empty: GripProjection = { snapshot: null, requests: [], events: [] };
const terminal = new Set(["completed", "failed", "stopped"]);
const settledRequest = new Set(["completed", "failed", "cancelled"]);
class JournalGap extends Error {
  constructor() { super("Grip event journal has a gap. Refresh Grip metadata to recover."); }
}
const cursorExpired = (error: unknown) => error instanceof ApiError && error.status === 410 && error.envelope.error.code === "cursor_expired";

export async function readGripHydration(api: ApiClient, signal: AbortSignal): Promise<GripProjection> {
  const snapshot = await api.call("getGripSnapshot", { signal });
  const requests = await allPages<GripRequestRecord>(async cursor => {
    const page = await api.call("listGripRequests", { query: { cursor, limit: 100 }, signal });
    return { items: page.items, next_cursor: page.next_cursor };
  });
  const events: GripEvent[] = [];
  const watermark = snapshot.event_sequence;
  let after = snapshot.session_start_sequence;
  if (after > watermark) throw new JournalGap();
  while (after < watermark) {
    const page = await api.call("replayGripEvents", { query: { after, limit: 100 }, signal });
    if (!page.events.length) throw new JournalGap();
    const through = Math.min(page.next_after, watermark);
    const current = page.events.filter(event => event.sequence <= watermark);
    if (through <= after || current.length !== through - after || current.some((event, index) => event.sequence !== after + index + 1)) throw new JournalGap();
    events.push(...current);
    after = through;
  }
  // Replay projects the transcript only. Snapshot already contains the authoritative work and decisions.
  return { snapshot, requests, events };
}

export function applyGripEvent(previous: GripProjection, event: GripEvent): GripProjection {
  if (!previous.snapshot || event.sequence <= previous.snapshot.event_sequence) return previous;
  if (event.sequence !== previous.snapshot.event_sequence + 1) throw new JournalGap();
  const snapshot = { ...previous.snapshot, event_sequence: event.sequence };
  const next = { ...previous, snapshot, events: [...previous.events, event] };
  function fence(reason: string) {
    if (!snapshot.fenced) snapshot.session_revision += 1;
    snapshot.fenced = true;
    snapshot.fence_reason = reason;
  }
  switch (event.event_type) {
    case "work.state_changed": {
      const work = event.payload as GripWorkRecord;
      snapshot.active_work = terminal.has(work.state) ? null : work;
      if (work.model_id) snapshot.effective_model_id = work.model_id;
      if (work.native_session_id) snapshot.native_session_id = work.native_session_id;
      if (work.state === "outcome_uncertain") fence(snapshot.fence_reason ?? "outcome_uncertain");
      break;
    }
    case "request.accepted":
    case "request.state_changed": {
      const request = event.payload as GripRequestRecord;
      const old = previous.requests.find(record => record.request_id === request.request_id);
      if (!old || request.receipt.state_revision >= old.receipt.state_revision) {
        next.requests = [...previous.requests.filter(record => record.request_id !== request.request_id), request];
      }
      if (event.event_type === "request.accepted") snapshot.effective_model_id = request.effective_model_id;
      if (request.receipt.state === "outcome_uncertain") fence(request.receipt.detail_code ?? "outcome_uncertain");
      break;
    }
    case "decision.requested":
    case "decision.resolved": {
      const decision = event.payload as GripDecision;
      const decisions = snapshot.pending_decisions.filter(entry => entry.decision_id !== decision.decision_id);
      snapshot.pending_decisions = decision.state === "pending" && event.event_type === "decision.requested" ? [...decisions, decision] : decisions;
      break;
    }
    case "session.reset": {
      snapshot.session_revision = (event.payload as GripSessionResetData).session_revision;
      snapshot.session_start_sequence = event.sequence;
      snapshot.active_work = null;
      snapshot.pending_decisions = [];
      snapshot.native_session_id = null;
      snapshot.fenced = false;
      snapshot.fence_reason = null;
      next.events = [];
      break;
    }
    default: break; // Conversation and tool events are projected from the ordered journal.
  }
  return next;
}

export function useGripData(api: ApiClient, enabled: boolean, onUnauthorised: () => void): GripData {
  const [data, setData] = useState(empty);
  const [connection, setConnection] = useState<GripData["connection"]>("loading");
  const [error, setError] = useState("");
  const refreshRef = useRef<() => Promise<void>>(async () => {});
  const modelRef = useRef<() => Promise<void>>(async () => {});
  const refresh = useCallback(() => refreshRef.current(), []);
  const refreshModel = useCallback(() => modelRef.current(), []);

  useEffect(() => {
    if (!enabled) return;
    let stopped = false;
    let generation = 0;
    let data = empty;
    let hydration: AbortController | undefined;
    let modelRead: AbortController | undefined;
    let modelRefreshRequested = 0;
    let socket: WebSocket | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let delay = 250;
    function publish(next: GripProjection) { data = next; setData(next); }
    function disconnect() {
      hydration?.abort();
      hydration = undefined;
      modelRead?.abort();
      socket?.close();
      socket = undefined;
      clearTimeout(timer);
    }
    function schedule(action: () => void) {
      clearTimeout(timer);
      timer = setTimeout(action, delay);
      delay = Math.min(delay * 2, 8_000);
    }
    async function readModel() {
      if (hydration || !data.snapshot) return;
      modelRead?.abort();
      const controller = new AbortController();
      modelRead = controller;
      try {
        const observed = await api.call("getGripSnapshot", { signal: controller.signal });
        if (controller.signal.aborted || stopped || data.snapshot?.event_sequence !== observed.event_sequence) return;
        if (data.snapshot.effective_model_id !== observed.effective_model_id) {
          publish({ ...data, snapshot: { ...data.snapshot, effective_model_id: observed.effective_model_id } });
        }
      } catch (failure) {
        if (!controller.signal.aborted && !stopped && failure instanceof ApiError && failure.status === 401) onUnauthorised();
      }
    }
    async function hydrate(clear: boolean, freshRetry: boolean) {
      const attempt = ++generation;
      disconnect();
      if (clear) publish(empty);
      setConnection(data.snapshot || clear ? "reconnecting" : "loading");
      setError("");
      const controller = new AbortController();
      hydration = controller;
      try {
        const seenModelRefresh = modelRefreshRequested;
        const next = await readGripHydration(api, controller.signal);
        if (stopped || attempt !== generation) return;
        hydration = undefined;
        publish(next);
        // The snapshot may predate a profile change while requests or events were being paged.
        if (modelRefreshRequested > seenModelRefresh) void readModel();
        connect(attempt);
      } catch (failure) {
        if (stopped || attempt !== generation) return;
        hydration = undefined;
        if (failure instanceof ApiError && failure.status === 401) { onUnauthorised(); return; }
        if (failure instanceof JournalGap || cursorExpired(failure)) {
          publish(empty);
          if (freshRetry) { await hydrate(true, false); return; }
        }
        setConnection("reconnecting");
        setError(describeError(failure));
      }
    }
    function connect(attempt: number) {
      if (stopped || attempt !== generation || !data.snapshot) return;
      const url = new URL(routes.connectGripEvents.path, window.location.href);
      url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
      const current = new WebSocket(url);
      socket = current;
      const isCurrent = () => !stopped && attempt === generation && socket === current;
      const after = data.snapshot.event_sequence;
      let opened = false;
      function resync() {
        ++generation;
        disconnect();
        publish(empty);
        setConnection("reconnecting");
        schedule(() => { void hydrate(true, true); });
      }
      current.onopen = () => {
        const subscription: GripSubscription = { schema_version: "1.0", after_sequence: after };
        if (isCurrent()) {
          opened = true;
          current.send(JSON.stringify(subscription));
        }
      };
      current.onmessage = ({ data: raw }) => {
        if (!isCurrent()) return;
        try {
          const incoming = JSON.parse(raw) as GripSocketControl | GripEvent;
          if (typeof incoming.type === "string") {
            const control = incoming as GripSocketControl;
            if (control.type === "resync_required" || (control.type === "welcome" && (after > control.last_sequence || after < control.earliest_sequence - 1)) || (control.type === "caught_up" && control.through_sequence > (data.snapshot?.event_sequence ?? after))) resync();
            else if (control.type === "caught_up") { delay = 250; setError(""); setConnection("connected"); }
            // Welcome announces replay bounds; caught_up confirms delivery through them.
            return;
          }
          const event = incoming as GripEvent;
          if (event.schema_version !== "1.0" || !Number.isSafeInteger(event.sequence) || !event.event_type) throw new JournalGap();
          const next = applyGripEvent(data, event);
          if (next !== data) {
            publish(next);
            if (event.event_type === "session.reset" || (event.event_type === "request.state_changed" && settledRequest.has((event.payload as GripRequestRecord).receipt.state))) void readModel();
          }
        } catch { resync(); }
      };
      current.onclose = ({ code, reason }) => {
        if (!isCurrent()) return;
        socket = undefined;
        if (code === 1008) {
          if (reason === "cursor_expired") resync();
          else {
            // Policy closures also cover invalid subscriptions and timeouts. Only HTTP 401 unpairs Studio.
            setConnection("reconnecting");
            schedule(() => { void hydrate(false, true); });
          }
          return;
        }
        // A rejected HTTP upgrade has no WS close frame. Confirm owner auth via HTTP.
        if (!opened) void readModel();
        setConnection("reconnecting");
        schedule(() => connect(attempt));
      };
    }
    refreshRef.current = () => hydrate(false, true);
    modelRef.current = () => {
      modelRefreshRequested++;
      return readModel();
    };
    setData(empty);
    void hydrate(false, true);
    return () => { stopped = true; disconnect(); refreshRef.current = modelRef.current = async () => {}; };
  }, [api, enabled, onUnauthorised]);

  return { ...data, connection, error, refresh, refreshModel };
}
