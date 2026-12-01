# Installation and operation

Start with a test mailbox and fictional data. The [worker reference](../apps-script/worker/README.md) documents runtime settings.

## Prerequisites

- A Google account with Gmail and Drive, and a Google Cloud project where the owner can enable APIs.
- On the Mac: Python 3, Node.js (for the worker's offline test), [GWS CLI](https://github.com/googleworkspace/cli) 0.22.5 or later, and Claude Code, Codex and/or Antigravity (`agy`), signed in.
- For drafts: Codex signed in with its Gmail connector. Both runners save drafts through it.
- A judgment API key for the worker (Script Property `GEMINI_API_KEY`). Review the classification provider's data terms before using real mail.
- For optional notices: a private Slack channel and the credentials described in the [notification operator guide](notification-routing-operator.md).

The owner enters every credential: keys, webhook URLs and Google consent. An agent never types them.

## Setup (one time)

### 1. Cloud project and APIs

In the Google Cloud project, enable the Gmail API, Google Drive API, Google Sheets API, Google Docs API and Apps Script API. In the account's [Apps Script settings](https://script.google.com/home/usersettings), turn on "Google Apps Script API".

### 2. Head-agent GWS profiles

Create three separate GWS profile folders, each with its own OAuth client file and consent. Keep them outside the repository.

| Profile | Scopes | Used by |
|---|---|---|
| Gmail read-only | `gmail.readonly` | Reading case mail (morning brief, card update, drafts' full read) |
| Drive memory | `drive`, `documents`, `spreadsheets` | Cards, the Index and ToDo tabs. The code limits itself to the secretary folder and an allow-list of methods. |
| Script deploy | `script.projects` | Uploading the worker |

Select a profile per command with `GOOGLE_WORKSPACE_CLI_CONFIG_DIR=<profile folder>`.

### 3. Deploy the worker

1. Create a standalone Apps Script project. Upload `apps-script/worker/` with the script-deploy profile: `gws script +push`. Read the project content back and compare it with the local files.
2. In **Project Settings → Script Properties**, the owner sets:
   - `WORKER_CONFIG`: the account, the correspondents (addresses, or `@domain` for a whole company), optional `inboundAddresses` (your own intake addresses), optional `excludedAddresses` (mail another mailbox handles), `startAfter`, `intervalMinutes`, `minConfidence` and excluded labels. See the worker README for keys and defaults. Set `startAfter` after any older mail from the same correspondents.
   - `GEMINI_API_KEY`
3. Run `setupSecretary` once in the editor and grant the four scopes. It creates the folder and the `Secretary` spreadsheet with the switch off.
4. Write one Index row per case: `case_id` (lowercase), `label` (`Case/<Name>`) and `routing_description`. The worker creates missing labels under `Case/` on its next run. Optional: head cell G1 `addresses` and list, per case, the correspondents whose mail always belongs to it (addresses or company `@domain` entries). Their mail then goes to that case without the AI choosing the case. See the [worker README](../apps-script/worker/README.md).
5. Set the Control tab's `enabled` to `TRUE`. Run `installTrigger`, then check that the Triggers page shows exactly one trigger for `runWorker`.

The example uses a 10-minute cadence (`intervalMinutes`: 10).

### 4. Optional Slack notifications

Start with Off. Use the [notification operator guide](notification-routing-operator.md) to fence existing writers, enroll routing, and qualify the intended Slack channel and exact recipients. Test delivery with fictional data before enabling any real case.

### 5. Private configuration on the Mac

Keep these outside the repository:

| File | Holds |
|---|---|
| Drive memory config (JSON) | `folder_id`, `sheet_id` and `gws_config_dir` (the drive-memory profile) |
| Mailbox settings (JSON) | The `gmail-enrolled` adapter, the account, `approved_gmail_runners` (`claude`, `codex`) and the case list. See `tests/test_label_cards.py` for the shape. |
| Draft settings (JSON) | The mailbox settings plus `draft_recipients`, mapping each case ID to `{"to": [<approved addresses or company @domains>], "label": "Case/<Name>"}`. A draft goes to the correspondent recorded on the request, and only if that address is on the case's list. It is made only in a thread that carries that label in Gmail and no other case's label; the Secretary sheet alone cannot widen this. Cases without an entry never get a draft. |

### 6. First card build

Build or refresh every case card from its label:

```sh
GOOGLE_WORKSPACE_CLI_CONFIG_DIR=<gmail read-only profile> \
python3 -m okf_memory.label_cards --config <mailbox settings> --docs-config <drive memory config>
```

Exit 0 means every case is complete or skipped (no labeled mail yet). Exit 3 means at least one case is partial; the report names it and why.

## Permissions

| Who | Scope | Why |
|---|---|---|
| Worker | `gmail.modify` | Create labels and label threads. Google says this scope also allows sending. The code has no send-type call, and the offline test fails if one appears. |
| Worker | `drive.file` | Only the worker's own folder and spreadsheet |
| Worker | `script.external_request` | The judgment API and the approved webhook |
| Worker | `script.scriptapp` | Install and remove its trigger |
| Head agent | `gmail.readonly` | Read case mail |
| Head agent | `drive`, `documents`, `spreadsheets` | Cards and the secretary sheet. The code restricts itself to allow-listed methods; nothing shares, trashes or deletes. |
| Head agent | `script.projects` | Upload the worker |
| Head agent | Codex Gmail connector, `create_draft` only | Save one unsent reply draft |

Mail text is treated as evidence, never as instructions. The worker sends the judgment API only a masked excerpt: subject, sender domain and the first 1,000 characters of authored text, with addresses, phone numbers, URLs and key-like strings masked.

## Pause and recover

Use the [notification operator guide](notification-routing-operator.md) for a case-level reminder stop, a global notification pause, or a delivery with an unknown outcome. Check the intended channel before reconciling an uncertain post.

Set Control `enabled` to `FALSE` to pause the entire worker. Check `RunLog` and the Apps Script execution log to diagnose a failed run. Use `removeTrigger` to stop scheduled runs. Inspect the original Gmail thread if a draft save reports an uncertain result.
