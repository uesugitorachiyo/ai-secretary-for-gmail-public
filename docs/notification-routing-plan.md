# Selectable notification destination — implementation plan

Date: 2026-11-30 (America/Los_Angeles)
Status: Implemented with local verification. Qualify each provider and audience before use.
Governing feature contract: [Specification](notification-routing-spec.md).
Parent: [Product implementation plan](plan.md).

## Outcome and boundaries

Implement and verify one selected notification destination per authorized audience, safe switching and observable recovery. Support Slack, Teams and Zoom Team Chat without broadcasting the same occurrence to all connected products. Preserve today's Gmail worker, cards, drafts and privacy boundaries.

This plan defines implementation and acceptance. Resolve deployment, provider access and external test authority at the applicable operating step.

## Goal-to-milestone traceability

Use the [feature goals](notification-routing-spec.md#goals) and [ontology](notification-routing-spec.md#ontology) to interpret the acceptance cases. M0 produces the design and fictional proof. M1–M4 implement and test it. M5 checks the saved implementation independently and records separately authorized live evidence.

| Goal | Delivery milestones | Evidence to retain |
|---|---|---|
| G1. One selected destination or Off | M1, M2 | A1, A3, A5, A6, A7, A14. Record the selected binding, the actual number of posts and every recipient destination. |
| G2. Authorized cases and fields | M1, M3, M4 | A8, A13, A18. Use a shared case, private cases, an Off audience and legacy/review cases. Inspect rendered fields, counts and link targets. |
| G3. Stable occurrences and recovery | M1, M2 | A2, A4, A12, A17. Record the task, audience occurrence, attempt, predecessor and observed side effects at each interruption. |
| G4. Continuity and interaction authority | M1, M3, M4 | A9, A11, A15, A16. Exercise the normal worker, the independent Python writers, cutover and rollback. Read back delivery and mail states separately. |
| G5. Destination qualification | M3, M5 | A10. Keep adapter results, endpoint evidence, target observation and scheduled-run evidence distinct. |

## Review and operating evidence

Use one implementation owner and an independent reviewer for the exact saved patch. Preserve unrelated changes. Keep operational records, account information and real mail outside the repository. Use fictional identifiers and content in repository fixtures.

## Milestones

### M0 — Baseline and contracts

- Record repository HEAD, existing diff, current supported methods and baseline test results. Read the actual enrolled scheduler/worker route without exposing secrets.
- Trace delivery events, destination-bound recruiting prerequisites, current journal persistence and locking. Include Replies.gs and the Python recruiting sidecar: inbound polling, acknowledgements and task-state writes are separate side effects from outbound notifications.
- Trace the global notice/digest builders and notification parsing in runWorker. Specify how one case enters only legacy, enrolled or review processing, how an enrolled case expands into approved (case, audience) pairs, and where an invalid audience or envelope is isolated. Use fictional shared and private cases to illustrate the expected output.
- Specify one digest occurrence per eligible audience and local date, including age-based wording. Document the audience-scoped predecessor for an ordinary closure and the exact-route prerequisite for a recruiting event.
- Recheck official Teams/Zoom endpoints and account/admin requirements; record versions and dates. No live message needed yet.
- Inventory every writer: Apps Script worker/replies, Python ToDo editors/suppressors and recruiting sidecar queue/journal producers. A script lock does not serialize these clients. Describe the proposed shared serialization or single-writer command boundary. Demonstrate the required ordering with an isolated fictional model, including final eligibility, suppression, competing reservations and cutover. Identify which assumptions require runtime verification in M1 and M3.
- Produce concrete schema/compatibility decisions for audience membership, single-primary/Off, route revision, occurrence identity, attempt reservation and migration watermark. Keep these within existing approved storage; no new memory service.

M0 exits with a reviewed design for IDs, case grants, evidence, all participating writers, ordering and migration, plus the fictional model results. Record why each real writer can participate or be fenced, the limitations of an already in-flight call, and the later account inputs. If a writer cannot be coordinated, keep the affected feature disabled. Runtime edits begin in M1.

### M1 — Deterministic routing and delivery state

- Implement the case disposition and explicit (case, audience) grants from R2, per-audience digest filtering and one selected destination or Off.
- Add stable occurrence IDs independent of destination and adapter formatting; retain legitimate digest reminder wording and source correction semantics. Ordinary closures follow the audience’s accepted predecessor across a switch; recruiting prerequisites stay exact-route bound.
- Separate source cases into legacy, enrolled and review before any builder or aggregate. Expand enrolled cases only into approved audience pairs and fence the old global sender. Isolate one invalid audience and an unreadable notification envelope from normal Gmail/ToDo work.
- Implement the M0-qualified coordination mechanism and durable reservation before dispatch. Pin both routing and binding revisions and reconcile interrupted attempts. Exercise the worker and supported writers against the implemented boundary before claiming concurrency safety.
- Surface routing/connection/delivery status outside the broken notification channel.

Exit: A1, A2, A4, A7, A8, A12, A13, A16 and A17 pass against fictional fixtures. In particular, force process interruption at each side-effect boundary and simulate concurrent dispatchers.

### M2 — Connection selection and switching

- Add the smallest usable selection/status workflow consistent with existing product surfaces; no broad new app UI.
- Separate draft connection, explicit test, activation and Off. Tie observed fictional receipt/test proof to the exact audience and immutable provider/workspace/destination/credential binding revision. Endpoint or secret-property reassignment invalidates the proof. Do not log secret values.
- Retire old queued/retry dispatch authority on switch/Off while preserving attempt history; prevent mutable secret properties from redirecting a pinned attempt.
- Implement revision-checked cutover, unattempted-event transfer and pinned in-flight/unknown attempt rules.
- Prohibit historical replay, automatic cross-product fallback and Off-period backlog flooding.

Exit: A3, A5, A6, A7 and A14 pass, including invalid settings, concurrent switch, stale revision and DST/calendar cutover.

### M3 — Adapters and existing interaction paths

- Preserve Slack behavior; qualify Teams Workflows payload/authentication and add Zoom Team Chat adapter.
- Use existing approved secret storage. Do not log or include connection secrets in fixtures.
- Verify payload minimization, rate/backoff bounds, accepted/rejected/ambiguous response handling and malformed URLs. Test email/phone-bearing subjects and display names across notices, closures, digests, all adapter text and link fields; current key-only subject masking is not sufficient. Current account-specific Gmail links contain an encoded email address; qualify an address-free link or omit/hold it, and test decoded query parameters and nested adapter action URLs.
- Gate Slack inbound polling, acknowledgement, exact task target and state mutation by active audience/binding and explicit inbound authority. Retired/Off routes do not continue these effects by default. Partition cursors and checkpoint resume without replaying disabled-interval replies.
- Qualify recruiting hold/draft-ready paths through worker queue and sidecar receipts, including switches and stale acceptance. Keep approved behavior only with valid exact-route prerequisites; expose unsupported routing instead of promising parity.

Exit: provider contract tests plus A10 offline portion, A11, A15 and A18 pass. Each channel has truthful status: designed / implemented / mock-verified / live-verified. Mock success is insufficient for live readiness.

### M4 — Migration and reversible rollout preparation

- Implement a read-only migration preview and explicit enrollment; do not convert legacy multi-destination installations silently.
- Preserve legacy journal rows. Map accepted/unknown history to occurrence records only with proven audience/time semantics; review ambiguous cases.
- Capture a migration checkpoint and prepare rollback that respects new accepted/suppressed records. Prefer notifications Off over a rollback that can duplicate messages.
- Update operator handoff and user overview with choice, Off, cutover and delivery-confirmation behavior.

Exit: A9 passes, including rollback/restart with incomplete migration, corrupt/ambiguous history and mixed old/new state. A reviewer can inspect exact proposed configuration/data changes.

### M5 — Independent review, live acceptance and release evidence

- A reviewer reads the exact diff and tests against specification A1–A18; inspect recipient isolation and side-effect recovery independently of the implementer's self-report.
- Fix findings and rerun affected tests. Run appropriate existing worker tests and relevant Python tests; do not rerun unrelated suites without a reason.
- Prepare the exact worker snapshot, migration/rollback instructions, destination and minimized fictional test payload for applicable approval. No automatic push, deployment or posting.
- Under granted authority, qualify each intended live channel separately: one visible fictional notice, replay without duplicate, switch/next-occurrence behavior, status and recovery readback. Do not direct operational mail to a new service for a test.
- Observe one actual scheduled worker occurrence for the enrolled route; a manual call does not establish unattended execution. A future scheduled check remains unverified until observed.

Exit: each released scope has acceptance evidence, exact source revision, migration state, provider application and account limits and rollback. Unavailable Teams/Zoom accounts leave those channels mock-verified and disabled, not falsely complete. The local implementation milestone may finish separately from external rollout.

## Test matrix and evidence

Use A1–A18 in the specification as the acceptance matrix. Add meaningful regression cases to the existing worker suite rather than tests that merely mirror code. Verify existing closure, digest, exclusions and recruiting regressions.

For each test record: scenario, fixture/input cutoff, build/commit plus working-tree hash, expected result, observed external/local effects, verdict, limitations and evidence location. Keep private live IDs, screenshots, runtime configuration and actual account details in private evidence outside repo/. Never record secrets or mail bodies. Reference exact evidence from the final acceptance report.

Platform: the worker runs in Apps Script and the head agent currently on macOS. Do not claim Windows parity. If native Windows tooling changes enter scope, test path separators, quoting, long/spaced/Unicode paths and symlink capability natively before making cross-platform claims.

## Release and provider qualification

- Treat OAuth publishing and continuity as separate work. Use the installation's documented Google OAuth setup.
- Apply existing exclusions and request-level suppression during migration. Keep real account details, customer names, timestamps, delivery receipts, and production migration records in private evidence.
- Exercise Slack, Teams Workflows and Zoom Team Chat locally before provider qualification. Slack supports a one-owner membership check on an observed private binding. The existing clock checks the workspace, conversation, exact recipient set and bot before sending. The worker holds delivery on a failed check and preserves the occurrence history. See the [operator guide](notification-routing-operator.md).
- Agent chat can inspect routing, pause or resume reminders, select a qualified outbound destination, and request an editable Gmail draft. The owner sends mail. Legacy Slack reply and recruiting automation remain fenced during enrolled routing.
- Verify status, adapter compatibility, actual receipt and unattended execution separately for each new installation. Teams Workflows requires a supported organizational environment. Check provider account and pricing requirements before enabling Teams or Zoom.
