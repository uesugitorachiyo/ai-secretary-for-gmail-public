# Secretary worker v1 (Google Apps Script)

The worker runs on Google's servers on a time-driven trigger. It finds new mail exchanged with the configured correspondents, labels each thread by case, and keeps reply state in the ToDo sheet. It never sends, drafts, forwards, trashes, deletes or shares anything. It can also send notices to Slack, Microsoft Teams and Google Chat, and save attachments to Drive. Both are off by default. The design and decisions are in the [specification](../../docs/spec.md) and the [plan](../../docs/plan.md).

Include `JapaneseTranslations.gs` with the worker files. It provides localized strings and patterns used at runtime.

## What one run does

1. Takes the script lock. If another run holds it, the run writes a `skipped` RunLog row and exits.
2. Verifies the secretary folder and spreadsheet, reads the Control switch, and exits when it is off.
3. Verifies the connected Gmail account.
4. Reads the Index tab. Creates any missing label for the registered cases, the parent label and the review label. It never creates or changes labels outside the parent.
5. Searches mail exchanged with the correspondents, and mail sent to the intake addresses, after the checkpoint, with an overlap. It also reads new messages in threads with a request that is open or changed in the last 14 days, up to `maxTrackedThreads` threads. It skips message IDs already recorded. It processes at most `maxMessagesPerRun` messages, oldest first, and stops early when the run budget is used.
6. For each message, it reads metadata first. Excluded, out-of-scope and earlier mail is recorded without reading the body.
7. Builds a minimized input: masked subject, sender domain and the first 1,000 characters of the authored text with quoted history removed. Email addresses, phone numbers, URLs and key-like strings are masked. Key-like strings are known key formats (private key blocks, web tokens, bot tokens, common provider prefixes), any value after a label such as `password:` or `APIキー：`, and any other unbroken run of 24 or more letters and digits that mixes both. Masking is a safety net, not a guarantee: do not send keys by email.
8. Asks the judgment API in one call:
   - which case the message belongs to, or, in a labeled thread, whether it still fits that case. When the correspondent is listed under exactly one case in the Index's optional `addresses` column, that case is used without this question.
   - for incoming mail, whether a reply is needed (two choices: a reply is needed, or none is, so FYI and thank-you mail no longer splits the answer and lands in review)
   - for mail the owner sent, whether it asks for something
9. Applies the case label, or `Case/Review` when the answer is uncertain, below the confidence threshold or conflicting. Mail matching no case stays unlabeled.
10. Updates the ToDo tab:
    - A reply from the other side closes every open request of that kind in the thread. The worker assumes the respondent has read the thread. If something stays unanswered, the next message reopens it.
    - Each new row keeps the subject as written (key-like strings hidden), the counterpart's address and the first 140 characters of the body (links, addresses, phone numbers and key-like strings hidden). Rows opened before these columns existed get them from Gmail on a later run, up to 20 per run.
    - When the sender already has one open request in the thread, the judgment API is also asked whether the message corrects it, withdraws it or leaves it. A correction keeps the row and its request ID. A withdrawal marks it `withdrawn`. Two or more open requests from the sender, or an uncertain answer, go to review.
    - A new ask from the owner marks earlier open waits in the thread `superseded`, so one reply from the other side closes the wait. Requests from the other side are never replaced.
    - New requests get the common CLI's request ID.
11. Appends WorkerState rows. If notifications are enabled, delivers them (see below). Then appends a RunLog row. RunLog counts superseded and withdrawn rows under `todo_closed`.

A transient judgment failure (HTTP 429 or 5xx) is retried on later runs. After `maxAttempts` failures, the thread goes to review. Other failures go to review at once. Each review logs a fixed reason phrase, never mail content, in the Apps Script execution log. Nothing is closed or dropped silently. If the head agent changed a ToDo row during the run, the worker leaves that row alone and logs `todo_conflict`.

## Configuration

Script Properties:

| Property | Content |
|---|---|
| `WORKER_CONFIG` | JSON configuration (below). Private. |
| `GEMINI_API_KEY` | Judgment API key. Private. For real mail, use a key from a paid-tier (billing-enabled) project. |
| `NOTIFY_CONFIG` | Optional. The `notifications` block as its own JSON, so it can change without editing `WORKER_CONFIG`. Use one place, not both. |
| Webhook URL properties | One per notification destination, named by its `urlProperty`. Private; entered by the owner. |
| `SECRETARY_FOLDER_ID`, `SECRETARY_SHEET_ID` | Set by `setupSecretary`. |

`WORKER_CONFIG` example with fictional values:

```json
{
  "account": "owner@example.test",
  "correspondents": ["sender@fictional.test", "@partner.test"],
  "inboundAddresses": ["contact@yourbusiness.test"],
  "excludedAddresses": ["@othermailbox.test"],
  "startAfter": "2026-11-01T00:00:00Z",
  "intervalMinutes": 60,
  "minConfidence": 0.8,
  "excludedLabels": ["AI Memory / Exclude"]
}
```

`correspondents` lists whose mail is read. Each entry is one address, or `@domain` for every address at exactly that domain; subdomains need their own entry. Public mail domains such as `@gmail.com`, and the mailbox's own domain, are refused as whole-domain entries, because they would take in unrelated people's mail.

`inboundAddresses` (optional) lists your own receiving addresses, such as a website's contact address that forwards to this mailbox. Incoming mail sent to one of them (To, Cc or Delivered-To) is read whoever sent it. Once the worker has labeled a thread or holds a request in it, later messages in that thread are read too, so your reply to an enquirer and their answer are followed. The same rules apply as for correspondents, and the mailbox address itself is refused.

`excludedAddresses` (optional) lists addresses or `@domain` entries whose mail another mailbox handles. A message is skipped, before its body is read or judged, when one of them is its sender or appears in To, Cc or Delivered-To. This wins over correspondents, intake addresses and tracked threads. Mail forwarded here from another Gmail account carries that account in Delivered-To, so excluding the account excludes everything it forwards. The same entry rules apply, and the mailbox address itself is refused.

Optional keys and their defaults are `excerptChars` (1000), `maxMessagesPerRun` (20), `overlapMinutes` (60), `maxAttempts` (3), `runBudgetMs` (240000), `folderName` (`Claude Secretary`), `labelParent` (`Case`), `reviewLabel` (`Case/Review`), `maxTrackedThreads` (30) and `model` (`gemini-decision-1`). `intervalMinutes` accepts 1, 5, 10, 15 or 30, or 60 times 1, 2, 4, 6, 8 or 12.

## Setup, start and stop

1. Create a dedicated Apps Script project with this folder's files. The planned route is `gws script +push`, which needs the Apps Script API and its scope approved. Pasting into the editor is the fallback.
2. Set `WORKER_CONFIG` and `GEMINI_API_KEY`.
3. Run `setupSecretary` once and grant the manifest's scopes. It creates the folder and the `Secretary` spreadsheet with the Index, ToDo, Attachments, WorkerState, RunLog and Control tabs. The switch starts off.
4. Have the head agent write the Index rows: case ID, label under `Case/` and routing description.
   Optional: write `addresses` in Index cell G1, and in each row list the correspondents whose mail always belongs to that case (addresses or company `@domain` entries, separated by commas). This works like a Gmail filter, and also for mail you send. It routes only mail already in scope through `correspondents` or `inboundAddresses`. A public mail domain such as `@gmail.com` stops the run. A correspondent listed under two cases is judged by the AI as usual, and a thread that already has a case label keeps it.
5. Set Control `enabled` to `TRUE`, then run `installTrigger`.

To stop at once, set Control `enabled` to `FALSE`; the next run exits before reading mail. To stop completely, run `removeTrigger`. Restarting continues from the recorded checkpoint.

## Attachments (worker v2)

Off unless `WORKER_CONFIG` sets `saveAttachments` to `true`. Use a test mailbox before enabling attachment storage.

- **Which mail.** Incoming mail from a correspondent, once its case is known: labeled, or inheriting the thread's case. Mail held for reply-state review still has its attachments filed, because its case is known. Unlabeled, review-routed and owner-sent mail is not read for attachments.
- **Which files.** PDF, Word, Excel, CSV, PowerPoint, images and plain text, at most `attachMaxBytes` (25 MB) each.
  - Inline images (an inline disposition, or a Content-ID without an `attachment` disposition) and images under `attachMinImageBytes` (30 KB) are signatures and logos. They are skipped without a ledger row.
  - Other types are recorded as `skipped: type`, and larger files as `skipped: size`. Neither is downloaded.
- **Where.** `<secretary folder>/<case>/Attachments/YYYY-MM-DD_<name>`. The worker creates no sharing permissions. Under `drive.file` the worker sees only folders it made, so it makes one folder per Index case (one Drive query per run, also with saving off). The head agent puts the case card in that same folder and never makes case folders itself.
- **Ledger.** One Attachments row per file: case, file name, Drive link, source message, sender address and name, received time, the mail's subject and Gmail link, SHA-256 and status (`saved`, `duplicate`, `skipped: type`, `skipped: size` or `failed`). A file whose SHA-256 is already saved in the same case is recorded as `duplicate` and points to the saved copy. Processing a message again adds no second row. The readable copy is the Attachment Ledger tab (below).
- **Limits.** At most `attachMaxFilesPerRun` (20) files or `attachMaxBytesPerRun` (100 MB) per run. Once either is reached, the run ends as `partial` and the next run continues.
- **Failures.** A file that cannot be downloaded or stored gets a `failed` row, and RunLog shows `attach_failed`. The mail work goes on. The head agent can still read the attachment from Gmail.
- **Refiling.** A `failed` row is retried in place when its message is processed again, never as a second row. After a fix, run `refileAttachments(days)` by hand (default 7 days): it files the attachments of mail already processed and logs how many messages it checked and files it saved.
- **Reading on the Mac.** `python3 -m okf_memory.case_files --docs-config <file> list --case <case>` lists a case's rows; `read --case <case> --file <name>` returns a saved PDF's text page by page.
- **No deletion.** The worker never deletes or shares a file. The owner deletes files in Drive.
- **Older spreadsheets.** A ledger with the first six or eight columns gets the missing headers from the worker itself (or from `setupAttachments`). Any other header row stops the run with a `store` error rather than being overwritten.

## The To-Do List and Attachment Ledger tabs

The worker provides two summary tabs. The worker rebuilds them from its own tabs at the end of every run, and writes only when their content changed.

- **To-Do List.** One row per request: Added, Project, To do, Contact, Address, Email (a link to the Gmail thread), Due and Status. Status is *Not started* (a reply you owe), *Waiting for reply*, *Needs review* or *Done*. Open requests come first, oldest first; settled ones stay for 7 days. "To do" is the ToDo row's `task`, or the mail subject until Claude writes one. Claude fills `task` and `due_date` from the case card in the daily card update (`label_cards`), or by `secretary_sheet set-task`. An open card item whose opening mail has no ToDo row (for example mail from before `startAfter`) gets a new row with the card's action ID, which is the worker's own request-ID scheme, so the worker tracks and closes it like its own.
- **Attachment Ledger.** One row per ledger entry, oldest first: Received, Project, From, File (a link to the saved file), Email (the mail's subject, linked to its thread) and Status. Shown only while attachment saving is on.
- **Edits do not last.** The worker rewrites both tabs. Change the ToDo tab's `task` and `due_date` instead. Values are written as plain text, never as formulas, so a mail subject cannot run in the sheet. A deleted tab comes back on the next run. A failure here never stops the mail work; RunLog shows `views_error`.

## Legacy notifications

For a new enrollment, follow the [selectable routing operator guide](../../docs/notification-routing-operator.md). This section documents the legacy notification settings before enrollment.

Notifications are off unless the `notifications` settings (in `WORKER_CONFIG` or `NOTIFY_CONFIG`) set `enabled` to `true` and at least one destination is listed. Nothing is broadcast by default.

**Events.** After each ToDo update, the worker builds common events from the ToDo tab:

| Event | When | Content version |
|---|---|---|
| `action_needed` | A "reply needed" request is open | Changes with the state, the last evidence message and the due date, so a correction gives a new notice |
| `closed` | A request that a destination was notified about is closed, withdrawn or superseded | The final state |
| `digest` | Once a day, at or after `digestHour` local time | One per day |

Notice example (fictional):

```text
🔔 From Pat Lee: this looks like it needs a reply | pine
Proof for the Pine brochure (Nov 5, 10:00)
> Two options for the cover are attached. Could you pick one by Friday…
Open in Gmail
Paste to Claude: About "Proof for the Pine brochure" in pine (Pat Lee · Nov 5 · thread 18c… · request 3fa…)
```

The frame is English. The subject and the opening words stay in the mail's own language, as written. Key-like strings are hidden in both, the opening words also hide links, addresses and phone numbers, and no notice carries an address. A closure notice reads "✅ Done: you replied to Pat Lee | pine" with the subject.

The digest starts "🕗 Good morning. Here is the mail to answer today" and lists replies you owe, replies you are waiting for, and rows needing your decision, oldest first: `• [pine] <subject> — your reply to Pat Lee, waiting 2 days · request …`. From `remindAfterDays` an item reads "stuck for"; from `escalateAfterDays` it is marked 🔥 and the digest adds "It is time to answer them" or "Shall Claude draft a reminder? Paste that line into Claude and ask." Any digest line can be pasted into the head agent. Daytime notices wait during quiet hours and go out afterwards. The digest is not held.

**Channels.** Each destination names its channel and the Script Property that holds its webhook URL. The URL is a credential: the owner enters it, and it never goes into `WORKER_CONFIG` or the sheet. The worker posts only to a URL that matches the channel's official webhook form.

| Channel | Connection | Delivered when | Unknown outcome |
|---|---|---|---|
| `slack` | Slack incoming webhook (`hooks.slack.com/services/...`) | HTTP 200 with the body `ok` | Held. Slack webhooks have no idempotency key. |
| `teams` | Teams Workflows webhook, "When a Teams webhook request is received". | HTTP 2xx | Held |
| `google_chat` | Google Chat incoming webhook. Needs a Business or Enterprise Google Workspace account. | HTTP 200 | Resent with the same `requestId`, which Google Chat treats as idempotent |

HTTP 429 and 5xx are retried on later runs, up to `maxAttempts`, and then marked `failed`. Other answers are `rejected` and not retried. A missing or malformed webhook URL holds the notice without a journal row and records `notify_config`. Posts to one destination are spaced by 1.1 seconds, for Google Chat's one message per second per space.

**Journal.** The `Notifications` tab records one row per delivery: key, destination, channel, event, content version, state, attempts and HTTP status. The delivery key combines event, content version and destination, so reruns never repeat a delivered notice and one channel's failure never holds back another. To reconcile a held `unknown` row, check the channel, then set the row's state to `accepted` or `resend`. A notification failure never changes the mail result. RunLog's `error_kind` shows the most serious notification problem: `notify_unknown`, `notify_failed`, `notify_config`, `notify_retry`, `notify_conflict` or `notify_error`.

**Configuration example** (fictional):

```json
"notifications": {
  "enabled": true,
  "digestHour": 8,
  "quietStartHour": 21,
  "quietEndHour": 7,
  "remindAfterDays": 3,
  "destinations": [
    {"id": "slack-main", "channel": "slack", "urlProperty": "SLACK_WEBHOOK_URL", "events": ["action_needed", "closed", "digest"]}
  ]
}
```

Other optional keys and their defaults: `escalateAfterDays` (5, at least `remindAfterDays`), `maxDeliveriesPerRun` (10), `maxAttempts` (3) and `maxDigestItems` (30). `events` defaults to all three types.

**Enabling.** The owner approves the destination, enters its webhook URL as the named Script Property, adds the `notifications` block, and runs `setupNotifications` once to create the `Notifications` tab. Until that tab exists, an enabled configuration records `notify_error` and sends nothing. The existing `script.external_request` scope covers webhook calls.

## Replying in Slack: "no reply needed"

The owner can reply in a notice's thread, for example "no reply needed" or "これはもう返信不要です", and that item's reminders stop. Under the morning digest, the reply must say which item it means ("the Role split one needs no reply"). The worker answers in the thread: "OK. No more reminders for "…" (case)." If it cannot tell which item or what was meant, it says so and changes nothing.

How it works: each run reads the channel's last 14 days for the worker's own notices and digests that have new thread replies, and reads only the owner's replies, newer than the last one handled. The judgment API is asked whether the reply says no reply is needed and, under a digest, which listed item it means. A "yes" sets that one ToDo row to `no_reply_needed`, the same state the head agent's command sets, so it leaves the digest and gets no further notices. Nothing else changes, and a reply is never acted on twice. Replies written before the feature was switched on are ignored. A Slack or judgment problem never stops the mail work; RunLog shows `replies_config`, `replies_retry` or `replies_error`.

Posting still goes through the webhook. Reading replies needs a Slack app with a bot token, which only the owner can create:

1. At api.slack.com/apps, open the app that owns the notification webhook (or create one from scratch in your workspace).
2. Under **OAuth & Permissions → Bot Token Scopes**, add `groups:history` for a private channel (or `channels:history` for a public one) and `chat:write`.
3. Click **Install to Workspace** (or **Reinstall**) and copy the **Bot User OAuth Token**, which starts with `xoxb-`.
4. In Apps Script, **Project Settings → Script Properties**, add `SLACK_BOT_TOKEN` with that token. It is a credential: never put it in `NOTIFY_CONFIG`, the sheet or a chat.
5. In the notification channel, type `/invite @<app name>` so the app can read the channel and answer in it.
6. Add the channel ID (channel name → details, at the bottom) and your Slack member ID (your profile → ⋮ → Copy member ID) to `NOTIFY_CONFIG`:

```json
"replies": {"channelId": "C0123ABCD", "ownerUserId": "U0123ABCD"}
```

`tokenProperty` defaults to `SLACK_BOT_TOKEN`; `enabled` defaults to true. Apps built for your own workspace keep Slack's standard reading limits; the 2025 limits apply only to apps distributed commercially outside the Slack Marketplace (docs.slack.dev, checked 2026-11-23).

For an enrolled `worker_v2` Slack route, configure `SLACK_FENCED_REPLIES_CHANNEL` with the verified private channel ID and `SLACK_FENCED_REPLIES_WEBHOOK_BOT` with the author ID of a confirmed webhook delivery in that channel. The webhook author and the bot used to post acknowledgements can differ. The active route must have live owner-only Slack membership verification. The worker checks the sender, the accepted delivery receipt, and current case eligibility before changing a request. On first activation it records a starting point for new replies.

Use `No reply needed` in an individual notice thread. For a digest with several items, add the exact item ID, for example `No reply needed for 0123456789abcdef01234567`. A reply under a digest with several items and no ID asks which item to stop. The scheduled digest and mail intake run on their existing schedule.

## Scopes

| Scope | Why |
|---|---|
| `gmail.modify` | Apply labels to threads and create labels. Google documents that this scope also authorizes sending. The code has no send-type call, and the test fails if one appears. |
| `drive.file` | Create and use the worker's own folder and spreadsheet only |
| `script.external_request` | Call the judgment API and, when enabled, the approved webhook destinations |
| `script.scriptapp` | Install and remove the time-driven trigger |

## Limits

Consumer accounts allow 6 minutes per run and 90 minutes of trigger time per day (Apps Script quotas page, checked 2026-11-21). RunLog records each run's elapsed time, so the daily total can be checked. If Google stops the triggers for the day, the next runs continue from the checkpoint. A search page returns up to 100 messages, and a run lists at most `maxListPages` pages.

**Data use.** Each new message's minimized excerpt goes to the judgment API. On Gemini's Free tier, Google may use inputs to improve its products and reviewers may read them, so use a paid tier for real mail. A planned `agent` mode will let the head agent judge instead, with no external judgment API.

If the judgment API rejects a batched request, each message in the batch goes to review and the worker records the error in RunLog.

## Tests

```sh
node worker.test.cjs
```

The offline test uses simulated Gmail, Drive, Sheets, trigger and judgment services. It checks:

- the absence of send-type and sharing calls, and the exact manifest scopes
- request IDs and thread links against the Python CLI
- masking and quote removal
- setup, the off switch and triggers
- routing: unlabeled, review, label inheritance, a new thread in an existing case, conflicts
- reply state: closing, thanks opening no wait, a later owner ask replacing the earlier wait, corrections keeping their request ID, withdrawals by either side, one reply closing every open request in the thread, FYI mail labeled without review
- retries and failures, account mismatch, the lock, batching across runs, and a concurrent ToDo edit
- Slack replies: configuration checks, a first run that only sets the starting point, the owner's reply under a notice, a digest reply naming its item, an unclear or unsure reply answered without a change, other members' replies and replies under a person's own messages ignored, no repeat on a rerun, a judgment outage held for the next run, stopped items leaving the digest, and a missing token or Slack error that leaves the mail work intact
- notifications: configuration checks, off by default, payload contracts for each channel, the reference layout with the subject as written and hidden keys, no address, the digest's stronger wording and plain-text form, subjects filled in for older rows without a repeat notice, deduplication across reruns, closure and correction notices, quiet hours, the daily digest, per-destination failure isolation, retries and their limit, unknown outcomes on idempotent and non-idempotent channels, rejected payloads, and refusal of foreign or missing webhook URLs
