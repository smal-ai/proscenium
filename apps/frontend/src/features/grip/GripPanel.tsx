import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowDown, RotateCcw, Send, Square, Wrench } from "lucide-react";
import type { ActivityEventData, ConversationEventData, GripEvent, GripRequestRecord } from "../../api";
import type { GripSurfaceProps } from "../../api/studio";
import { ChatMarkdown } from "../chat/ChatMarkdown";
import { handleSubmitEnter } from "../chat/controls";
import { useChatScroll } from "../chat/useChatScroll";
import { GripDecisionCard } from "./GripDecisionCard";
import "../chat/chat.css";
import "./grip.css";

type Entry = { key: string } & (
  | { kind: "request"; request: GripRequestRecord }
  | { kind: "reply"; text: string }
  | { kind: "tool"; activity: ActivityEventData }
);
type ToolEntry = Extract<Entry, { kind: "tool" }>;

export function gripTranscript(events: GripEvent[], requests: GripRequestRecord[], sessionStart: number): Array<Entry | ToolEntry[]> {
  const records = new Map(requests.map(request => [request.request_id, request]));
  const entries = new Map<string, Entry>();
  for (const event of events) {
    if (event.sequence <= sessionStart) continue;
    if (event.event_type === "request.accepted" || event.event_type === "request.state_changed") {
      const record = event.payload as GripRequestRecord;
      const key = `request.${record.request_id}`;
      if (!entries.has(key)) entries.set(key, { key, kind: "request", request: records.get(record.request_id) ?? record });
    } else if (event.event_type === "assistant.delta" || event.event_type === "assistant.completed") {
      const message = event.payload as ConversationEventData;
      const key = `reply.${event.work_id}.${message.message_id}`;
      const earlier = entries.get(key);
      const partial = earlier?.kind === "reply" ? earlier.text : "";
      entries.set(key, { key, kind: "reply", text: event.event_type === "assistant.delta" ? partial + message.text : message.text || partial });
    } else if (event.event_type === "tool.started" || event.event_type === "tool.completed") {
      const activity = event.payload as ActivityEventData;
      const key = `tool.${event.work_id}.${activity.invocation_id}`;
      entries.set(key, { key, kind: "tool", activity });
    }
  }
  const rows: Array<Entry | ToolEntry[]> = [];
  let tools: ToolEntry[] = [];
  const flush = () => {
    if (tools.length) rows.push(tools.length > 1 ? tools : tools[0]);
    tools = [];
  };
  for (const entry of entries.values()) {
    if (entry.kind === "tool" && ["running", "completed"].includes(entry.activity.state)) tools.push(entry);
    else { flush(); rows.push(entry); }
  }
  flush();
  return rows;
}

function ToolActivity({ activity }: { activity: ActivityEventData }) {
  const label = `Tool: ${activity.display_name || activity.name}`;
  const state = activity.state.replaceAll("_", " ");
  if (activity.state === "failed" || activity.state === "outcome_uncertain") return <article className={`activity activity-${activity.state}`}>
    <div className="activity-heading"><strong>{label}</strong><span>{state}</span></div>
    {activity.summary && <p className="activity-error" role="status">{activity.summary}</p>}
  </article>;
  return <details className="activity"><summary><span className={`activity-dot${activity.state === "completed" ? " complete" : ""}`} />{label}<span>{state}</span></summary>
    {activity.summary && <p>{activity.summary}</p>}
  </details>;
}

export function GripPanel({ api, data, commands, visible }: GripSurfaceProps) {
  const { snapshot, requests, events, connection, error, refresh } = data;
  const { draft, updateDraft, pending, busy, canQueue, canStop, canReset, submit, stop, reset } = commands;
  const work = snapshot?.active_work;
  const sessionStart = snapshot?.session_start_sequence ?? 0;
  const rows = useMemo(() => gripTranscript(events, requests, sessionStart), [events, requests, sessionStart]);
  const { scrollRef, contentRef, isFollowing, onScroll, jumpToLatest } = useChatScroll(`grip.${sessionStart}`, requests, events);
  const [confirmResetRevision, setConfirmResetRevision] = useState<number | null>(null);
  const sessionRevision = snapshot?.session_revision;
  const confirmReset = confirmResetRevision !== null && confirmResetRevision === sessionRevision;
  const freshTrigger = useRef<HTMLButtonElement>(null);
  const confirmButton = useRef<HTMLButtonElement>(null);
  const stale = connection !== "connected";
  const status = snapshot?.fenced ? "Fenced" : work?.state === "stop_requested" ? "Stopping…" : snapshot?.pending_decisions.length || work?.state === "awaiting_user" ? "Needs your input" : work || busy ? "Working…" : snapshot ? "Ready" : "Loading";
  useEffect(() => {
    if (confirmResetRevision !== null && sessionRevision !== confirmResetRevision) setConfirmResetRevision(null);
  }, [confirmResetRevision, sessionRevision]);
  useEffect(() => { if (visible && confirmReset) confirmButton.current?.focus(); }, [visible, confirmReset]);
  function toggleReset(trigger: HTMLButtonElement) {
    freshTrigger.current = trigger;
    setConfirmResetRevision(confirmReset ? null : sessionRevision ?? null);
  }
  function cancelReset() { setConfirmResetRevision(null); freshTrigger.current?.focus(); }
  return <section className="chat-panel grip-panel" aria-label="Grip" hidden={!visible} onKeyDown={event => {
    if (confirmReset && !busy && event.key === "Escape" && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229 && !event.defaultPrevented) {
      event.preventDefault(); cancelReset();
    }
  }}>
    <header className="copilot-identity grip-identity">
      <span className="copilot-mark"><Wrench size={16} aria-hidden="true" /></span>
      <div><h2>Grip</h2><small>{snapshot?.effective_model_id ?? (snapshot ? "No model configured" : "Loading model…")}{work && ` · ${work.state.replaceAll("_", " ")}`}</small></div>
      <button type="button" className="subtle fresh-session-trigger" disabled={!canReset} aria-controls={confirmReset ? "grip-reset-confirm" : undefined} aria-expanded={confirmReset} onClick={event => toggleReset(event.currentTarget)}><RotateCcw size={12} aria-hidden="true" />Fresh session</button>
    </header>
    <div className="chat-scroll" ref={scrollRef} onScroll={onScroll}><div className="chat-scroll-content" ref={contentRef}>
      {!rows.length && snapshot && <div className="conversation-empty"><h3>Workstation technician</h3><p>Check ComfyUI, LM Studio, Blender MCP, Mixamo, imports or repo health. Read-only checks run automatically. Changes ask for your approval first.</p></div>}
      {rows.map(row => Array.isArray(row) ? <details className="activity activity-group" key={row[0].key} data-entry-key={row[0].key} data-member-keys={row.map(tool => tool.key).join("\n")}>
        <summary><span className={`activity-dot${row.every(tool => tool.activity.state === "completed") ? " complete" : ""}`} /><span className="activity-group-label">{row.length} tool activities</span><span>Show</span></summary>
        <div className="activity-group-items">{row.map(tool => <ToolActivity key={tool.key} activity={tool.activity} />)}</div>
      </details> : <div key={row.key} data-entry-key={row.key}>
        {row.kind === "tool" ? <ToolActivity activity={row.activity} /> : row.kind === "request" ? <article className="message user-message"><div className="message-heading"><strong>You</strong><span>{row.request.receipt.state.replaceAll("_", " ")}</span></div><p>{row.request.submission.text}</p></article> :
          <article className="message assistant-message"><div className="message-heading"><strong>Grip</strong></div><ChatMarkdown text={row.text} /></article>}
      </div>)}
    </div></div>
    {!isFollowing && <button className="chat-jump subtle" onClick={jumpToLatest}><ArrowDown size={13} aria-hidden="true" />Jump to latest</button>}
    <div className="chat-recovery">
      {snapshot?.fenced && <div className="grip-warning" role="alert"><strong>Grip is fenced</strong>{snapshot.fence_reason && <p>{snapshot.fence_reason}</p>}<p>Inspect unresolved workstation effects before starting more work.</p>
        <button type="button" className="subtle" disabled={!canReset} aria-controls={confirmReset ? "grip-reset-confirm" : undefined} aria-expanded={confirmReset} onClick={event => toggleReset(event.currentTarget)}>Clear fence &amp; start fresh session</button>
      </div>}
      {snapshot?.pending_decisions.map(decision => <GripDecisionCard key={`${decision.decision_id}.${decision.state_revision}.${decision.fingerprint}`} api={api} decision={decision} stale={stale} onRefresh={refresh} />)}
      {confirmReset && <section id="grip-reset-confirm" className="reset-session-card" aria-label="Confirm fresh Grip session">
        <h3>Start fresh Grip session</h3><p>{snapshot?.fenced ? "Starting a fresh session clears the fence and starts a new conversation without undoing or replaying previous workstation effects." : "Clear this conversation view and start a new Grip session."} Previous requests and events remain in workstation history.</p>
        <div className="reset-session-actions"><button ref={confirmButton} type="button" className="primary" disabled={!canReset} onClick={() => void reset(confirmResetRevision).then(done => {
          if (done) setConfirmResetRevision(current => current === confirmResetRevision ? null : current);
        })}>Start fresh session</button><button type="button" className="subtle" disabled={busy} onClick={cancelReset}>Cancel</button></div>
      </section>}
    </div>
    <div className="composer">
      {error && <div className="retry-card"><p role="alert">{error}</p><button disabled={busy} onClick={() => void refresh()}>Refresh Grip metadata</button></div>}
      {commands.error && <p role="alert">{commands.error}</p>}
      {pending && !busy && <section className="retry-card" aria-label="Grip request awaiting confirmation"><strong>Request awaiting confirmation</strong><code>{pending.request_id}</code><p>The original request is retained. Retry with the same ID to reconcile it without submitting a duplicate.</p><button disabled={stale} onClick={() => void submit(true)}>Reconcile original request / retry same ID</button></section>}
      <label className="sr-only" htmlFor="grip-draft">Message Grip</label>
      <textarea id="grip-draft" aria-label="Message Grip" placeholder="What should Grip check?" value={draft} onChange={event => updateDraft(event.target.value)} onKeyDown={event => handleSubmitEnter(event, () => { void submit(); })} />
      <div className="composer-actions grip-actions"><button className="stop" disabled={!canStop} onClick={() => void stop()}><Square size={11} fill="currentColor" aria-hidden="true" />Stop</button>
        <button className="primary" disabled={!canQueue} onClick={() => void submit()}><Send size={12} aria-hidden="true" />Queue</button>
        <span className="assistant-status" role="status">{status}{connection === "reconnecting" && " · reconnecting"}</span>
      </div>
    </div>
  </section>;
}
