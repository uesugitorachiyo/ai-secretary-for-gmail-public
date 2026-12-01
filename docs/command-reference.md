# Command reference: on-demand CLI and fictional demos

Use these commands for on-demand case work and fictional demos. For the secretary itself, start with the [README](../README.md) and the [handoff](handoff.md).

Run the [offline test suites](../README.md#try-it-with-fictional-data). The default tests use fictional data and mock storage; some inspect the installed GWS CLI version. Tests that invoke GWS authentication status or CLI dry-runs are skipped unless explicitly enabled with `OAM_RUN_GWS_INTEGRATION=1`. Live trial modules contain deliberately nonfunctional placeholder configuration; do not point them at personal data without a separate security and permissions review.

Read the [specification](spec.md) and [plan](plan.md) before connecting services. Keep real mail and configuration outside the repository.

## Run a fictional morning brief

The on-demand commands use Python and an authenticated Claude Code or Codex CLI. The bundled configuration opens only the fictional mailbox. Run from the repository root. Use `--runner codex` to select Codex or omit the option to use Claude Code.

```sh
python3 -m okf_memory.cli morning-brief --config fixtures/gmail_brief/demo.json --as-of 2026-11-06T16:00:00Z
python3 -m okf_memory.cli morning-brief --config fixtures/gmail_brief/demo.json --as-of 2026-11-06T16:00:00Z --runner codex
python3 -m okf_memory.cli morning-brief --config fixtures/gmail_brief/demo.json --as-of 2026-11-07T16:00:00Z --format json
python3 -m okf_memory.cli case-status --config fixtures/gmail_brief/demo.json --case atlas --as-of 2026-11-06T16:00:00Z --include-attachment
```

The second brief moves Pine into **Waiting on the other party**, closes Maple and leaves Cove in **Our replies**. Fixture source links open the original local messages. The Atlas command reads the actual fictional PDF using macOS PDFKit and Swift. Use `--attachment-name Q17.pdf` to request that file by name. The report quotes verified page text and includes the originating message and attachment links. A PDF without readable text or a missing PDF produces an explicit source gap while preserving independently verified mail actions.

Exit status 0 means the declared scope was processed, 2 means configuration or account validation failed, and 3 means the command reported a partial result. The brief shows the search window, requested cutoff and verified-through time. A partial mail read can show last verified actions for review.

## Reproduce the fictional acceptance run

From the repository root on macOS, run the same scenario with each authenticated agent. The inspection uses the bundled fictional mailbox, the real PDFKit extractor and a temporary card directory. These runs make agent inference calls and verify the reported decisions against the fixtures.

```sh
python3 -B -m tests.run_gmail_acceptance --runner claude
python3 -B -m tests.run_gmail_acceptance --runner codex
```

The runner checks the morning list at two cutoffs, the Atlas PDF and reply preview, agreement between full and incremental reads, the saved revision history, and recovery when mail coverage ends before the requested cutoff.

## Refresh a fictional Atlas case card

Use a new temporary store for this local prototype. Run the first command to create the card, then run the second command twice. The first run reads two original bodies. The next reads the correction, and the repeat reads zero bodies. The current and previous revisions are in `cards/atlas.md` under the temporary store. The same card command also accepts an explicitly enrolled Gmail connector case.

```sh
store=$(mktemp -d)
python3 -m okf_memory.case_card --config fixtures/gmail_brief/demo.json --case atlas --as-of 2026-11-04T08:09:00Z --store "$store" --runner codex
python3 -m okf_memory.case_card --config fixtures/gmail_brief/demo.json --case atlas --as-of 2026-11-04T08:10:00Z --store "$store" --runner codex
```

To see what happens when newer mail is unavailable, rerun the second command with
`--as-of 2026-11-10T00:00:00Z`. This cutoff exceeds the fixture's coverage.
The command exits 3 and reports `current_status: unknown`. The `last_verified`
object contains the saved checkpoint, revision, actions and source links when
the prior sources are still in scope. If their membership cannot be confirmed,
the field is null. A partial refresh leaves the saved card untouched.

## Preview a reply locally

Add `--reply-preview` to `case-status` to see a reply template and its source links. For example:

```sh
python3 -m okf_memory.cli case-status --config fixtures/gmail_brief/demo.json --case atlas --as-of 2026-11-06T16:00:00Z --reply-preview
```

Bracketed text marks the response or dependency for the operator to resolve. The preview appears for verified actions that our desk owns. Cases with incomplete evidence or items requiring review hold the preview. Use Gmail to compose and send the reviewed reply.

## Use the local handoff from Apps Script triage

Save one `okf-triage-v1` JSON line from the authorized fictional Apps Script execution log in a private file. Use its exact `as_of` value with the enrolled Gmail configuration:

```sh
python3 -m okf_memory.cli morning-brief --config "$BRIEF_CONFIG" --runner codex --as-of "$CUTOFF" --card-store "$PRIVATE_CARD_DIR" --triage-report "$PRIVATE_TRIAGE_JSON" --reply-preview
```

The CLI rereads Gmail metadata, verifies the new source set for the case, and passes the corresponding state as a preliminary hint. A missing or mismatched hint leaves the Gmail-based assessment in place. The same command saves the local card and displays the editable reply preview and source links.

## Save one reply draft from the morning brief

Use a private live configuration with one Gmail thread enrolled for the selected case. Add the approved correspondent as `draft_recipient` in that case entry. Both runners use the existing signed-in Codex Gmail connection to save drafts. With the `gmail-enrolled` adapter, the separate read-only GWS connection supplies the brief.

```sh
python3 -m okf_memory.cli morning-brief --config "$BRIEF_CONFIG" --runner codex --save-draft example-case
```

Use `--runner claude` for Claude Code. The command shows the morning brief for that case and saves an editable reply in its Gmail conversation when one verified reply is due. It uses the reply template by default. To supply your own text, add `--draft-body-file "$PRIVATE_REPLY_FILE"` with a private UTF-8 text file. Open the Gmail link, review the recipient and body, fill any placeholders, and send it yourself.

The CLI reuses an identical verified draft and preserves other existing drafts. Incomplete coverage, disputed evidence, and multiple replies due stop draft creation. If Gmail cannot confirm the save, inspect the conversation before retrying. The reply stays due until the owner sends it.

## Simulate action-needed notifications

Save a complete fictional `morning-brief --format json` report locally and pass it to `python3 -m okf_memory.notification_preview --brief first-report.json`. Save that output locally, then pass it as `--previous first-preview.json` with the next report from the same case scope. The output lists new and retired notices plus the checkpoint for the next simulation. A partial or ambiguous brief holds the last verified checkpoint. Use `--disabled` to pause the simulation. This preview has no Slack connection.

To exercise the private-destination and receipt checks, add `--mock-delivery mock-destination.json` to both commands. Use a fictional operator and destination, for example `{"operator":"demo","destination":{"id":"fixture-private","private":true,"members":["demo"]},"next_outcome":"unknown"}`. The next run suppresses attempts already in the receipt journal. Add an unknown notice ID to `observed_deliveries` to simulate a later confirmation of delivery. This updates the receipt without resending the notice.

## Read enrolled Gmail threads

For on-demand case routing, add exact Gmail label IDs to a case's `routing_labels` array with the `gmail` or `fixture` adapter. Continue to configure the allowed threads, message IDs, or intake label as before. Routing labels classify only mail already inside that scope. If multiple approved cases match a message or labels route one enrolled thread to different cases, the report asks for review. Excluded mail is skipped before routing. Use explicit thread-to-case enrollment for recurring card refresh.

For an approved real-mail pilot, use a separate configuration with the intended account, a provider label ID or an explicit allowlist, selected cases and authorized thread expansion. The Gmail adapter uses fixed read-only GWS command routes and checks the authenticated identity before fetching mail. Configure exclusion label IDs as used by the account. Real mailbox data may only be passed to an agent after the operator has approved that exact scope and data path. The fixture commands above require no Gmail connection.

For a live refresh from the common CLI, set `adapter` to `"gmail-connector"` in a private configuration outside the repository. Set the expected `account`, `thread_expansion` to `"enrolled"`, and list the same native Gmail thread IDs in `thread_ids` and the appropriate `cases` entries. Include older threads in `enrolled_threads` when they must stay in scope. Use the agent authorization settings below. Both runners use the Gmail connection of the installed Codex CLI. This route reads plain-text mail and checks the account. A thread returning the 100-message limit is reported as partial. The connector retrieves the enrolled conversations in memory and filters excluded messages before classification. The `scope.messages_read` field counts eligible messages available to the brief. For a named case PDF, the connector can use original bytes supplied in the Gmail message. For separately stored PDFs, the CLI rechecks the parent and requests the original file from the Gmail connector. A failed download reports partial coverage with a link to the conversation.

```sh
python3 -m okf_memory.cli morning-brief --config "$BRIEF_CONFIG" --runner claude --format json
python3 -m okf_memory.cli morning-brief --config "$BRIEF_CONFIG" --runner codex --format json
```

For a recurring Gmail case, use the same morning command with a selected case and a private local card directory outside the repository. The first invocation creates the card. Subsequent runs check its retained sources and send only new bodies from that case to the classifier. The other cases still use their original mail. If the card cannot be verified, the brief marks that case for review. The connector currently transfers the whole enrolled thread on each check. In JSON output, `scope.case_card.connector_messages_received` counts those messages and `scope.case_card.new_bodies_read` counts new bodies used for the card. Replace the example case ID with an explicitly enrolled case.

```sh
python3 -m okf_memory.cli morning-brief --config "$BRIEF_CONFIG" --runner codex --card-case maple --card-store "$PRIVATE_CARD_DIR"
```

For native Gmail reads, select `"adapter": "gmail-enrolled"` in the private configuration. Every selected thread must appear in both `thread_ids` and `enrolled_threads` and map to exactly one case. Use the approved read-only GWS profile via `GOOGLE_WORKSPACE_CLI_CONFIG_DIR`. Use a separate private card directory when switching adapters. With this adapter, supplying only `--card-store` keeps one card per case. Omitting that option reads all eligible bodies. Both commands check the authenticated account, exclusion labels and thread membership. A changed or missing retained source requires review. The command counts messages in `scope.messages_read` and lists card revisions and body counts in `scope.case_cards`.

```sh
python3 -m okf_memory.cli morning-brief --config "$BRIEF_CONFIG" --runner "$RUNNER" --card-store "$PRIVATE_CARD_DIR"
```

A private coordinator can pass an explicitly scoped Gmail connector capture to the same command. Use `adapter: "gmail-snapshot"`, a local `snapshot` manifest, the exact thread IDs mapped to cases, and an approved account and agent data path. The manifest carries `source: "gmail_connector"`, the verified account, the exact thread IDs, `verified_through`, and message metadata with locally captured body paths. Run with `--as-of` at the verified capture time or an earlier cutoff. Recapture before asking about newer messages. A capture is temporary input and belongs outside the repository.

For real Gmail inputs, set `allow_gmail_to_agent` to true and list the approved providers in `approved_gmail_runners`, for example `["claude", "codex"]` when both are authorized. Omitting the list preserves the original Claude-only route. Both classifiers receive the same selected evidence. The common reader constructs the original links. The default models are Sonnet for Claude Code and `gpt-6.2-sol` for Codex. Use the respective configuration keys `model` and `codex_model` to override them. Both use `effort`, which defaults to `medium`.

### Draft a scheduled recruiting reply after Slack delivery

This scheduled integration uses the legacy notification journal. Enrollment fences old writer paths. Keep the legacy scheduler stopped in an enrolled installation until its write path is authorized. Use the interactive draft workflow above for an owner-reviewed draft.

Run `python3 -m okf_memory.recruiting_draft --config <mailbox-settings> --docs-config <drive-settings> --calendar-profile <calendar-readonly-profile> --plan <private-plan> --wait-seconds 900` from the repository with the normal Gmail read-only profile selected via `GOOGLE_WORKSPACE_CLI_CONFIG_DIR`. The optional wait polls the worker's Notifications tab for Slack acceptance. It exits when the enrolled request is handled or the wait expires. A scheduled caller can run the command without the wait.

The private plan holds `request_id`, `thread_id`, `slack_destination`, `interviewer_calendar`, `candidate_dates` (explicit Pacific weekdays when both candidates are available), and `reply_template` (with one literal `{slots}` placeholder). Keep it outside the repository. The weekday window is 10:00–17:00 Pacific and the command chooses the earliest one-hour opening on each of the first three available dates.

The worker's accepted `action_needed` Slack delivery authorizes the lookup for the enrolled request only. The existing draft workflow checks the current request, approved correspondent, Gmail label, and latest message. Matching drafts are reused. A different existing draft is left for review. The command has no send operation.

For a new request whose IDs are not known yet, replace `request_id` and `thread_id` with an exact `subject`, `counterpart` mailbox address, and timezone-qualified `not_before` timestamp. Enroll the plan before sending the request. The command resolves a single new open recruiting request and requires its accepted Slack delivery before reading availability. Ambiguous matches are held.

A macOS user LaunchAgent can invoke this command periodically with a private `--completion-file`. Once a draft is saved, reused, or held for review because a different draft already exists, the same plan is skipped on scheduled runs. Invoke without the completion file to verify replay against the existing Gmail draft. The job processes the enrolled plan when the Mac and its authorized session are available. Register a new private plan for each new request.

For unattended recruiting intake, use a private plan with `mode: "inbox"`, `not_before` (timezone-qualified rollout cutoff), `slack_destination`, and `interviewer_calendar`. The job uses the existing recruiting draft recipient list, limited to individual addresses, and ignores prior mail. Its completion journal records one result per request. A run without the completion file rechecks results against Gmail without changing the journal.

The repository documents automatic scheduling in English. One supported request is:

> Could you suggest three one-hour interview slots for both interviewers next week on Tuesday or Thursday afternoon?

“Next week” is the Monday-starting week after the Gmail receipt date in US Pacific time. The configured Pacific afternoon window is noon to 5 p.m. Include the interview duration and both candidate weekdays. When two weekdays are offered, three distinct options may include multiple non-overlapping slots on the same day. The reply is drafted in English for an English request.

English and Japanese are enabled by default and each receives a reply in the language of the request. An installation can select the languages in its private plan with `languages: ["en"]`, `["ja"]`, or `["en","ja"]`. Japanese supports the equivalent relative wording and the original explicit-date format. Unrecognized wording, conflicting conditions, and insufficient availability go to review. The manually reviewed draft workflow remains available for those requests.

Set `notify_schedule_holds: true` in the private inbox plan to queue a scheduling review notice. Deploy the matching worker notification code first. If an eligible request has incomplete or unsupported scheduling wording, the worker posts a localized checklist to the same configured Slack destination that accepted the original recruiting notice. The checklist contains a request ID and fixed reason labels. The scheduler creates no draft for these requests.

A held request is checked again when the worker records new evidence in the same thread. The clarification must come from the same approved sender. A complete restatement is supported. For recognized incomplete requests, a short clarification can also fill in the missing weekday, afternoon window or duration without changing the original receipt date used for “next week.” Other combinations remain held. Existing Gmail drafts and send restrictions continue to apply.

After a held scheduling request is resolved and the existing Gmail draft writer verifies the reply, the worker sends one draft-ready notice to the Slack destination that accepted the scheduling hold. The localized notice links to the Gmail thread. The job reuses a matching draft after an interrupted run and the notification journal suppresses repeated delivery.

When a request remains incomplete after a clarification, it stays on hold and the assistant creates no draft. The same private Slack destination receives an update listing only the remaining conditions in the original request's language. An identical list is delivered at most once per request. The worker uses its existing quiet hours and delivery rules.

If the worker leaves the original evidence pointer in place, a request with a delivered scheduling hold can also recover from an explicitly marked clarification (such as “To clarify:” or its Japanese equivalent). This path verifies the original message and one subsequent delivered message in the same thread and retains the approved sender and latest-message checks.
