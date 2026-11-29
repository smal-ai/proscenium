import { useEffect, useRef, useState } from "react";
import { ApiError, type ApiClient, type GripRequestReceipt, type GripRequestSubmit, type GripResetCommand, type GripStopCommand } from "../../api";
import { describeError, durableCommand, id, readPrivate, writePrivate } from "../../app/storage";
import type { GripData } from "./useGripData";

const draftKey = "grip.draft";
const submitKey = "grip.request";
const savedSubmission = () => readPrivate<GripRequestSubmit>(`command.${submitKey}`);
const stoppable = new Set(["pending", "running", "awaiting_user"]);

export function gripAvailability(data: GripData, busy: boolean, pending: boolean, draft: string) {
  const ready = !!data.snapshot && data.connection === "connected";
  const work = data.snapshot?.active_work;
  const canAct = ready && !busy && !pending;
  return {
    ready,
    canQueue: canAct && !work && !data.snapshot?.fenced && !!draft.trim(),
    canStop: ready && !!work && stoppable.has(work.state) && !busy,
    canReset: canAct && (!work || work.state === "outcome_uncertain"),
  };
}

export type GripCommands = ReturnType<typeof useGripCommands>;

export function useGripCommands(api: ApiClient, data: GripData, onUnauthorised: () => void) {
  const [draft, setDraft] = useState(() => readPrivate<string>(draftKey) ?? "");
  const [pending, setPending] = useState(savedSubmission);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [submitted, setSubmitted] = useState<string | null>(null);
  const [stopped, setStopped] = useState<string | null>(null);
  const [resetRevision, setResetRevision] = useState<number | null>(null);
  const locked = useRef(false);
  const work = data.snapshot?.active_work;
  const waitingForRequest = !!submitted && !data.requests.some(record => record.request_id === submitted);
  const waitingForReset = resetRevision !== null && data.snapshot?.session_revision === resetRevision;
  const availability = gripAvailability(data, busy || waitingForReset, !!pending || waitingForRequest, draft);
  const { ready, canQueue, canReset } = availability;
  const canStop = availability.canStop && work?.work_id !== stopped;
  const confirmed = pending && data.requests.find(record => record.request_id === pending.request_id);

  function updateDraft(value: string) {
    writePrivate(draftKey, value || null);
    setDraft(value);
  }
  function clearMatchingDraft(text: string) {
    if (readPrivate<string>(draftKey)?.trim() === text) updateDraft("");
  }
  useEffect(() => {
    if (!pending || !confirmed || locked.current) return;
    // Admission may be observed in the journal even when the response was lost.
    if (confirmed.submission.text !== pending.text || confirmed.submission.profile_id !== pending.profile_id) return;
    writePrivate(`command.${submitKey}`, null);
    clearMatchingDraft(pending.text);
    setPending(null);
    setError("");
  }, [pending, confirmed, busy]);

  async function perform(task: () => Promise<unknown>) {
    if (locked.current) return false;
    locked.current = true; setBusy(true); setError("");
    try { await task(); return true; }
    catch (failure) {
      if (failure instanceof ApiError && failure.status === 401) onUnauthorised();
      setError(describeError(failure));
      return false;
    } finally { locked.current = false; setBusy(false); }
  }
  async function submit(retry = false) {
    if (retry ? (!pending || busy || !ready) : !canQueue) return;
    const request = pending ?? { schema_version: "1.0", request_id: id(), text: draft.trim() } satisfies GripRequestSubmit;
    await perform(async () => {
      setPending(request);
      try {
        const receipt = await durableCommand<GripRequestSubmit, GripRequestReceipt>(submitKey, () => request, body => api.call("submitGripRequest", { body, idempotencyKey: body.request_id }), "request_id");
        setSubmitted(receipt.request_id);
        clearMatchingDraft(request.text);
      } finally { setPending(savedSubmission()); }
    });
  }
  async function stop() {
    if (!canStop || !work) return;
    await perform(async () => {
      await durableCommand<GripStopCommand, unknown>(`grip.stop.${work.work_id}`, () => ({ schema_version: "1.0", operation_id: id(), target_work_id: work.work_id }), body => api.call("stopGripWork", { body, idempotencyKey: body.operation_id }));
      setStopped(work.work_id);
    });
  }
  async function reset(expectedRevision: number) {
    if (!canReset || data.snapshot?.session_revision !== expectedRevision) return false;
    return perform(async () => {
      await durableCommand<GripResetCommand, unknown>(`grip.reset.${expectedRevision}`, () => ({ schema_version: "1.0", operation_id: id(), expected_revision: expectedRevision }), body => api.call("resetGripSession", { body, idempotencyKey: body.operation_id }));
      setResetRevision(expectedRevision);
    });
  }
  return { draft, updateDraft, pending, busy, error, canQueue, canStop, canReset, submit, stop, reset };
}
