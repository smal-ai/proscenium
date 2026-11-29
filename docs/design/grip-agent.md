# Grip: machine-scoped operator Copilot

**Design baseline:** additive wire contract `1.0`. The [owner policy](../owner-policy.md#7-machine-scoped-grip-operator) and [normative contracts](../contracts/README.md#grip) govern permissions and wire shapes. This design does not assert runtime or native acceptance.

## Runtime and isolation

- Grip diagnoses and operates the Proscenium workstation. Its native working directory is `${APP_ROOT}`, not a project. No active project is required. Project switches do not change Grip's session, journal or pending decisions, or the browser-local draft.
- Reuse the `CopilotClient` in `copilot/native.py`, not the creative native session, tool bindings or prompt context. Create or resume an independent Grip session with `memory={"enabled": False}` and `enable_session_store=False`. Register only the Grip tools below, with no creative workers, creative MCP bindings or automatic project context. A shared authenticated client does not grant shared session authority or expose credentials as tool data.
- Store Grip's native session binding, requests, work, command receipts, decisions and ordered journal in a private `0600` `grip.sqlite3` under the application data directory (`~/.local/share/proscenium/grip.sqlite3` by default), outside project directories and project backups. Adding Grip does not migrate existing registry or project databases. Profile metadata uses the existing registry representation.
- Publish committed journal notifications to the event hub key `__grip__`, reserved internally for Grip. It is not a project ID and is never a route parameter or a valid project stream subscription. SQLite is the replay authority. Owner authentication covers every Grip HTTP request and the socket upgrade. Do not mount Grip handlers on tool or worker channels, or expose them as tools to creative Copilot.
- Persist admission and dispatch state before native effects. Keep actual native identities when known and record `outcome_uncertain` and fence when they cannot be reconciled. A browser disconnect does not cancel work. Recovery must not automatically resend uncertain native requests, rerun mutations or reuse approvals. Allow at most one active Grip work item. Stop targets that work through native cancellation and cancels its pending decisions. Reset is revision-checked, does not claim an unknown effect was undone, and starts a fresh conversation binding without erasing durable history. Refuse reset while running work or unresolved native effects make it unsafe.

## Model selection

Resolve the first configured model in this order:

1. `grip_model_id` on the selected authoring profile, otherwise its `lead_model_id`. The selected profile is the explicit request `profile_id`, if supplied, otherwise the profile selected for the active project. Reject an unknown explicit profile. An omitted or null profile ID uses automatic selection.
2. `grip_model_id`, then `lead_model_id`, on the configured default profile, or the first available profile if there is no default.
3. `runtime.grip_model`, then `runtime.lead_model`.

The optional nullable profile override is editable in **Services & models**. Null clears it. An omitted override on an existing profile update preserves it, so older callers need not resend it. Freeze the effective profile and non-empty `effective_model_id` on `GripRequestRecord` at admission, including in `request.accepted` and `request.state_changed` payloads. Model changes affect new requests only. Report the effective Grip model separately from the creative lead.

## Tools and approval (Option A)

| Classification | Tool | Bound |
| --- | --- | --- |
| Automatic | `grip_inspect_environment` | Bounded, sanitised environment, doctor checks, structured local Git metadata and fixed loopback service probes. No credential resolution, dotenv reads, raw environment dump, Git contents, diffs or remote URLs. MCP declarations and the Blender socket probe do not prove authentication or tool readiness. |
| Automatic | `grip_list_projects` | Registered project metadata only. |
| Automatic | `grip_read_config` | Validated non-secret configuration view, not raw private configuration bytes. |
| Automatic | `grip_inspect_import_source` | Dry-run inspection of the named import source. No registration or writes. |
| Automatic | `search_web` | Public research. Do not send secrets or private context. The backend authenticates its request to the fixed search endpoint without exposing credentials to Grip. Grip results omit the creative `project_id` field. |
| Automatic unless the URL matches the approval rule | Native `web_fetch` | Public HTTP(S) URLs only, without credentials or query strings. Approval is required when the percent-decoded URL contains `purchase` as a standalone word, matched case-insensitively. Do not send private context. |
| Automatic within safe roots, otherwise approve once or hard-deny | Native `view` | Reads of canonical non-secret paths in explicitly safe roots, including Proscenium docs and skills, are automatic. Other permitted reads require approval. The private configuration directory and every `.env*` name are excluded. |
| Approve once | `grip_manage_service` | Start, stop or restart an external unit whose loaded definition, files, executable and independence can be verified before and after the operation. Opaque wrappers and unverified dependency chains are refused. |
| Approve once | `grip_update_config` | Schema-validated non-secret `config.json` mutation with an exact diff. Raw file and shell writes must not bypass validation. |
| Approve once | `grip_import_project`, `grip_backup_project`, `grip_verify_backup` | Validate canonical sources, destinations and recovery preconditions. Import and backup require an offline runtime, so direct the owner to the offline commands if Studio is running. Verification requires approval even when read-only. |
| Approve once | `grip_write_file` | Exact unified diff, canonical target and bound prior digest and inode (or proven absence). Revalidate live registration and write through a no-follow directory descriptor under the registration barrier. Systemd and environment backing files inherit the rules of their logical paths, including independence and content checks for named external units and drop-ins. |
| Automatic only when verified read-only, otherwise approve once or hard-deny | Native `bash` | Apply the classifier below, including to indirect effects. |

Apply hard denials before considering automatic execution or approval. Resolve canonical paths, ancestors, links and aliases, including prospective write paths. Recheck before execution. Deny raw reads of the private configuration directory and reading, printing or transmitting credentials (all `.env*` names, `.ssh`, private keys, `~/.config/mixamo/`, session cookies, auth tokens and credential stores). Do not surface secrets in tool output, cards, event summaries or prompts. Deny stopping, restarting, disabling, uninstalling or killing `proscenium.service`, including via a wrapper, alias or underlying process. Deny writes to its unit tree, shared systemd manager configuration, type-wide drop-ins, generators, environment directories and dependency links. For a restart, finish cleanly and direct the owner to `proscenium service restart`. Deny direct creative file edits under any registered project's workspace, including inactive projects and indirect writes through shell or links. Native `edit` and `write` are not available. Host-controlled import and backup do not grant raw workspace editing rights. Approval cannot waive a hard denial.

For automatic `bash`, match one known read-only executable and an exact argument grammar, with paths resolved into safe roots where applicable. Use fixed status/doctor/version/list probes and bounded no-pager journal reads. Require known read-only options and a non-secret environment. Raw Git and `curl` are not exposed through `bash`: the host probes return only local branch, worktree and change-count metadata or status for fixed loopback diagnostic routes. Deny shell file writes, redirections, compound commands, expansions, wrappers and unreviewable arguments. Raw `proscenium` status and doctor commands and reviewable diagnostic pipelines still require approval. This is a tool dispatch policy, not an OS sandbox.

Every permission callback must match an observed current turn and a persisted pre-tool invocation for that session, call, work and request. Streamed activity does not substitute for the pre-tool record. Before a typed effect (including backup verification), or granting an approved shell dispatch, write a durable `mutation_dispatched` marker. Clear it only after a verified effect or proof that a file publication was not applied or was durably restored. Failed or interrupted dispatch without such proof retains the marker, fences the work as `outcome_uncertain` and blocks Reset. A later idle event does not remove that fence.

Persist a `GripDecision` and render it as a `DecisionCard` before any action needing approval. A permission decision requires an `invocation_id`, a tool name and the exact command or diff in `command_text`. Include the `target_paths` array. Use canonical paths when applicable, or a non-empty `summary` identifying the affected resources when there are no paths. Warn when the active project has live work or unfinished jobs. Fingerprint the exact invocation, arguments, canonical targets and relevant preconditions. The owner answer must match the pending decision, revision, fingerprint and command identity. `approve_once` admits only that unchanged invocation. Reclassify and require a new decision if anything relevant changes. For `grip_write_file`, reject the changed invocation and require a new tool call. Both `approve_once` and `decline` require null `text`. Use `answer` with non-empty `text` for native user input, not as permission. A conversational request or pasted approval text is not an approval record.

`grip_write_file` and `grip_update_config` enforce atomic no-replace creation (`os.link`), non-blocking `flock` and verified `renameat2(RENAME_EXCHANGE)` destination checks under `activation_lock`, while temporary-entry cleanup in shared user-writable directories relies on the single-owner, non-sandbox workstation boundary (POSIX has no inode-pinned unlink syscall).

## Owner protocol

All paths below are under `/api/v1/grip`. Use the owner's cookie, normal same-origin checks, and the existing CSRF and idempotency headers for writes. `Idempotency-Key` matches the body `request_id` or `operation_id` as applicable. Reject same-ID requests with different bodies and path/body decision ID mismatches.

| Method and path | Operation | Exchange |
| --- | --- | --- |
| `GET /snapshot` | `getGripSnapshot` | `GripSnapshot`: active work, pending decisions, session revision, model, fence, journal watermark and exclusive session start sequence. |
| `POST /requests` | `submitGripRequest` | `GripRequestSubmit` → `GripRequestReceipt`. `202` for admission, `200` for replay. |
| `GET /requests` | `listGripRequests` | `GripRequestPage` using `cursor` and `limit`. Exposes immutable submissions, acceptance time, admission-time model and current receipts. |
| `POST /stop` | `stopGripWork` | `GripStopCommand` → `CommandReceipt`. Admission is not native acknowledgement. |
| `POST /reset` | `resetGripSession` | `GripResetCommand` → `CommandReceipt`. |
| `POST /decisions/{decision_id}/answer` | `answerGripDecision` | `GripDecisionAnswer` → `CommandReceipt`. |
| `GET /events` | `replayGripEvents` | Ordered `GripEventPage` using exclusive `after` and bounded `limit`. |
| `GET /events/ws` | `connectGripEvents` | Same-origin, owner-authenticated upgrade (`101`). Send `GripSubscription` with `after_sequence`, then receive `GripSocketControl` and ordered `GripEvent` envelopes. |

`session_start_sequence` starts at `0`. Fresh session atomically advances it to the sequence of the committed `session.reset` event. That event carries the new `session_revision`. Earlier history stays in SQLite and remains available through the history and replay routes. The active UI only renders events after the session start sequence.

1. Fetch `GET /api/v1/grip/snapshot` and capture `event_sequence`, `session_start_sequence`, active work and pending decisions. Page `GET /api/v1/grip/requests` via `next_cursor` for durable submissions and receipts. Match user messages to current-session request IDs from the journal, rather than inserting pre-reset requests into the conversation.
2. Page `GET /api/v1/grip/events?after=<cursor>&limit=100`, starting at `snapshot.session_start_sequence`. Follow `next_after` and apply only events through the captured `snapshot.event_sequence`, inclusive, to reconstruct assistant messages, tool activities and decisions. If a page extends beyond that watermark, leave the newer events for the socket. Keep snapshot work and pending-decision state authoritative at the watermark. Request, work and decision events carry their machine records. Assistant and tool events carry `ConversationEventData` and `ActivityEventData` respectively.
3. Connect WebSocket `/api/v1/grip/events/ws` and send `GripSubscription` with `after_sequence` set to the last applied sequence (the snapshot watermark after hydration). `welcome` gives replay bounds and `caught_up` marks the initial socket replay watermark. Deduplicate by sequence and resume ordinary reconnects after the last applied sequence. A live `session.reset` clears the active conversation projection and marks the new session start.
4. On `resync_required` after an expired or out-of-range cursor, or on detecting a journal gap during replay or live streaming, clear the local event and conversation state. Repeat steps 1–3 from a fresh snapshot, not from the broken cursor.

HTTP replay follows `Store.events()`: return ascending events strictly after `after`, and report `next_after` as the last returned sequence (or `after` if the page is empty) and `last_available` as the server's current watermark. If `after` exceeds that watermark, reject with HTTP `410` and `cursor_expired`. `after` equal to the watermark returns an empty page. The journal retains pre-reset events, so the session start is not a retention cutoff. Treat `410 cursor_expired` during HTTP replay like WebSocket `resync_required` and repeat hydration. No Grip envelope carries a project ID.

## Studio

**Grip** is the third tab: **Copilot | Critic | Grip**. It works before project activation and its badge counts pending decisions even while another tab is selected. Show Markdown replies, grouped tool activity, decisions and a text input with **Queue**, **Stop** and **Fresh session** (Reset). Use the same `DecisionCard` interaction conventions without creative controls: no Target, Jobs, Agents, image uploads or Steer. Project selection and creative activity remain separate.
