/** Integration-owned component seams. All business records come from generated contracts. */
import type { ComponentType } from "react";
import type { GripData } from "../features/grip/useGripData";
import type { GripCommands } from "../features/grip/useGripCommands";
import type { ApiClient } from "./client";
import type { Artifact, ContextSnapshot, Decision, Event, ItemRecord, JobRecord, ProjectSnapshot, RequestRecord, RequestTarget, RetainedArtifactSummary, ReviewTicket, VersionRecord } from "./generated/contracts";

export interface ComposerSeedIntent {
  nonce: string;
  target: RequestTarget;
  templateText?: string;
  focusChat?: boolean;
}

export interface AssistantStatusProps {
  jobs?: JobRecord[];
  snapshot: ProjectSnapshot | null;
  requests: RequestRecord[];
  events: Event[];
  connection: string;
  hydrated?: boolean;
  submitting?: boolean;
  autoReleasingRequestId?: string | null;
  stopping?: boolean;
  compact?: boolean;
}

export type TurnSelection = Omit<ContextSnapshot, "schema_version" | "context_id" | "project_id" | "captured_at">;
export type ContextPreparer = () => Promise<TurnSelection>;

export const emptySelection = (): TurnSelection => ({
  item_id: null,
  version_id: null,
  view_mode: "none",
  target: null,
  camera: null,
  range: null,
  selected_objects: [],
  attachments: [],
  annotations: [],
  approved_findings: [],
});

export interface ReviewSurfaceProps {
  inspectedArtifact?: Artifact | null;
  inspectedArtifactSummary?: RetainedArtifactSummary | null;
  onClearArtifact?: () => void;
  visible?: boolean;
  api: ApiClient;
  projectId: string;
  version: VersionRecord | null;
  jobs: JobRecord[];
  items?: ItemRecord[];
  retainedArtifacts?: RetainedArtifactSummary[];
  refreshRevision: number;
  annotationRevision?: number;
  selection?: TurnSelection;
  // An explicit board/shot selection without media must not auto-select another panel.
  storyboardNavigationRevision?: number;
  onBeginNavigation?: () => number;
  onContextChange: (selection: TurnSelection) => void;
  onContextPreparer?: (prepare: ContextPreparer | null) => void;
  onNavigate?: (version: VersionRecord, selection: TurnSelection) => void;
  onQueue: (text: string, selection: TurnSelection) => void | Promise<void>;
}

export interface CatalogueSurfaceProps {
  visible?: boolean;
  retainedArtifacts?: RetainedArtifactSummary[];
  onCreateAsset?: () => void;
  onInspectArtifact?: (artifact: Artifact) => void;
  api: ApiClient;
  projectId: string;
  items: ItemRecord[];
  selectedVersionId: string | null;
  refreshRevision: number;
  onSelect: (version: VersionRecord) => void;
}

export interface StoryboardSurfaceProps extends ReviewSurfaceProps {
  externalTarget?: { versionId: string; shotId: string; nonce: string };
}

export interface ReviewNavigationProps {
  reviewNavigationEpoch?: number;
  onBeginNavigation?: () => number;
  isCurrentReviewNavigation?: (epoch: number) => boolean;
}

export interface OutlinerSurfaceProps extends ReviewNavigationProps {
  api: ApiClient;
  projectId: string;
  version: VersionRecord | null;
  viewedShotId?: string | null;
  items: ItemRecord[];
  retainedArtifacts: RetainedArtifactSummary[];
  retainedArtifactReadOrder: number;
  selectionRevision: number;
  hydrated: boolean;
  visible: boolean;
  topologyRevision: number;
  connection: string;
  onOpenVersion: (version: VersionRecord) => void;
  onOpenShot: (version: VersionRecord, shotId: string) => void;
  onSelectShot?: (board: VersionRecord, shotId: string) => void;
  onInspectArtifact: (artifact: Artifact) => void;
}

export interface CriticSurfaceProps {
  api: ApiClient;
  projectId: string;
  selection: TurnSelection;
  refreshRevision: number;
  reviews?: ReviewTicket[];
  externalTarget?: { reviewId: string; nonce: string };
  items?: ItemRecord[];
  retainedArtifacts?: RetainedArtifactSummary[];
  pendingDecisions?: Decision[];
  onInspectArtifact?: (artifact: Artifact) => void;
  onRefresh?: () => Promise<void>;
  onQueue: (text: string, selection: TurnSelection) => void | Promise<void>;
  onSteer?: (text: string, selection: TurnSelection) => void | Promise<void>;
}

export interface GripSurfaceProps {
  api: ApiClient;
  visible: boolean;
  data: GripData;
  commands: GripCommands;
}

export interface StudioComponents {
  grip?: ComponentType<GripSurfaceProps>;
  assistantStatus?: ComponentType<AssistantStatusProps>;
  review?: ComponentType<ReviewSurfaceProps>;
  outliner?: ComponentType<OutlinerSurfaceProps>;
  catalogue?: ComponentType<CatalogueSurfaceProps>;
  storyboards?: ComponentType<StoryboardSurfaceProps>;
  critic?: ComponentType<CriticSurfaceProps>;
}
