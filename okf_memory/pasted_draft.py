"""Save an editable Gmail draft for one request or a pasted notification line.

The reference video's flow: a Slack notice ends with one line for the agent. The owner pastes it,
and the agent opens that thread and the case card and works from there. This command resolves the
line through the Secretary sheet, reads that one thread in full, and saves at most one unsent reply
draft through the existing draft route. It never sends mail. The draft goes to the correspondent the
worker recorded on the request (its counterpart address), and only if that address is on the case's
approved list under `draft_recipients` in the private mailbox settings, together with the case's Gmail
label. The thread must carry that label in Gmail and no other case's label.
"""

import argparse
import json
import re
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .brief import _reply_preview, build_brief
from .drive_memory import GWSWorkspace, StorageInconsistentError, WorkspaceError
from .gmail_draft import save_draft
from .label_cards import case_config
from .mail_reader import RUNNERS, BriefConfig, BriefConfigError, GmailReader, MailUnavailable
from .secretary_sheet import SecretarySheet, SheetError

PENDING = ("open", "review")
_THREAD = re.compile(r"[0-9a-f]{6,32}")
_REQUEST_ID = re.compile(r"[0-9a-f]{24}")
_CASE_LABEL = re.compile(r"Case/(?!Review$)[^/\s][^/]{0,60}")
_ADDRESS = re.compile(r"[^\s@<>,;]+@[^\s@<>,;]+\.[^\s@<>,;]+")
_DOMAIN = re.compile(r"@[^\s@<>,;]+\.[^\s@<>,;]+")
PUBLIC_DOMAINS = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com",
                  "yahoo.co.jp", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com"}


def draft_recipients(path):
    """The approved correspondents and Gmail label per case, from the private mailbox settings.

    Each entry is {"to": [address or "@domain", ...], "label": "Case/<Name>"}; one address may be given
    as a plain string. A draft goes to the request's own correspondent, and only when it is on this list.
    The list and label live here, not in the editable Secretary sheet, so the sheet alone can never widen
    which threads are read or who a draft is addressed to.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = data.get("draft_recipients", {})
    if not isinstance(entries, dict):
        raise BriefConfigError("draft_recipients must map case IDs to approved addresses and a label.")
    approved = {}
    for case, entry in entries.items():
        to, label = (entry.get("to"), entry.get("label")) if isinstance(entry, dict) else (None, None)
        to = [to] if isinstance(to, str) else to
        valid = isinstance(to, list) and bool(to) and all(
            isinstance(item, str) and (_ADDRESS.fullmatch(item) or (
                _DOMAIN.fullmatch(item) and item[1:].casefold() not in PUBLIC_DOMAINS)) for item in to)
        if not valid or not isinstance(label, str) or not _CASE_LABEL.fullmatch(label):
            raise BriefConfigError(f"draft_recipients.{case} needs \"to\" (approved addresses or company @domains) "
                                   f"and a \"label\" of the form Case/<Name>.")
        approved[case] = {"to": [item.casefold() for item in to], "label": label}
    return approved


def approved_recipient(entry, pending):
    """The one correspondent the open requests name, if the case's approved list allows it."""
    named = {item["counterpart_address"].casefold() for item in pending if item.get("counterpart_address")}
    plain = [item for item in entry["to"] if not item.startswith("@")]
    if not named and len(entry["to"]) == 1 and len(plain) == 1:
        return plain[0]  # rows made before the worker recorded addresses
    if len(named) != 1:
        raise SheetError("The line's open requests do not name exactly one correspondent address.")
    address = named.pop().strip()
    # One plain address only: anything that could carry a second recipient is refused before matching.
    if not _ADDRESS.fullmatch(address) or address.count("@") != 1:
        raise SheetError("The request's correspondent address is malformed.")
    if address in entry["to"] or "@" + address.partition("@")[2] in entry["to"]:
        return address
    raise BriefConfigError("The request's correspondent is not on the case's approved draft list.")


def gmail_thread_labels(base, thread):
    """The label names on a thread's messages, through Gmail read methods only."""
    reader = GmailReader(base)
    names = {item.get("id"): item.get("name") for item in reader._get(["labels", "list"]).get("labels", [])}
    data = reader._get(["threads", "get"], id=thread, format="minimal")
    return {names.get(label) for message in data.get("messages", []) for label in message.get("labelIds", [])}


def draft_from_line(sheet, base, recipients, line, now, *, body=None, build=build_brief, save=save_draft,
                    thread_labels=None, expected_request=None, body_from_report=None, exact_request_id=None):
    found = sheet.lookup(line, now)
    if exact_request_id is not None and [item["request_id"] for item in found["requests"]] != [exact_request_id]:
        raise SheetError("The draft request must match exactly one ToDo row.")
    pending = [item for item in found["requests"] if item["state"] in PENDING]
    if not pending:
        raise SheetError("The line's requests are all settled; there is nothing to reply to.")
    if expected_request is not None:
        request, thread_id = expected_request
        if (found["case"] != "recruiting" or len(pending) != 1
                or pending[0]["request_id"] != request or pending[0]["thread_id"] != thread_id
                or pending[0]["kind"] != "reply_needed" or pending[0]["state"] != "open"):
            raise SheetError("The enrolled recruiting request is no longer open in the expected thread.")
    threads = {item["thread_id"] for item in pending}
    if len(threads) != 1 or not _THREAD.fullmatch(next(iter(threads))):
        raise SheetError("The line's open requests are not in exactly one Gmail thread.")
    case, thread = found["case"], threads.pop()
    # A line about mail the owner owes gets a reply; a line about a wait gets a reminder (reference video 18:20).
    kinds = {item["kind"] for item in pending}
    if len(kinds) != 1 or not kinds <= {"reply_needed", "awaiting_reply"}:
        raise SheetError("The line's open requests mix replies owed and waits; paste one of them.")
    nudge = kinds == {"awaiting_reply"}
    if case not in recipients:
        raise BriefConfigError(f"No approved draft recipient is set for case {case}.")
    to = approved_recipient(recipients[case], pending)
    # The sheet names the thread, but Gmail and the private settings decide it: the thread must carry the
    # case's approved label and no other case's label, so an edited sheet cannot point the read or the draft
    # at any other thread in the mailbox.
    label = recipients[case]["label"]
    labels = (thread_labels or (lambda t: gmail_thread_labels(base, t)))(thread)
    if label not in labels:
        raise SheetError(f"The line's thread does not carry the {label} label in Gmail.")
    others = sorted(name for name in labels if name and _CASE_LABEL.fullmatch(name) and name != label)
    if others:
        raise SheetError(f"The line's thread also carries another case's label ({', '.join(others)}).")
    config = case_config(base, case, case, [thread])
    config = replace(config, cases={case: {**config.cases[case], "draft_recipient": to}})
    report = build(config, now, None, False, None)
    if exact_request_id is not None:
        actions = [item["id"] for item in report["theirs" if nudge else "ours"] if item["case"] == case]
        if actions != [exact_request_id]:
            raise SheetError("The verified Gmail action does not match this exact draft request.")
    preview = _reply_preview(report)
    result = {"case": case, "thread_link": found["thread_link"], "card_link": found["card_link"],
              "requests": [item["request_id"] for item in pending], "coverage": report["coverage"],
              "replies_due": len(report["ours"]), "preview": preview, "draft": "reminder" if nudge else "reply"}
    if body_from_report is not None:
        body = body_from_report(report, preview)
    try:
        result["gmail_draft"] = save(config, case, report, preview, body, **({"nudge": True} if nudge else {}))
    except (BriefConfigError, MailUnavailable) as error:
        result["gmail_draft"] = {"status": "held", "issue": str(error)}
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, type=Path, help="private mailbox settings with draft_recipients")
    parser.add_argument("--docs-config", required=True, type=Path)
    parser.add_argument("--runner", choices=RUNNERS, default="claude")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--request-id", help="the exact request ID from the Secretary sheet")
    target.add_argument("--line", help="the pasted notice or digest line")
    parser.add_argument("--draft-body-file", type=Path, help="optional private UTF-8 reply text")
    args = parser.parse_args(argv)
    if args.request_id is not None and not _REQUEST_ID.fullmatch(args.request_id):
        parser.error("--request-id must be 24 lowercase hexadecimal characters")
    line = f"request {args.request_id}" if args.request_id is not None else args.line
    try:
        base = BriefConfig.load(args.config, args.runner)
        docs = json.loads(args.docs_config.read_text(encoding="utf-8"))
        sheet = SecretarySheet(GWSWorkspace(docs["gws_config_dir"]), docs["sheet_id"])
        body = None
        if args.draft_body_file:
            raw = args.draft_body_file.read_bytes()
            if len(raw) > 8192:
                raise BriefConfigError("The draft body is over 8 KiB.")
            body = raw.decode("utf-8")
        result = draft_from_line(sheet, base, draft_recipients(args.config), line,
                                 datetime.now(timezone.utc), body=body, exact_request_id=args.request_id)
    except (BriefConfigError, SheetError, StorageInconsistentError, WorkspaceError, OSError, KeyError, ValueError) as error:
        print(f"Pasted draft: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["gmail_draft"].get("status") not in ("held",) else 3


if __name__ == "__main__":
    raise SystemExit(main())
