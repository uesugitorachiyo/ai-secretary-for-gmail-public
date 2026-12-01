"""Save one explicitly selected reply draft in an enrolled Gmail thread."""

import asyncio
from datetime import datetime, timezone
from email.utils import getaddresses
from hashlib import sha256
from pathlib import Path
import re

from .gmail_connector import _THREAD_LIMIT, _exclusions, _with_connector
from .mail_reader import BriefConfigError, MailUnavailable, _parts, gmail_thread_url, timestamp
from .models import ConcurrentWriterLockError
from .storage import OKFStorage


def draft_scope(config, case):
    threads = {thread for thread, owner in config.thread_cases.items() if owner == case}
    recipient = config.cases[case].get("draft_recipient")
    if (config.adapter not in {"gmail-enrolled", "gmail-connector"} or len(threads) != 1
            or not threads <= config.enrolled):
        raise BriefConfigError("Draft saving requires one explicitly enrolled Gmail thread for the selected case.")
    if (not isinstance(recipient, str) or not re.fullmatch(r"[^\s@<>,;]+@[^\s@<>,;]+", recipient)
            or recipient.casefold() in config.identities):
        raise BriefConfigError("Set the selected case's draft_recipient to its approved correspondent.")
    return next(iter(threads)), recipient.casefold()


def _headers(message):
    relevant = {"from", "to", "cc", "bcc", "reply-to", "message-id", "in-reply-to", "subject"}
    headers = {}
    for item in message["payload"]["headers"]:
        name = item["name"].casefold()
        if name in relevant:
            if name in headers:
                raise MailUnavailable("Gmail returned ambiguous reply headers.")
            headers[name] = item["value"]
    return headers


def _addresses(*headers):
    return {address.casefold() for _, address in getaddresses(headers) if address}


def _authored_body_matches(content, body):
    normalized = (content or "").replace("\r\n", "\n").strip()
    if normalized == body:
        return True
    quote = normalized.removeprefix(f"{body}\n\n")
    return quote != normalized and re.fullmatch(r"On [^\n]+ wrote:\n(?:>[^\n]*(?:\n|$))+", quote) is not None


def _draft_matches(message, thread, account, recipient, parent_id, body):
    headers = _headers(message)
    return (message["thread_id"] == thread and set(message["label_ids"]) == {"DRAFT"}
            and _addresses(headers.get("from", "")) == {account}
            and _addresses(headers.get("to", "")) == {recipient}
            and not headers.get("cc") and not headers.get("bcc")
            and headers.get("in-reply-to") == parent_id
            and any(part.get("mime_type") == "text/plain"
                    and _authored_body_matches(part.get("body", {}).get("content"), body)
                    for part in _parts(message["payload"])))


def _message_time(message):
    return datetime.fromtimestamp(int(message["internal_date"]) / 1000, timezone.utc)


async def _save(config, thread, recipient, parent, cutoff, body, lock, nudge=False):
    url = gmail_thread_url(config.account, thread)
    intent = lock.root_dir / f"{parent}.pending"

    async def operation(call, _resource):
        async def read_thread():
            result = await call("gmail.read_email_thread", {"thread_id": thread, "max_messages": _THREAD_LIMIT})
            messages = result["messages"]
            if (result.get("id") != thread or not 0 < len(messages) < _THREAD_LIMIT
                    or any(m.get("thread_id") != thread for m in messages)):
                raise MailUnavailable("Gmail could not verify complete coverage of the selected thread.")
            return messages

        exclusions = config.exclude_labels | await _exclusions(call)
        messages = await read_thread()
        delivered = [m for m in messages if "DRAFT" not in m["label_ids"]]
        latest = max(delivered, key=_message_time, default=None)
        # A reply answers the correspondent's latest incoming email. A reminder (nudge) follows up the latest
        # email of the one-to-one exchange: the owner's own request, or the correspondent's promise.
        labels = set(latest["label_ids"]) if latest else set()
        outgoing = "SENT" in labels
        if (not latest or latest.get("id") != parent or _message_time(latest) > cutoff
                or sum(_message_time(m) == _message_time(latest) for m in delivered) != 1
                or labels & exclusions or (outgoing and not nudge)):
            raise MailUnavailable("The selected source is no longer the latest eligible email for this draft.")
        headers = _headers(latest)
        parent_id, subject = headers.get("message-id", ""), headers.get("subject", "")
        sender, addressee = (config.account, recipient) if outgoing else (recipient, config.account)
        if (_addresses(headers.get("from", "")) != {sender}
                or (headers.get("reply-to") and _addresses(headers["reply-to"]) != {sender})
                or _addresses(headers.get("to", "")) != {addressee}
                or headers.get("cc") or headers.get("bcc") or not re.fullmatch(r"<[^<>\s]+>", parent_id)
                or not subject or "\n" in subject or "\r" in subject):
            raise MailUnavailable("The latest email is outside the approved one-to-one reply scope.")

        profile = await call("gmail.get_profile", {})
        if profile.get("email", "").casefold() != config.account:
            raise BriefConfigError("The connected Gmail account does not match the configuration.")
        pending = [m for m in messages if "DRAFT" in m["label_ids"]]
        if pending:
            matches = len(pending) == 1 and _draft_matches(pending[0], thread, config.account, recipient, parent_id, body)
            return {"status": "reused" if matches else "existing_draft", "url": url}
        if intent.exists():
            raise MailUnavailable("A previous draft save has an unknown outcome. Check Gmail before retrying.")

        # Keep an intent until the saved reply is verified. Never retry a write with an unknown result.
        lock._write_file_safely(intent, "Draft save awaiting verification.\n")
        result = await call("gmail.create_draft", {
            "to": recipient, "subject": subject if subject.lower().startswith("re:") else f"Re: {subject}",
            "reply_message_id": parent,
            "payload": {"mime_type": "text/plain", "charset": "UTF-8", "body": {"content": body}},
            "response_fields": ["id", "message"],
        })
        created = result.get("message", {}).get("id")
        saved = [m for m in await read_thread() if m.get("id") == created]
        if not result.get("id") or len(saved) != 1 or not _draft_matches(saved[0], thread, config.account,
                                                                          recipient, parent_id, body):
            raise MailUnavailable("Gmail did not confirm the saved draft. Check the conversation before retrying.")
        return {"status": "saved", "url": url}

    try:
        result = await _with_connector(config.account, operation, allow_draft=True)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as error:
        if isinstance(error, BriefConfigError):
            raise
        raise MailUnavailable("Gmail could not verify the reply draft.") from None
    if result["status"] in {"saved", "reused"}:
        intent.unlink(missing_ok=True)
    return result


def save_draft(config, case, report, preview, body=None, nudge=False):
    """Save one reply draft, or with nudge=True one reminder to a correspondent who has not answered.

    A reminder needs the owner's own text (body): there is no template for it.
    """
    thread, recipient = draft_scope(config, case)
    actions = [row for row in report["theirs" if nudge else "ours"] if row["case"] == case]
    if preview["status"] == "needs_review":
        raise MailUnavailable("Resolve incomplete or ambiguous evidence before saving a draft.")
    if not actions:
        return {"status": "no_wait_open" if nudge else "no_reply_due"}
    if len(actions) != 1:
        raise MailUnavailable("Select a case with exactly one confirmed " + ("wait" if nudge else "reply due")
                              + " before saving a draft.")
    if nudge and body is None:
        raise BriefConfigError("A reminder draft needs its text: write it and pass it as the draft body.")
    evidence = actions[0]["sources"]
    latest = max(evidence, key=lambda source: timestamp(source["date"]))
    parent = latest["id"]
    if not re.fullmatch(r"[0-9a-f]+", parent) or latest["verification"] != "verified":
        raise MailUnavailable("The selected action lacks a verified Gmail source.")
    if body is None:
        body = next(d for d in preview["drafts"] if d["action_id"] == actions[0]["id"])["body"]
    content = body.replace("\r\n", "\n").strip()
    if not content or len(content.encode("utf-8")) > 8192 or "\x00" in content:
        raise BriefConfigError("Provide a nonempty UTF-8 draft body of at most 8 KiB.")
    scope_key = sha256(f"{config.account}\n{thread}".encode()).hexdigest()
    lock = OKFStorage(Path.home() / ".cache" / "open-agent-memory" / "gmail-drafts" / scope_key)
    try:
        lock.root_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock.acquire_lock(holder="gmail-draft")
    except (OSError, ConcurrentWriterLockError):
        raise MailUnavailable("The local Gmail draft lock is unavailable. No draft write was attempted.") from None
    try:
        return asyncio.run(asyncio.wait_for(_save(config, thread, recipient, parent,
                                                  timestamp(report["verified_through"]), content, lock, nudge),
                                            timeout=60))
    except (OSError, asyncio.TimeoutError):
        raise MailUnavailable("The Gmail draft operation did not finish. Check Gmail before retrying.") from None
    finally:
        lock.release_lock()
