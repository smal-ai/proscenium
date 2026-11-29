import { lazy, Suspense } from "react";
import { createRoot } from "react-dom/client";
import { StudioApp } from "./app/StudioApp";
import { capturePairing, watchPairingHash } from "./app/Pairing";
import { StoryboardBrowser } from "./features/storyboards";
import { CriticPanel } from "./features/review/CriticPanel";
import { GripPanel } from "./features/grip/GripPanel";
import type { ReviewSurfaceProps } from "./api/studio";
import { Outliner } from "./features/outliner/Outliner";
import { CatalogueBrowser } from "./features/catalogue";
import { AssistantStatus } from "./features/chat";

const ReviewWorkspace = lazy(() => import("./features/review/ReviewWorkspace").then(module => ({ default: module.ReviewWorkspace })));
function LazyReview(props: ReviewSurfaceProps) {
  return <Suspense fallback={<div className="empty-panel" role="status">Loading Review workspace…</div>}><ReviewWorkspace {...props} /></Suspense>;
}

capturePairing(); // A deliberate full-page visit can replace an existing session.
watchPairingHash(); // Same-tab fragments never replace a stored owner session.
createRoot(document.getElementById("root")!).render(<StudioApp components={{
  assistantStatus: AssistantStatus, review: LazyReview, outliner: Outliner, catalogue: CatalogueBrowser,
  storyboards: StoryboardBrowser, critic: CriticPanel, grip: GripPanel,
}} />);
