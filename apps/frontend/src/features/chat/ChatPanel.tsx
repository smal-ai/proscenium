import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowDown, Paperclip, RotateCcw, Square, MessageSquare } from "lucide-react";
import type { ActivityEventData, ApiClient, Artifact, Attachment, Event, ItemRecord, JobRecord, ProjectSnapshot, RequestRecord, ResumeCommand, RetainedArtifactSummary, ReviewTicket, VersionRecord, VersionRef } from "../../api";
import type { ComposerSeedIntent, ContextPreparer, ReviewNavigationProps, TurnSelection } from "../../api/studio";
import { describeError, id, readPrivate, writePrivate } from "../../app/storage";
import { DecisionCard } from "./DecisionCard";
import { Conversation } from "./Conversation";
import type { useRequestComposer } from "./useRequestComposer";
import { canStartFreshSession, defaultResumeMode, executeResumeCommand, heldRequestIds, isAutoReleasingWork, isIdleAutoReleaseReady, isNativeSessionMissing, resumableWork, resumeCommand } from "./resume";
import { useAutoRelease, type AutoReleaseController } from "./useAutoRelease";
import { useChatScroll } from "./useChatScroll";
import { ComposerPanel, JobList, jobsBadgeState, jobsForTurn } from "./ComposerPanel";
import { AssistantStatus } from "./AssistantStatus";
import { TargetPicker } from "./TargetPicker";
import { applyReviewAttachmentOverrides, prepareSubmissionContext, uniqueVersions, type DraftTarget, type ReviewAttachmentOverrides } from "./target";
import { canNavigateHistory, promptHistory, stepHistory, type HistoryCursor } from "./promptHistory";
import { agentsForTurn, busyAgent, nativeAgents, type NativeSpecialist } from "./agents";
import { SendControl } from "./SendControl";
import { canAttributeRetainedOutputToRequest, isRenderPassStreamArtifact, OutputCards } from "./OutputCards";
import { draftBlocksSend, handleSubmitEnter, steerWorkId, stopWorkId, UPLOAD_IMAGE_ACCEPT, uploadImageBlob, type ComposerPanelMode } from "./controls";
import "./chat.css";

export { AssistantStatus } from "./AssistantStatus";
export { AUTO_RELEASE_VISIBILITY_TIMEOUT_MS } from "./useAutoRelease";

const pendingExistingError = "Choose a published item for Existing… or switch target mode before sending.";
const resetSessionDescription = "Clears the current Copilot session link and seals unsettled Copilot state. The next request opens a fresh session. New requests use the active model configuration. Assets, versions, artefacts, reviews and chat history stay intact.";
const resetHeldQueueDescription = "Held queued requests run first in the fresh session and keep their admitted profile.";
const EMPTY_ITEMS: ItemRecord[] = [];
const EMPTY_SUMMARIES: RetainedArtifactSummary[] = [];

export function shouldShowQueueHold(snapshot: ProjectSnapshot | null, mode: "queue" | "steer", requests: RequestRecord[] = [], events: Event[] = [], autoReleasingRequestId: string | null = null): boolean {
  if (mode !== "queue" || !snapshot || isIdleAutoReleaseReady(snapshot, requests, events, autoReleasingRequestId)) return false;
  const execution = snapshot.execution;
  return (execution ? (Boolean(execution.fenced) || execution.queue_released === false) : snapshot.project.state === "awaiting_resume")
    || requests.some(r => r.submission.type === "stop" && r.receipt.state === "outcome_uncertain")
    || ["fenced", "awaiting_resume", "queue_paused", "work_stopped", "resume_pending", "uncertain_stop", "stop_requested"].includes(execution?.hold_reason_code ?? "")
    || (!execution?.hold_reason_code && Boolean(execution?.hold_reason) && !["running", "awaiting_user"].includes(snapshot.active_work?.state ?? ""));
}

export function shouldShowResumeCard(snapshot: ProjectSnapshot | null, requests: RequestRecord[], resumableCount: number, uncertainStop: boolean, autoReleasingRequestId: string | null = null): boolean {
  if (!snapshot) return false;
  const work = snapshot.active_work;
  const execution = snapshot.execution;
  const reason = execution?.hold_reason_code;
  if (!execution && snapshot.project.state === "awaiting_resume") return true;
  if (isNativeSessionMissing(snapshot) || uncertainStop || resumableCount > 0 || (work && ["stopped", "awaiting_resume", "outcome_uncertain", "failed"].includes(work.state))) return true;
  if (["queue_paused", "work_stopped", "resume_pending"].includes(reason ?? "") || (execution?.queue_released === false && !execution.fenced)) return true;
  if (execution?.fenced) {
    if (work && ["running", "awaiting_user"].includes(work.state)
      && !(reason === "awaiting_resume" && isAutoReleasingWork(snapshot, requests, autoReleasingRequestId))) return true;
    if (reason && !["awaiting_resume", "stop_requested", "active_work_running", "awaiting_user"].includes(reason)) return true;
  }
  return Boolean(execution?.fenced
    && work?.state !== "stop_requested"
    && [...heldRequestIds(snapshot, requests)].some(id => id !== autoReleasingRequestId));
}

interface Upload { uploadId: string; name: string; file: File; artifact: Artifact | null; busy: boolean; error: string }
export interface ChatPanelProps extends ReviewNavigationProps {
  api: ApiClient; projectId: string; snapshot: ProjectSnapshot | null; requests: RequestRecord[]; events: Event[]; jobs: JobRecord[]; selection: TurnSelection;
  composer: ReturnType<typeof useRequestComposer>; onRefresh: () => Promise<void>;
  autoRelease?: AutoReleaseController;
  prepareContext?: ContextPreparer;
  items?: ItemRecord[]; retainedArtifacts?: RetainedArtifactSummary[]; retainedArtifactReadOrder?: number; reviews?: ReviewTicket[]; publicationEvents?: Event[]; seedIntent?: ComposerSeedIntent | null;
  onOpenVersion?: (version: VersionRecord) => void; onOpenReview?: (reviewId: string) => void;
  visible?: boolean; hydrated?: boolean; connection?: string; showHeaderStatus?: boolean; onInspectArtifact?: (artifact: Artifact) => void;
}

export function shouldShowPendingRequestCard(composer: Pick<ChatPanelProps["composer"], "pending" | "busy"> & { pendingNeedsConfirmation?: boolean }): boolean {
  return Boolean(composer.pending && (composer.pendingNeedsConfirmation ?? !composer.busy));
}

export function shouldShowPendingStopCard(composer: Pick<ChatPanelProps["composer"], "pendingStop" | "stopping"> & { pendingStopNeedsConfirmation?: boolean }): boolean {
  return Boolean(composer.pendingStop && (composer.pendingStopNeedsConfirmation ?? !composer.stopping));
}

export function ChatPanel({ visible = true, api, projectId, snapshot, requests, events, jobs, selection, prepareContext, composer, autoRelease, onRefresh, items, retainedArtifacts = EMPTY_SUMMARIES, retainedArtifactReadOrder, reviews, publicationEvents, seedIntent, hydrated = true, connection = "Connected", showHeaderStatus = true, reviewNavigationEpoch, onBeginNavigation, isCurrentReviewNavigation, onInspectArtifact, onOpenVersion, onOpenReview }: ChatPanelProps) {
  const [draft, setDraft] = useState(() => readPrivate<string>(`draft.${projectId}`) ?? "");
  const draftRef = useRef(draft); draftRef.current = draft;
  const [attachments, setAttachments] = useState<Attachment[]>(() => readPrivate<Attachment[]>(`attachments.${projectId}`) ?? []);
  const [reviewAttachmentOverrides, setReviewAttachmentOverrides] = useState<ReviewAttachmentOverrides>({});
  const reviewAttachments = applyReviewAttachmentOverrides(selection, reviewAttachmentOverrides);
  useEffect(() => {
    const ids = new Set(selection.attachments.map(attachment => attachment.artifact_id));
    setReviewAttachmentOverrides(previous => {
      const entries = Object.entries(previous);
      const kept = entries.filter(([artifactId]) => ids.has(artifactId));
      return kept.length === entries.length ? previous : Object.fromEntries(kept);
    });
  }, [selection.attachments]);
  function changeReviewAttachment(artifactId: string, role: Attachment["role"] | null) {
    setReviewAttachmentOverrides(previous => ({ ...previous, [artifactId]: role }));
  }
  const [uploads, setUploads] = useState<Upload[]>([]);
  const [mode, setMode] = useState<"queue" | "steer">("queue");
  const [draftTarget, setDraftTarget] = useState<DraftTarget>(() => readPrivate<DraftTarget>(`target.${projectId}`) ?? "current_view");
  const [pendingExisting, setPendingExisting] = useState(false);
  const [references, setReferences] = useState<VersionRef[]>(() => readPrivate<VersionRef[]>(`ref_versions.${projectId}`) ?? []);
  const [includeCurrentViewAsReference, setIncludeCurrentViewAsReference] = useState(() => readPrivate<boolean>(`include_current_view_ref.${projectId}`) ?? false);
  const [targetWork, setTargetWork] = useState("");
  const [resumeWorkId, setResumeWorkId] = useState("");
  const [pendingResume, setPendingResume] = useState<ResumeCommand | null>(() => readPrivate(`command.resume.${projectId}`));
  const [confirmReset, setConfirmReset] = useState(false);
  const freshTriggerRef = useRef<HTMLButtonElement>(null);
  const confirmButtonRef = useRef<HTMLButtonElement>(null);
  const localAutoRelease = useAutoRelease(projectId, snapshot, requests);
  const activeAutoRelease = autoRelease ?? localAutoRelease;
  const [error, setError] = useState("");
  const [resuming, setResuming] = useState(false);
  const [preparing, setPreparing] = useState(false);
  const preparingLatch = useRef(false);
  const messageRef = useRef<HTMLTextAreaElement>(null);
  const [composerPanel, setComposerPanel] = useState<ComposerPanelMode>("message");
  const caret = useRef({ start: 0, end: 0 });
  const historyCursor = useRef<HistoryCursor | null>(null);
  const seenSeeds = useRef(new Set<string>());
  const snapshotRef = useRef(snapshot); snapshotRef.current = snapshot;
  const requestsRef = useRef(requests); requestsRef.current = requests;
  const eventsRef = useRef(events); eventsRef.current = events;
  const agentsRef = useRef<NativeSpecialist[]>([]);
  const { scrollRef, contentRef, isFollowing, onScroll, jumpToLatest } = useChatScroll(projectId, requests, events);
  const work = snapshot?.active_work;
  const canSteerWorkId = steerWorkId(snapshot);
  const canStopWorkId = stopWorkId(snapshot);
  const hasUncertainStop = useMemo(() => requests.some(record => record.submission.type === "stop" && record.receipt.state === "outcome_uncertain"), [requests]);
  const uncertainStop = hasUncertainStop || snapshot?.execution?.hold_reason_code === "uncertain_stop";
  const stale = connection !== "Connected" || !hydrated;
  const activeWorkId = work?.work_id ?? null;
  const turnJobs = jobsForTurn(jobs, activeWorkId);
  const jobsBadge = jobsBadgeState(turnJobs, stale, activeWorkId);
  const agents = useMemo(() => nativeAgents(snapshot, events, agentsRef.current), [snapshot, events]);
  agentsRef.current = agents;
  const turnAgents = agentsForTurn(agents, work);
  const agentsActive = turnAgents.some(busyAgent);
  const agentsUncertain = turnAgents.some(agent => busyAgent(agent) && agent.freshness !== "live");
  const history = useMemo(() => promptHistory(projectId, requests), [projectId, requests]);
  const catalogue = items ?? snapshot?.items ?? EMPTY_ITEMS;
  const { artifactsById, suppressedOutputIds } = useMemo(() => {
    const summariesById = new Map(retainedArtifacts.map(summary => [summary.artifact.artifact_id, summary]));
    const artifactsById = new Map<string, Artifact>();
    const suppressedOutputIds = new Set<string>();
    for (const [id, summary] of summariesById) {
      artifactsById.set(id, summary.artifact);
      if (isRenderPassStreamArtifact(summary)) suppressedOutputIds.add(id);
    }
    return { artifactsById, suppressedOutputIds };
  }, [retainedArtifacts]);
  const renderedOutputIds = useMemo(() => {
    const rendered = new Set<string>();
    const activityInvocationIds = new Set<string>();
    for (const event of events) {
      if (!event.event_type.startsWith("tool.") && !event.event_type.startsWith("subagent.")) continue;
      const { invocation_id, artifact_ids } = event.payload as unknown as ActivityEventData;
      activityInvocationIds.add(invocation_id);
      for (const id of artifact_ids ?? []) if (!suppressedOutputIds.has(id)) rendered.add(id);
    }
    const requestIds = new Set(requests.map(r => r.request_id));
    const workIds = new Set(requests.map(r => r.receipt.work_id).filter(Boolean));
    for (const summary of retainedArtifacts) {
      const { artifact, invocation_id, request_id, work_id } = summary;
      if (suppressedOutputIds.has(artifact.artifact_id)) continue;
      if (invocation_id && activityInvocationIds.has(invocation_id) || canAttributeRetainedOutputToRequest(summary) &&
        (request_id && requestIds.has(request_id) || work_id && workIds.has(work_id))) rendered.add(artifact.artifact_id);
    }
    return rendered;
  }, [events, requests, retainedArtifacts, suppressedOutputIds]);
  const resumable = useMemo(() => resumableWork(snapshot, events, requests), [snapshot, events, requests]);
  const onConversationError = useCallback((e: unknown) => setError(describeError(e)), []);
  const autoReleasingRequestId = activeAutoRelease.requestId;
  const showResumeCard = useMemo(() => shouldShowResumeCard(snapshot, requests, resumable.length, uncertainStop, autoReleasingRequestId), [snapshot, requests, resumable.length, uncertainStop, autoReleasingRequestId]);
  const showQueueHold = useMemo(() => shouldShowQueueHold(snapshot, mode, requests, events, autoReleasingRequestId), [snapshot, mode, requests, events, autoReleasingRequestId]);
  const statusProps = { snapshot, requests, events, jobs, hydrated, connection, submitting: composer.busy || preparing, stopping: composer.stopping, autoReleasingRequestId };
  const chosenResumeWork = resumable.length === 1 ? resumable[0] : resumable.find(record => record.work_id === (resumeWorkId || work?.work_id));
  const canReleaseQueue = !uncertainStop && (!work || ["completed", "failed", "stopped"].includes(work.state));
  const nativeSessionMissing = isNativeSessionMissing(snapshot);
  const canReset = canStartFreshSession(snapshot, { resuming, pendingResume, submitting: statusProps.submitting, stopping: statusProps.stopping });
  const freshSessionTitle = canReset ? "Start a fresh native Copilot session and seal unsettled session state"
    : resuming ? "Resume or reset is already in progress"
    : pendingResume ? "Reconcile the pending Resume command first"
    : statusProps.submitting || statusProps.stopping ? "Wait for the current request or Stop to finish"
    : !snapshot ? "Wait for the project to load"
    : "Stop active work before starting a fresh session";
  const resumeDefault = defaultResumeMode(snapshot, { uncertainStop, hasChosenResumeWork: Boolean(chosenResumeWork), canReleaseQueue });
  const [resumeMode, setResumeMode] = useState<ResumeCommand["mode"]>(resumeDefault);
  const recoveryStateKey = `${projectId}:${uncertainStop}:${work?.work_id ?? ""}:${work?.state ?? ""}:${Boolean(snapshot?.execution?.fenced)}:${snapshot?.execution?.hold_reason_code ?? ""}:${snapshot?.execution?.fence_reason ?? ""}`;
  useEffect(() => setResumeMode(resumeDefault), [recoveryStateKey, resumeDefault]);
  useEffect(() => setConfirmReset(false), [projectId]);
  useEffect(() => { if (!canReset) setConfirmReset(false); }, [canReset]);
  useEffect(() => { if (confirmReset && canReset) confirmButtonRef.current?.focus(); }, [confirmReset, canReset]);
  const showResetQueueNote = (confirmReset || (showResumeCard && resumeMode === "reset_session")) && heldRequestIds(snapshot, requests).size > 0;
  const effectiveReferences = uniqueVersions([...references, ...(includeCurrentViewAsReference && selection.item_id && selection.version_id ? [{ item_id: selection.item_id, version_id: selection.version_id }] : [])]);
  const uploadingCount = uploads.filter(upload => upload.busy).length;
  const validSteerTarget = mode === "queue" || (!!canSteerWorkId && targetWork === canSteerWorkId);
  const sendBlocked = draftBlocksSend(composerPanel, draft, uploads) || composer.busy || !!composer.pending;
  const changeDraft = useCallback((value: string) => { setDraft(value); writePrivate(`draft.${projectId}`, value); }, [projectId]);
  const changeTarget = useCallback((target: DraftTarget) => {
    setPendingExisting(false);
    setError(previous => previous === pendingExistingError ? "" : previous);
    setDraftTarget(target);
    writePrivate(`target.${projectId}`, target);
  }, [projectId]);
  function changeReferences(versions: VersionRef[]) { setReferences(versions); writePrivate(`ref_versions.${projectId}`, versions); }
  function changeIncludeView(include: boolean) { setIncludeCurrentViewAsReference(include); writePrivate(`include_current_view_ref.${projectId}`, include); }
  const focusMessage = useCallback(() => {
    requestAnimationFrame(() => {
      const input = messageRef.current;
      if (!input) return;
      input.focus();
      input.setSelectionRange(caret.current.start, caret.current.end);
    });
  }, []);
  function rememberCaret() {
    if (messageRef.current) caret.current = { start: messageRef.current.selectionStart, end: messageRef.current.selectionEnd };
  }
  const starter = useCallback((kind: "asset" | "scene" | "storyboard") => {
    changeTarget({ kind: "new_item", item_kind: kind, intent_id: id() });
    if (!draftRef.current.trim()) {
      const text = kind === "storyboard" ? "Plan a storyboard for " : kind === "asset" ? "Create an asset: " : "Build a scene: ";
      changeDraft(text); caret.current = { start: text.length, end: text.length };
    }
    setComposerPanel("message"); focusMessage();
  }, [changeTarget, changeDraft, focusMessage]);
  useEffect(() => {
    if (!seedIntent || seenSeeds.current.has(seedIntent.nonce)) return;
    seenSeeds.current.add(seedIntent.nonce);
    changeTarget(structuredClone(seedIntent.target));
    if (!draft.trim() && seedIntent.templateText) { changeDraft(seedIntent.templateText); caret.current = { start: seedIntent.templateText.length, end: seedIntent.templateText.length }; }
    setComposerPanel("message"); focusMessage();
  }, [seedIntent, projectId]);
  function changeAttachments(value: Attachment[]) { setAttachments(value); writePrivate(`attachments.${projectId}`, value); }
  function closePanel() {
    setComposerPanel("message");
    focusMessage();
  }
  function togglePanel(panel: Exclude<ComposerPanelMode, "message">) {
    rememberCaret();
    if (composerPanel === panel) closePanel();
    else setComposerPanel(panel);
  }
  async function upload(value: Upload) {
    setUploads(old => old.map(u => u.uploadId === value.uploadId ? { ...u, busy: true, error: "" } : u));
    try {
      const artifact = await api.call("uploadImage", { path: { project_id: projectId, upload_id: value.uploadId }, body: uploadImageBlob(value.file), idempotencyKey: value.uploadId });
      if (artifact.state !== "ready" || artifact.kind !== "image") throw new Error("Image is not ready for context capture.");
      setUploads(old => old.filter(u => u.uploadId !== value.uploadId));
      setAttachments(old => { const next = [...old, { artifact_id: artifact.artifact_id, role: "reference" as const }]; writePrivate(`attachments.${projectId}`, next); return next; });
    } catch (e) { setUploads(old => old.map(u => u.uploadId === value.uploadId ? { ...u, busy: false, error: describeError(e) } : u)); }
  }
  async function send() {
    if (pendingExisting) { setError(pendingExistingError); return; }
    if (preparingLatch.current || sendBlocked) return;
    if (!validSteerTarget) { setError("Steer is unavailable for this work. Switch to Queue deliberately to send a new request."); return; }
    if (composerPanel === "target") closePanel();
    preparingLatch.current = true; setPreparing(true); setError("");
    const requestId = id();
    const text = draft;
    const submittedMode = mode;
    const submittedWorkId = targetWork;
    const submittedTargetMode = draftTarget;
    const capturedSelection = structuredClone(selection);
    const capturedReferences = structuredClone(effectiveReferences);
    const profileId = snapshot?.settings.default_profile_id ?? null;
    const capturedAttachments = structuredClone(attachments);
    const submittedIds = new Set(capturedAttachments.map(a => a.artifact_id));
    try {
      const context = await prepareSubmissionContext({ target: submittedTargetMode, selection: capturedSelection, references: capturedReferences, attachments: capturedAttachments, items: catalogue, reviewAttachmentOverrides }, prepareContext);
      if (submittedMode === "steer" && steerWorkId(snapshotRef.current) !== submittedWorkId) throw new Error("Work is no longer steerable. Your Steer mode and draft are retained. Switch to Queue deliberately.");
      const autoReleasing = submittedMode === "queue" && isIdleAutoReleaseReady(snapshotRef.current, requestsRef.current, eventsRef.current);
      if (autoReleasing) activeAutoRelease.start(requestId);
      const submitted = await composer.submit(text, context, submittedMode, submittedMode === "steer" ? submittedWorkId : null, profileId, requestId);
      activeAutoRelease.settle(requestId, submitted);
      if (submitted) {
        if (readPrivate<string>(`draft.${projectId}`) === text) changeDraft("");
        setReviewAttachmentOverrides({});
        setAttachments(old => { const next = old.filter(a => !submittedIds.has(a.artifact_id)); writePrivate(`attachments.${projectId}`, next); return next; });
      }
    } catch (e) { activeAutoRelease.settle(requestId, null); setError(describeError(e)); }
    finally { preparingLatch.current = false; setPreparing(false); }
  }
  async function resume(original?: ResumeCommand, modeOverride?: ResumeCommand["mode"]) {
    if (!snapshot || resuming || (!original && pendingResume)) return;
    setResuming(true); setError("");
    try {
      const body = original ?? resumeCommand(snapshot, events, modeOverride ?? resumeMode, chosenResumeWork?.work_id ?? "", id());
      setPendingResume(body);
      const result = await executeResumeCommand(api, projectId, body);
      if (result?.state === "outcome_uncertain") {
        const detail = result.detail_code ? ` · ${result.detail_code}` : "";
        if (body.mode === "reset_session") setError(`Session reset did not complete${detail}. Inspect recovery status before trying again.`);
        else if (body.mode === "reconcile_only") setError(`Reconciliation could not clear recovery hold${detail}.`);
        else setError(`Resume needs recovery${detail}. Use Reconcile only before continuing original work.`);
      }
      if (modeOverride === "reset_session") setConfirmReset(false);
      setPendingResume(null);
      await onRefresh();
    } catch (e) { setError(describeError(e)); await onRefresh(); }
    finally { setPendingResume(readPrivate(`command.resume.${projectId}`)); setResuming(false); }
  }
  async function startFreshSession() {
    if (canReset) await resume(undefined, "reset_session");
  }
  function cancelFreshSession() {
    setConfirmReset(false);
    freshTriggerRef.current?.focus();
  }
  const workOutputs = snapshot?.execution?.work_outputs;
  const fallbackOutputs = useMemo(() => workOutputs?.filter(output => ["publication_blocked", "retained_unpublished"].includes(output.status)).map(output => {
      const unrenderedIds = output.artifact_ids.filter(id => !renderedOutputIds.has(id) && !suppressedOutputIds.has(id));
      const cards = <OutputCards visible={visible} api={api} projectId={projectId} artifactIds={unrenderedIds} artifactsById={artifactsById} onInspectArtifact={onInspectArtifact} />;
      if (output.status === "publication_blocked") return <section className="publication-status" key={output.work_id} role="status"><strong>Finished · publication blocked</strong><p>{output.summary || output.reason_code || "Retained outputs remain accessible. No catalogue publication is confirmed."}</p>{cards}</section>;
      return unrenderedIds.length > 0 ? <div className="retained-turn-outputs" key={output.work_id}>{cards}</div> : null;
    }), [api, projectId, workOutputs, artifactsById, renderedOutputIds, suppressedOutputIds, visible, onInspectArtifact]);
  return <div className="chat-panel copilot-panel"><div className="chat-scroll" ref={scrollRef} onScroll={onScroll}><div className="chat-scroll-content" ref={contentRef}>
    <div className="copilot-identity"><span className="copilot-mark"><MessageSquare size={16} /></span><div><strong>Project Copilot</strong><small title={work?.work_id}>{work ? work.state.replaceAll("_", " ") : "No active work"}</small></div>{showHeaderStatus && <AssistantStatus {...statusProps} />}
      <button ref={freshTriggerRef} type="button" className="subtle fresh-session-trigger" aria-label="Start fresh Copilot session" aria-controls="fresh-session-confirm" aria-expanded={confirmReset} disabled={!canReset} title={freshSessionTitle} onClick={() => setConfirmReset(open => !open)}><RotateCcw size={12} aria-hidden="true" />Fresh session</button>
    </div>
    {fallbackOutputs}
    {work?.state === "awaiting_resume" && requests.some(r => r.receipt.work_id === work.work_id && r.receipt.detail_code === "native_turn_aborted") && <p className="run-error" role="status">Copilot interrupted this turn. Review the latest failure, then use Resume to continue the original work.</p>}
    <Conversation visible={visible} api={api} projectId={projectId} snapshot={snapshot} requests={requests} events={events} publicationEvents={publicationEvents} jobs={jobs} reviews={reviews} onRefresh={onRefresh} onError={onConversationError} onStarter={starter} items={catalogue} retainedArtifacts={retainedArtifacts} retainedArtifactReadOrder={retainedArtifactReadOrder} reviewNavigationEpoch={reviewNavigationEpoch} onBeginNavigation={onBeginNavigation} isCurrentReviewNavigation={isCurrentReviewNavigation} onInspectArtifact={onInspectArtifact} onOpenVersion={onOpenVersion} onOpenReview={onOpenReview} />
  </div></div>
    {!isFollowing && <button className="chat-jump subtle" onClick={jumpToLatest}><ArrowDown size={13} />Jump to latest</button>}
    <div className="chat-recovery">
      {snapshot?.pending_decisions.map(decision => <DecisionCard key={`${decision.decision_id}.${decision.state_revision}`} api={api} decision={decision} onRefresh={onRefresh} />)}
      {confirmReset && <section id="fresh-session-confirm" className="reset-session-card" aria-label="Start fresh Copilot session" onKeyDown={event => {
        if (event.key === "Escape" && !resuming && !event.nativeEvent.isComposing && !event.defaultPrevented) {
          event.preventDefault();
          cancelFreshSession();
        }
      }}>
        <h3>Start fresh Copilot session</h3>
        <p>{resetSessionDescription}</p>
        {showResetQueueNote && <p>{resetHeldQueueDescription}</p>}
        <div className="reset-session-actions">
          <button ref={confirmButtonRef} type="button" className="primary" disabled={!canReset} onClick={() => void startFreshSession()}>Start fresh session</button>
          <button type="button" className="subtle" disabled={resuming} onClick={cancelFreshSession}>Cancel</button>
        </div>
      </section>}
      {showResumeCard && <section className="resume-card" aria-label="Resume Copilot">
        <h3>Resume Copilot</h3>
        <p>Choose how to continue. Reconcile only checks known outcomes without sending a prompt.</p>
        {resumeMode === "reset_session" && <>
          <p>{nativeSessionMissing && "The previous native Copilot session is missing on disk. "}{resetSessionDescription}</p>
          {showResetQueueNote && <p>{resetHeldQueueDescription}</p>}
        </>}
        <div className="resume-controls">
          <select aria-label="Resume mode" value={resumeMode} disabled={resuming || !!pendingResume} onChange={e => setResumeMode(e.target.value as ResumeCommand["mode"])}>
            <option value="reconcile_only">Reconcile only</option>
            <option value="continue_work" disabled={!resumable.length || uncertainStop}>Continue original work</option>
            <option value="release_held_queue" disabled={!canReleaseQueue}>Release held queue</option>
            <option value="reset_session" disabled={!canReset}>Start fresh Copilot session</option>
          </select>
          <button disabled={resuming || !!pendingResume || (resumeMode === "continue_work" && !chosenResumeWork) || (resumeMode === "release_held_queue" && !canReleaseQueue) || (resumeMode === "reset_session" && !canReset)} onClick={() => void resume()}>{resumeMode === "reset_session" ? "Start fresh session" : "Resume"}</button>
        </div>
        {resumeMode === "continue_work" && resumable.length > 1 && <label>Original work<select aria-label="Original work to continue" value={chosenResumeWork?.work_id ?? ""} disabled={resuming || !!pendingResume} onChange={event => setResumeWorkId(event.target.value)}><option value="">Select original work</option>{resumable.map(record => <option key={record.work_id} value={record.work_id}>{record.work_id} · {record.state}</option>)}</select></label>}
      </section>}
      {pendingResume && <section className="retry-card" aria-label="Resume awaiting confirmation"><strong>Resume awaiting confirmation</strong><p>{pendingResume.mode === "reset_session" ? "Start fresh Copilot session" : pendingResume.mode} · {pendingResume.work_id ?? "project"}. The original command and target revision are retained.</p><button disabled={resuming} onClick={() => void resume(pendingResume)}>Reconcile original Resume</button></section>}
    </div>
    <div className="composer" onKeyDown={event => {
      if (composerPanel === "message" || event.defaultPrevented || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        closePanel();
      } else if (composerPanel === "target" && (event.ctrlKey || event.metaKey)) {
        handleSubmitEnter(event, () => { void send(); });
      }
    }}>
      {(composer.error || error) && <p role="alert">{composer.error || error}</p>}
      {shouldShowPendingRequestCard(composer) && <div className="retry-card"><strong>Request awaiting confirmation</strong><code>{composer.pending?.submission.request_id}</code><p>Its original text and context are frozen. Your draft is retained.</p><button disabled={composer.busy} onClick={() => void composer.retry(false)}>Reconcile original request / retry same ID</button></div>}
      {shouldShowPendingStopCard(composer) && <div className="retry-card"><strong>Stop awaiting confirmation</strong>{uncertainStop ? <p>The original Stop needs reconciliation through Resume → Reconcile only. Do not send another Stop.</p> : <button disabled={composer.stopping} onClick={() => void composer.retry(true)}>Reconcile original Stop receipt</button>}</div>}
      {uncertainStop && <p className="publication-status" role="status">The original Stop has an uncertain outcome. Use Resume → Reconcile only before continuing. No duplicate Stop is available.</p>}
      {showQueueHold && <p className="queue-hold" role="status">Queue will be held until resumed or released. {snapshot?.execution?.hold_reason || snapshot?.execution?.fence_reason || "Execution awaits explicit Resume."}</p>}
      {uploads.map(u => <div className="upload-state" key={u.uploadId}><span>{u.name} · {u.busy ? "Uploading and validating…" : u.error}</span>{!u.busy && <><button onClick={() => void upload(u)}>Retry same upload</button><button onClick={() => setUploads(old => old.filter(x => x.uploadId !== u.uploadId))}>Remove</button></>}</div>)}
      <TargetPicker api={api} projectId={projectId} items={catalogue} selection={selection} target={draftTarget} references={references} includeCurrentViewAsReference={includeCurrentViewAsReference} onTarget={changeTarget} onReferences={changeReferences} onIncludeView={changeIncludeView} pendingExisting={pendingExisting} onPendingExistingChange={setPendingExisting} open={composerPanel === "target"} onToggle={() => togglePanel("target")} onClose={closePanel} attachments={attachments} onAttachments={changeAttachments} reviewAttachments={reviewAttachments} onReviewAttachment={changeReviewAttachment} uploadingCount={uploadingCount} />
      {composerPanel === "message" && <><label className="sr-only" htmlFor="message-draft">Message Copilot</label><textarea ref={messageRef} id="message-draft" aria-label="Message Copilot" value={draft} onChange={e => { historyCursor.current = null; changeDraft(e.target.value); }} onCompositionStart={() => { historyCursor.current = null; }} onClick={() => { historyCursor.current = null; }} onSelect={e => { caret.current = { start: e.currentTarget.selectionStart, end: e.currentTarget.selectionEnd }; }} placeholder="Describe the next iteration…" onKeyDown={e => {
        if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
        if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key) || ((e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) && ["ArrowUp", "ArrowDown"].includes(e.key))) historyCursor.current = null;
        if (handleSubmitEnter(e, () => { void send(); })) return;
        if (canNavigateHistory({ key: e.key, ctrlKey: e.ctrlKey, metaKey: e.metaKey, altKey: e.altKey, shiftKey: e.shiftKey, isComposing: e.nativeEvent.isComposing }, draft, e.currentTarget.selectionStart, e.currentTarget.selectionEnd, historyCursor.current)) {
          const next = stepHistory(history, historyCursor.current, draft, e.key === "ArrowUp" ? "older" : "newer");
          if (next.text !== draft || next.cursor) { e.preventDefault(); historyCursor.current = next.cursor; changeDraft(next.text); caret.current = { start: next.text.length, end: next.text.length }; focusMessage(); }
        }
      }} /></>}
      {composerPanel === "jobs" && <ComposerPanel panelId="composer-jobs" title="Independent jobs" onClose={closePanel}><JobList api={api} projectId={projectId} jobs={turnJobs} items={catalogue} onRefresh={onRefresh} onError={e => setError(describeError(e))} /></ComposerPanel>}
      {composerPanel === "agents" && <ComposerPanel panelId="composer-agents" title="Native specialists" onClose={closePanel}>{turnAgents.map(agent => <div className="native-agent-row" key={agent.activity_key}><strong>{agent.display_name || agent.name}</strong><small>{agent.state.replaceAll("_", " ")} · {agent.state === "outcome_uncertain" ? "uncertain" : stale ? "last known" : agent.freshness.replaceAll("_", " ")}</small><small>Model: {agent.model_id ?? "not reported"}</small></div>)}{!turnAgents.length && <small>{stale ? "Native specialist activity is not confirmed while reconnecting." : "No native specialists in this turn."}</small>}</ComposerPanel>}
      <div className="composer-status-row">
        <nav className="composer-links" aria-label="Composer panels">
          <button className={`${jobsBadge.tone}-jobs`} aria-label={jobsBadge.ariaLabel} aria-controls="composer-jobs" aria-expanded={composerPanel === "jobs"} onClick={() => togglePanel("jobs")}>Jobs{jobsBadge.tone !== "empty" && <span className="jobs-indicator" aria-hidden="true" />}<span className={`composer-count${jobsBadge.tone === "empty" ? " empty" : ""}`}>{jobsBadge.text}</span></button>
          <button className={agentsActive ? "active-agents" : undefined} aria-label={`Agents: ${turnAgents.length}${stale ? " · last known" : ""}${agentsUncertain ? " · uncertain specialist activity" : ""}`} aria-controls="composer-agents" aria-expanded={composerPanel === "agents"} onClick={() => togglePanel("agents")}>Agents{agentsActive && <span className="jobs-indicator" aria-hidden="true" />}<span className={`composer-count${turnAgents.length ? "" : " empty"}`}>{turnAgents.length}{stale || agentsUncertain ? "?" : ""}</span></button>
        </nav>
        <AssistantStatus {...statusProps} />
      </div>
      {mode === "steer" && <label className="steer-target">Active work target<select aria-label="Steer active work target" value={targetWork} onChange={e => setTargetWork(e.target.value)}><option value="">Select active work explicitly</option>{canSteerWorkId && <option value={canSteerWorkId}>{canSteerWorkId} · {work?.state}</option>}{targetWork && targetWork !== canSteerWorkId && <option value={targetWork}>{targetWork} · unavailable</option>}</select><small>Steer corrects active work. It does not undo completed actions.</small></label>}
      {mode === "steer" && (!canSteerWorkId || targetWork !== canSteerWorkId) && <div className="steer-unavailable" role="status"><p>{!canSteerWorkId ? `Steer is unavailable because work is ${work?.state.replaceAll("_", " ") ?? "not active"}${snapshot?.execution?.fenced ? " or execution is paused" : ""}. Your draft and mode are retained.` : "Select the eligible work explicitly before sending Steer."}</p><button onClick={() => setMode("queue")}>Switch to Queue</button></div>}
      <div className="composer-actions"><label className="attach-button" title="Attach PNG, JPEG, WebP or HEIC"><Paperclip size={15} /><span className="sr-only">Attach images</span><input aria-label="Attach images" type="file" accept={UPLOAD_IMAGE_ACCEPT} multiple onChange={e => { const next = [...(e.target.files ?? [])].map(file => ({ uploadId: id(), name: file.name, file, artifact: null, busy: true, error: "" })); setUploads(old => [...old, ...next]); next.forEach(u => void upload(u)); e.target.value = ""; }} /></label>
        <button className="stop" disabled={!canStopWorkId || uncertainStop || composer.stopping || !!composer.pendingStop || work?.state === "stop_requested"} onClick={() => { if (canStopWorkId && stopWorkId(snapshotRef.current) === canStopWorkId) void composer.stop(canStopWorkId); }}><Square size={11} fill="currentColor" />{composer.stopping || work?.state === "stop_requested" ? "Stop requested" : "Stop"}</button>
        <SendControl mode={mode} onMode={setMode} disabled={sendBlocked || preparing || pendingExisting || !validSteerTarget} onSend={() => void send()} />
      </div>
    </div>
  </div>;
}
