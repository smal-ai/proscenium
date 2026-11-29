import { Component, lazy, memo, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Bookmark, Camera as CameraIcon, ChevronLeft, ChevronRight, Download, Info, MapPin, Pause, PenLine, Play, X } from "lucide-react";
import type { AnnotationSnapshot, Artifact, Camera, FrameAvailability, FrameMap, FrameRange, FrameReceipt, FrameTarget, JobRecord, Markup, PreviewSegment, ProxyMapping, SpatialHit, VersionRecord } from "../../api/generated/contracts";
import { emptySelection, type ContextPreparer, type ReviewSurfaceProps, type TurnSelection } from "../../api/studio";
import { matchingStoryboardShot, versionRequestTarget } from "../chat/target";
import { seedReadyArtifacts, useArtifactObservations } from "../readyArtifactIndex";
import { AnnotationEditor } from "./AnnotationEditor";
import { AnnotationsDrawer, draftFromSnapshot, mergeHydratedDrafts, mergeItemAnnotations, resolveAnnotationEntry, type AnnotationEntry } from "./AnnotationsDrawer";
import { frameTarget, mediaUrl, segmentAt, sequenceTarget, stableJson, typingTarget } from "./media";
import { flushDraft, readDrafts, saveDraft, saveDraftEdit, type Draft } from "./outbox";
import { ProgressivePlayer } from "./ProgressivePlayer";
import { SequencePlayer } from "./SequencePlayer";
import type { FrozenProxyCapture, ProxyCapture, ProxyPinPlacement, SpatialPinMarker } from "./ProxyView";
import { readProxyCapture, writeProxyCapture, type PendingProxyCapture } from "./proxyCaptureStore";
import { allPages } from "./records";
import { formatRenderPresetOption, RENDER_PRESETS, resolveRenderTargetDimensions, type RenderPresetId } from "./renderFraming";
import { annotationContext, cleanTargetRole, unmappedVideoContext } from "./context";
import { DecodedReviewImage, decodedImageIdentity } from "./DecodedReviewImage";
import { frameCamera } from "./frameCamera";
import { InspectionObjects } from "./InspectionObjects";
import { generationOutputs, imageTarget, targetJobId } from "./jobIdentity";
import { canStepKeyframePass, describeKeyframePassStatus, isFrameRendering, resolveDirectKeyframeJump, sortedReadyFrames, stepKeyframePass } from "./keyframeStepping";
import { formatPassOptionLabels, orderVersionJobs, selectablePassJobs } from "./passOrder";
import { pinMarkupLabel, sha256Hex, verifySpatialMapping } from "./spatial";
import { SpatialPinDock, SpatialPinFallbackView, SpatialPinHeader, useSpatialPinController } from "./SpatialPinDock";
import { compatibleObjects, useReviewSelection } from "./state";
import { clipSequenceDelivery, currentRetainedPreview, directPublishedVideo, MediaMetadata, RetainedReview, ReviewEmpty, ReviewModeSwitcher, ReviewVideo, SequenceReelReview } from "./ReviewChrome";
import { proxyJobsFingerprint, reviewJobsFingerprint } from "./refreshKeys";
import "./review.css";

const ProxyView = lazy(() => import("./ProxyView").then(module => ({ default: module.ProxyView })));

type Mode = "3d_inspection" | "keyframes" | "animation";
type StoryboardPanel = { shot_id: string; frame_id: string; role: string; composition: string; artifact_id: string };
type StoryboardTarget = StoryboardPanel & { target: FrameTarget };
type UnmappedCapture = FrozenProxyCapture & { clickUv: [number, number] };
const NO_OBJECTS: TurnSelection["selected_objects"] = [];

function formatTargetOrigin(origin: FrameTarget["origin"]): string {
  if (origin === "proxy_capture") return "3D capture";
  return origin.replaceAll("_", " ").replace(/^./, c => c.toUpperCase());
}

function mergeSavedSnapshots(previous: AnnotationSnapshot[], incoming: readonly AnnotationSnapshot[]) {
  const newest = new Map(previous.map(a => [a.annotation_id, a]));
  for (const annotation of incoming) {
    if ((annotation.saved_revision ?? 0) >= (newest.get(annotation.annotation_id)?.saved_revision ?? 0)) {
      newest.set(annotation.annotation_id, annotation);
    }
  }
  return [...newest.values()];
}

class MediaBoundary extends Component<{children: ReactNode; onError?: (message: string) => void}, {error: string}> {
  state = {error: ""};
  static getDerivedStateFromError(error: Error) { return {error: error.message}; }
  componentDidCatch(error: Error) { this.props.onError?.(error.message); }
  render() { return this.state.error ? <p role="alert">media_unavailable: {this.state.error}</p> : this.props.children; }
}

export const ReviewWorkspace = memo(function ReviewWorkspace(props: ReviewSurfaceProps) {
  // An exact version change or deliberate board/shot selection resets media. Receipt refreshes do not.
  const readyArtifacts = useRef(new Map<string, Artifact>());
  const readiness = useArtifactObservations(props.projectId, props.retainedArtifacts, props.inspectedArtifactSummary);
  return <Workspace key={`${props.projectId}:${props.version?.version_id ?? "none"}:${props.storyboardNavigationRevision ?? "default"}`} {...props} readyArtifacts={readyArtifacts.current} readiness={readiness}/>;
});

function Workspace({visible: surfaceVisible = true, api, projectId, version: suppliedVersion, inspectedArtifact, inspectedArtifactSummary, onClearArtifact, jobs, retainedArtifacts, refreshRevision, annotationRevision, selection: external, storyboardNavigationRevision, onBeginNavigation, onNavigate, onContextChange, onContextPreparer, onQueue, readyArtifacts, readiness}: ReviewSurfaceProps & {readyArtifacts: Map<string, Artifact>; readiness: ReturnType<typeof useArtifactObservations>}) {
  const visible = surfaceVisible && !inspectedArtifact;
  const [refreshedVersion, setRefreshedVersion] = useState<VersionRecord | null>(null);
  const [itemVersions, setItemVersions] = useState<VersionRecord[]>([]);
  const version = refreshedVersion ?? suppliedVersion;
  const [mode, setMode] = useState<Mode>("keyframes");
  const [drawer, setDrawer] = useState<"annotations" | "details" | null>(null);
  const [frames, setFrames] = useState<FrameReceipt[]>([]);
  const [segments, setSegments] = useState<PreviewSegment[]>([]);
  const [loadedArtifacts, setArtifacts] = useState<Artifact[]>([]);
  const [loadedStoryboardTargets, setStoryboardTargets] = useState<StoryboardTarget[]>([]);
  const { observations, current: readinessRef } = readiness;
  const unavailableArtifacts = observations.revoked;
  const liveInspectedArtifact = currentRetainedPreview(projectId, inspectedArtifact, observations.observed);
  const inspectedUnavailable = !!inspectedArtifact && liveInspectedArtifact?.state !== "ready";
  const artifacts = useMemo(() => unavailableArtifacts.size ? loadedArtifacts.map(value => unavailableArtifacts.get(value.artifact_id) ?? value) : loadedArtifacts, [unavailableArtifacts, loadedArtifacts]);
  const storyboardTargets = useMemo(() => unavailableArtifacts.size ? loadedStoryboardTargets.filter(panel => !unavailableArtifacts.has(panel.artifact_id)) : loadedStoryboardTargets, [unavailableArtifacts, loadedStoryboardTargets]);
  useEffect(() => {
    if (!unavailableArtifacts.size) return;
    for (const id of unavailableArtifacts.keys()) readyArtifacts.delete(`${projectId}:${id}`);
    setArtifacts(previous => previous.some(value => unavailableArtifacts.has(value.artifact_id))
      ? previous.map(value => unavailableArtifacts.get(value.artifact_id) ?? value) : previous);
    setStoryboardTargets(previous => previous.some(panel => unavailableArtifacts.has(panel.artifact_id))
      ? previous.filter(panel => !unavailableArtifacts.has(panel.artifact_id)) : previous);
  }, [unavailableArtifacts, projectId, readyArtifacts]);
  const [storyboardPanelIndex, setStoryboardPanelIndex] = useState(0);
  const [mapping, setMapping] = useState<ProxyMapping | null>(null);
  const [pinnedMapping, setPinnedMapping] = useState<ProxyMapping | null>(null);
  const [pinnedMappingError, setPinnedMappingError] = useState<string | null>(null);
  const [proxyLoadError, setProxyLoadError] = useState<{ proxyId: string; message: string } | null>(null);
  const [pinMode, setPinMode] = useState(false);
  const [editing2D, setEditing2D] = useState(false);
  const [restorePinCamera, setRestorePinCamera] = useState<Camera | null>(null);
  const [restorePinNonce, setRestorePinNonce] = useState(0);
  const [frameRequest, setFrameRequest] = useState<{nonce: number; proxyId: string; restore: Camera | null; restoreNonce: number} | null>(null);
  const [unmappedCapture, setUnmappedCapture] = useState<UnmappedCapture | null>(null);
  const [frameMap, setFrameMap] = useState<{id: string; map: FrameMap; startedSeq: number} | null>(null);
  const activeFrameMap = frameMap && !unavailableArtifacts.has(frameMap.id) && (observations.lastRevoked.get(frameMap.id) ?? 0) <= frameMap.startedSeq ? frameMap : null;
  const activeFrameMapRef = useRef(activeFrameMap);
  activeFrameMapRef.current = activeFrameMap;
  useEffect(() => {
    if (frameMap && !activeFrameMap) setFrameMap(null);
  }, [frameMap, activeFrameMap]);
  const [availabilityByJob, setAvailabilityByJob] = useState<Record<string,FrameAvailability>>({});
  const [sequenceJobId, setSequenceJobId] = useState<string | null>(null);
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);
  const [target, setTarget] = useState<FrameTarget | null>(null);
  const [captureReady, setCaptureReady] = useState(false);
  const [decodedImage, setDecodedImage] = useState<string | null>(null);
  const [camera, setCamera] = useState<Camera | null>(null);
  const [targetCamera, setTargetCamera] = useState<Camera | null>(null);
  const [range, setRange] = useState<FrameRange | null>(null);
  const [requestedFrame, setRequestedFrame] = useState(1);
  const [frameInput, setFrameInput] = useState("1");
  const [frameNotice, setFrameNotice] = useState("");
  // A media refresh may finish after the user changes mode, pass or frame.
  const readSelection = useRef({mode, selectedJobId, target});
  readSelection.current = {mode, selectedJobId, target};
  const framePointerDown = useRef(false);
  const frameInputEdited = useRef(false);
  const [playing, setPlaying] = useState(false);
  const [playAll, setPlayAll] = useState(false);
  const [stoppedAtTerminalGap, setStoppedAtTerminalGap] = useState(false);
  const [seekNonce, setSeekNonce] = useState(0);
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const [draftId, setDraftId] = useState<string | null>(null);
  const draftsRef = useRef(drafts);
  draftsRef.current = drafts;
  const draftIdRef = useRef(draftId);
  draftIdRef.current = draftId;
  const placementTokenRef = useRef(0);
  const [placementCommitting, setPlacementCommitting] = useState(false);
  const invalidatePendingPlacement = useCallback(() => {
    placementTokenRef.current += 1;
    setPlacementCommitting(false);
  }, []);
  useLayoutEffect(() => () => { placementTokenRef.current += 1; }, []);
  useLayoutEffect(() => {
    if (!visible) {
      invalidatePendingPlacement();
      setPlaying(false); setPlayAll(false); setStoppedAtTerminalGap(false); setCaptureReady(false); setPinMode(false); setUnmappedCapture(null);
    }
  }, [visible, invalidatePendingPlacement]);
  const [saved, setSaved] = useState<AnnotationSnapshot[]>([]);
  const [error, setError] = useState("");
  const [queueingView,setQueueingView]=useState(false);
  const [pendingCapture, setPendingCapture] = useState<PendingProxyCapture | null>(null);
  const pendingCaptureRef = useRef<PendingProxyCapture | null>(null);
  const captureHandler = useRef<ProxyCapture | null>(null);
  const [proxyReady, setProxyReady] = useState(false);
  const [renderPreset, setRenderPreset] = useState<RenderPresetId>("16:9");
  const [viewportPixels, setViewportPixels] = useState<{width: number; height: number} | null>(null);
  const [captureStoreReady, setCaptureStoreReady] = useState(false);
  const captureLatch = useRef(false);
  const bindCapture = useCallback((capture: ProxyCapture | null) => {captureHandler.current = capture; setProxyReady(!!capture);}, []);
  const captureKey = `${projectId}:${version?.version_id}`;
  const externalShotId = version?.kind === "storyboard" ? matchingStoryboardShot(version, external?.request_target) : undefined;
  const explicitStoryboardSelection = storyboardNavigationRevision !== undefined;
  // An explicitly selected board or unrendered shot is itself the context, not another shot's first panel.
  const initialised = useRef(explicitStoryboardSelection || Boolean(externalShotId && !external?.target));
  const initialShotSelection = useRef(Boolean(externalShotId));
  const autoRecoveredInterrupted = useRef(explicitStoryboardSelection);
  const emittedPrimary = useRef("");
  const externalPrimary = JSON.stringify({target: external?.target ?? null, annotation: external?.annotations.map(a => [a.annotation_id,a.saved_revision]) ?? []});
  const choice = useReviewSelection();
  const scope = `${projectId}:${version?.version_id}`;
  const scopedSelection = choice.scope === scope ? choice.selected : NO_OBJECTS;
  const versionId = version?.version_id;
  const versionJobs = useMemo(() => jobs.filter(j => j.target.version?.version_id === versionId), [jobs, versionId]);
  const orderedVersionJobs = useMemo(() => orderVersionJobs(versionJobs, version?.preview_job_ids), [versionJobs, version?.preview_job_ids]);
  const passJobs = useMemo(() => selectablePassJobs(orderedVersionJobs, mode, artifacts), [orderedVersionJobs, mode, artifacts]);
  const passLabels = useMemo(() => formatPassOptionLabels(passJobs), [passJobs]);
  const animationPasses = useMemo(() => selectablePassJobs(orderedVersionJobs, "animation", artifacts).filter(job =>
    job.kind === "render" && (job.render_spec?.purpose === "draft_motion" || job.render_spec?.purpose === "final" || (job.expected_frames ?? 0) > 1)), [orderedVersionJobs, artifacts]);
  const jobsKey = reviewJobsFingerprint(versionJobs);
  const latestInputsRef = useRef({version, versionJobs, jobs, retainedArtifacts});
  latestInputsRef.current = {version, versionJobs, jobs, retainedArtifacts};
  const refreshRead = useRef<(() => void) | null>(null);
  const proxyJobsKey = proxyJobsFingerprint(jobs, versionId);
  const annotationTrigger = annotationRevision ?? refreshRevision;
  const draft = drafts.find(d => d.key === draftId);
  const isSpatialDraft = Boolean(draft && draft.annotation.spatial_hits.length > 0);
  const show2DEditor = Boolean(draft && (!isSpatialDraft || editing2D));
  const pinnedHit = isSpatialDraft ? draft!.annotation.spatial_hits[0] : null;
  const editorPreparer = useRef<ContextPreparer | null>(null);
  const registerEditorPreparer = useCallback((prepare: ContextPreparer | null) => {editorPreparer.current = prepare;}, []);
  const reviewJobId = (draft ? targetJobId(draft.annotation.target, orderedVersionJobs, artifacts, sequenceJobId) : null)
    ?? selectedJobId ?? targetJobId(target, orderedVersionJobs, artifacts, sequenceJobId);
  const currentAnimIndex = animationPasses.findIndex(job => job.job_id === reviewJobId);
  const nextAnimJobId = playAll && currentAnimIndex >= 0 ? animationPasses[currentAnimIndex + 1]?.job_id : undefined;
  const nextPassSegment = useMemo(() => nextAnimJobId ? segments.filter(clip => clip.job_id === nextAnimJobId)
    .sort((a, b) => a.source_frames.start - b.source_frames.start)[0] : undefined, [nextAnimJobId, segments]);
  const activeJob = jobs.find(j => j.job_id === reviewJobId);
  const currentFrames=useMemo(()=>frames.filter(f=>!reviewJobId||f.job_id===reviewJobId),[frames,reviewJobId]);
  const currentSegments=useMemo(()=>segments.filter(s=>!reviewJobId||s.job_id===reviewJobId),[segments,reviewJobId]);
  const availability=availabilityByJob[reviewJobId ?? ""] ?? null;
  const jobTerminal = activeJob ? ["succeeded", "failed", "cancelled"].includes(activeJob.state) : false;
  const emptyImageMessage = activeJob?.render_spec && !jobTerminal ? `Frame ${requestedFrame} pending. No ready review image yet.`
    : !target && storyboardTargets.length ? "No panel selected. Choose a panel in Shots to review its image."
    : "No ready review image. Rendering is an explicit Queue request.";
  const clearPresentation = useCallback(() => setCaptureReady(false), []);
  const stopPlayAll = useCallback(() => {
    setPlayAll(false);
    setStoppedAtTerminalGap(true);
  }, []);
  const readyFrames = useMemo(() => reviewJobId ? sortedReadyFrames(currentFrames) : [], [currentFrames, reviewJobId]);
  const activeStoryboardPanel = storyboardTargets[storyboardPanelIndex];
  const matchesPanel = (panel: StoryboardTarget) => panel.target.artifact_id === target?.artifact_id && panel.shot_id === target?.shot_id;
  const storyboardIndex = activeStoryboardPanel && matchesPanel(activeStoryboardPanel) ? storyboardPanelIndex : storyboardTargets.findIndex(matchesPanel);
  const storyboardPanel = storyboardTargets[storyboardIndex];
  const displayedFrame = mode === "keyframes" ? (target?.source_frame ?? target?.sequence_frame ?? (reviewJobId ? requestedFrame : Math.max(1, storyboardIndex + 1))) : requestedFrame;
  const imageOrdinal = mode === "keyframes" ? (target?.source_frame ?? target?.sequence_frame) : (target?.sequence_frame ?? target?.source_frame);
  const passStatus = mode === "keyframes" ? describeKeyframePassStatus({readyFrames, displayedFrame, job: activeJob, availability}) : null;
  const activeFrameOrdinal = mode === "keyframes" ? displayedFrame : (captureReady && target ? (target.sequence_frame ?? target.source_frame ?? requestedFrame) : requestedFrame);
  useEffect(() => {
    if (!frameInputEdited.current) setFrameInput(String(activeFrameOrdinal));
  }, [activeFrameOrdinal, mode, draftId]);
  const assembly = version?.kind === "sequence" ? artifacts.find(a => a.kind === "video" && a.state === "ready") : undefined;
  const clipReel = version?.kind === "sequence" ? clipSequenceDelivery(artifacts, version.version_id) : undefined;
  const directVideo = version && !clipReel && !activeFrameMap && !frames.length && !segments.length ? directPublishedVideo(artifacts, version) : undefined;
  const videoOnlyVersion = !!directVideo && !storyboardTargets.length && !mapping && !target && !orderedVersionJobs.some(job => job.kind === "render") && !initialShotSelection.current && !externalShotId && !selectedJobId && mode !== "3d_inspection";
  const mappedSequence = mode === "animation" && !!assembly && !!activeFrameMap;
  const animationVideo = mode === "animation" && !mappedSequence ? directVideo : undefined;
  const unmappedVideoPlayback = Boolean(clipReel || videoOnlyVersion || animationVideo);
  const deliveryJob = versionJobs.find(job => job.kind === "encode" && job.state === "succeeded" && job.availability === "complete" && job.artifact_ids.includes(assembly?.artifact_id ?? ""));
  const deliveryManifest = deliveryJob ? artifacts.find(a => deliveryJob.artifact_ids.includes(a.artifact_id) && a.kind === "document" && a.purpose === "metadata" && a.state === "ready") : undefined;
  const targetUnavailable = !!target && (unavailableArtifacts.has(target.artifact_id) || !!target.media_artifact_id && unavailableArtifacts.has(target.media_artifact_id)
    || !!target.frame_map_artifact_id && unavailableArtifacts.has(target.frame_map_artifact_id)
    || artifacts.some(value => value.state !== "ready" && (value.artifact_id === target.artifact_id || value.artifact_id === target.media_artifact_id || value.artifact_id === target.frame_map_artifact_id)));
  const readyToCapture = visible && !targetUnavailable && (mode === "keyframes" ? !!target && decodedImage === decodedImageIdentity(projectId, target) : captureReady);
  const imageFailure = useCallback((message: string) => setError(message), []);

  const changeDraft = useCallback((next: Draft) => {
    setDrafts(previous => [...previous.filter(d => d.key !== next.key), next]);
    if (next.state === "saved" && next.annotation.saved_revision !== null) {
      // Discard needs the acknowledged snapshot even if no list refresh follows Save.
      setSaved(previous => mergeSavedSnapshots(previous, [structuredClone(next.annotation)]));
    }
  }, []);

  // Resolve exact pinned ProxyMapping by mapping_artifact_id when a spatial annotation is active.
  const matchingCurrentMap = useMemo(() => {
    if (!pinnedHit || !version || !mapping) return null;
    if (mapping.project_id !== projectId || mapping.mapping_artifact_id !== pinnedHit.mapping_artifact_id) return null;
    return verifySpatialMapping(mapping, pinnedHit, version.source.digest) === null ? mapping : null;
  }, [mapping, pinnedHit, projectId, version]);

  const pinnedMappingId = pinnedHit?.mapping_artifact_id;

  useEffect(() => {
    setPinnedMapping(null);
    setPinnedMappingError(null);
    if (!pinnedHit || !version) return;
    if (version.version_id !== pinnedHit.version_id) {
      setPinnedMappingError(`Pinned version ${pinnedHit.version_id} differs from ${version.version_id}`);
      return;
    }
    if (matchingCurrentMap) {
      setPinnedMapping(matchingCurrentMap);
      return;
    }
    const controller = new AbortController();
    const {signal} = controller;
    api.call("getVersionProxyMapping", {
      path: {project_id: projectId, version_id: pinnedHit.version_id},
      query: {mapping_artifact_id: pinnedHit.mapping_artifact_id},
      signal,
    }).then(result => {
      if (signal.aborted) return;
      const mismatch = result.project_id !== projectId || result.mapping_artifact_id !== pinnedHit.mapping_artifact_id
        ? "Historical mapping does not match the pinned identity" : verifySpatialMapping(result, pinnedHit, version.source.digest);
      if (mismatch) setPinnedMappingError(mismatch);
      else setPinnedMapping(result);
    }).catch(e => {
      if (!signal.aborted) setPinnedMappingError(e instanceof Error ? e.message : String(e));
    });
    return () => controller.abort();
  }, [
    api,
    matchingCurrentMap,
    pinnedHit?.instance_id,
    pinnedHit?.mapping_artifact_id,
    pinnedHit?.object_id,
    pinnedHit?.proxy_artifact_id,
    pinnedHit?.sample_frame,
    pinnedHit?.version_id,
    projectId,
    version?.source.digest,
    version?.version_id,
  ]);

  const exactPinnedMapping = pinnedHit && version && pinnedMapping && pinnedMapping.mapping_artifact_id === pinnedMappingId
    && pinnedMapping.project_id === projectId && !verifySpatialMapping(pinnedMapping, pinnedHit, version.source.digest) ? pinnedMapping : null;
  const resolvedMapping = pinnedHit ? (matchingCurrentMap ?? exactPinnedMapping) : mapping;
  const proxyIdentity = pinnedHit ?? resolvedMapping;
  const revokedMapping = proxyIdentity && [proxyIdentity.mapping_artifact_id, proxyIdentity.proxy_artifact_id].some(id => id != null &&
    (unavailableArtifacts.has(id) || artifacts.some(artifact => artifact.artifact_id === id && artifact.state !== "ready")));
  const proxyUnavailableReason = revokedMapping ? "The mapping or proxy artefact is no longer available."
    : (pinnedHit ? pinnedMappingError : null) ?? (proxyLoadError && proxyLoadError.proxyId === proxyIdentity?.proxy_artifact_id
      ? `Could not load the inspection proxy: ${proxyLoadError.message}` : null);
  const activeMapping = proxyUnavailableReason ? null : resolvedMapping;
  const selected = useMemo(() => activeMapping ? compatibleObjects(scopedSelection, activeMapping)
    : proxyUnavailableReason ? NO_OBJECTS : scopedSelection, [activeMapping, proxyUnavailableReason, scopedSelection]);
  useLayoutEffect(() => {
    if (scopedSelection !== selected || (activeMapping && choice.scope !== scope && choice.selected.length)) choice.select(scope, selected);
  }, [activeMapping, choice.scope, choice.select, choice.selected.length, scope, scopedSelection, selected]);

  const resolveDiscardBaseline = useCallback(async (current: Draft): Promise<AnnotationSnapshot | null> => {
    const matches = (annotation: AnnotationSnapshot) => annotation.annotation_id === current.annotation.annotation_id
      && annotation.saved_revision !== null && annotation.saved_revision >= (current.annotation.saved_revision ?? 0);
    const cached = saved.find(matches);
    if (cached) return cached;
    try {
      const fetched = await allPages(cursor => api.call("listAnnotations", {path: {project_id: projectId}, query: {cursor, limit: 100, version_id: current.annotation.target.version_id ?? undefined}}));
      setSaved(previous => mergeSavedSnapshots(previous, fetched));
      return fetched.find(matches) ?? null;
    } catch {
      return null;
    }
  }, [api, projectId, saved]);

  const spatialController = useSpatialPinController({
    enabled: Boolean(draft && isSpatialDraft && !editing2D),
    api,
    draft,
    versionKind: version?.kind,
    proxyUnavailableReason,
    onChange: changeDraft,
    onQueue,
    onContextPreparer: registerEditorPreparer,
    placementCommitting,
    resolveDiscardBaseline,
  });

  useEffect(() => {
    let active = true;
    readProxyCapture(captureKey).then(capture => {if (active) {pendingCaptureRef.current = capture; setPendingCapture(capture); setCaptureStoreReady(true);}})
      .catch(e => {if (active) setError(`Capture recovery unavailable: ${String(e)}`);});
    return () => {active = false;};
  }, [captureKey]);

  useEffect(() => {
    if (version?.kind === "sequence" && activeFrameMap && target && target.origin !== "sequence_render" && target.source_frame) {
      try {setTarget(sequenceTarget(target.source_frame,target,activeFrameMap.map,activeFrameMap.id));}
      catch (e) {setCaptureReady(false);setError(String(e));}
    }
  },[version?.kind,activeFrameMap,target]);

  useEffect(() => {
    if (externalPrimary === emittedPrimary.current) return;
    setPlayAll(false);
    setStoppedAtTerminalGap(false);
    invalidatePendingPlacement();
    setUnmappedCapture(null);
    if (!external?.target) return;
    initialised.current = true; setPlaying(false); setCaptureReady(false); setPinMode(false); setEditing2D(false); setFrameNotice("");
    setSequenceJobId(null);
    setSelectedJobId(external.target.render_job_id);
    const annotation = external.annotations.find(a => a.target.artifact_id === external.target?.artifact_id);
    const spatial = Boolean(annotation && annotation.spatial_hits.length > 0);
    setTarget(structuredClone(external.target));
    setTargetCamera(annotation ? structuredClone(annotation.camera) : external.target.render_job_id ? frameCamera(external.target, jobs) : structuredClone(external.camera));
    setRange(external.range);
    setRequestedFrame(external.target.sequence_frame ?? external.target.source_frame ?? 1);
    setSeekNonce(n => n + 1);
    setMode(spatial || external.view_mode === "3d_inspection" ? "3d_inspection" : external.view_mode === "animation" ? "animation" : "keyframes");
    choice.select(scope, external.selected_objects);
    if (annotation) {
      if (spatial && annotation.camera) {
        setRestorePinCamera(structuredClone(annotation.camera));
        setRestorePinNonce(n => n + 1);
      }
      const restored = draftFromSnapshot(annotation, projectId);
      // Navigation must never reconstruct an unacknowledged operation from its snapshot.
      setDrafts(previous => mergeHydratedDrafts(previous, [restored]));
      setDraftId(restored.key);
    } else setDraftId(null);
  }, [externalPrimary]);

  useEffect(() => {
    let active = true;
    readDrafts(projectId).then(result => {
      if (!active) return;
      setDrafts(previous => mergeHydratedDrafts(result, previous));
      if (!autoRecoveredInterrupted.current && version) {
        autoRecoveredInterrupted.current = true;
        const interrupted = result.find(d => d.state === "failed" && d.operation && d.annotation.target.version_id === version.version_id);
        if (interrupted) {
          setDraftId(current => {
            if (current) return current;
            if (interrupted.annotation.spatial_hits.length > 0) {
              setMode("3d_inspection");
              setEditing2D(false);
              if (interrupted.annotation.camera) {
                setRestorePinCamera(structuredClone(interrupted.annotation.camera));
                setRestorePinNonce(n => n + 1);
              }
            }
            return interrupted.key;
          });
        }
      }
    }).catch(e => {if (active) setError(`Draft recovery failed: ${String(e)}`);});
    return () => {active = false;};
  }, [projectId, version?.version_id]);

  useEffect(() => {
    let active = true; let flushing = false;
    async function reconnect() {
      if (flushing) return; flushing = true;
      try {
        const pending = (await readDrafts(projectId)).filter(d => d.state === "failed" && (d.operation || d.markup));
        for (const draft of pending) {
          if (!active) break;
          await flushDraft(api,draft,next => {if (active) changeDraft(next);});
        }
      } catch (e) {if (active) setError(`Outbox reconciliation failed: ${String(e)}`);} finally {flushing=false;}
    }
    window.addEventListener("online",reconnect);
    return () => {active=false;window.removeEventListener("online",reconnect);};
  },[api,projectId,changeDraft]);

  useEffect(() => {
    if (!suppliedVersion?.version_id) return;
    const controller = new AbortController();
    const {signal} = controller;
    async function read() {
      const {version, versionJobs, jobs} = latestInputsRef.current;
      if (!version) return;
      const errors: string[] = [];
      const versionErrors: string[] = []; const jobErrors: string[] = []; const planErrors: string[] = [];
      const captureError = (error: unknown, into = errors) => { if (!signal.aborted) into.push(error instanceof Error ? error.message : String(error)); };
      const receipts: FrameReceipt[] = []; const clips: PreviewSegment[] = [];
      const media: Artifact[] = [];
      const readVersion = async () => {
        try {
          const versions = await allPages(cursor => api.call("listItemVersions", {path: {project_id: projectId, item_id: version.item_id}, query: {cursor, limit: 100}, signal}));
          if (signal.aborted) return version;
          setItemVersions(versions.filter(v => v.project_id === projectId && v.item_id === version.item_id).sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at) || b.version_id.localeCompare(a.version_id, undefined, {numeric: true})));
          const current = versions.find(v => v.version_id === version.version_id);
          if (current) {
            if (current.project_id !== projectId || current.item_id !== version.item_id || current.source.digest !== version.source.digest || current.source_commit !== version.source_commit) throw new Error("Pinned source version identity changed");
            setRefreshedVersion(current);
            return current;
          }
        } catch (e) {captureError(e, versionErrors);}
        return version;
      };
      const readJobs = () => Promise.all(versionJobs.filter(job => job.render_spec !== null).map(async job => {
        await Promise.all([
          allPages(cursor => api.call("listFrameReceipts", {path: {project_id: projectId, job_id: job.job_id}, query: {cursor, limit: 100}, signal})).then(page => receipts.push(...page)).catch(e => captureError(e, jobErrors)),
          allPages(cursor => api.call("listPreviewSegments", {path: {project_id: projectId, job_id: job.job_id}, query: {cursor, limit: 100}, signal})).then(page => clips.push(...page)).catch(e => captureError(e, jobErrors)),
          api.call("getFrameAvailability", {path: {project_id: projectId, job_id: job.job_id}, signal}).then(value => {if (!signal.aborted) setAvailabilityByJob(previous=>({...previous,[job.job_id]:value}));}).catch(e => captureError(e, jobErrors)),
        ]);
      }));
      const readStoryboard = async (): Promise<StoryboardPanel[]> => {
        try {
          const plan = await api.call("getVersionShotPlan", {path: {project_id: projectId, version_id: version.version_id}, signal});
          if (plan.project_id !== projectId) throw new Error("Shot plan does not match active project");
          return plan.shots.flatMap(shot => shot.frames.flatMap(frame => frame.artifact_id ? [{shot_id: shot.shot_id, frame_id: frame.frame_id, role: frame.role, composition: frame.composition, artifact_id: frame.artifact_id}] : []));
        } catch (e) {captureError(e, planErrors);}
        return [];
      };
      const [pinned, , panelsFromPlan] = await Promise.all([
        readVersion(), readJobs(), version.kind === "storyboard" ? readStoryboard() : [],
      ]);
      if (signal.aborted) return;
      const storyboardPanels = pinned.kind !== "storyboard" ? [] : version.kind === "storyboard" ? panelsFromPlan : await readStoryboard();
      if (signal.aborted) return;
      errors.push(...versionErrors, ...jobErrors, ...(pinned.kind === "storyboard" ? planErrors : []));
      const artifactCacheKey = (id: string) => `${projectId}:${id}`;
      seedReadyArtifacts(readyArtifacts, projectId, latestInputsRef.current.retainedArtifacts);
      const artifactIds = [...new Set([...pinned.artifact_ids, ...storyboardPanels.map(panel => panel.artifact_id), ...versionJobs.flatMap(job => job.artifact_ids)])];
      await Promise.all(artifactIds.map(async artifact_id => {
        const key = artifactCacheKey(artifact_id);
        try {
          const observed = readyArtifacts.get(key) ?? await api.call("getArtifact", {path: {project_id: projectId, artifact_id}, signal});
          if (signal.aborted) return;
          if (observed.project_id !== projectId || observed.artifact_id !== artifact_id) throw new Error("Artefact does not match requested identity");
          const artifact = readinessRef.current.revoked.get(artifact_id) ?? observed;
          if (artifact.state === "ready") readyArtifacts.set(key, artifact);
          else readyArtifacts.delete(key);
          media.push(artifact);
        } catch (e) {captureError(e);}
      }));
      if (signal.aborted) return;
      const completeVideo = media.find(a => a.kind === "video" && a.purpose === "final" && a.state === "ready");
      const encodedParameters = completeVideo?.derived_from.find(t => t.kind === "encode")?.parameters;
      const encodedMapHash = encodedParameters && "frame_map_sha256" in encodedParameters && typeof encodedParameters.frame_map_sha256 === "string" ? encodedParameters.frame_map_sha256 : null;
      const mapArtifact = media.find(a => a.kind === "frame_map" && a.state === "ready" && (!encodedMapHash || a.sha256 === encodedMapHash));
      if (mapArtifact && !readinessRef.current.revoked.has(mapArtifact.artifact_id)) {
        const startedSeq = readinessRef.current.sequence;
        try {
          const bytes = await api.call("getArtifactContent", {path: {project_id: projectId, artifact_id: mapArtifact.artifact_id}, signal});
          const { revoked, lastRevoked } = readinessRef.current;
          if (!signal.aborted && !revoked.has(mapArtifact.artifact_id) && (lastRevoked.get(mapArtifact.artifact_id) ?? 0) <= startedSeq) {
            const map = JSON.parse(new TextDecoder().decode(bytes)) as FrameMap;
            if (map.project_id !== projectId || map.sequence_version_id !== version.version_id || map.frames.length !== map.frame_count) throw new Error("Frame map target mismatch");
            setFrameMap({id: mapArtifact.artifact_id, map, startedSeq});
          }
        } catch (e) {captureError(e);}
      }
      if (!signal.aborted) {
        // Keep admission order, not asynchronous HTTP completion order, for initial display.
        const orderedMedia = artifactIds.flatMap(id => media.filter(a => a.artifact_id === id).map(a => readinessRef.current.revoked.get(id) ?? a));
        const panels: StoryboardTarget[] = storyboardPanels.flatMap(panel => {
          const artifact = orderedMedia.find(a => a.artifact_id === panel.artifact_id && a.project_id === projectId && a.state === "ready" && a.kind === "image" && a.dimensions && ["image/png", "image/jpeg", "image/webp"].includes(a.media_type));
          if (!artifact?.dimensions) return [];
          return [{...panel, target: {origin: artifact.purpose === "reference" ? "reference" as const : "concept" as const, artifact_id: artifact.artifact_id, displayed_sha256: artifact.sha256, dimensions: artifact.dimensions, item_id: pinned.item_id, version_id: pinned.version_id, shot_id: panel.shot_id, render_job_id: null, source_frame: null, media_artifact_id: null}}];
        });
        setStoryboardTargets(panels);
        const ordered = orderVersionJobs(versionJobs, pinned.preview_job_ids);
        const rank = new Map(ordered.map((job, index) => [job.job_id, index]));
        receipts.sort((a,b) => (rank.get(a.job_id) ?? Infinity) - (rank.get(b.job_id) ?? Infinity) || a.source_frame - b.source_frame);
        setFrames(receipts); setSegments(clips); setArtifacts(orderedMedia);
        const selection = readSelection.current;
        const setReceipt = (receipt: FrameReceipt, initial: boolean) => {
          const first = frameTarget(receipt, pinned);
          setTarget(first); setTargetCamera(frameCamera(first, jobs));
          if (initial) setRequestedFrame(receipt.source_frame);
        };
        if (!initialised.current) {
          const [firstPass] = selectablePassJobs(ordered, selection.mode, orderedMedia);
          if (firstPass) {
            initialised.current = true;
            setSelectedJobId(firstPass.job_id);
            const first = receipts.find(receipt => receipt.job_id === firstPass.job_id);
            const image = generationOutputs(firstPass, orderedMedia)[0];
            if (first) setReceipt(first, true);
            else if (image) setTarget(imageTarget(image, pinned, versionJobs));
            else {
              setTarget(null); setCaptureReady(false);
              setRequestedFrame(firstPass.render_spec?.frames.start ?? 1);
            }
          } else if (panels[0]) {
            initialised.current = true;
            setTarget(panels[0].target); setStoryboardPanelIndex(0); setTargetCamera(null); setMode("keyframes");
          } else {
            const image = orderedMedia.find(a => pinned.artifact_ids.includes(a.artifact_id) && a.kind === "image" && a.state === "ready" && a.dimensions)
              ?? versionJobs.flatMap(job => generationOutputs(job, orderedMedia))[0];
            if (image) {
              initialised.current = true;
              setTarget(imageTarget(image, pinned, versionJobs));
            }
          }
        } else if (selection.selectedJobId && !selection.target) {
          const first = receipts.find(receipt => receipt.job_id === selection.selectedJobId);
          if (first) setReceipt(first, selection.mode === "keyframes");
        }
        if (errors.length) setError(`Some review data is unavailable: ${[...new Set(errors)].join(". ")}`);
      }
    }
    let running = false;
    let queued = false;
    refreshRead.current = () => {
      if (signal.aborted) return;
      queued = true;
      if (running) return;
      running = true;
      void (async () => {
        try {
          while (queued && !signal.aborted) {
            queued = false;
            try { await read(); }
            catch (error) { if (!signal.aborted) setError(String(error)); }
          }
        } finally {
          running = false;
        }
      })();
    };
    return () => { controller.abort(); refreshRead.current = null; };
  }, [api, projectId, suppliedVersion?.version_id, suppliedVersion?.artifact_ids.join("|")]);

  // Schedule one catch-up read instead of aborting slow reads on progress ticks.
  useEffect(() => {
    refreshRead.current?.();
  }, [api, projectId, suppliedVersion?.version_id, suppliedVersion?.artifact_ids.join("|"), jobsKey, refreshRevision]);

  useEffect(() => {
    const digest = version?.source.digest;
    // A standalone published video omits the mode switcher only once known proxy
    // support has been checked. Other versions read the proxy on entering 3D.
    if (!visible || (mode !== "3d_inspection" && !directVideo) || pinnedMappingId || !versionId || !digest) return;
    const controller = new AbortController();
    const {signal} = controller;
    api.call("getVersionProxyMapping", {path: {project_id: projectId, version_id: versionId}, signal}).then(result => {
      if (result.version_id !== versionId || result.project_id !== projectId || result.source_closure_digest !== digest) throw new Error("Proxy mapping does not match pinned source");
      // The visible static proxy/sample is pinned too. A refresh must not replace
      // its GLB, reset orbit, or erase a working view because a read went offline.
      if (!signal.aborted) setMapping(previous => previous?.source_closure_digest === digest ? previous : result);
    }).catch(() => { /* Keep an already validated mapping available offline. */ });
    return () => controller.abort();
  }, [api, projectId, versionId, version?.source.digest, proxyJobsKey, mode, visible, pinnedMappingId, directVideo?.artifact_id]);

  useEffect(() => {
    const itemId = version?.item_id;
    if (!versionId || !itemId) return;
    const controller = new AbortController();
    const {signal} = controller;
    allPages(cursor => api.call("listAnnotations", {path: {project_id: projectId}, query: {cursor, limit: 100}, signal})).then(result => {
      if (!signal.aborted) setSaved(previous => {
        const scoped = result.filter(({target}) => target.item_id === itemId || (target.item_id === null && target.version_id === versionId));
        return mergeSavedSnapshots(previous, scoped);
      });
    }).catch(e => {if (!signal.aborted) setError(String(e));});
    return () => controller.abort();
  }, [api, projectId, versionId, version?.item_id, annotationTrigger]);

  const present = useCallback((next: FrameTarget) => {
    if (draftId) return;
    if (activeFrameMap && version?.kind === "sequence") {
      try {next = sequenceTarget(next.source_frame!, next, activeFrameMap.map, activeFrameMap.id);} catch {setError("Sequence mapping unavailable for presented frame"); return;}
    }
    setTarget(previous => JSON.stringify(previous) === JSON.stringify(next) ? previous : next);
    setTargetCamera(frameCamera(next,jobs));
    setCaptureReady(true);
  }, [draftId, activeFrameMap, version?.kind,jobs]);

  const hasServerTarget = !draft?.targetBlob || Boolean(draft.targetUploaded);
  const spatialUnavailable = Boolean(isSpatialDraft && proxyUnavailableReason);
  const draftContext = draft ? annotationContext(spatialUnavailable
    ? {...draft.annotation, spatial_hits: [], spatial_status: "unavailable"}
    : draft.annotation, version?.kind) : null;
  // A presented frame owns its shot ID. Without a frame, a selected pass uses
  // its own shot ID and clears the previous pin if it is board-wide.
  const selectedJob = selectedJobId ? versionJobs.find(job => job.job_id === selectedJobId) : undefined;
  const selectedJobShotId = selectedJob ? (selectedJob.target.shot_id ?? selectedJob.render_spec?.shot_id ?? null) : null;
  const viewedShotId = target ? target.shot_id : selectedJobId ? selectedJobShotId : externalShotId;
  const requestTarget = version ? versionRequestTarget(version, version.kind, mode === "3d_inspection" ? null : viewedShotId) : undefined;
  const context: TurnSelection = inspectedArtifact ? {...emptySelection(), request_target: {kind: "project"}, attachments: !inspectedUnavailable && liveInspectedArtifact?.kind === "image" ? [{artifact_id: inspectedArtifact.artifact_id, role: "reference"}] : []} : draft && draftContext ? {...draftContext, annotations: draft.state === "saved" && !spatialUnavailable ? draftContext.annotations : [],
    // A local capture has no stable artefact ID until the outbox uploads it.
    target: hasServerTarget ? draftContext.target : null,
    attachments: draft.state === "saved" ? draftContext.attachments : hasServerTarget ? [{artifact_id: draft.annotation.target.artifact_id, role: cleanTargetRole(draft.annotation.target)}] : []}
    : unmappedVideoPlayback ? unmappedVideoContext(version)
    : {...emptySelection(), item_id: version?.item_id ?? null, version_id: version?.version_id ?? null,
    request_target: requestTarget,
    view_mode: mode, target: mode === "3d_inspection" || !readyToCapture ? null : target,
    camera: mode === "3d_inspection" ? camera : targetCamera, selected_objects: selected,
    range: mode === "3d_inspection" && activeMapping ? {start: activeMapping.sample_frame, end: activeMapping.sample_frame} : range,
    attachments: mode !== "3d_inspection" && target && !targetUnavailable ? [{artifact_id: target.artifact_id, role: cleanTargetRole(target)}] : []};
  const contextKey = JSON.stringify(context);
  const prepareState = useRef({context, draftKey: draft?.key});
  prepareState.current = {context, draftKey: inspectedArtifact ? undefined : draft?.key};
  // Workspace alone owns the shell registration. The editor delegates internally,
  // so its cleanup can never clear a newer workspace's shell handler.
  useLayoutEffect(() => {
    onContextPreparer?.(async () => {
      if (prepareState.current.draftKey) {
        const prepare = editorPreparer.current;
        if (!prepare) throw new Error("Annotation preparation is not ready");
        return prepare();
      }
      return structuredClone(prepareState.current.context);
    });
    return () => onContextPreparer?.(null);
  }, [onContextPreparer]);
  useEffect(() => {const selection = JSON.parse(contextKey) as TurnSelection; emittedPrimary.current = JSON.stringify({target: selection.target, annotation: selection.annotations.map(a => [a.annotation_id,a.saved_revision])}); onContextChange(selection);}, [contextKey, onContextChange]);

  function showKeyframe(receipt: FrameReceipt, beginNavigation = true) {
    if (!version) return;
    if (beginNavigation) onBeginNavigation?.();
    setStoppedAtTerminalGap(false);
    frameInputEdited.current = false;
    const frame = frameTarget(receipt, version);
    setSelectedJobId(receipt.job_id);
    setTarget(frame);
    setTargetCamera(frameCamera(frame, jobs));
    setRequestedFrame(receipt.source_frame);
    setSeekNonce(n => n + 1);
    setFrameInput(String(receipt.source_frame));
    setPlaying(false);
    setCaptureReady(false);
    setFrameNotice("");
  }

  function showStoryboardPanel(index: number) {
    const panel = storyboardTargets[index];
    if (!panel) return;
    onBeginNavigation?.();
    setStoppedAtTerminalGap(false);
    frameInputEdited.current = false;
    setSelectedJobId(null);
    setTarget(panel.target);
    setStoryboardPanelIndex(index);
    setRequestedFrame(index + 1);
    setFrameInput(String(index + 1));
    setTargetCamera(null);
    setPlaying(false);
    setCaptureReady(false);
    setFrameNotice("");
  }

  function commitFrameInput(raw: string) {
    setPlayAll(false);
    setStoppedAtTerminalGap(false);
    frameInputEdited.current = false;
    const ordinal = Number(raw);
    if (!raw.trim() || !Number.isFinite(ordinal) || ordinal < 1 || (mode === "keyframes" && !Number.isSafeInteger(ordinal))) {
      setFrameInput(String(activeFrameOrdinal));
      return;
    }
    if (mode === "animation") {
      const next = Math.trunc(ordinal);
      if (next !== activeFrameOrdinal || next !== requestedFrame) onBeginNavigation?.();
      setPlaying(false); setCaptureReady(false); setRequestedFrame(next); setSeekNonce(n => n + 1); setFrameInput(String(next)); setFrameNotice("");
      return;
    }
    if (!readyFrames.length && storyboardPanel && storyboardTargets[ordinal - 1]) {
      showStoryboardPanel(ordinal - 1);
      return;
    }
    const result = resolveDirectKeyframeJump({requestedOrdinal: ordinal, displayedFrame, readyFrames, job: activeJob, availability});
    if (result.kind === "found") showKeyframe(result.frame);
    else if (!readyFrames.length && ordinal === displayedFrame) {
      setFrameInput(String(displayedFrame));
      setFrameNotice("");
    } else {
      setFrameInput(String(result.revertFrame));
      setRequestedFrame(result.revertFrame);
      setFrameNotice(result.message);
    }
  }

  const storyboardCount = storyboardPanel ? storyboardTargets.length : 0;
  const canStepKeyframe = (delta: -1 | 1) => canStepKeyframePass(readyFrames, displayedFrame, delta, storyboardCount);

  function step(delta: -1 | 1, shot = false) {
    if (draftId) return;
    setPlayAll(false);
    setStoppedAtTerminalGap(false);
    setPlaying(false);
    if (shot) {
      const currentIndex = passJobs.findIndex(job => job.job_id === reviewJobId);
      const next = passJobs[currentIndex + delta];
      if(next) chooseJob(next.job_id);
      return;
    }
    if (mode === "keyframes") {
      if (!canStepKeyframe(delta)) return;
      const next = stepKeyframePass(readyFrames, displayedFrame, delta);
      if (next) showKeyframe(next);
      else if (storyboardPanel) showStoryboardPanel(storyboardIndex + delta);
      return;
    }
    if (mode !== "animation") return;
    if (mappedSequence && activeFrameMap) {
      const next = Math.min(activeFrameMap.map.frame_count, Math.max(1, requestedFrame + delta));
      if (next !== activeFrameOrdinal || next !== requestedFrame) onBeginNavigation?.();
      setRequestedFrame(next);
      setFrameNotice("");
      return;
    }
    if (!currentFrames.length && storyboardPanel && storyboardTargets[storyboardIndex + delta]) {
      showStoryboardPanel(storyboardIndex + delta);
      setMode("keyframes");
      return;
    }
    if (!currentFrames.length) return;
    const ordinal = Math.max(1, activeFrameOrdinal + delta);
    if (ordinal !== activeFrameOrdinal || ordinal !== requestedFrame) onBeginNavigation?.();
    setRequestedFrame(ordinal); setSeekNonce(n => n + 1); setCaptureReady(false);
    const pending = !currentFrames.some(f => f.source_frame === ordinal) && isFrameRendering(ordinal, activeJob, availability);
    setFrameNotice(pending ? `Frame ${ordinal} is pending. Last identified image retained.` : "");
  }

  function chooseJob(identity:string, beginNavigation = true) {
    setPlayAll(false);
    setStoppedAtTerminalGap(false);
    setPlaying(false);
    frameInputEdited.current = false;
    setFrameNotice("");
    const first=frames.find(f=>f.job_id===identity);
    const job=versionJobs.find(j=>j.job_id===identity);
    const image=job ? generationOutputs(job,artifacts)[0] : undefined;
    const selectable = passJobs.some(pass => pass.job_id === identity);
    if (!version || (!first && !image && !selectable)) {setError(`No ready review output for ${identity}. Current image and job retained.`);return;}
    if (beginNavigation) onBeginNavigation?.();
    initialised.current = true;
    setSelectedJobId(identity);
    setSequenceJobId(first && version.kind === "sequence" ? identity : null);
    setCaptureReady(false);setRange(null);setTargetCamera(null);setError("");
    if(first) showKeyframe(first, false);
    else if(image){setMode("keyframes");setTarget(imageTarget(image,version,versionJobs));setRequestedFrame(1);setFrameInput("1");}
    else {
      const start = job?.render_spec?.frames.start ?? 1;
      setTarget(null); setRequestedFrame(start); setFrameInput(String(start)); setSeekNonce(n => n + 1);
    }
  }

  function changeMode(next: Mode) {
    if (mode !== next) {
      onBeginNavigation?.();
      invalidatePendingPlacement();
      frameInputEdited.current = false;
      if (!draftId && target && reviewJobId && targetJobId(target, orderedVersionJobs, artifacts, sequenceJobId) === reviewJobId) {
        const confirmed = target.sequence_frame ?? target.source_frame;
        if (confirmed != null) {setRequestedFrame(confirmed); setFrameInput(String(confirmed));}
      }
      setCaptureReady(false);
      setPlaying(false);
      setPlayAll(false);
      setStoppedAtTerminalGap(false);
      setPinMode(false);
      setUnmappedCapture(null);
      setFrameNotice("");
      setMode(next);
      if (next === "animation" && !(assembly && activeFrameMap)) {
        const passes = selectablePassJobs(orderedVersionJobs, next, artifacts);
        if (!passes.some(job => job.job_id === reviewJobId)) {
          if (passes[0]) chooseJob(passes[0].job_id, false);
        }
      }
    }
  }

  function togglePlayback() {
    if (!visible || mappedSequence) return;
    if (playing) {setPlaying(false);return;}
    const endFrame = availability?.source_range.end ?? activeJob?.render_spec?.frames.end;
    const restartAtStart = !playAll && (stoppedAtTerminalGap || (endFrame !== undefined && activeFrameOrdinal >= endFrame));
    setStoppedAtTerminalGap(false);
    if (restartAtStart) {
      const startFrame = availability?.source_range.start ?? activeJob?.render_spec?.frames.start ?? currentFrames[0]?.source_frame ?? 1;
      if (activeFrameOrdinal !== startFrame) setCaptureReady(false);
      setRequestedFrame(startFrame);
      // The requested ordinal may already be the start while the player is
      // stopped on an internal gap. Reapply the seek even in that case.
      setSeekNonce(n => n + 1);
    }
    setPlaying(true);
  }

  function playScene(job: JobRecord, index: number, beginNavigation = false) {
    if (!version) return false;
    setStoppedAtTerminalGap(false);
    const first = frames.find(receipt => receipt.job_id === job.job_id);
    const startFrame = availabilityByJob[job.job_id]?.source_range.start ?? job.render_spec?.frames.start ?? first?.source_frame ?? 1;
    const firstClip = segmentAt(segments.filter(clip => clip.job_id === job.job_id), startFrame);
    if (!first || first.source_frame !== startFrame || !firstClip) {
      setPlaying(false);
      setPlayAll(false);
      setFrameNotice(`Scene ${index + 1} is not ready to play. Full animation playback stopped.`);
      return false;
    }
    const firstTarget = frameTarget(first, version);
    const atConfirmedStart = reviewJobId === job.job_id && captureReady && target?.render_job_id === job.job_id && target.source_frame === startFrame;
    frameInputEdited.current = false;
    if (beginNavigation) onBeginNavigation?.();
    setSelectedJobId(job.job_id);
    if (!atConfirmedStart) {
      setTarget(firstTarget);
      setTargetCamera(frameCamera(firstTarget, jobs));
      setCaptureReady(false);
      setSeekNonce(n => n + 1);
    }
    setSequenceJobId(job.job_id);
    setRange(null);
    setError("");
    setFrameNotice("");
    setRequestedFrame(startFrame);
    setPlayAll(true);
    setPlaying(true);
    return true;
  }

  function startPlayAll() {
    if (visible && animationPasses[0]) playScene(animationPasses[0], 0, true);
  }

  function advancePlayAll() {
    if (!playAll || currentAnimIndex < 0) return false;
    const next = animationPasses[currentAnimIndex + 1];
    if (!next) {setPlayAll(false);return false;}
    // On failure playScene stops and reports the missing start instead of claiming completion.
    playScene(next, currentAnimIndex + 1, false);
    return true;
  }

  const keydownRef = useRef<(event: KeyboardEvent) => void>(() => {});
  keydownRef.current = (event: KeyboardEvent) => {
      if (event.defaultPrevented || !visible || (clipReel || videoOnlyVersion) && !draft) return;
      if (event.target instanceof Element && event.target.closest("aside.left-panel, [aria-label='Navigator'], button, [role=button], [role=tab], [role=treeitem], a, [role=link], summary, select")) return;
      if (animationVideo && event.target instanceof Element && event.target.closest("video")) return;
      if (event.key === "Escape" && pinMode) { event.preventDefault(); setPinMode(false); return; }
      if (typingTarget(event.target) || event.ctrlKey || event.metaKey || event.altKey || draftId) return;
      const modes: Record<string, Mode> = {"1": "3d_inspection", "2": "keyframes", "3": "animation"};
      if (modes[event.key]) {event.preventDefault(); changeMode(modes[event.key]);}
      else if (animationVideo) return; // Leave transport keys to the native video controls.
      else if (event.code === "Space" && mode === "animation" && !mappedSequence) {event.preventDefault(); togglePlayback();}
      else if (event.key === "ArrowLeft" || event.key === "ArrowRight") {event.preventDefault(); step(event.key === "ArrowLeft" ? -1 : 1, event.shiftKey);}
  };
  useEffect(() => {
    const key = (event: KeyboardEvent) => keydownRef.current(event);
    window.addEventListener("keydown", key); return () => window.removeEventListener("keydown", key);
  }, []);

  function beginPinPlacement(expected: Draft | undefined) {
    const token = ++placementTokenRef.current;
    const expectedKey = draftIdRef.current;
    const expectedJson = expected ? stableJson(expected.annotation) : null;
    setPlacementCommitting(true);
    return {
      current: () => placementTokenRef.current === token,
      canWrite: () => {
        if (placementTokenRef.current !== token || draftIdRef.current !== expectedKey) return false;
        if (!expectedKey) return true;
        const live = draftsRef.current.find(d => d.key === expectedKey);
        // The controller is busy *because* this placement is committing. Check
        // draft identity and competing operations, not the combined busy flag.
        return Boolean(live && live === expected && live.state === "browser-local" && !live.operation && !live.fallbackOperation
          && !spatialController.discard.discardLatch.current && stableJson(live.annotation) === expectedJson);
      },
      finish: () => { if (placementTokenRef.current === token) setPlacementCommitting(false); },
    };
  }

  async function handlePlacePin(placement: ProxyPinPlacement) {
    if (placementCommitting || !visible || (draft && spatialController.busy)) return;
    setFrameNotice("");
    if (!version || !activeMapping?.mapping_artifact_id) {
      setError("Pinned proxy mapping artefact identity is unavailable.");
      return;
    }
    const existing = draft && isSpatialDraft && draft.annotation.saved_revision === null ? draft : null;
    const commit = beginPinPlacement(draft);
    setPinMode(false);
    setUnmappedCapture(null);
    setError("");
    try {
      const png = await placement.capture.png;
      const displayedSha256 = await sha256Hex(png);
      if (!commit.canWrite()) return;
      const shotId = versionJobs.find(job => job.artifact_ids.includes(activeMapping.proxy_artifact_id))?.target.shot_id ?? null;
      const noteText = existing?.annotation.text ?? "";
      const hit: SpatialHit = {
        proxy_artifact_id: activeMapping.proxy_artifact_id,
        mapping_artifact_id: activeMapping.mapping_artifact_id,
        version_id: activeMapping.version_id,
        sample_frame: activeMapping.sample_frame,
        object_id: placement.node.object_id,
        instance_id: placement.node.instance_id,
        space: "blender_world_m",
        position: placement.position,
        normal: placement.normal,
        camera: placement.capture.camera,
      };
      const pinnedTarget: FrameTarget = {
        origin: "proxy_capture",
        artifact_id: `local-capture-${crypto.randomUUID()}`,
        displayed_sha256: displayedSha256,
        dimensions: placement.capture.dimensions,
        item_id: version.item_id,
        version_id: activeMapping.version_id,
        shot_id: shotId,
        render_job_id: null,
        source_frame: activeMapping.sample_frame,
        media_artifact_id: null,
      };
      if (!Number.isFinite(placement.pinUv[0]) || !Number.isFinite(placement.pinUv[1])) {
        throw new Error("Spatial pin projection is unavailable for this camera");
      }
      const clampedUv: [number, number] = [
        Math.min(1, Math.max(0, placement.pinUv[0])),
        Math.min(1, Math.max(0, placement.pinUv[1])),
      ];
      const markups: Markup[] = [{
        id: crypto.randomUUID(),
        kind: "pin",
        points: [clampedUv],
        width_px: 6,
        colour: "#ff5555",
        text: pinMarkupLabel(noteText, placement.node.instance_id),
      }];
      const annotation: AnnotationSnapshot = {
        annotation_id: existing?.annotation.annotation_id ?? crypto.randomUUID(),
        saved_revision: null,
        target: pinnedTarget,
        range: {start: activeMapping.sample_frame, end: activeMapping.sample_frame},
        camera: placement.capture.camera,
        markups,
        text: noteText,
        spatial_hits: [hit],
        spatial_status: "valid",
      };
      const next: Draft = {
        key: existing?.key ?? annotation.annotation_id,
        projectId,
        annotation,
        state: "browser-local",
        targetBlob: png,
        targetUploaded: false,
      };
      await saveDraftEdit(next);
      if (!commit.canWrite()) return;
      changeDraft(next);
      setDraftId(next.key);
      setEditing2D(false);
      setRestorePinCamera(null);
    } catch (e) {
      if (commit.current()) setError(String(e));
    } finally {
      commit.finish();
    }
  }

  function handlePinMiss(reason: "empty" | "unmapped", fallback?: UnmappedCapture) {
    if (reason === "empty") {
      setError("Clicked background outside proxy geometry. Click a mesh surface to place a 3D pin.");
      return;
    }
    setPinMode(false);
    setUnmappedCapture(fallback ?? null);
    setError("Clicked surface has no unique authored proxy mapping. Create a 2D snapshot note instead.");
  }

  async function startUnmappedSnapshotNote() {
    if (!unmappedCapture || !version || !activeMapping || placementCommitting || !visible) return;
    const captured = unmappedCapture;
    const commit = beginPinPlacement(draft);
    setUnmappedCapture(null);
    setError("");
    try {
      const png = await captured.png;
      const displayedSha256 = await sha256Hex(png);
      if (!commit.canWrite()) return;
      const shotId = versionJobs.find(job => job.artifact_ids.includes(activeMapping.proxy_artifact_id))?.target.shot_id ?? null;
      const pinnedTarget: FrameTarget = {
        origin: "proxy_capture",
        artifact_id: `local-capture-${crypto.randomUUID()}`,
        displayed_sha256: displayedSha256,
        dimensions: captured.dimensions,
        item_id: version.item_id,
        version_id: activeMapping.version_id,
        shot_id: shotId,
        render_job_id: null,
        source_frame: activeMapping.sample_frame,
        media_artifact_id: null,
      };
      const annotation: AnnotationSnapshot = {
        annotation_id: crypto.randomUUID(),
        saved_revision: null,
        target: pinnedTarget,
        range: {start: activeMapping.sample_frame, end: activeMapping.sample_frame},
        camera: captured.camera,
        markups: [{
          id: crypto.randomUUID(),
          kind: "pin",
          points: [[Math.min(1, Math.max(0, captured.clickUv[0])), Math.min(1, Math.max(0, captured.clickUv[1]))]],
          width_px: 6,
          colour: "#ff5555",
          text: "Snapshot note",
        }],
        text: "",
        spatial_hits: [],
        spatial_status: "unavailable",
      };
      const next: Draft = {
        key: annotation.annotation_id,
        projectId,
        annotation,
        state: "browser-local",
        targetBlob: png,
        targetUploaded: false,
      };
      await saveDraftEdit(next);
      if (!commit.canWrite()) return;
      changeDraft(next);
      setDraftId(next.key);
      setEditing2D(true);
    } catch (e) {
      if (commit.current()) setError(String(e));
    } finally {
      commit.finish();
    }
  }

  async function renderThisView() {
    if (!visible || captureLatch.current || !version || !captureStoreReady) return;
    captureLatch.current = true; setQueueingView(true); setError("");
    try {
      let pending = pendingCaptureRef.current;
      if (pending && pending.phase !== "upload") throw new Error("Resolve the retained Copilot request before dismissing this capture. It will not be queued again automatically.");
      if (!pending) {
        const capture = captureHandler.current;
        if (!capture || !activeMapping) throw new Error("The published inspection proxy is not ready to capture");
        // All source identities, camera, selected pairs and actual pixels freeze
        // before any await. The upload is not a request to render/generate.
        const frozen = capture({targetDimensions: resolveRenderTargetDimensions(renderPreset), opaqueBackdrop: true});
        const uploadId = crypto.randomUUID();
        const sampleFrame = activeMapping.sample_frame;
        const selection = structuredClone({...context, request_target: versionRequestTarget(version, version.kind), target: null, camera: frozen.camera, annotations: [], approved_findings: [], attachments: [], range: {start: sampleFrame, end: sampleFrame}});
        const shotId = versionJobs.find(job => job.artifact_ids.includes(activeMapping.proxy_artifact_id))?.target.shot_id ?? null;
        const png = await frozen.png;
        const sha256 = await sha256Hex(png);
        pending = {key: captureKey, uploadId, png, sha256, dimensions: frozen.dimensions, selection, sampleFrame, shotId, phase: "upload"};
        pendingCaptureRef.current = pending; setPendingCapture(pending);
      }
      await writeProxyCapture(pending.key, pending, pending.uploadId);
      const artifact = await api.call("uploadImage", {path: {project_id: projectId, upload_id: pending.uploadId}, body: pending.png, idempotencyKey: pending.uploadId});
      if (artifact.project_id !== projectId || artifact.state !== "ready" || artifact.kind !== "image" || artifact.media_type !== "image/png" || artifact.sha256 !== pending.sha256 || artifact.bytes !== pending.png.size || artifact.dimensions?.width !== pending.dimensions.width || artifact.dimensions.height !== pending.dimensions.height) throw new Error("Capture upload acknowledgement does not match the frozen PNG hash/dimensions");
      const selection: TurnSelection = {...pending.selection, request_target: versionRequestTarget(version, version.kind), target: {origin: "proxy_capture", artifact_id: artifact.artifact_id, displayed_sha256: pending.sha256, dimensions: pending.dimensions, item_id: pending.selection.item_id, version_id: pending.selection.version_id, source_frame: pending.sampleFrame, shot_id: pending.shotId, render_job_id: null, media_artifact_id: null}, attachments: [{artifact_id: artifact.artifact_id, role: "reference"}]};
      pending = {...pending, selection, phase: "handoff"};
      await writeProxyCapture(pending.key, pending, pending.uploadId);
      pendingCaptureRef.current = pending; setPendingCapture(pending);
      try {await onQueue("Render this view", structuredClone(selection));}
      catch (e) {
        pending = {...pending, phase: "uncertain"}; pendingCaptureRef.current = pending; setPendingCapture(pending);
        await writeProxyCapture(pending.key, pending, pending.uploadId);
        throw e;
      }
      await writeProxyCapture(pending.key, null, pending.uploadId);
      pendingCaptureRef.current = null; setPendingCapture(null);
    } catch (e) {setError(String(e));}
    finally {captureLatch.current = false; setQueueingView(false);}
  }

  async function annotate() {
    setPlaying(false);
    setPlayAll(false);
    setFrameNotice("");
    if (!visible || !target || !readyToCapture || mode === "3d_inspection") return;
    // The target comes from a decoded image or rVFC-confirmed animation presentation.
    await startDraft(target);
  }

  async function startDraft(pinned: FrameTarget) {
    setFrameNotice("");
    const annotation: AnnotationSnapshot = {annotation_id: crypto.randomUUID(), saved_revision: null,
      target: structuredClone(pinned), range, camera: pinned.render_job_id ? frameCamera(pinned,jobs) : pinned.origin === "sequence_render" ? null : structuredClone(targetCamera), markups: [], text: "", spatial_hits: [], spatial_status: "unavailable"};
    const next: Draft = {key: annotation.annotation_id, projectId, annotation, state: "browser-local"};
    try {await saveDraft(next); changeDraft(next); setEditing2D(false); setDraftId(next.key);} catch (e) {setError(String(e));}
  }

  function applyAnnotationView(annotation: AnnotationSnapshot) {
    const spatial = annotation.spatial_hits.length > 0;
    setStoppedAtTerminalGap(false);
    setSelectedJobId(annotation.target.render_job_id);
    setTarget(structuredClone(annotation.target));
    setMode(spatial ? "3d_inspection" : annotation.target.media_artifact_id ? "animation" : "keyframes");
    setRequestedFrame(annotation.target.sequence_frame ?? annotation.target.source_frame ?? 1);
    setTargetCamera(structuredClone(annotation.camera));
    setRange(structuredClone(annotation.range));
    choice.select(scope, annotation.spatial_hits.map(h => ({object_id: h.object_id, instance_id: h.instance_id})));
    setRestorePinCamera(spatial ? structuredClone(annotation.camera) : null);
    if (spatial && annotation.camera) setRestorePinNonce(n => n + 1);
  }

  async function restore(entry: AnnotationEntry) {
    invalidatePendingPlacement();
    setFrameNotice("");
    setSequenceJobId(null);
    setPlaying(false);
    setPlayAll(false);
    setPinMode(false);
    setUnmappedCapture(null);
    setEditing2D(false);
    setDrawer(null);
    const next = resolveAnnotationEntry(entry, drafts, projectId);
    if (onNavigate && next.annotation.target.version_id && next.annotation.target.item_id && version?.version_id !== next.annotation.target.version_id) {
      try {
        const targetVersion = (await allPages(cursor => api.call("listItemVersions", {path: {project_id: projectId, item_id: next.annotation.target.item_id!}, query: {cursor, limit: 100}}))).find(v => v.version_id === next.annotation.target.version_id);
        if (!targetVersion) throw new Error(`Version unavailable: ${next.annotation.target.version_id}`);
        await saveDraft(next);
        onNavigate(targetVersion, annotationContext(next.annotation, targetVersion.kind));
        return;
      } catch (e) {setError(String(e)); return;}
    }
    applyAnnotationView(next.annotation);
    changeDraft(next);
    setDraftId(next.key);
    try {await saveDraft(next);} catch (e) {setError(String(e)); return;}
    if (onNavigate && version && next.annotation.target.version_id === version.version_id) {
      onNavigate(version, annotationContext(next.annotation, version.kind));
    }
  }

  function closeDraft() {
    invalidatePendingPlacement();
    setPinMode(false);
    setUnmappedCapture(null);
    setEditing2D(false);
    setRestorePinCamera(null);
    setDraftId(null);
  }

  function discardActiveDraft(draftKey: string, mode: "delete_new" | "revert_edits", restored?: Draft) {
    invalidatePendingPlacement();
    setPinMode(false);
    setUnmappedCapture(null);
    if (mode === "delete_new") {
      setDrafts(previous => previous.filter(d => d.key !== draftKey));
      if (draftIdRef.current === draftKey) closeDraft();
      return;
    }
    // The discard transaction has already persisted the acknowledged baseline.
    if (!restored || restored.annotation.saved_revision === null) {
      setError("Saved annotation baseline is unavailable; reload annotations before discarding edits.");
      return;
    }
    setError("");
    setDrafts(previous => [...previous.filter(d => d.key !== draftKey && d.key !== restored.key), restored]);
    if (draftIdRef.current !== draftKey) return;
    applyAnnotationView(restored.annotation);
    setDraftId(restored.key);
  }

  const merged = useMemo(() => version ? mergeItemAnnotations({itemId: version.item_id, currentVersionId: version.version_id, drafts, saved, itemVersions}) : null,
    [version, drafts, saved, itemVersions]);

  if (inspectedArtifact) return <RetainedReview visible={surfaceVisible} inspectedArtifact={liveInspectedArtifact} {...{projectId, version, inspectedArtifactSummary, onClearArtifact}}/>;
  if (!version || !merged) return <ReviewEmpty mode={mode} onChange={changeMode}/>;
  if (clipReel && !draft) return <SequenceReelReview visible={visible} projectId={projectId} artifact={clipReel}/>;
  if (videoOnlyVersion && !draft) return <SequenceReelReview visible={visible} projectId={projectId} artifact={directVideo} heading="Published video"/>;
  const activePins: SpatialPinMarker[] = draft && isSpatialDraft
    ? draft.annotation.spatial_hits.map((hit, idx) => ({
      id: `${draft.key}-${idx}`,
      position: hit.position,
      instanceId: hit.instance_id,
      label: pinMarkupLabel(draft.annotation.text, hit.instance_id),
    }))
    : [];
  const effectiveRestoreCamera = draft && isSpatialDraft
    ? restorePinCamera
    : target?.version_id === activeMapping?.version_id && target?.source_frame === activeMapping?.sample_frame
      ? targetCamera
      : null;
  const frameOverride = frameRequest && frameRequest.proxyId === activeMapping?.proxy_artifact_id &&
    frameRequest.restore === effectiveRestoreCamera && frameRequest.restoreNonce === restorePinNonce;
  // Compatible with the current dock and the placement-aware dock on integration.
  const placementProps = {placementCommitting};

  return <section className="review-workspace" aria-label="Review workspace">
    {show2DEditor ? null : draft && isSpatialDraft ? (
      <SpatialPinHeader
        {...placementProps}
        draft={draft}
        pinMode={pinMode}
        proxyUnavailableReason={proxyUnavailableReason}
        controller={spatialController}
        onTogglePinMode={() => { if (!placementCommitting) setPinMode(p => !p); }}
        onRestoreView={() => {
          if (draft.annotation.camera) {
            setRestorePinCamera(structuredClone(draft.annotation.camera));
            setRestorePinNonce(n => n + 1);
          }
        }}
        onEdit2D={() => { invalidatePendingPlacement(); setPinMode(false); setUnmappedCapture(null); setEditing2D(true); }}
      />
    ) : (
      <nav className="review-bar" aria-label="Review mode"><ReviewModeSwitcher mode={mode} onChange={changeMode}/>
        <div className="toolbar-spacer"/><div className="toolbar-group review-command-actions">
          {assembly?.purpose === "final" && deliveryJob && deliveryManifest && <>
            <a className="toolbar-btn" title="Final encode · technical completion is not owner selection" href={mediaUrl(projectId,assembly.artifact_id)} download={`${version.version_id}.mp4`}><Download size={13}/>Download final video</a>
            <a className="toolbar-btn" title="Final encode · technical completion is not owner selection" href={mediaUrl(projectId,deliveryManifest.artifact_id)} download={`${version.version_id}-manifest.json`}><Download size={13}/>Download delivery manifest</a>
          </>}
          <button className="toolbar-btn" aria-pressed={drawer === "annotations"} onClick={() => setDrawer(drawer === "annotations" ? null : "annotations")}><Bookmark size={13}/>Annotations{merged.thisVersion.length > 0 && <span className="toolbar-count">{merged.thisVersion.length}</span>}</button>
          <button className="toolbar-btn" aria-pressed={drawer === "details"} onClick={() => setDrawer(drawer === "details" ? null : "details")}><Info size={13}/>Details</button>
          {mode === "3d_inspection" ? <>
            <button
              className="toolbar-btn"
              aria-pressed={pinMode}
              disabled={!visible || !proxyReady || !activeMapping?.mapping_artifact_id || queueingView || placementCommitting}
              onClick={() => { setUnmappedCapture(null); setPinMode(p => !p); }}
            >
              <MapPin size={14}/>Pin note
            </button>
            <div className="toolbar-group render-capture-group">
              <label className="toolbar-field">
                <span className="sr-only">Render output format</span>
                <select
                  aria-label="Render output format"
                  disabled={!visible || !activeMapping || !proxyReady || queueingView || !!pendingCapture}
                  value={pendingCapture ? "retained" : renderPreset}
                  onChange={e => setRenderPreset(e.target.value as RenderPresetId)}
                >
                  {pendingCapture && <option value="retained">{pendingCapture.dimensions.width} × {pendingCapture.dimensions.height} retained</option>}
                  {RENDER_PRESETS.map(preset => (
                    <option key={preset.id} value={preset.id}>{formatRenderPresetOption(preset.id, viewportPixels)}</option>
                  ))}
                </select>
              </label>
              <button className="toolbar-btn toolbar-btn-accent" disabled={!visible || (!pendingCapture && (!activeMapping || !proxyReady)) || !captureStoreReady || queueingView || (!!pendingCapture && pendingCapture.phase !== "upload")} onClick={() => void renderThisView()}><CameraIcon size={14}/>{pendingCapture?.phase === "upload" ? `Retry captured view upload (${pendingCapture.dimensions.width} × ${pendingCapture.dimensions.height})` : "Render this view"}</button>
            </div>
          </> : !mappedSequence && !animationVideo && <button className="toolbar-btn toolbar-btn-accent" aria-label="Annotate presented frame" disabled={!visible || !target || !readyToCapture} onClick={() => void annotate()}><PenLine size={14}/>Annotate</button>}
        </div>
      </nav>
    )}
    {!draft && drawer === "annotations" && <AnnotationsDrawer version={version} merged={merged} onClose={() => setDrawer(null)} onRestore={entry => void restore(entry)}/>}
    {!draft && drawer === "details" && <section className="review-drawer" aria-label="Pinned version details">
      <button className="toolbar-btn toolbar-icon-btn drawer-close" aria-label="Close review drawer" onClick={() => setDrawer(null)}><X size={14}/></button>
      <h2>Pinned version details</h2>
      <div className="review-version-identity"><code>Git {version.source_commit.slice(0, 10)}</code><code>{version.version_id}</code></div>
      <p>{version.name} · {version.artifact_ids.length} version artefacts</p>
      <div className="review-drawer-items"><strong>Published image artefacts</strong>{artifacts.filter(a => a.kind === "image").map(a => <span className="toolbar-chip" key={a.artifact_id}>{a.artifact_id}: {a.state} · {a.purpose}</span>)}</div>
    </section>}
    {!show2DEditor && (mode === "3d_inspection" || isSpatialDraft) && <InspectionObjects mapping={activeMapping} unavailableReason={proxyUnavailableReason} pinned={Boolean(pinnedHit)} sampleFrame={pinnedHit ? undefined : resolvedMapping?.sample_frame}
      loading={Boolean(pinnedHit && !activeMapping && !proxyUnavailableReason)} selected={selected} onSelect={pairs => choice.select(scope, pairs)} />}
    {draft && show2DEditor ? (
      <AnnotationEditor
        key={draft.key}
        api={api}
        draft={draft}
        versionKind={version?.kind}
        onChange={changeDraft}
        onQueue={onQueue}
        onContextPreparer={registerEditorPreparer}
        onReturnTo3D={isSpatialDraft && !proxyUnavailableReason ? () => setEditing2D(false) : undefined}
        spatialFallback={isSpatialDraft && proxyUnavailableReason ? {reason: proxyUnavailableReason, controller: spatialController} : undefined}
        onClose={closeDraft}
        onDiscard={discardActiveDraft}
        resolveDiscardBaseline={resolveDiscardBaseline}
      />
    ) : draft && isSpatialDraft && proxyUnavailableReason ? (
      <SpatialPinFallbackView draft={draft} reason={proxyUnavailableReason} controller={spatialController}/>
    ) : (mode === "3d_inspection" || (draft && isSpatialDraft)) ? (
      activeMapping ? (
        <MediaBoundary key={activeMapping.proxy_artifact_id} onError={message => setProxyLoadError({ proxyId: activeMapping.proxy_artifact_id, message })}>
          <Suspense fallback={<div className="review-proxy" role="status">Loading 3D inspection viewer…</div>}>
            <ProxyView
              visible={visible}
              url={mediaUrl(projectId, activeMapping.proxy_artifact_id)}
              mapping={activeMapping}
              pinMode={pinMode}
              pins={activePins}
              onSelect={pairs => choice.select(scope, pairs)}
              onCamera={setCamera}
              onCaptureReady={bindCapture}
              renderPreset={draft && isSpatialDraft ? "viewport" : renderPreset}
              onViewportPixels={setViewportPixels}
              onPlacePin={placement => void handlePlacePin(placement)}
              onPinMiss={handlePinMiss}
              restoreCamera={frameOverride ? null : effectiveRestoreCamera}
              restoreCameraNonce={restorePinNonce}
              frameNonce={frameRequest?.nonce}
              suppressFramingGate={Boolean(draft && isSpatialDraft)}
            />
          </Suspense>
        </MediaBoundary>
      ) : pinnedHit ? (
        <div className="viewer-empty">Loading pinned 3D proxy {pinnedHit.mapping_artifact_id}…</div>
      ) : (
        <div className="viewer-empty">Inspection proxy unavailable for {version.version_id}. {proxyUnavailableReason} Image-space review remains available.</div>
      )
    ) : mode === "animation" ? assembly && activeFrameMap ? <SequencePlayer visible={visible} key={assembly.artifact_id} projectId={projectId} artifact={assembly} mapping={activeFrameMap.map} requestedFrame={requestedFrame} onCapture={async (blob,frame,width,height) => {
          const mapIsCurrent = () => activeFrameMapRef.current?.id === activeFrameMap.id && !readinessRef.current.revoked.has(activeFrameMap.id)
            && (readinessRef.current.lastRevoked.get(activeFrameMap.id) ?? 0) <= activeFrameMap.startedSeq;
          if (!mapIsCurrent()) return;
          const upload_id=crypto.randomUUID();const capture=await api.call("uploadImage",{path:{project_id:projectId,upload_id},body:blob,idempotencyKey:upload_id});
          if (!mapIsCurrent()) return;
          const pinned:FrameTarget={origin:"sequence_render",artifact_id:capture.artifact_id,displayed_sha256:capture.sha256,dimensions:{width,height},item_id:version.item_id,version_id:version.version_id,shot_id:null,render_job_id:null,source_frame:null,media_artifact_id:assembly.artifact_id,sequence_version_id:version.version_id,sequence_frame:frame,frame_map_artifact_id:activeFrameMap.id};
          setTarget(pinned);setCaptureReady(true);await startDraft(pinned);
         }}/> : directVideo ? <ReviewVideo key={directVideo.artifact_id} visible={visible} url={mediaUrl(projectId, directVideo.artifact_id)} label={`Published video ${directVideo.artifact_id}`}/>
           : <ProgressivePlayer visible={visible} key={reviewJobId} projectId={projectId} version={version} frames={currentFrames} segments={currentSegments} availability={availability} expectedEndFrame={availability?.source_range.end ?? activeJob?.render_spec?.frames.end} jobTerminal={jobTerminal} requestedFrame={requestedFrame} seekNonce={seekNonce} nextPassSegment={nextPassSegment} playing={playing} onPlaying={setPlaying} onPresented={present} onUnpresented={clearPresentation} onPlaybackStopped={stopPlayAll} onEndedPass={advancePlayAll} completionMessage={playAll ? "Full animation playback complete" : "Playback complete"}/>
           : target && !targetUnavailable ? <div className="review-image"><DecodedReviewImage visible={visible} projectId={projectId} target={target} onReadiness={setDecodedImage} onFailure={imageFailure}/></div> : <div className="viewer-empty">{emptyImageMessage}</div>}
    {show2DEditor ? null : draft && isSpatialDraft ? (
      <SpatialPinDock {...placementProps} draft={draft} proxyUnavailableReason={proxyUnavailableReason} controller={spatialController} onClose={closeDraft} onDiscard={discardActiveDraft} resolveDiscardBaseline={resolveDiscardBaseline}/>
    ) : (
      <div className={`review-bar review-transport-bar${mode === "3d_inspection" ? "" : " review-playback-transport"}`} aria-label="Review transport">
        {mode === "3d_inspection" ? <>
          {activeMapping && <span className="toolbar-chip">Sample frame {activeMapping.sample_frame}</span>}
          <button className="toolbar-btn" disabled={!visible || !proxyReady || !activeMapping} onClick={() => {
            if (activeMapping) setFrameRequest(previous => ({nonce: (previous?.nonce ?? 0) + 1,
              proxyId: activeMapping.proxy_artifact_id, restore: effectiveRestoreCamera, restoreNonce: restorePinNonce}));
          }}>Frame model</button>
          {selected.length > 0 && <span className="toolbar-chip">{selected.length} object(s) selected</span>}
          <div className="toolbar-spacer"/>
          <span className="toolbar-meta">
            {pinMode ? "Pin note active · click mesh surface to place pin · drag to orbit" : "Static inspection proxy · orbit / click to select"}
          </span>
        </> : animationVideo ? <>
          <MediaMetadata artifact={animationVideo} audio={false} video={true}/>
          <div className="toolbar-spacer"/>
          <a className="toolbar-btn" href={mediaUrl(projectId, animationVideo.artifact_id)} download={animationVideo.artifact_id}><Download size={13}/>Download video</a>
        </> : <>
          <div className="toolbar-group">
            {mode === "animation" && !mappedSequence && <button className="toolbar-btn toolbar-icon-btn" aria-label={playing ? "Pause" : "Play"} title={playing ? "Pause (Space)" : "Play (Space)"} disabled={!visible} onClick={togglePlayback}>{playing ? <Pause size={14}/> : <Play size={14}/>}</button>}
            {mode === "animation" && !mappedSequence && animationPasses.length > 1 && (playing && playAll
              ? <button className="toolbar-btn toolbar-btn-accent" aria-label="Pause all" aria-pressed="true" title="Pause full animation playback" onClick={() => {setPlaying(false);setPlayAll(false);}}><Pause size={13}/>Pause all</button>
              : <button className="toolbar-btn" aria-label="Play all" aria-pressed="false" title="Play all scenes in order" disabled={!visible} onClick={startPlayAll}><Play size={13}/>Play all</button>)}
            <button className="toolbar-btn toolbar-icon-btn" aria-label="Previous frame" title="Previous frame (←)" disabled={mode === "keyframes" && !canStepKeyframe(-1)} onClick={() => step(-1)}><ChevronLeft size={15}/></button>
            <label className="toolbar-field"><span>Frame</span><input aria-label="Frame" type="number" min="1" value={frameInput}
              onPointerDown={() => { framePointerDown.current = true; }}
              onPointerUp={() => { framePointerDown.current = false; }}
              onPointerCancel={() => { framePointerDown.current = false; }}
              onPointerLeave={() => { framePointerDown.current = false; }}
              onBlur={e => {
                framePointerDown.current = false;
                if (frameInputEdited.current) commitFrameInput(e.currentTarget.value);
              }}
              onKeyDown={e => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  commitFrameInput(e.currentTarget.value);
                }
                else if (e.key === "ArrowUp" || e.key === "ArrowDown") {
                  e.preventDefault();
                  const ordinal = e.currentTarget.valueAsNumber;
                  commitFrameInput(String(Math.max(1, (Number.isFinite(ordinal) ? Math.trunc(ordinal) : activeFrameOrdinal) + (e.key === "ArrowUp" ? 1 : -1))));
                }
              }}
              onChange={e => {
                const {value} = e.currentTarget;
                frameInputEdited.current = true;
                setFrameInput(value);
                if (framePointerDown.current || document.activeElement !== e.currentTarget) commitFrameInput(value);
              }}/></label>
            <button className="toolbar-btn toolbar-icon-btn" aria-label="Next frame" title="Next frame (→)" disabled={mode === "keyframes" && !canStepKeyframe(1)} onClick={() => step(1)}><ChevronRight size={15}/></button>
          </div>
          {playAll && currentAnimIndex >= 0 && <span className="toolbar-chip">Scene {currentAnimIndex + 1} of {animationPasses.length}</span>}
          {passStatus && <span className="toolbar-chip" title={passStatus === "Only rendered frame" ? `Only frame ${readyFrames[0].source_frame} was rendered in this pass` : undefined}>{passStatus}</span>}
          {frameNotice && <span className="toolbar-chip review-frame-notice" role="status">{frameNotice}</span>}
          {!readyFrames.length && storyboardPanel && <span className="toolbar-chip" title={`${storyboardPanel.role} · ${storyboardPanel.composition}`}>{storyboardPanel.shot_id} · {storyboardPanel.frame_id} ({storyboardIndex + 1} of {storyboardTargets.length})</span>}
          {passJobs.length > 0 && <label className="toolbar-field"><span>Pass</span><select aria-label="Shot / render job" value={reviewJobId && passLabels.has(reviewJobId) ? reviewJobId : ""} onChange={e=>chooseJob(e.target.value)}>{(!reviewJobId || !passLabels.has(reviewJobId)) && <option value="" disabled>No associated job</option>}{passJobs.map(job=><option key={job.job_id} value={job.job_id}>{passLabels.get(job.job_id)}</option>)}</select></label>}
          <div className="toolbar-spacer"/>
          {target && <span className="toolbar-chip">{target.dimensions.width} × {target.dimensions.height} · {formatTargetOrigin(target.origin)} · {imageOrdinal == null ? "still" : `f${imageOrdinal}`}</span>}
          {activeJob?.render_spec && <span className="toolbar-meta">{activeJob.render_spec.engine} · {activeJob.render_spec.purpose} · {activeJob.render_spec.samples} spp</span>}
        </>}
      </div>
    )}
    {unmappedCapture && (
      <section className="review-status-banner" aria-label="Unmapped proxy surface fallback">
        <span>No unique authored object/instance identity matched that mesh.</span>
        <button className="toolbar-btn toolbar-btn-accent" onClick={() => void startUnmappedSnapshotNote()}>Create 2D snapshot note</button>
        <button className="toolbar-btn" onClick={() => setUnmappedCapture(null)}>Dismiss</button>
      </section>
    )}
    {pendingCapture && <section className="review-status-banner" aria-label="Retained inspection capture"><span>Capture {pendingCapture.uploadId} · {pendingCapture.dimensions.width} × {pendingCapture.dimensions.height} · {pendingCapture.phase}</span>{pendingCapture.phase !== "upload" && <><span>Inspect and resolve the retained request in Copilot. This capture is not automatically queued again.</span><button className="toolbar-btn" disabled={queueingView} onClick={async () => {try {await writeProxyCapture(pendingCapture.key, null, pendingCapture.uploadId); pendingCaptureRef.current = null; setPendingCapture(null);} catch (e) {setError(String(e));}}}>Dismiss capture after resolving Copilot request</button></>}</section>}
    {error && <div className="review-status-banner" role="status">{error}</div>}
  </section>;
}
