# Grip: machine-scoped operator Copilot

**Design baseline:** additive wire contract `1.0`. The [owner policy](../owner-policy.md#7-machine-scoped-grip-operator) and [normative contracts](../contracts/README.md#grip) govern permissions and wire shapes. This design does not assert runtime or native acceptance.

## Runtime and isolation

- Grip diagnoses and operates the Proscenium workstation. Its native working directory is `${APP_ROOT}`, not a project. No active project is required. Project switches do not change Grip's session, journal or pending decisions.
- Reuse the `CopilotClient` in `copilot/native.py`, not the creative native session, tool bindings, prompt context or credentials. Create or resume an independent Grip session with `memory={"enabled": False}` and `enable_session_store=False`. Register only the Grip tools below, with no creative workers, tools or project context. A shared client does not grant shared session authority.
- Store Grip's native session binding, requests, work, command receipts, decisions and ordered journal in a private `grip.sqlite3` under the application data directory (`~/.local/share/proscenium/grip.sqlite3` by default). Initialise only this new store. There are zero migrations on existing registry or project SQLite databases. Profile metadata uses the existing registry representation.
- Publish committed journal notifications to the event hub key `__grip__`, reserved internally for Grip. It is not a project ID and is never a route parameter or a valid project stream subscription. SQLite is the replay authority. Owner authentication covers every Grip HTTP request and the socket upgrade. Do not mount Grip handlers on tool or worker channels, or expose them as tools to creative Copilot.
- Persist admission and dispatch state before native effects. Keep actual native identities when known and record `outcome_uncertain` and fence when they cannot be reconciled. A browser disconnect does not cancel work. Recovery must not automatically resend uncertain native requests, rerun mutations or reuse approvals. Allow at most one active Grip work item. Stop targets that work through native cancellation and cancels its pending decisions. Reset is revision-checked, does not claim an unknown effect was undone, and starts a fresh conversation binding without erasing durable history. Refuse reset while running work or unresolved native effects make it unsafe.

## Model selection

Resolve the first configured model in this order:

1. `AuthoringProfile.grip_model_id` on the selected profile, otherwise its `lead_model_id`. The selected profile is the explicit request `profile_id`, if supplied, else the active project's effective authoring profile. Reject an unknown explicit profile; omitted or null requests use automatic selection.
2. `grip_model_id`, then `lead_model_id`, on the configured default profile, or the first available profile if there is no default.
3. `runtime.grip_model`, then `runtime.lead_model`.

The optional nullable profile override is editable in **Services & models**. Null clears it. An omitted override on an existing profile update preserves it, so older callers need not resend it. Freeze the effective profile and non-empty `effective_model_id` on `GripRequestRecord` at admission, including in `request.accepted` and `request.state_changed` payloads. Model changes affect new requests only. Report the effective Grip model separately from the creative lead.

## Tools and approval (Option A)

| Classification | Tool | Bound |
| --- | --- | --- |
| Automatic | `grip_inspect_environment` | Bounded, sanitised environment, service status/logs/doctor, and read-only model, MCP and CLI probes. No raw environment dump. |
| Automatic | `grip_list_projects` | Registered project metadata only. |
| Automatic | `grip_read_config` | Validated non-secret configuration view, not raw private configuration bytes. |
| Automatic | `grip_inspect_import_source` | Dry-run inspection of the named import source. No registration or writes. |
| Automatic | `search_web`, `web_fetch` | Public research and fetch. Do not send secrets, private context or authenticated URLs. |
| Automatic within safe roots | Native `view` | Reads of canonical non-secret paths in explicitly safe roots, including Proscenium docs and skills. |
| Approve once | `grip_manage_service` | Start, stop or restart an identified external service. No Proscenium self-shutdown. |
| Approve once | `grip_update_config` | Schema-validated non-secret `config.json` mutation with an exact diff. Raw file and shell writes must not bypass validation. |
| Approve once | `grip_import_project`, `grip_backup_project`, `grip_verify_backup` | Validate canonical sources, destinations and recovery preconditions. Use the existing operation safeguards. Verification requires approval even when read-only. Report busy or offline prerequisites without bypassing them. |
| Approve once | Native `edit`, `write` | Exact permitted patch or write and destination. Never edit registered creative workspaces. |
| Automatic only when verified read-only, otherwise approve once or hard-deny | Native `bash` | Apply the classifier below, including to indirect effects. |

Apply hard denials before considering automatic execution or approval. Resolve canonical paths, ancestors, links and aliases, including prospective write paths. Recheck before execution. Deny reading, printing or transmitting credentials (`.env*`, `.ssh`, private keys, `~/.config/mixamo/`, session cookies, auth tokens and credential stores). Do not surface secrets in tool output, cards, event summaries or prompts. Deny stopping, restarting, disabling, uninstalling or killing `proscenium.service`, including via a wrapper, alias or underlying process. For a restart, finish cleanly and direct the owner to `proscenium service restart`. Deny direct creative file edits under any registered project's workspace, including inactive projects and indirect writes through shell or links. Host-controlled import and backup do not grant raw workspace editing rights. Approval cannot waive a hard denial.

For automatic `bash`, match one known read-only executable and an exact argument grammar, with paths resolved into safe roots where applicable. Start with fixed status/doctor/version/list probes and bounded service log reads. Require known read-only options and a non-secret environment. Do not infer safety from a command name or substring. Shell expansions, redirects, assignments, pipes, compound commands, embedded scripts, wrappers and unknown options are not automatic. Other commands need approval only if effects, targets and relevant privileges can be bounded without crossing a hard denial. If analysis cannot exclude a forbidden effect, deny rather than offering an unreviewable command. This is a tool dispatch policy, not an OS sandbox.

Persist a `GripDecision` and render it as a `DecisionCard` before any action needing approval. A permission decision requires an `invocation_id`, a tool name and the exact command or diff in `command_text`. Include the `target_paths` array. Use canonical paths when applicable, or a non-empty `summary` identifying the affected resources when there are no paths. Warn when the active project has live work or unfinished jobs. Fingerprint the exact invocation, arguments, canonical targets and relevant preconditions. The owner answer must match the pending decision, revision, fingerprint and command identity. `approve_once` admits only that unchanged invocation. Reclassify and require a new decision if anything relevant changes. Both `approve_once` and `decline` require null `text`. Use `answer` with non-empty `text` for native user input, not as permission. A conversational request or pasted approval text is not an approval record.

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

Add **Grip** as the third tab: **Copilot | Critic | Grip**. Keep it usable before project activation and keep its badge in sync with pending Grip decisions even while another tab is selected. Show conversation, activity, decisions, request entry, Stop and Reset. Use the same `DecisionCard` interaction conventions without creative capabilities. No Target, Jobs, Agents, Uploads or Steer chrome. Project selection and creative activity remain separate.
