# Operate selectable Gmail notifications

Use the existing Secretary spreadsheet and Apps Script editor. The outbound adapters cover Slack, Teams Workflows and Zoom Team Chat. Use a provider for live delivery only after qualifying the exact destination and audience on your account. Google Chat can remain a legacy destination. An audience can be Off. The selector leaves Gmail and its case cards available.

## Before an enrolled rollout

Review the deployed worker and the actual trigger, and identify every older Apps Script copy, Python CLI, card updater, recruiting scheduler and direct Sheet writer. Stop admitting older notification or task-state writes and drain admitted runs. Keep those copies and manual write paths fenced. The Mac recruiting scheduler imports a separate installed package. An unloaded job alone does not fence future admission.

Turn off the worker in Control. In the Apps Script editor, stage one JSON operation in the Script Property `ROUTING_CHANGE` and run `routingOperator`. The execution result is available in the editor log. Use `{"action":"preview"}` first, optionally supplying the proposed `policy`. Preview reads counts and preserves legacy rows. After the exact fence and intended rollout have been approved, enroll with `{"action":"enroll","expected":0,"writersDrained":true,"fenceEvidence":"reviewed-fence-id"}`. The initial revision is Off. An interrupted initial enrollment can resume with the same attestation while Control is Off. Existing routing tables must be preserved. Never delete the Control marker or routing history to force rollback.

## Qualify and select a connection

Use opaque identifiers for parts of the configuration such as the recipient, workspace, destination and credential version. Store actual URLs and tokens only in the existing Script Properties. Verify actual conversation membership and choose an expiration based on the period for which those recipients can be established. When membership or credential changes, pause that scope and requalify the revised binding. Set `notifications.enabled` to true in the existing notification settings for automated dispatch.

Example group for a single recipient. The example identifiers and property names are fictional.

```json
{
  "approved": ["person-a"],
  "recipients": ["person-a"],
  "membershipEvidence": "membership-review-id",
  "membershipUntil": "2026-12-15T18:00:00Z",
  "selection": {
    "connection": "office-notices",
    "channel": "zoom",
    "workspace": "office",
    "conversation": "approved-chat",
    "version": "v1",
    "urlProperty": "ZOOM_NOTICE_URL",
    "tokenProperty": "ZOOM_NOTICE_TOKEN"
  }
}
```

Slack and Teams use their own URL property without a token property. Zoom uses the Team Chat Incoming Webhook token and its own `ZOOM_*_TOKEN` property. The Teams adapter uses the URL-authenticated Workflows trigger and an Adaptive Card. Tenant-authenticated trigger variants require separate qualification. A staged connection cannot receive operating notices merely because it exists.

- For an approved external test, use `action: "test"` with the current `expected` policy revision, the `audience` ID, the full `group`, and an opaque fictional `reference`. Include `legacy: true` only when qualifying a retained legacy group. The body is fixed fictional text.
- Observe that exact fictional reference in the intended provider app. Use `action: "observe"` with the same identifying fields and an additional `observation` reference for the reviewed recipient and destination. If a fictional test is unresolved, check the provider before any decision. A manual `retry_test` needs a fresh reference and separate `nonDeliveryEvidence`.
- Apply a full policy with `action: "apply"`, the current `expected` revision and an audit `reference`. Set `policy.timezone` to the existing Apps Script project timezone. Map audience IDs to groups in `policy.audiences`. Map each retained legacy destination to its own group in `policy.legacy`. Define one case disposition in `policy.cases`, for example `"pine":{"mode":"enrolled","grants":{"audience-a":["subject","age"]}}`. The other modes are `legacy` and `review`. The supported optional fields are `subject`, `counterpart`, `snippet`, `age` and `due`. The case and request references identify the notice. Cases without an unambiguous grant are held.
- To stop one audience, use `action: "off"` with its `audience` ID, current `expected` and a `reference`. For rollback use `action: "pause_all"` with `expected` and `reference`. This keeps all routing and mail evidence. Messages already accepted cannot be recalled. Never resume with an old sender that ignores those records.

## Verify the owner-only Slack channel automatically

For an already selected and observed Slack binding with one approved recipient, the installed Slack bot can check membership using `groups:read`. Authorize that scope on the existing app and keep its bot token in the existing `SLACK_BOT_TOKEN` Script Property. The app must be in the intended private channel. Use the existing webhook, approved audience and worker trigger. Slack's [private-channel read scope](https://docs.slack.dev/reference/scopes/groups.read/) grants basic information for private channels where the app is a member.

With production approval, stage `{"action":"enable_slack_membership","audience":"owner","expected":11,"reference":"confirmed-owner-slack-channel"}` with the actual audience and current revision. This reads Slack and pins the bot's Slack user ID against the existing workspace, channel, recipient and webhook binding. It preserves the original notification start time and accepted journal. The active route and its matching registered alias use freshly verified membership in place of the manual expiration. Off still stops delivery.

Look for `slack_membership_verified` in status and the time-driven worker log. The worker repeats the check immediately before a notice is posted. A changed or unconfirmed destination, recipient or bot stops delivery and appears as `slack_membership_unconfirmed` in RoutingHolds. No provider fallback occurs. Fix the approved channel or bot and verify status before using it again. To roll back the runtime, put the affected audience Off before restoring the previous source. Manual assurance dates remain applicable to routes using manual verification.

## Check status and recover

Run the `status` operation. RunLog shows notification errors independently of the provider. RoutingAttempts retains the pinned route, HTTP status and delivery state. RoutingHolds identifies unconfirmed source scopes and closures. RoutingCommands shows whether each submitted Python task edit was applied or rejected. An accepted provider response establishes endpoint acceptance. Qualification requires actual visible receipt separately.

If a provider may have received a notice, use its receipt prefix and the private journal to identify the exact attempt. With reviewed evidence, select `confirm_acceptance` or `confirm_non_delivery` using `expected`, the full `attempt` ID and an `observation` reference. A qualified retry applies to the same still-authorized binding only. Historical legacy receipts remain in Notifications. To establish a historical predecessor for a new closure, `map_legacy_predecessor` requires the exact legacy `legacyDelivery` key, its `destination`, the independently verified `audience`, `recipientMappingConfirmed: true`, `expected` and a `reference`. Ambiguous rows stay in the legacy journal.

Fenced routing currently holds legacy Slack replies and automatic recruiting on both Python entry points. Keep a legacy-only installation if those interactions are required today. In fenced mode the head agent can submit an authorized no-reply-needed request, then confirm its application in RoutingCommands. A draft never completes a task.

## Run controls from Codex or Claude Code

Use the owner's existing conversation and the configured private mailbox and Drive settings. Deploy the reviewed worker, then use the protected operator action `enable_chat_controls` with `expected` and a `reference`. To make an already observed connection available for selection, use the protected operator action `register_approved_route` with the same `audience` and verified `group`, current `expected` revision and a separate `reference`. Registering a connection leaves the current primary in place. On a first Teams connection, verify the authorized organizational Workflows environment and the intended private conversation before preparing provider changes.

```sh
python3 -m okf_memory.secretary_sheet --docs-config "$DRIVE_SETTINGS" routing-status
python3 -m okf_memory.secretary_sheet --docs-config "$DRIVE_SETTINGS" pause-reminders --case-id example-case --expected-revision "$REVISION"
python3 -m okf_memory.secretary_sheet --docs-config "$DRIVE_SETTINGS" resume-reminders --all --expected-revision "$REVISION"
python3 -m okf_memory.secretary_sheet --docs-config "$DRIVE_SETTINGS" select-route --audience owner --connection example-teams --expected-revision "$REVISION"
python3 -m okf_memory.secretary_sheet --docs-config "$DRIVE_SETTINGS" route-command-status --command-id "$COMMAND_ID"
python3 -m okf_memory.secretary_sheet --docs-config "$DRIVE_SETTINGS" reminder-command-status --command-id "$COMMAND_ID"
python3 -m okf_memory.pasted_draft --config "$MAILBOX_SETTINGS" --docs-config "$DRIVE_SETTINGS" --runner codex --request-id "$REQUEST_ID"
```

Read the current revision before each change. Pause or resume one case with `--case-id`, or control the separate global gate with `--all`. Global resume leaves case pauses, request-level no-reply state and exclusions in force. Use `--off` in place of `--connection` to stop an audience. A CLI receipt begins as queued. Read the command receipt and authoritative status after the worker processes it. The CLI reports configured routes. The Apps Script status operation evaluates current provider proofs and reports held routes and inconclusive attempts. For a draft, use `--runner claude` in Claude Code. The existing recipient, label, current thread and draft checks run before saving. Open the resulting Gmail draft to edit and send it yourself.

## Link a ToDo to the end of a Calendar meeting

Use an existing authorized Google Calendar reader to look up the exact event in the exact calendar. Save the checked event fields `id`, `status`, `start.dateTime`, `end.dateTime` and `endTimeUnspecified` (if returned) as a private JSON object. Use one timed, confirmed occurrence and the calendar's actual ID. For a recurring meeting, read its specific occurrence rather than the series. Check the ToDo's request ID and `updated_at` before linking.

```sh
python3 -m okf_memory.secretary_sheet --docs-config "$DRIVE_SETTINGS" set-calendar-meeting \
  --request-id "$REQUEST_ID" --expected-updated-at "$TODO_UPDATED_AT" \
  --calendar-id "$CALENDAR_ID" --event-id "$EVENT_ID" --event-json "$EVENT_JSON"
python3 -m okf_memory.secretary_sheet --docs-config "$DRIVE_SETTINGS" calendar-meeting-status --command-id "$COMMAND_ID"
```

Wait for the worker's `applied` receipt. The worker checks the confirmed end time at dispatch. At that instant and later it omits the request from the enrolled Slack morning digest. The ToDo stays in its current state and can still receive individual notices or be closed by the usual reply workflow. Other destinations and the command-line morning report continue to use the ToDo state. The ledger records only a hash of the Calendar identity and the UTC cutoff. Calendar details are never included in the Slack payload.

This uses the end time from the event lookup. The worker has no Calendar access and does not refresh the link automatically. For a moved event, read the updated occurrence and link it again using the current ToDo revision. For a cancellation or an incorrect link, call `set-calendar-meeting --request-id "$REQUEST_ID" --expected-updated-at "$TODO_UPDATED_AT" --clear` and check its receipt. Clearing restores normal digest eligibility for an open item. Without a valid registered cutoff, the worker uses normal digest eligibility. All-day events and unspecified end times cannot be linked.

## Verify one Slack or Teams notification from the existing clock trigger

Use a verified private conversation with one recipient and a current observed binding. Select that connection for the test audience. After scoped approval for the fictional send, stage `arm_scheduled_test` with `channel` (`slack` or `teams`), `audience`, `expected`, a fresh fictional `reference` and a UTC `expires` timestamp within the next day. For routes using manual assurance, the timestamp must precede its expiry. Allow an ordinary execution outside quiet hours. The existing trigger must be present and unambiguous. Changing the routing policy supersedes the armed test. A manual worker run cannot consume it. The fictional message uses fixed text with the reference and no Gmail content.

The worker reserves this occurrence once. A timeout or interrupted write stays visible for reconciliation and does not send again. Check Apps Script Executions for the time-driven run, `routingStatus().scheduled_test` and the exact attempt in RoutingAttempts, then verify the reference in the intended conversation. An endpoint acceptance and a worker execution need separate visible-receipt evidence. The test uses the existing clock trigger documented by [Google Apps Script](https://developers.google.com/apps-script/guides/triggers/events#time-driven_events).
