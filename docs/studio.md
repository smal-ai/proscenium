# Studio guide

## Lexicon

| Term | Meaning |
| --- | --- |
| **Studio** | The complete desktop interface (`1920 × 1080` reference viewport). |
| **Studio header** | Top bar with **Projects**, workspace path, connection health, metadata refresh and configuration. |
| **Navigator** | Left panel containing **Shots** (storyboards), **Outliner** (published relationships) and **Assets** (catalogue and retained outputs). |
| **Review workspace** | Central panel containing review modes (**3D Inspection**, **Keyframes**, **Animation**), viewer and review controls. |
| **Viewport** | The active 3D, keyframe or animation viewing surface inside the Review workspace. |
| **Assistant panel** | Right panel with three tabs: **Copilot**, **Critic** and **Grip**. It also contains activity status, **Chat focus** and collapse controls. |
| **Conversation** | Scrollable Copilot log of requests, replies, tool/specialist activity, output cards and owner decisions. |
| **Composer** | Target and context picker, message input, attachments, split **Queue/Steer** Send button, **Stop**, and a row with **Jobs**, **Agents** and Copilot status. |
| **Splitter** | Keyboard-accessible draggable divider used to resize Navigator and Assistant panels. |
| **Review selection** | The published version, frame, camera and objects currently inspected in the Review workspace. |
| **Request target** | What the next Copilot message asks to create, discuss or revise. |
| **References** | Supporting published versions, images, annotations and approved VLM findings attached to a request. |

## Layouts and navigation

Open **Services & models** (labelled with the active authoring profile in the header)
to inspect bounded live provider status and workstation bridge configuration. Use
**New profile** or **Edit** to set Copilot lead and worker models, then select the
profile for this project. **Use for this project** selects a newly saved profile.
The generation-attempt limit is editable even before an explicit profile selection.
Changes affect future requests, not settings frozen into existing work. Refreshing
status does not start services or consume generation attempts.
In **Services & models → Authoring profiles**, set the optional **Grip model** to
override the profile's **Lead model** for Grip. Leave it blank to use **Lead model**.

- **Split view:** Navigator, Review workspace and Assistant panel shown side by side.
- **Chat focus:** Assistant expands across the Review workspace's area while hiding Review. Navigator remains independently collapsible and resizable. Selecting any catalogue item, version, storyboard shot or retained output automatically restores **Split view** so the chosen media opens immediately in the Review workspace.
- **Collapse and resize:** Both Navigator and Assistant collapse into narrow icon rails and remember their Split-view widths per project. Drag a **Splitter** or focus it and use `ArrowLeft` / `ArrowRight` (`Shift` for larger steps).
- **Hidden Review safety:** Entering Chat focus preserves the selected version, camera, frame and unsaved annotation drafts while pausing playback, disabling hidden Review shortcuts and suspending 3D render loops until restored.
- **Review controls:** A unified command toolbar groups the mode switcher, annotation/details drawers and contextual actions above the viewport. The compact transport toolbar keeps frame stepping, pass selection and media metadata below it. An open annotation draft replaces both bars with drawing tools and a feedback dock. Outside text fields and annotation drafts, use `1`–`3` for **3D Inspection**, **Keyframes** and **Animation**, `Space` for progressive animation playback, and `←` / `→` to step frames (`Shift` to step passes).
- **New projects:** Once project hydration completes, a newly created or empty project opens in **Chat focus** with Navigator collapsed so the Composer has room. Existing projects restore their saved layout or Split view.
- **First open of an existing storyboard project:** In a browser without a saved layout or viewed version, Studio opens in **Split view** with **Shots** selected and the first ready panel in **Keyframes**. It uses the owner's selected storyboard version when available, otherwise the current version. Any interaction during loading takes precedence.

## Starting work: assets, scenes or storyboards

Each project maintains one persistent Conversation. Storyboard-first is optional:

- **Optional starter actions:** Empty projects offer **Plan a storyboard**, **Create an asset** and **Build a scene**, or you can type any prompt directly. Starter buttons prepare a target and draft without sending a request or overwriting existing draft text.
- **Develop a storyboard together:** In the Composer, try “Pitch a complete timed storyboard for this brief, then refine it with me one shot at a time.” Copilot presents the whole board in Conversation first. Start with the opening shot or name another, then revise it until you want to move on. For a published board, use **Target → Existing…** to pin the version and shot. Discussing a pitch does not publish it or generate panels.
- **Define hero assets from a storyboard:** Ask Copilot for a complete hero-asset shortlist in Conversation, then refine one asset at a time. Explicitly ask for concept generation when ready. Copilot can use ready shot panels or attached sketches as references for a standalone asset concept without overwriting storyboard frames.
- **Asset-first workflow:** Use **New asset** at the top of **Navigator → Assets** (or target a new asset in the Composer) to author, import or generate standalone assets without creating a storyboard first.
- **Version history:** Assets starts with version histories collapsed. Expand an item to inspect its versions without changing the owner selection. Only one item or version `⋯` disclosure stays open at a time. Press `Escape` to close it and return focus to its button. **Check selection status** appears only when a selection change needs reconciliation.
- **Pinned reuse:** Publishing a new asset version never silently updates existing scenes or storyboards. Dependent items adopt newer versions only through an explicit revision.
- **Asset tags:** `character`, `motion` and `wardrobe` are optional searchable tags on assets, not item kinds or proof of compatibility.

## Exploring published relationships

- **Shots** shows the selected published board's shots and panels. A shot can list
  exact **Planned assets** from `planned_assets`. The optional field records shot
  intent, not scene binding, included source files or evidence of on-screen use.
  An omitted field means unrecorded, while an empty list declares no shot-local
  pins. Board-wide asset dependencies remain separate.
  Selecting a published version, shot or panel there updates Review and the
  Composer's **Current view** target. Opening the tab alone does not navigate.
  Use **Open storyboard in Review** to target the whole board already shown in Shots.
- **Outliner** is read-only. Choose an exact published version, then switch between
  **Uses** and **Used by**. Expand one node at a time to read its direct relationships.
  **Used by** defaults to **Latest per item** (`latest_per_item`): it prefers the
  current version if it uses the pin, otherwise showing the newest matching
  historical version. Choose **All versions** for the full history. **Uses** always
  shows the exact pinned inputs.
  **Structure** shows local occurrences such as shots and panels. **Inputs & bindings**
  distinguishes planned assets, declared dependencies, scene bindings and verified
  source inclusions. **Origins / Derivatives** shows provenance between versions.
  Follow pagination for more direct relationships. Partial coverage is not proof
  that nothing uses the version. Use **Refresh relationships** after a stale page
  or to check coverage again.
- Expanding or collapsing branches leaves Review, the Composer and drafts alone.
  Choosing an exact published version, **Focus in Outliner** and **Back** update
  Review and the Composer's **Current view** target without leaving the Outliner.
  Selecting a different version or storyboard shot outside Outliner starts a new
  traversal from that target.
  Use **Open version**, **Open shot in Shots**, **Inspect panel** or **Inspect artefact**
  for deliberate navigation to the exact recorded target. These controls do not
  publish, re-pin dependencies, rewrite Composer drafts or confer owner approval.

## Reviewing published versions

- **3D Inspection navigation:** Drag to orbit, right-drag to pan and use the wheel to zoom. Use **Shift+wheel** or **W/S** to move forwards and backwards without changing the orbit distance, **A/D** to move sideways, and **Q/E** to move down or up. Hold **Shift** with a movement key for faster travel. Double-click a surface outside pin mode to centre the orbit on that point. **Frame model** restores the fitted view.
- **3D Inspection → Objects at frame N** lists the persistent object and instance
  pairs for the active verified proxy map only. Select an object or hold **Ctrl**
  / **Cmd** to toggle multiple objects. This selects object context, not a spatial
  hit. If the historical map is unavailable, the list reports that state rather
  than substituting another sample or accepting a hit against it.

- **Version status:** The Review header shows **Viewing vX · vY available** when there is a newer publication. Use **View vY** to switch. Unsaved drafts stay on their original version. Dismiss **Draft kept on vX** without changing the draft.
- **3D Inspection:** **Render output format** offers **16:9 · 1920 × 1080**, **16:10 · 1920 × 1200** and **Match viewport**. Fixed formats show a live safe frame inside the canvas, including when inspecting through a restored render camera. Spatial pin placement and editing hide the guide. **Render this view** captures the framed composition at the selected camera aspect, or uses the full viewport at its native pixel size for **Match viewport**. If upload fails, **Retry captured view upload** uses the same capture, camera and retained dimensions rather than taking a new image.
- **Keyframes:** Arrows step between rendered frames in the selected pass, including over gaps. A pass with one rendered frame disables both arrows. If you enter an unavailable frame, the transport explains why and keeps the frame number in sync with the image shown.
- **Pass order:** **Pass** lists numbered shots or scenes with their frame ranges and render purposes. The published preview order takes precedence. Unlisted passes follow by frame range, then by natural shot or scene name. Proxy jobs stay out of the list. Changes made with `set_preview_order` refresh the list without reopening the version.
- **Animation:** **Play** plays the active pass. **Play all** starts at the first animation pass in the list and advances through the remaining passes in order. Playback does not skip a missing scene or substitute another frame for annotation. Press `Space` to pause or resume the current run.
- **Annotations:** The drawer starts on **This version**. Switch to **All versions of this item** to see historical notes. Opening a historical note takes you to its original version.
- **Annotation actions:** The 2D editor and 3D pin dock group **Keep draft & close**, **Discard draft** or **Discard edits**, **Save annotation** and **Queue feedback** at the bottom. **Keep draft & close** retains local edits on this browser. **Discard draft** immediately removes an untouched 2D draft and asks for confirmation before removing notes, marks or pins. **Discard edits** keeps the editor open and atomically restores the acknowledged server revision, including its text, markup and pinned view or camera. If the saved revision is unavailable, the draft remains open. Discard never deletes an in-flight save or an operation pending retry, including one started in another tab.

## Request targeting and references

The **Target** bar above the draft opens the picker in place of the text box. It separates what you are viewing from what you want Copilot to change. Queue or Steer can still send a valid draft from the picker. Close it with **X**, `Escape` or the Target bar to return to editing.

- **Current view:** Pins the inspected asset, scene, storyboard version or storyboard shot at submission time. An inspected sequence or Unity result is attached as a viewed version (`request_target: null`), not as an item or shot target. With nothing selected, the target is **Project**. Subsequent browsing never changes an admitted request.
- **Project:** General project discussion, research or cross-item planning.
- **Existing…:** Choose a published asset, scene or storyboard and pin an exact version, including older versions. Sending is disabled until you choose an item or switch target mode, even if you close the picker. For a storyboard, choose the entire version or a specific shot. Later publications do not move the pin.
- **New…:** Choose **Asset**, **Scene** or **Storyboard** and optionally name it. This records creation intent without inventing a published version ID.

Open **References** inside the picker to add published versions without changing the primary target. You can also include the current Review version when one is open. Use the Composer's attachment control to upload supporting images, then use **Attached images** in the picker to preview, change the role of or remove an upload. The Target bar counts distinct references and extra context, with uploads in progress counted separately. **Current view** shows any Review images and a compact summary of selected objects, annotations, approved findings, camera and frame range. Explicit targets do not capture hidden Review drafts or viewport images.

## Composer controls, counters and history

**Enter** submits Queue or Steer prompts and question or review forms. **Shift+Enter** inserts a newline in multiline fields.

- **Split Send button:** Click the main button to submit using the active mode (**Queue** or **Steer**). Use the chevron menu to switch modes without sending.
- **Guarded Steer:** Steer is enabled only when eligible work is actively running or awaiting input with execution unfenced. If work finishes or pauses, your Steer selection and draft are preserved with an explicit **Switch to Queue** action.
- **Prompt history:** Press `ArrowUp` in an empty Composer (or with the caret at index `0`) to recall earlier project prompts, and `ArrowDown` to move forward back to your unsent draft. Recalling history restores text only, keeping your current target, mode and attachments intact.
- **Panel links:** **Jobs** and **Agents** sit beneath the text box. Either replaces the text box or switches directly from the Target picker. Returning to the draft restores your selection and focus.
  - **Jobs:** The badge counts unfinished jobs. A `?` marks last known counts or an uncertain outcome. Failed jobs from the current turn and uncertain jobs appear first under **Needs attention**. **Finished (N)** contains only succeeded and cancelled jobs from the current turn and is collapsed by default. Settled jobs leave the panel when the turn ends, while unfinished jobs remain visible regardless of turn. Open **Details** for exact IDs, provider information and, where offered, cancellation of that independent job only.
  - **Agents:** Counts all native specialists invoked in the current turn, highlights running or uncertain activity and clears on idle. The panel shows each specialist's task label, state, freshness and model without counting wrapper `task` calls.

## Live output, failures and retained media

- **Live following:** Conversation follows new requests, streamed replies and tool updates automatically, pauses when you scroll up and offers **Jump to latest**. Empty tool-only assistant turns and `usage.recorded` telemetry events do not render inline rows in Conversation.
- **Project links in replies:** Copilot and specialist replies turn exact, known project IDs into named links. Hover to see the raw ID. Published items and versions open in **Review**, ready media opens for inspection, and VLM reviews open in **Critic**. Job IDs, non-media artefacts and IDs in fenced code blocks remain unlinked.
- **Copilot status:** On the right of the Composer row opposite **Jobs** and **Agents**, or in the Critic footer and at the bottom of the collapsed right rail. It displays **Sending…**, **Working…** (with live active tool, specialist or running-job step detail), **Needs your input**, **Paused**, **Stopping…**, **Needs recovery** or **Ready**, and marks disconnected states as reconnecting rather than assuming idle.
- **Actionable diagnostics:** Failed and uncertain tool calls expand their sanitised reason immediately while keeping technical IDs collapsed. Automatic policy rejections, owner declines, host holds, non-zero shell exit codes and structured schema/publication errors are distinguished explicitly.
- **Retained outputs vs publication:** Registered images remain viewable and downloadable through authenticated artefact cards in Conversation and **Navigator → Assets → Retained outputs** even when catalogue publication fails (**Finished · publication blocked**). Clicking a retained image opens it directly in the Review workspace without fabricating a catalogue version, and selecting a published storyboard displays its ready `ShotPlan` panels in **Keyframes** mode. Standalone concept images are never labelled as 3D meshes.

## Stopping, holding and explicit Resume

- **Pending owner Decisions:** Decision cards stay anchored above the Composer alongside **Resume Copilot**, independently of Conversation scrolling. Commands are readable, with original payloads and fingerprints available under **Technical details & fingerprint**. The recovery area scrolls when needed to keep the Composer visible.
- **Queue holds:** When execution is genuinely fenced, paused or awaiting reconciliation (never during ordinary active execution), the Composer shows the hold reason before submission. Held Queue requests can be cancelled individually with **Cancel held request**.
- **Idle restart or project switch:** An eligible idle restart or activation hold shows **Ready**, without a Queue hold notice. Submitting a new **Queue** prompt releases it when no requests were already held. Explicit holds pair the Queue notice with **Resume Copilot**.
- **Conversation history:** Long conversations load the newest events first. Earlier history fills in without moving the reading position when you have scrolled up.
- **Stop vs Resume:** **Stop** cancels Copilot work through verified native barriers without stopping independent external jobs. **Resume Copilot** appears above the Composer when work or held requests require explicit recovery or queue release. It does not appear during ordinary Queue submission or while requests wait their turn behind active work. Choose a mode, then click **Resume**:
  - **Reconcile only:** Inspects native state and settles proven barriers without sending a prompt.
  - **Continue original work:** Resumes the selected work with its latest acknowledged request context and original generation budget.
  - **Release held queue:** Unfences an idle project so held Queue requests can dispatch.

## Visual Critic inbox and chat-aligned review

- **Realtime Critic badge:** The **Critic** tab header counts reviews currently awaiting human attention (once per review, regardless of finding count). Routine agent self-checks stay out of **Pending** unless escalated with an explicit question; owner-requested critiques count while processing and while unreviewed findings remain, clearing automatically on zero-defect completion or when you click **Done without changes**.
- **Pending / All inbox:** Defaults to **Pending**, listing compact review cards newest-first with only the **review name** and **24-hour SAST date/time** (`Date unavailable` when unrecorded).
- **Critique conversation & anchored actions:** Selecting a card displays the original criteria, any lead escalation question, and atomic **Critic** finding entries with clickable target images and expandable evidence, above an anchored Composer that submits selected revisions against the reviewed target/version via **Queue** or **Steer**.

## Grip workstation operator

- **Grip** is the third Assistant tab: **Copilot | Critic | Grip**. It works even
  with no active project. Switching projects preserves its machine-scoped session,
  journal and pending decisions, as well as the unsent Grip draft in this browser.
- Grip shows Markdown replies and groups consecutive routine tool activity. Its
  controls are **Queue**, **Stop** and **Fresh session**, with no Target, Jobs,
  Agents, image uploads or Steer. **Queue** submits a request when Grip is idle and
  not fenced. **Fresh session** is blocked while work is pending, running or stopping.
  Once interrupted work has settled, the fence alert offers **Clear fence & start
  fresh session**. Confirm to start a new conversation without deleting history,
  undoing prior workstation effects or replaying work.
- The Grip tab badge counts pending decisions even when another tab is selected.
  `DecisionCard`s appear above the input:
  - `permission`: **Approve once** (`approve_once`) allows only the displayed
    invocation, or choose **Decline** (`decline`). The card shows the proposed
    command or diff and affected resources.
  - `user_input`: **Send answer** (`answer` with non-empty text) or **Decline**
    (`decline`). Answers cannot be whitespace-only or contain credentials.

See the [operator guide](operator.md#grip-workstation-operations) for what Grip
can and cannot do.

## Audio and soundtracks

With Stable Audio configured, Copilot can generate music or sound effects through
`prepare_audio_generation` and `submit_generation`. Use the inline Chat controls to
listen, **Inspect audio** to see the retained track and its metadata in Review, or
find the track in the Navigator under **Retained media**.

A published `SequenceMap` with `silent: false` uses ready `audio_tracks` to assemble
a soundtrack. Tracks can be delayed, trimmed, balanced and faded. Assembly mixes the
tracks to stereo AAC at 44.1 kHz alongside the mapped H.264 frames. Press Play in
Review to hear the soundtrack. Existing `silent: true` sequences still export without audio.

Retained audio accepts FLAC, PCM WAV, MP3, and Ogg with Vorbis, Opus or FLAC.
Registration requires FFmpeg and FFprobe to verify and measure the decoded audio.
Offline project import currently accepts only silent sequences.

## Generated video and storyboard proof reels

With MiniMax H3 configured, Copilot can generate short scenes with native stereo
audio. Request a video pass explicitly after selecting storyboard panels. Use
FL2VA to guide motion between panels or Ref2VA to hold characters and locations
consistent across shots. Discussing a storyboard pitch does not generate video.

Play a ready MP4 directly in its Chat card. **Inspect video** opens the retained
clip in Review with its dimensions, frame rate, duration and audio channels.
Download it from either surface, or find it in **Navigator → Assets → Retained
media**. Render-pass streams stay out of Chat cards.

To make a proof reel, ask Copilot to publish a clip-only `SequenceMap` from the
chosen clips and assemble it. `preserve_clip_audio: true` keeps the native shot
audio and can mix an optional underscore. `silent: true` exports without sound.
Open the assembled sequence version in Review to play or download the reel.
This checks pacing, motion and sound before Blender or Unity production. It is
not a frame-mapped production render.
