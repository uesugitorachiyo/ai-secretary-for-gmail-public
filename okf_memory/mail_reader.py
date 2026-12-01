"""Read-only mailbox sources for the on-demand Gmail brief."""

from __future__ import annotations

import base64
import binascii
import json
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import SourceRef, SourceVerificationState

MAX_MESSAGES = 300
MAX_PDF_BYTES = 5 * 1024 * 1024
_EXCLUDED = {"AI Memory / Exclude", "exclude", "TRASH", "SPAM", "DRAFT"}


RUNNERS = ("claude", "codex", "antigravity")
_DEFAULT_MODELS = {"claude": ("model", "sonnet"), "codex": ("codex_model", "gpt-6.2-sol"),
                   "antigravity": ("antigravity_model", "gemini-4-neon-medium")}


class BriefConfigError(ValueError):
    """The requested mailbox scope or account could not be established."""


class MailUnavailable(RuntimeError):
    """A read could not establish complete coverage."""


def timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", value
    ):
        raise BriefConfigError("Use an RFC3339 date/time with a timezone.")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        raise BriefConfigError("Invalid date/time.") from None


def _strings(value, name):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise BriefConfigError(f"{name} must be an array of nonempty strings.")
    return frozenset(value)


@dataclass(frozen=True)
class BriefConfig:
    path: Path
    adapter: str
    account: str
    identities: frozenset
    zone: ZoneInfo
    lookback_days: int
    message_ids: frozenset
    thread_ids: frozenset
    label: str | None
    enrolled: frozenset
    cases: dict
    thread_cases: dict
    exclude_labels: frozenset
    fixture: Path | None
    model: str
    effort: str
    runner: str = "claude"
    case_labels: dict = field(default_factory=dict)
    output_language: str | None = None  # the language Claude writes action text in; None keeps the mail's wording

    @classmethod
    def load(cls, path, runner="claude"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise BriefConfigError("Could not read the JSON brief configuration.") from None
        if not isinstance(data, dict):
            raise BriefConfigError("The configuration must be a JSON object.")
        adapter = data.get("adapter", "fixture")
        account = data.get("account", "")
        if adapter not in ("fixture", "gmail", "gmail-snapshot", "gmail-connector", "gmail-enrolled") or not isinstance(account, str) or not re.fullmatch(r"[^\s@]+@[^\s@]+", account):
            raise BriefConfigError("Choose a mailbox adapter and expected account.")
        try:
            zone = ZoneInfo(data.get("timezone", "UTC"))
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise BriefConfigError("Use a valid IANA timezone.") from None
        lookback = data.get("lookback_days", 14)
        if type(lookback) is not int or not 1 <= lookback <= 366:
            raise BriefConfigError("lookback_days must be between 1 and 366.")
        message_ids = _strings(data.get("message_ids", []), "message_ids")
        thread_ids = _strings(data.get("thread_ids", []), "thread_ids")
        enrolled = _strings(data.get("enrolled_threads", []), "enrolled_threads")
        label = data.get("label_id")
        if (label is not None and (not isinstance(label, str) or not label)) or not (message_ids or thread_ids or label):
            raise BriefConfigError("Specify a label ID or an explicit message or thread allowlist.")
        expansion = data.get("thread_expansion", "none")
        if expansion not in ("none", "enrolled") or ((thread_ids or enrolled) and expansion != "enrolled"):
            raise BriefConfigError("Explicit thread reads require thread_expansion=enrolled.")
        if not enrolled <= thread_ids:
            raise BriefConfigError("Every enrolled thread must be on the explicit thread allowlist.")
        cases, thread_cases, case_labels = data.get("cases"), {}, {}
        if not isinstance(cases, dict) or not cases:
            raise BriefConfigError("Configure at least one case.")
        for key, case in cases.items():
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", key) or not isinstance(case, dict):
                raise BriefConfigError("Invalid case ID or case definition.")
            if not isinstance(case.get("name"), str) or not case["name"].strip():
                raise BriefConfigError("Every case requires a display name.")
            _strings(case.get("aliases", []), "aliases")
            for label_id in _strings(case.get("routing_labels", []), "routing_labels"):
                case_labels.setdefault(label_id, set()).add(key)
            for thread in _strings(case.get("threads", []), "case threads"):
                if thread in thread_cases:
                    raise BriefConfigError("A thread cannot be assigned to more than one case.")
                thread_cases[thread] = key
        fixture = None
        if case_labels and adapter not in ("fixture", "gmail"):
            raise BriefConfigError("Label routing requires the fixture or on-demand Gmail reader.")
        if adapter != "fixture" and data.get("allow_gmail_to_agent") is not True:
            raise BriefConfigError("Gmail requires an approved account, read scope and agent data path.")
        if runner not in RUNNERS:
            raise BriefConfigError("Choose a supported classification runner.")
        if adapter != "fixture":
            approved = _strings(data.get("approved_gmail_runners", ["claude"]), "approved_gmail_runners")
            if runner not in approved:
                raise BriefConfigError("The selected runner is outside the approved Gmail data path.")
        if adapter in ("fixture", "gmail-snapshot"):
            key = "fixture" if adapter == "fixture" else "snapshot"
            if not isinstance(data.get(key), str) or not data[key]:
                raise BriefConfigError(f"Specify the {key} manifest.")
            fixture = path.parent / data[key]
        if adapter in ("gmail-snapshot", "gmail-connector", "gmail-enrolled") and (not thread_ids or label or message_ids or set(thread_cases) != thread_ids):
            raise BriefConfigError("This Gmail adapter requires an exact allowlist of mapped threads.")
        if adapter == "gmail-enrolled" and enrolled != thread_ids:
            raise BriefConfigError("Enroll every mapped thread for native incremental reads.")
        if adapter in ("gmail-connector", "gmail-enrolled") and (len(thread_ids) > 100 or any(
                not re.fullmatch(r"[0-9a-f]+", thread) for thread in thread_ids)):
            raise BriefConfigError("Use at most 100 exact Gmail thread IDs.")
        model = data.get(*_DEFAULT_MODELS[runner])
        effort = data.get("effort", "medium")
        if not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", model) or effort not in ("low", "medium", "high"):
            raise BriefConfigError("Invalid model or effort.")
        output_language = data.get("output_language")
        if output_language is not None and (not isinstance(output_language, str)
                                            or not re.fullmatch(r"[A-Za-z][A-Za-z ()-]{1,39}", output_language)):
            raise BriefConfigError("output_language must be a language name such as Japanese or English.")
        identities = _strings(data.get("identities", []), "identities")
        if any(not re.fullmatch(r"[^\s@]+@[^\s@]+", identity) for identity in identities):
            raise BriefConfigError("Invalid mailbox identity.")
        return cls(path, adapter, account.casefold(), zone=zone, lookback_days=lookback,
                   identities=frozenset(v.casefold() for v in identities | {account}),
                   message_ids=message_ids, thread_ids=thread_ids, label=label, enrolled=enrolled,
                   cases=cases, thread_cases=thread_cases, fixture=fixture, model=model, effort=effort, runner=runner,
                   exclude_labels=_strings(data.get("exclude_labels", []), "exclude_labels") | _EXCLUDED,
                   case_labels=case_labels, output_language=output_language)

    def routing_candidates(self, thread, labels):
        mapped = self.thread_cases.get(thread)
        candidates = {mapped} if mapped else set()
        for label in labels:
            candidates.update(self.case_labels.get(label, ()))
        return candidates

    def routed_case(self, thread, labels):
        candidates = self.routing_candidates(thread, labels)
        return next(iter(candidates)) if len(candidates) == 1 else None

    def case_id(self, selector):
        matches = [key for key, case in self.cases.items() if selector.casefold() in {
            key.casefold(), case["name"].casefold(), *(a.casefold() for a in case.get("aliases", []))
        }]
        if len(matches) != 1:
            raise BriefConfigError("The case is unknown or ambiguous. Use an explicit case ID.")
        return matches[0]


@dataclass(frozen=True)
class Attachment:
    name: str
    mime_type: str
    size: int
    locator: str


@dataclass(frozen=True)
class Mail:
    source: SourceRef
    thread: str
    date: datetime
    direction: str
    body: str | None
    url: str
    attachments: tuple[Attachment, ...] = ()
    labels: frozenset[str] = frozenset()
    sender: str = ""

    def reference(self):
        return {"id": self.source.ref_id, "url": self.url, "date": self.source.date,
                "verification": self.source.verification_state.value}


@dataclass
class Snapshot:
    requested_as_of: datetime
    window_start: datetime
    verified_through: datetime | None
    messages: list[Mail] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    connector_messages_received: int | None = None


def _sender_address(sender):
    senders = {addr.casefold() for _, addr in getaddresses([sender]) if addr}
    return next(iter(senders)) if len(senders) == 1 else ""


def _direction(sender, recipients, identities):
    address = _sender_address(sender)
    targets = {addr.casefold() for _, addr in getaddresses(recipients) if addr}
    if not address:
        return "unknown"
    if address in identities and targets - identities:
        return "outgoing"
    if address not in identities and targets & identities:
        return "incoming"
    return "unknown"


def _in_window(config, thread, date, start, end):
    return date <= end and (date >= start or thread in config.enrolled)


def gmail_thread_url(account, thread):
    return f"https://mail.google.com/mail/u/?authuser={quote(account, safe='')}#all/{quote(thread, safe='')}"


class SnapshotReader:
    def __init__(self, config):
        self.config = config
        self.root = config.fixture.resolve().parent
        try:
            self.manifest = json.loads(config.fixture.read_text(encoding="utf-8"))
            if self.manifest["account"].casefold() != config.account:
                raise BriefConfigError("The mailbox account does not match the configuration.")
            if config.adapter == "gmail-snapshot":
                scope = _strings(self.manifest["thread_ids"], "captured thread IDs")
                if self.manifest.get("source") != "gmail_connector" or scope != config.thread_ids:
                    raise BriefConfigError("The Gmail capture does not match the explicit thread scope.")
                for item in self.manifest["messages"]:
                    if (item["thread"] not in scope or not re.fullmatch(r"[0-9a-f]+", item["id"])
                            or not re.fullmatch(r"[0-9a-f]+", item["thread"])):
                        raise BriefConfigError("The Gmail capture contains an out-of-scope or invalid reference.")
            self.through = timestamp(self.manifest["verified_through"])
            self.since = timestamp(self.manifest["verified_from"]) if "verified_from" in self.manifest else None
            if self.since and self.since > self.through:
                raise MailUnavailable("Invalid fixture coverage range.")
            if not isinstance(self.manifest["messages"], list):
                raise TypeError()
        except BriefConfigError:
            raise
        except (KeyError, OSError, TypeError, ValueError, AttributeError):
            raise MailUnavailable("The snapshot manifest cannot establish mailbox coverage.") from None

    def _path(self, locator):
        path = (self.root / locator).resolve()
        if not path.is_relative_to(self.root):
            raise MailUnavailable("A source path is outside the fixture directory.")
        return path

    def read(self, end, selected_case=None, *, known_ids=frozenset(), reread_known=False):
        cfg = self.config
        start = end - timedelta(days=cfg.lookback_days)
        snapshot = Snapshot(end, start, min(end, self.through))
        if self.through < end:
            snapshot.issues.append("The mailbox snapshot ends before the requested time.")
        seen, found_threads, retained = set(), set(), set()
        for item in self.manifest["messages"]:
            try:
                ref, thread = item["id"], item["thread"]
                labels = set(item.get("labels", []))
                found_threads.add(thread)
                if ref not in cfg.message_ids and thread not in cfg.thread_ids and cfg.label not in labels:
                    continue
                if ref in seen:
                    raise MailUnavailable("A message ID occurred more than once.")
                seen.add(ref)
                if labels & cfg.exclude_labels or item.get("excluded", False):
                    continue
                date = timestamp(item["date"])
                candidates = cfg.routing_candidates(thread, labels)
                if selected_case and selected_case not in candidates and not cfg.case_labels:
                    continue
                if not _in_window(cfg, thread, date, start, snapshot.verified_through):
                    continue
                if not isinstance(ref, str) or not isinstance(thread, str):
                    raise MailUnavailable("Invalid fixture message reference.")
                if ref in known_ids:
                    retained.add(ref)
                    if not reread_known:
                        continue
                path = self._path(item["path"])
                body = None
                if not cfg.case_labels or (len(candidates) == 1 and (not selected_case or selected_case in candidates)):
                    if path.stat().st_size > 256 * 1024:
                        raise MailUnavailable("A message exceeds the supported read size.")
                    body = path.read_text(encoding="utf-8")
                direction = _direction(item["from"], item["to"], cfg.identities)
                if cfg.adapter == "gmail-snapshot":
                    source = SourceRef(ref, "gmail_capture", date.isoformat(),
                                       verification_state=SourceVerificationState.VERIFIED)
                    url = gmail_thread_url(cfg.account, thread)
                    attachments = ()
                    if direction == "unknown" or (direction == "outgoing") != ("SENT" in labels):
                        raise MailUnavailable("The captured message direction conflicts with Gmail metadata.")
                else:
                    source = SourceRef(ref, "fixture_mail", date.isoformat(),
                                       verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED)
                    url = path.as_uri()
                    attachments = tuple(Attachment(**a) for a in item.get("attachments", []))
                snapshot.messages.append(Mail(source, thread, date, direction, body, url, attachments,
                                              frozenset(labels), _sender_address(item["from"])))
            except (KeyError, OSError, TypeError, ValueError, MailUnavailable):
                snapshot.issues.append("An enrolled source could not be read.")
        if not cfg.message_ids <= seen:
            snapshot.issues.append("An allowlisted message is absent from the snapshot.")
        if not cfg.thread_ids <= found_threads:
            snapshot.issues.append("An allowlisted thread is absent from the snapshot.")
        if retained != known_ids:
            snapshot.issues.append("A previously retained message is missing or outside the current scope.")
        if any(issue != "The mailbox snapshot ends before the requested time." for issue in snapshot.issues):
            snapshot.verified_through = None
        if self.since is not None and end < self.since:
            snapshot.verified_through = None
            snapshot.issues.append("The requested time precedes the available snapshot.")
        if len(snapshot.messages) > MAX_MESSAGES:
            snapshot.messages = []
            snapshot.verified_through = None
            snapshot.issues.append("The selected scope exceeds the message limit.")
        return snapshot

    def attachment(self, message, attachment):
        path = self._path(attachment.locator)
        if path.stat().st_size > MAX_PDF_BYTES:
            raise MailUnavailable("The PDF exceeds the supported read size.")
        return path.read_bytes(), path.as_uri()


def _decode(data):
    if not isinstance(data, str) or len(data) > (MAX_PDF_BYTES * 4 // 3 + 8):
        raise MailUnavailable("The message encoding could not be read.")
    try:
        return base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        raise MailUnavailable("The message encoding could not be read.") from None


def _parts(payload):
    yield payload
    if payload.get("mimeType", payload.get("mime_type", "")).startswith("multipart/"):
        for part in payload.get("parts", []):
            yield from _parts(part)


class GmailReader:
    """Calls only Gmail read methods. The operator supplies approved GWS authentication."""

    def __init__(self, config):
        self.config = config

    def _get(self, route, **params):
        try:
            process = subprocess.run(
                ["gws", "gmail", "users", *route, "--params", json.dumps({"userId": "me", **params})],
                capture_output=True, check=True, timeout=25,
            )
            result = json.loads(process.stdout)
            if not isinstance(result, dict) or "error" in result:
                raise ValueError()
            return result
        except (OSError, subprocess.SubprocessError, ValueError):
            raise MailUnavailable("Gmail read failed or timed out. Check the approved connection.") from None

    def _listed(self, start, end):
        if not self.config.label:
            return set()
        refs, tokens = set(), set()
        token = None
        while True:
            params = {"labelIds": [self.config.label], "maxResults": 100,
                      "q": f"after:{int(start.timestamp()) - 1} before:{int(end.timestamp()) + 1}"}
            if token:
                params["pageToken"] = token
            result = self._get(["messages", "list"], **params)
            refs.update(m["id"] for m in result.get("messages", []))
            token = result.get("nextPageToken")
            if not token:
                return refs
            if token in tokens or len(tokens) >= 20 or len(refs) >= MAX_MESSAGES:
                raise MailUnavailable("Gmail listing exceeded the bounded pagination limit.")
            tokens.add(token)

    def _resolved_exclusions(self):
        names = {name.casefold() for name in self.config.exclude_labels}
        return self.config.exclude_labels | {
            label["id"] for label in self._get(["labels", "list"])["labels"]
            if label["name"].casefold() in names
        }

    def _mail(self, ref, listed, start, end, selected_case, expected=None, *, exclusions=None):
        cfg = self.config
        meta = self._get(["messages", "get"], id=ref, format="metadata", metadataHeaders=["From", "To", "Cc"])
        if meta["id"] != ref:
            raise MailUnavailable("Gmail returned an unexpected message ID.")
        labels = set(meta.get("labelIds", []))
        if expected is not None and (meta["threadId"], labels) != expected:
            raise MailUnavailable("The enrolled message changed during the read.")
        if labels & (cfg.exclude_labels if exclusions is None else exclusions):
            return None
        thread = meta["threadId"]
        candidates = cfg.routing_candidates(thread, labels)
        if selected_case and selected_case not in candidates and not cfg.case_labels:
            return None
        if ref not in cfg.message_ids and thread not in cfg.thread_ids and (ref not in listed or cfg.label not in labels):
            return None
        date = datetime.fromtimestamp(int(meta["internalDate"]) / 1000, timezone.utc)
        if not _in_window(cfg, thread, date, start, end):
            return None
        url = gmail_thread_url(cfg.account, thread)
        source = SourceRef(ref, "gmail", date.isoformat(), verification_state=SourceVerificationState.VERIFIED)
        if cfg.case_labels and (len(candidates) != 1 or (selected_case and selected_case not in candidates)):
            return Mail(source, thread, date, "unknown", None, url, labels=frozenset(labels))
        content = self._get(["messages", "get"], id=ref, format="full")
        if (content["id"] != ref or content["threadId"] != thread
                or set(content.get("labelIds", [])) != labels):
            raise MailUnavailable("Message scope changed during the read.")
        payload = content["payload"]
        headers = {h["name"].casefold(): h["value"] for h in payload.get("headers", [])}
        direction = _direction(headers.get("from", ""), [headers.get("to", ""), headers.get("cc", "")], cfg.identities)
        parts = list(_parts(payload))
        text = next((p["body"]["data"] for p in parts if p.get("mimeType") == "text/plain"
                     and p.get("body", {}).get("data") and not p.get("filename")), None)
        if text is None:
            raise MailUnavailable("An authorized message has no supported plain-text body.")
        body_bytes = _decode(text)
        if len(body_bytes) > 256 * 1024:
            raise MailUnavailable("A message exceeds the supported read size.")
        attachments = tuple(Attachment(p["filename"], p["mimeType"], p["body"]["size"], p["body"]["attachmentId"])
                            for p in parts if p.get("filename") and p.get("body", {}).get("attachmentId"))
        return Mail(source, thread, date, direction, body_bytes.decode("utf-8"), url, attachments,
                    frozenset(labels), _sender_address(headers.get("from", "")))

    def read(self, end, selected_case=None):
        cfg = self.config
        start = end - timedelta(days=cfg.lookback_days)
        snapshot = Snapshot(end, start, None)
        profile = self._get(["getProfile"])
        identity = profile.get("emailAddress")
        if not isinstance(identity, str):
            raise MailUnavailable("Gmail did not return an authenticated account.")
        if identity.casefold() != cfg.account:
            raise BriefConfigError("The authenticated Gmail account does not match the configuration.")
        try:
            exclusions = self._resolved_exclusions() if cfg.case_labels else None
            listed = self._listed(start, end)
            refs = set(cfg.message_ids) | listed
            for thread in sorted(cfg.thread_ids):
                if selected_case and not cfg.case_labels and cfg.thread_cases.get(thread) != selected_case:
                    continue
                result = self._get(["threads", "get"], id=thread, format="minimal")
                if result["id"] != thread:
                    raise MailUnavailable("Gmail returned an unexpected thread.")
                refs.update(m["id"] for m in result.get("messages", []))
            if len(refs) > MAX_MESSAGES:
                raise MailUnavailable("The selected scope exceeds the message limit.")
        except (MailUnavailable, KeyError, TypeError, ValueError) as err:
            snapshot.issues.append(str(err) if isinstance(err, MailUnavailable) else "Gmail discovery returned an incomplete response.")
            return snapshot
        for ref in sorted(refs):
            try:
                message = self._mail(ref, listed, start, end, selected_case, exclusions=exclusions)
                if message is not None:
                    snapshot.messages.append(message)
            except (MailUnavailable, KeyError, TypeError, ValueError):
                if "One or more authorized messages could not be read." not in snapshot.issues:
                    snapshot.issues.append("One or more authorized messages could not be read.")
        if exclusions is not None:
            try:
                if self._resolved_exclusions() != exclusions:
                    raise MailUnavailable("Gmail exclusion labels changed during routing.")
            except (MailUnavailable, KeyError, TypeError, AttributeError):
                snapshot.messages.clear()
                snapshot.issues.append("The Gmail routing exclusions could not be reverified.")
        if not snapshot.issues:
            snapshot.verified_through = end
        return snapshot

    def attachment(self, message, attachment):
        result = self._get(["messages", "attachments", "get"], messageId=message.source.ref_id, id=attachment.locator)
        return _decode(result.get("data")), message.url


class EnrolledGmailReader(GmailReader):
    """Verify enrolled thread membership before reusing a saved message."""

    def attachment(self, message, attachment):
        if message.thread not in self.config.enrolled or attachment not in message.attachments:
            raise MailUnavailable("The PDF is outside the enrolled source scope.")
        try:
            self._verify_attachment_parent(message)
            data, url = super().attachment(message, attachment)
            self._verify_attachment_parent(message)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise MailUnavailable("The PDF source could not be verified.") from None
        if len(data) != attachment.size:
            raise MailUnavailable("The PDF bytes do not match the verified attachment size.")
        return data, url

    def _verify_attachment_parent(self, message):
        excluded = self._exclusions()
        ref = message.source.ref_id
        parent = self._get(["messages", "get"], id=ref, format="minimal")
        labels = frozenset(parent["labelIds"])
        if ((parent["id"], parent["threadId"], labels) != (ref, message.thread, message.labels)
                or labels & excluded):
            raise MailUnavailable("The PDF source changed scope during verification.")

    def _exclusions(self):
        if self._get(["getProfile"])["emailAddress"].casefold() != self.config.account:
            raise MailUnavailable("The authenticated Gmail account does not match.")
        return self._resolved_exclusions()

    def _inventory(self, threads):
        entries = {}
        for thread in sorted(threads):
            data = self._get(["threads", "get"], id=thread, format="minimal")
            if data["id"] != thread or not data["messages"]:
                raise MailUnavailable("Incomplete enrolled thread.")
            for row in data["messages"]:
                ref = row["id"]
                if (row["threadId"] != thread or not re.fullmatch(r"[0-9a-f]+", ref)
                        or ref in entries or len(entries) >= MAX_MESSAGES
                        or not isinstance(row["labelIds"], list)):
                    raise MailUnavailable("Invalid enrolled thread inventory.")
                entries[ref] = thread, frozenset(row["labelIds"])
        return entries

    def read(self, end, selected_case=None, *, retained=None, rebuild=False):
        retained = retained or {}
        start = end - timedelta(days=self.config.lookback_days)
        threads = {t for t in self.config.thread_ids
                   if selected_case is None or self.config.thread_cases[t] == selected_case}
        if not threads:
            return Snapshot(end, start, end)
        try:
            exclusions = self._exclusions()
            inventory = self._inventory(threads)
            eligible = {ref: row for ref, row in inventory.items() if not row[1] & exclusions}
            for ref, message in retained.items():
                if (ref not in eligible or eligible[ref][0] != message.thread
                        or ("SENT" in eligible[ref][1]) != (message.direction == "outgoing")):
                    raise MailUnavailable("A retained source is missing or outside the current scope.")
            messages = []
            for ref in sorted(eligible):
                if ref in retained and not rebuild:
                    continue
                message = self._mail(ref, set(), start, end, selected_case, expected=eligible[ref])
                if message is not None:
                    if (message.direction == "unknown"
                            or ("SENT" in eligible[ref][1]) != (message.direction == "outgoing")):
                        raise MailUnavailable("Unverified message direction.")
                    messages.append(message)
            if self._inventory(threads) != inventory or self._exclusions() != exclusions:
                raise MailUnavailable("The enrolled mailbox scope changed during verification.")
            return Snapshot(end, start, end, messages, connector_messages_received=len(messages))
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise MailUnavailable("Incomplete native Gmail response.") from None
