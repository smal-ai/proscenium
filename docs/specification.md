# Runtime specification

**Specification:** 3.2.0. **Contract:** 1.0.0. **Wire:** `schema_version: "1.0"`.

The local-runtime branch originated from accepted revision
[`6b714c0`](https://github.com/smal-ai/proscenium/commit/6b714c0dd574abe3995cf7020b988190336cefdf),
whose [historical specification and accepted journeys](https://github.com/smal-ai/proscenium/blob/6b714c0dd574abe3995cf7020b988190336cefdf/docs/specification.md)
remain the baseline archive. Additive contract `1.0` extensions are documented in the
files below.

## Maintained interfaces

| File | Authority |
| --- | --- |
| [Owner policy](owner-policy.md) | Active-project and Grip scope, caller separation, generation budgets and explicit controls. |
| [Studio guide](studio.md) | Studio lexicon, layouts, request targeting, Composer controls and recovery UX. |
| [Contract overview](contracts/README.md) | Additive 1.0 extensions, compatibility and binding regeneration. |
| [JSON Schema](contracts/schema.json) | Closed wire records and native tool envelopes. |
| [OpenAPI](contracts/openapi.yaml) | HTTP operations and shared records. |
| [State transitions](contracts/state-transitions.json) | Work/job transitions and guards. |
| [Operator guide](operator.md) | Local startup, configuration, recipes, SSH and recovery. |

The backend's packaged schema/transitions and frontend bindings are generated from
these contract inputs. Use `make generate` and `make check-generated` to keep them
consistent. Do not add competing hand-written wire shapes or silently change the
contract revision.

## Runtime invariants

- One user and at most one active project on a Linux workstation.
- One persistent Copilot session per project with immutable per-request context (`request_target`, `reference_versions`, `execution_scope`, media targets and annotations) and explicit Queue, Steer, Stop and Resume.
- One separate, machine-scoped Grip operator session, available only to the owner and independent of project activation.
- Request targeting decouples creative intent (`project`, pinned `item`, storyboard `shot` or `new_item`) from the current Review workspace selection without widening active-project scope or resetting task generation budgets.
- Native tools own Blender/Unity authoring, while host tools provide read-only capability discovery (`get_project_capabilities`), non-materialising schema/semantic validation (`validate_authored_document`) and deterministic local workflow preparation (`prepare_image_generation`).
- Browser disconnection does not cancel work. Creative Copilot holds execution after a backend restart or an unsolicited native abort until explicit Resume. Grip instead fences interrupted work when its outcome cannot be proven.
- Git/Git LFS retain source history. Publications and jobs pin immutable source, dependencies and media identities. Storyboard publications require canonical `AuthoredShotPlan` JSON entry points.
- Execution completion, retained-artefact availability, catalogue publication, VLM findings and owner creative selection remain distinct records; unpublished retained outputs remain accessible through authenticated artefact routes.
- Configured ComfyUI and LM Studio endpoints remain independent. Generation uses the shared `(project_id, generation_task_id, target_id)` budget ledger.

`make check` verifies the checkout's build, contracts and offline domain/runtime suites;
`make test-browser` runs the hermetic Playwright browser suite. Historical native
acceptance archives remain on
[`impl/studio`](https://github.com/smal-ai/proscenium/tree/impl/studio/docs/evidence/release).

## Published version relationships

`feat/version-relationships` implements the read-only Outliner, optional shot-local
asset pins and explicitly pinned source composition as additive contract 1.0
extensions. See the [design](design/version-relationships.md),
[implementation plan](design/version-relationships-plan.md),
[Wave 4 recovery evidence](design/version-relationships-wave4-2026-11-28.md) and
[Wave 5 native Blender evidence](design/version-relationships-wave5-e10-2026-11-28.md).
Branch implementation is not deployment or release acceptance.

## Grip workstation operator

Grip adds workstation diagnostics and approve-once operations without extending
creative Copilot's project scope. See the [design](design/grip-agent.md) for model
selection, tool boundaries and session recovery, and the [owner policy](owner-policy.md#7-machine-scoped-grip-operator)
for the approval matrix.
