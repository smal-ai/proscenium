---
name: image-generation
description: Generate or correct project concept images with the configured, budgeted local ComfyUI adapter, including explicit FLUX.2 Klein reference conditioning.
---

# Project image generation

- Work only in the active project and current human task. Use its host-assigned
  generation-task identity. Steer, delegation and Resume retain that task's allowance.
- Call `get_project_capabilities` first. Honour host `request_target`, pinned
  `reference_versions` and `execution_scope`. `planning_only` forbids inference,
  preview rendering and scene execution.
- For one standalone concept without a published source, use `prepare_image_generation`
  to resolve the creation intent or original generation-task target. Do not invent a fake source item or a new target ID
  for every correction. Other empty-settings targets must be existing real item IDs or
  explicitly pre-bound targets.
- For multiple storyboard frames, publish the storyboard first and use
  `settings.target_slot` with the normative SelectionSlot: `storyboard_frame` names its
  exact storyboard VersionRef, shot and frame IDs. An `assembly_shot` names its exact
  sequence VersionRef and entry ID. An `item` slot names a real project item.
  With a slot, `target_id` is only a caller alias. The host resolves the actual budget key.
  Renaming aliases or publishing a later version does not reset that frame/entry's budget.
  For multiple standalone hero assets, publish each asset first and use its own
  `item` slot. See the `hero-assets` skill.
- Discover relevant project references and identify composition, style and identity roles.
  Inspect the actual bytes. Do not copy a previous project's treatment or ask for approval
  of routine creative progression. Missing essential input is reported explicitly.
- Call `prepare_image_generation` with a stable `operation_id`, prompt, decimal
  seed and optional reference artefact IDs/target slot. Omit `project_id` and
  `generation_task_id`: the host binds them automatically. Omit width, height and
  steps to use capability `default_dimensions`/`default_steps`, unless the user
  requested valid multiple-of-16 dimensions within `max_pixels`.
  It registers exact prompt/workflow artefacts locally without consuming an attempt.
  Replay the same input/ID after acknowledgement loss. It returns the exact `submit_request`.
- Use the **host-selected, frozen image family**. The default `comfy-image-1` remains the
  FLUX.2 Klein path. When conditioning, pass 1–4 distinct `reference_artifact_ids`
  in deliberate order. The host chains `ReferenceLatent` in exact list order on
  both positive and negative conditioning. `reference_artifact_ids[0]` is `image 1`,
  `reference_artifact_ids[1]` is `image 2`, and so on. Name each image's role in the prompt.
- For an explicitly configured `comfy-sd-turbo-img2img-1` or
  `comfy-sd-turbo-img2img-fp16-1` provider, use the exact host preparation tool's pinned
  SD-Turbo profile instead. Both require one actual 512×512 reference, no implicit
  resize, the pinned checkpoint for that profile, four
  SDTurboScheduler steps at denoise 0.5 and cfg 1. LoadImage feeds VAEEncode and the sampler's
  `latent_image` while CLIPTextEncode supplies prompt conditioning. This is **img2img**,
  not FLUX ReferenceLatent. Include the actual image in `input_artifact_ids`.
- A filename in prose is never image conditioning. The host chooses the profile through
  private `provider_options.image_profiles`, not tool JSON. Do not change the family,
  checkpoint or graph of a previously admitted job, including the retained Klein job.
- Submit the returned `submit_request` through native `submit_generation`. Do not POST inference
  directly or try `retry_job` to bypass the ledger. `settings` may contain only the target
  slot above. The exact graph is the execution specification, not opaque settings.
  Image-to-3D is a separate configured capability and is not invoked by these image profiles.
- The host preflights actual node schemas/model choices, checks queues/memory and obtains
  its shared GPU claim. Busy/unavailable means waiting or an actionable failure. Never
  start/stop services, unload models, clear a global queue or substitute another endpoint.
- Retain the admitted job identity. A timeout does not authorise another inference.
  Wait with `get_job(job_id=..., wait_seconds=15)` (bounded `0..30`), not rapid
  polling. Reconcile the existing prompt and verified immutable outputs. A genuinely
  new correction is a new GenerationSubmit under the same canonical task/target allowance.
- Inspect with `get_artifact(artifact_id=..., include_image=true)`. Never copy
  `.proscenium/artefacts/.../content` just to call `view`.
  Distinguish technical execution, agent assessment and
  owner selection. Do not replace source authoring or owner selection automatically.
- A VLM review is a separate explicit `request_vlm_review` call (include a short `title`,
  concise visual `criteria` without policy boilerplate, and pass any registered `reference`
  or `start` comparison frame alongside the candidate in `targets`) when a `configured` or
  `ready` VLM provider is reported by capabilities. Call `get_vlm_review(review_id=..., wait_seconds=15)`
  to inspect your current work's validated findings for bounded self-correction within the
  remaining task budget, or call `escalate_vlm_review` with a clear question when you need
  owner judgement in **Critic**. Only owner-approved findings in host context carry owner
  instruction or selection authority.
- Report exact job/output identities and limitations. Missing telemetry is unknown, not zero.
- Publish a standalone `asset` without requiring a storyboard. Validate publications
  with `validate_authored_document` before `checkpoint_sources`/`publish_outputs`.
  Use `checkpoint_sources(entry_path=...)` with dependencies/`required_runtime`
  when needed (omit `retained_files`; registered image artefacts belong in
  `PublishedItem.artifact_ids`, never in `retained_files`), then pass its receipt's
  `source_closure` directly to `publish_outputs`.
  Never script source-closure sorting or SHA-256 digests.
  Dependent scenes/storyboards retain exact version pins until explicit adoption.
  Never silently replace requested inference with SVG/vector drawings or use relative
  workspace viewer links as browser URLs. Report retained artefact identities.

## FLUX.2 prompting craft (`comfy-image-1`)

The four-step distilled Klein 4B recipe sends your exact prompt to the `qwen_3_4b`
CLIP encoder without prompt upsampling. See [BFL's prompting reference](https://docs.bfl.ml/guides/prompting_unified_reference).

- **Subject first.** Write natural prose, not comma-separated keyword lists. Lead
  with subject and action, then describe style, setting, light, mood and camera.
  Aim for 30–80 words per frame (10–30 for rough exploration). For a consistent
  series, end prose prompts with `Style: [style]. Mood: [mood].`
- **Positive phrasing only.** `ConditioningZeroOut` zeroes negative text conditioning,
  so there is no negative prompt. Instead of “no blur”, “no text” or “no people”,
  write “sharp focus throughout”, “clean empty backdrop” or “an empty street”.
- **Camera, light and composition.** Pick details that serve the shot:
  - Lens: 24mm wide, 35mm documentary, 50mm neutral, 85mm portrait, 135mm+ telephoto,
    macro or anamorphic. Aperture: f/1.4–f/2.8 for shallow depth of field, f/8–f/16 for deep focus.
  - Light: name the source, direction and softness. Try golden hour, blue hour,
    overcast, Rembrandt, rim light or backlighting, practical lighting or a softbox key.
    Specify diffused or harsh direct light, e.g. “a softbox key light from upper left”.
  - Composition: rule of thirds, leading lines, foreground/background layers,
    low, high or Dutch angle, symmetry or negative space.
- **Hex colours on named objects.** Write “walls in hex #C4725A” or “coat in deep
  teal hex #1B6B6F”. Never leave a hex colour unassigned.
- **Fixed seed, one change.** For VLM corrections or a frame series, keep the decimal
  `seed` fixed and change one element per run. For multi-subject or production series,
  use prose or compact JSON as prompt text with only the fields needed: `scene`, `subjects`,
  `style`, `color_palette`, `lighting`, `mood`, `background`, `composition`, `camera`.
- **Single-reference edits.** With one `reference_artifact_ids` entry, use three parts:
  1. Name the exact target by position, size, colour or what it is next to.
  2. State what changes and into what: give the exact hex, material, quoted text or pose.
  3. List every major detail that must stay unchanged, such as framing, lighting,
     pose, facial identity, texture and background.
- **Multi-reference composites.** Use up to four ordered `ReferenceLatent` inputs.
  Put the base scene first as `image 1`. Name inputs in `reference_artifact_ids` order
  (`image 1`, `image 2`, up to `image 4`), not `@` mentions or FLUX 3 layout syntax.
  Give each one role: subject, asset/prop, setting or style. Specify how the pieces
  interact and inherit lighting: “The character from image 2 sits at the table in
  image 1, lit by the warm window light of image 1.”
- **Character continuity.** Repeat one verbatim character description block across
  shots and use the approved anchor frame as `image 1` for continuity-led shots.
- **Typography and graphics.** Put short exact text early in quotation marks, e.g.
  `"EXIT"`, with placement, lettering style, size and hex colour. Use an overlay
  for complex UI labels when exact layout matters.
