# Selectable notification destination — specification

Date: 2026-11-30 (America/Los_Angeles)
Status: Owner-requested specification; not implemented or deployed.
Companion: [Implementation plan](notification-routing-plan.md).
Parent: [Product specification](spec.md).

## Purpose and authority

Give each enrolled audience one place to receive the Gmail secretary’s notices. A change of destination should preserve the history of earlier notices and the next scheduled digest.

This specification supersedes the parent specification's “one or more destinations” and destination-only deduplication rules **for a scope explicitly enrolled in the new single-primary routing mode**. It does not silently migrate existing installations or invalidate their historical evidence. Existing email, privacy, sender, rights, draft and attachment boundaries remain in force.

## Legacy baseline

- `apps-script/worker/Notify.gs` defines Slack, Teams and Google Chat adapters, a destinations list, quiet hours and a notification journal.
- `routeEvents` visits every configured destination. `deliveryKey` includes event ID, content version and destination ID. This supports multiple copies and same-destination rerun suppression; it does not establish safe channel switching.
- `runNotifications` posts and then records the result. A process exit after the remote service accepts a post but before journal persistence can leave no local acceptance evidence. Design reservation and recovery before changing delivery semantics.
- Slack has historical live-delivery evidence. Teams and Google Chat have mock evidence. Zoom Team Chat has no current adapter. These are bounded baseline statements, not fresh live acceptance tests.
- Existing Slack reply handling and recruiting scheduling events can be destination-bound. Preserve their existing approved behavior; do not imply Teams/Zoom support equivalent replies.
- The repository had pre-existing uncommitted edits in Notify.gs, Util.gs, Worker.gs and worker.test.cjs. Do not discard, overwrite or claim ownership of them.

## Goals

A client is the owner or organization operating one secretary installation for one enrolled Gmail mailbox. A recipient is a person who may see a notice. The installation can start with the owner as its only recipient. A customer mentioned in mail is a correspondent. A customer relationship, employment, or use of a collaboration product grants no routing authority.

| ID | Goal | Observable success |
|---|---|---|
| G1 | Give each audience one delivery choice. | With multiple available connections, one eligible occurrence goes only to the selected binding. Switching changes future eligible delivery. Off stops dispatch. A1, A3, A5, A6, A7, A14 |
| G2 | Show each audience only its approved cases and fields. | Shared and private cases, counts, links and digest wording respect explicit grants in both routing modes. A8, A13, A18 |
| G3 | Preserve meaningful notifications across retries and restarts. | The worker distinguishes a correction, a closure and a new local-day digest from a repeat. An interrupted post produces a visible recovery state. A2, A4, A12, A17 |
| G4 | Keep mail work and approved interactions functioning through change. | Invalid settings pause the affected notifications while mail work continues. Migration and rollback preserve receipts and suppression decisions. Slack and recruiting side effects stay within their approved scope. A9, A11, A15, A16 |
| G5 | Establish what each enabled destination actually delivers. | Each released Slack, Teams or Zoom Team Chat binding has separate evidence of endpoint acceptance and observed receipt of the fictional test in the intended destination. A10 |

## Non-goals and deferred work

- This increment serves one enrolled mailbox. Multi-tenant hosting, identity provisioning, a new memory store, a broad settings UI and a new monitoring service are outside scope.
- Slack, Microsoft Teams and Zoom **Team Chat** are the selectable products. Google Chat remains available in legacy mode. Zoom meetings, new Google Chat selection, automatic failover and cross-product broadcasting are outside scope.
- Daily digests retain their age-based reminder wording. Standalone reminder schedules, automatic backfills and an on-demand open-items summary are deferred.
- Teams and Zoom provide outbound notices. Two-way commands and recruiting parity on those products require a separate specification. Gmail sending, OAuth continuity, billing and changes to approved mailbox or credential scopes remain separate work.

## Ontology

The identifiers below describe what must remain distinguishable inside one installation. M0 records their storage representation, migration and lifecycle. A display name, email address or webhook URL is unsuitable as a stable ID.

| Entity | Identity, relationships and cardinality |
|---|---|
| Recipient and audience | A recipient has an enrolled person reference and can belong to multiple audiences. An audience has a stable audience ID and an explicitly approved membership. Active delivery requires one or more authorized recipients. An audience may be the owner alone. |
| Case and access grant | A stable case ID groups related mail and zero or more tasks. An explicit grant pairs one case ID with one audience ID. A case can have multiple named audience grants, and an audience can have grants for several cases. A grant authorizes disclosure only of the approved notice fields to that audience. |
| Task or request | A stable request ID identifies one mail obligation. A routable task belongs to exactly one resolved case. Its state and source evidence belong to the mail workflow. Several audiences can receive notices about the same task. |
| Notification occurrence | One intended communication for one audience. A task occurrence refers to one request, event kind and meaningful source revision. One digest occurrence covers zero or more eligible tasks for one audience and one date in the configured scheduling timezone. An accepted action-needed occurrence for that audience can be the predecessor of an ordinary closure. |
| Connection and binding revision | A connection has a stable local connection ID. Each immutable binding revision identifies one provider, workspace or tenant, target conversation and credential version. A connection may have successive revisions. The secret stays in approved secret storage. Test proof and authority are specific to the audience and binding revision. |
| Route selection and cutover | Each enrolled audience has one effective selection, either Off or one active binding revision. Other connections may be configured. A cutover creates an effective routing revision with its activation time, preserving the prior revision for audit. |
| Delivery attempt | One identified reservation for one occurrence, one routing revision and one binding revision. An occurrence has zero or more recorded attempts over time and at most one live reservation. A safe retry adds an identifiable attempt and retains earlier outcomes. |
| Evidence | A reservation, provider result, operator observation or reconciliation decision has a stable reference to its subject and records time and provenance. An endpoint receipt supports acceptance of a post. An observation in the intended destination supports visible delivery. Only mail evidence or a separately authorized task command supports a task-state change. |

### State transitions and authorization

1. **Routing.** A candidate binding progresses from configured to verified for a named audience after a fictional test is observed in the intended destination. Activation checks that proof and the expected routing revision. An active selection can change to Off or to another verified binding. Rotation creates a new binding revision and requires fresh verification. A failed change leaves the prior selection effective.
2. **Delivery.** An eligible occurrence starts pending. A durable reservation moves it in flight before a post. An established result records acceptance, rejection or a safely retryable failure. Acceptance ends dispatch for that occurrence. A safe retry requires the same still-authorized binding and a remaining attempt allowance. Exhaustion stops further posts. Missing or ambiguous evidence moves the occurrence to needs confirmation. Reconciliation records its basis. Only proof of safe non-delivery or qualified idempotency can permit another post under the active authorization. Cancellation or suppression prevents subsequent dispatch. An observed receipt can supplement the acceptance history.
3. **Mail state.** The worker retains its existing open, review and terminal task states. A separately authorized no-reply-needed decision suppresses that request across all audiences. Delivery, display, switching and retry never complete or reopen a task.
4. **Authority.** The installation owner approves audience membership, case access, destination and fields. A route setting selects within that authority. Mail text, provider success, channel membership alone and another audience’s receipt confer no permission. At enrollment verify that the destination’s actual recipients are within the approved audience. Check the current grant, effective route, intended destination and eligible task immediately before dispatch. If membership or binding can no longer be established, hold the affected output and show its status. Inbound commands require separate authorization under R7.

## Requirements

### R1 — Explicit choice

Each enrolled audience has exactly one active primary destination, or Off. The audience may keep several validated connections available, but only its selected connection receives ordinary notifications. Choice is deterministic configuration, never inferred by a language model. Invalid or ambiguous routing stops the affected scope with a visible error; it must not broaden recipients. Parse and validate notification configuration independently from the mail-processing configuration. One invalid audience must not stop other valid audiences or Gmail labeling, ToDo updates, card work or attachment tracking. If the entire notification envelope is unreadable, pause all notification dispatch safely and report the error while the normal runWorker mail path continues. Do not merely demonstrate this isolation by calling routeEvents directly.

The ordinary user-facing settings show current destination, connection/verification status, Off, and any issue requiring attention. Use the existing settings/status surface or a small documented configuration workflow first. A new application UI is not required. Stored connection secrets stay in the existing approved secret location, not in Sheets, source, logs or memory.

### R2 — Audience isolation

Classify each source request once, before any notice, count or digest is built. In a mixed installation its resolved case has exactly one routing disposition: explicitly retained legacy, enrolled in single-primary routing, or held for review. Only legacy cases may enter the legacy fan-out and global digest. A case marked both legacy and enrolled, an unresolved case, or a conflicting grant is held until resolved. If the legacy sender cannot be fenced, keep the installation in its existing mode until an atomic cutover is possible.

For an enrolled case, create one candidate per distinct, explicitly authorized (case, audience) pair. The same case may therefore appear in two authorized audiences’ digests. Duplicate grants for the same pair contribute one candidate. An audience set to Off contributes no dispatch or digest content for that audience. Another independently authorized audience can remain active for the same case. An enrolled case never falls back to legacy, even when every associated audience is Off. Apply exclusions, suppression and permissions before computing each audience’s counts, age-based wording or rendered context. A case with no proven recipient remains in review.

### R3 — Identity across runs

Use the ontology’s task, occurrence and attempt identities. An occurrence remains stable across process restarts, channel changes and formatting-only edits. A substantive source correction can create a new task occurrence. One audience’s local-calendar-day digest can include age-based reminder wording and has one occurrence identity for that date. On the following local day, a new eligible digest has a new identity. Pin the scheduling timezone and cover DST and date boundaries.

Record each attempt’s pinned route revision, binding revision, state, timestamps and provider evidence. Preserve legacy journal readers through a versioned migration. Store task state independently.

### R4 — Dispatch and recovery

Atomically claim/reserve the audience occurrence before invoking an external post. Competing worker executions must not both dispatch it. Inventory all writers, including Apps Script, the Python no-reply-needed/row editor and the recruiting sidecar. Apps Script’s script lock alone does not coordinate those independent clients. M0 identifies how all writers can participate in a shared serialization or single-writer command boundary and demonstrates the design on fictional interleavings. M1 and M3 must verify the implemented paths before claiming cross-writer safety. Order suppression, Off/cutover, final eligibility check and reservation consistently. A confirmed suppression must prevent a subsequently started dispatch; a dispatch already in flight cannot be recalled and must be visible/reconciled. Do not imply an ordinary Sheets read followed by a write is atomic compare-and-swap. Persist the selected routing revision and destination on that attempt. If the process stops after reservation and the external outcome cannot be established, recover as **needs confirmation**, not as an automatically new send. A crash after remote acceptance but before local commit has the same conservative result.

Track at least: pending/unattempted, in-flight reservation, accepted by endpoint, needs confirmation, rejected, retryable failure, exhausted failure, cancelled/suppressed. Accepted by an HTTP endpoint is not proof the human saw a message, and neither is proof the mail task is finished. Do not promise exactly-once delivery across external services.

A pinned attempt preserves audit history, not continuing permission to dispatch to a retired route. At dispatch time, revalidate the active audience, exclusions, route revision and immutable connection binding. Switching or Off invalidates old queued/retry dispatch authority; hold or cancel those attempts without recreating the same occurrence on the new route. An already-started external call is handled by cutover serialization and reconciliation.

Use documented provider idempotency only where verified for the exact endpoint. A transport timeout or ambiguous remote outcome is not permission to resend. Classify 429/5xx and other failures against current provider guarantees rather than assuming an error response proves no side effect. Retry with a bound and stable identity only when safe; otherwise hold visibly. Do not automatically fail over to another product.

### R5 — Safe switching

A new connection is configured and tested before activation. A connection binding is immutable and includes the provider, intended workspace/tenant, destination and a non-secret credential/binding version. Do not treat a mutable Script Property name or stable destination ID as identity. Replacing an endpoint or credential is a new binding revision that invalidates old activation proof. Never copy or expose the secret value in records; store an opaque binding reference/version. Test proof is tied to that exact binding and audience, including an observed fictional message in the intended target. Recheck proof and binding before activation and dispatch; endpoint success alone cannot activate a connection. Configuration edits use an expected revision and an activation timestamp. Failed validation/test leaves the previous active route intact. A draft choice is not an activated route. Off takes effect independently of connection testing.

- An accepted historical occurrence is not replayed to the new destination.
- Pending occurrences with no claimed attempt may move to the new route after rechecking eligibility and exclusions.
- Existing in-flight, retry and unknown attempts keep their pinned history; do not clone them to the new route. Old queued/retry attempts are held or cancelled once the route is retired, rather than posting later to that old route. Switching must show unresolved attempts. Block activation while a live dispatcher owns the affected scope, or use an equally tested serialization mechanism. A failed or stale switch cannot repoint a reserved attempt through a mutable secret property.
- The next eligible local-day digest uses the new primary route and includes any age-based reminder wording in that one message.
- Switching does not backfill historical events or generate an extra summary.

Ordinary closure routing is audience-scoped: if an action-needed occurrence was accepted on route A, the audience changes to B, and the task then closes, the new eligible closure occurrence may go to B without resending its predecessor. Its prerequisite is that same audience’s accepted action-needed occurrence, not delivery to B. If predecessor acceptance cannot be established, surface the held closure in status and retain the source task state. Recruiting hold-to-draft-ready prerequisites remain bound to their exact approved connection and interaction scope and are not relaxed by this ordinary-closure rule.

A delivered test notice must be clearly marked as a test and use fictional content. Test delivery is not an operational reminder and cannot mark a real task notified or completed.

### R6 — Off, exclusions and visibility

Off prevents new external dispatches for the scope after activation; explain that already accepted messages cannot be recalled. An in-flight attempt must resolve under the serialized cutover rules. Do not build an unlimited hidden backlog or replay notifications accumulated while Off. On resume, send future eligible occurrences; include current eligible items in the next normal digest rather than replaying all missed events.

Current exclusions and explicit no-reminder decisions apply before event creation, digest building and dispatch. Recheck a queued occurrence before posting. A card refresh, configuration migration or route switch must not reopen a closed/suppressed item. Private per-customer exclusions belong in private configuration, not public examples.

Surface stale connection, invalid configuration, unresolved delivery and failed dispatch on the existing status surface. Status must remain inspectable even if the notification channel is broken. This increment does not install another alerting service.

### R7 — Provider and interaction boundaries

Preserve Slack notice formatting subject to payload minimization below. Explicitly gate inbound Slack reply behavior as well as outbound dispatch. The existing reply reader/acknowledgement path is an independent external reader and state writer, so outbound routing alone is insufficient. Before polling, authorize the inbound connection, audience, source conversation and permitted reader. Before interpreting a command, establish its allowed targets from the authorized notification or digest and its current case grants. Validate the acting sender and exact target before acknowledging or changing a ToDo row. Recheck authorization before the write. Retired routes and Off perform no Slack polling, reply acknowledgements or state changes unless a separate owner-approved inbound setting expressly permits them. Do not carry over a global reply cursor or use user text to select another audience. On activation/resume, checkpoint so replies from the disabled interval are not automatically replayed as new commands; explicit reconciliation is a separate action. Keep per-connection/audience cursor and provenance isolation. Preserve equivalent checks for the recruiting sidecar, queued scheduling notices, hold receipts and draft-ready dependencies; old acceptance evidence cannot authorize a new binding or another audience. Qualify Teams Workflows and Zoom Team Chat using current official documentation at implementation time, including authentication, account/admin requirements, accepted payload, limits and the distinction between endpoint acceptance and visible delivery.

Teams/Zoom in this increment are outbound notification destinations. Do not advertise reply-to-close, draft requests, interactive buttons that modify state, or recruiting parity until separately implemented and tested. Events currently bound to Slack or a specific destination must be mapped explicitly. Before activating single-primary mode for an audience, either qualify those prerequisites on the chosen route or visibly hold the incompatible interaction path. An audience still dependent on its old route may remain in legacy mode until resolved; do not silently maintain a second active primary route. Never bypass a scheduling prerequisite by sending to a different channel.

Do not send credentials, unapproved mail content, unrelated cases, or private HR material to a newly connected service. Preserve existing payload minimization and per-destination owner approval. The inspected current subject path masks key-like strings but does not establish address minimization. Apply a tested common minimizer to subjects, display names, snippets, digest lines, closures and provider-specific text/links before dispatch. Use fictional subjects/display names containing email addresses and phone numbers as normal-content fixtures; withhold any field that cannot be safely minimized under the approved policy. The current Gmail-link helper embeds a URL-encoded account address in authuser; that conflicts with the parent no-address payload promise. Notification links must use a qualified address-free source-link form, including provider action URLs and nested/encoded fields. If an address-free link cannot be qualified, omit the link or hold the notice visibly rather than silently relaxing the policy. Explain account selection where an address-free link depends on the user opening the correct mailbox. Retain authoritative source/account verification inside the approved head-agent path; do not add contact data to link labels or URLs.

## Migration and rollback

New mode is opt-in per audience after a dry-run inventory. Legacy multi-destination configuration remains legacy until explicitly migrated. Before migration, identify current destinations, scopes, accepted/unknown/in-flight attempts and source-event coverage. No arbitrary historical replay.

Backfill occurrence acceptance from legacy rows only when event, audience and occurrence mapping is unambiguous. Preserve originals and mark uncertain mappings for review. Define a cutover watermark and retain unresolved historical attempts so they cannot be silently replayed. Dry-run lists counts/statuses without mail content or secrets.

Rollback must preserve the new acceptance/suppression evidence. Do not simply launch an older sender that ignores it. If a compatible rollback cannot preserve deduplication, disable affected notifications and restore service only through a reviewed reconciliation plan; mail tracking and card updates can continue.

## Acceptance

All cases below use fictional fixtures first. Live acceptance requires an approved destination and visible observation in the target provider application.

| ID | Required result |
|---|---|
| A1 | Three available connections, one primary: one occurrence reaches only the chosen audience destination. |
| A2 | Restart/replay and concurrent execution: no second post for an accepted/reserved occurrence. |
| A3 | After a switch following acceptance, replay sends no historical notice. The next eligible local-day digest produces exactly one post on the new route, including any age-based reminder wording. |
| A4 | Timeout, crash before post, and crash after remote acceptance/before local commit: unresolved outcome is visible, no cross-channel resend. |
| A5 | Failed connection test or stale settings revision: no partial activation and old route preserved. |
| A6 | Quiet-hours unattempted occurrence follows new route; a previously claimed/retry/unknown attempt does not migrate automatically. |
| A7 | Off/resume: no delivery while Off and no missed-event flood on resume; exclusions still apply. |
| A8 | Two audiences share one explicitly granted case and each has a private case. Each receives its own eligible notice and digest once. Duplicate grants add no copies. Private items, counts and age-based wording appear only for their authorized audience. Set one audience Off and verify the other still receives its authorized shared case. |
| A9 | Legacy migration, ambiguous history and rollback: preserve evidence and do not replay history. |
| A10 | Teams/Zoom contract tests; each enabled live route has one observed fictional delivery plus replay with no duplicate. |
| A11 | Existing Slack closures, scheduling holds and draft-ready prerequisites retain their tested behavior or explicitly report unsupported routing. |
| A12 | Content-only formatting changes do not replay; source corrections and legitimate new digest reminder wording are not lost; local dates/DST are covered. |
| A13 | Mixed legacy/new enrollment, Off and ambiguous mapping: actual legacy and new dispatch plus digest aggregates are disjoint; no old global sender leaks excluded cases. |
| A14 | Retried old attempts do not post after switching/Off; endpoint or credential-property reassignment invalidates binding/test proof and cannot redirect a reserved attempt. |
| A15 | Retired/Off inbound route cannot poll, acknowledge or mutate tasks; cross-audience targets, disabled-interval replies, cursor migration and recruiting queued/receipt paths are rejected or explicitly reconciled. Cross-writer suppression/reservation races are serialized, with in-flight limits explicit. |
| A16 | Normal runWorker continues Gmail/ToDo work with one invalid audience or a malformed whole notification envelope, while affected dispatch pauses visibly. |
| A17 | Accepted notice on A, switch to B, then ordinary closure: one eligible closure on B, no predecessor replay; recruiting dependencies remain exact-route bound. |
| A18 | Email-bearing/phone-bearing fictional subjects, display names and snippets are minimized in all notice/digest/closure formats and adapter/link fields, including decoded query parameters and nested action URLs; unapproved data is withheld. |

No implementation, deployment or live testing is established by this document. Product-ready status requires the plan's recorded evidence.

## Evidence and sources

Baseline: Notify.gs (`CHANNELS`, `deliveryKey`, `routeEvents`, `runNotifications`), worker README notification section, worker.test.cjs, and parent docs/spec.md and docs/plan.md.

Official provider references, recheck at implementation:
- [Teams Workflows incoming webhook](https://learn.microsoft.com/microsoftteams/platform/webhooks-and-connectors/how-to/add-incoming-webhook)
- [Zoom Incoming Webhook chatbot](https://support.zoom.com/hc/en/article?id=zm_kb&sysparm_article=KB0067640)
