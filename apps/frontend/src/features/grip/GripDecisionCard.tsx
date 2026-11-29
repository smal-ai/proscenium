import { useRef, useState } from "react";
import { ShieldQuestion } from "lucide-react";
import type { ApiClient, GripDecision, GripDecisionAnswer } from "../../api";
import { describeError, durableCommand, id, readPrivate } from "../../app/storage";
import { handleSubmitEnter } from "../chat/controls";

type Action = GripDecisionAnswer["action"];

export function gripDecisionAnswer(decision: GripDecision, action: Action, answer: string, operationId: string): GripDecisionAnswer {
  const validId = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
  const text = action === "answer" ? answer.trim() : null;
  if (!validId.test(decision.decision_id) || !validId.test(operationId)
      || !Number.isSafeInteger(decision.state_revision) || decision.state_revision < 0
      || !/^[a-f0-9]{64}$/.test(decision.fingerprint) || decision.state !== "pending"
      || !(action === "decline" || (decision.kind === "permission" && action === "approve_once") || (decision.kind === "user_input" && action === "answer" && text))) {
    throw new Error("This Grip decision or answer is invalid. No decision was sent.");
  }
  return { schema_version: "1.0", operation_id: operationId, decision_id: decision.decision_id, expected_revision: decision.state_revision, fingerprint: decision.fingerprint, action, text };
}

export function GripDecisionCard({ api, decision, onRefresh, stale = false }: { api: ApiClient; decision: GripDecision; onRefresh: () => Promise<void>; stale?: boolean }) {
  const key = `grip.decision.${decision.decision_id}.${decision.state_revision}.${decision.fingerprint}`;
  const [retained, setRetained] = useState(() => readPrivate<GripDecisionAnswer>(`command.${key}`));
  const [answer, setAnswer] = useState(retained?.text ?? "");
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState(false);
  const [error, setError] = useState("");
  const sending = useRef(false);
  const permission = decision.kind === "permission";
  const disabled = busy || sent || stale;
  const actionDisabled = (action: Action) => disabled || (!!retained && retained.action !== action);
  async function respond(action: Action) {
    if (sending.current || actionDisabled(action)) return;
    sending.current = true; setBusy(true); setError("");
    try {
      await durableCommand<GripDecisionAnswer, unknown>(key, () => gripDecisionAnswer(decision, action, answer, id()), body => api.call("answerGripDecision", { path: { decision_id: decision.decision_id }, body, idempotencyKey: body.operation_id }));
      setSent(true);
    } catch (failure) {
      setRetained(readPrivate<GripDecisionAnswer>(`command.${key}`));
      setError(describeError(failure));
      await onRefresh();
    } finally { sending.current = false; setBusy(false); }
  }
  return <section className="decision-card">
    <div className="eyebrow"><ShieldQuestion size={14} aria-hidden="true" />{permission ? "permission" : "user input"}</div>
    <h3>{permission ? `Approve ${decision.tool_name || "operation"}?` : decision.tool_name || "Grip needs your input"}</h3>
    {decision.summary && <p>{decision.summary}</p>}
    {!permission && decision.prompt !== decision.summary && <p>{decision.prompt}</p>}
    {permission && decision.command_text !== undefined && <pre className="decision-code"><code>{decision.command_text}</code></pre>}
    {!!decision.target_paths?.length && <ul aria-label="Target paths">{decision.target_paths.map((path, index) => <li key={`${path}.${index}`}><code>{path}</code></li>)}</ul>}
    {decision.warning && <div className="grip-warning" role="alert">{decision.warning}</div>}
    <details className="decision-details"><summary>Technical details &amp; fingerprint</summary>
      <small>Exact revision {decision.state_revision} · Work {decision.work_id} · Invocation {decision.invocation_id ?? "not reported"}</small>
      <code className="fingerprint">{decision.fingerprint}</code>
      <pre className="decision-code"><code>{decision.prompt}</code></pre>
      {!!decision.options.length && <ul>{decision.options.map((option, index) => <li key={`${option}.${index}`}>{option}</li>)}</ul>}
    </details>
    {!permission && <label>Your answer<textarea aria-label="Decision answer" value={answer} readOnly={!!retained} disabled={disabled} onChange={event => setAnswer(event.target.value)} onKeyDown={event => handleSubmitEnter(event, () => { if (answer.trim()) void respond("answer"); })} /><small>Enter to send · Shift+Enter for newline</small></label>}
    <div className="button-row">{permission
      ? <button className="primary" disabled={actionDisabled("approve_once")} onClick={() => void respond("approve_once")}>Approve once</button>
      : <button className="primary" disabled={actionDisabled("answer") || !answer.trim()} onClick={() => void respond("answer")}>Send answer</button>}
      <button disabled={actionDisabled("decline")} onClick={() => void respond("decline")}>Decline</button></div>
    {permission && <small>Approval permits only this operation.</small>}
    {sent && <small role="status">Answer sent. Waiting for the journal.</small>}
    {retained && !sent && <small role="status">An unconfirmed answer is retained. Retry the original action to reconcile it.</small>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
