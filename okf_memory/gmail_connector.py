"""Read the explicitly enrolled Gmail threads using the signed-in Codex connector."""

import asyncio
from http.client import HTTPException, HTTPSConnection
import json
import re
import tempfile
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from .mail_reader import (
    Attachment, BriefConfigError, MailUnavailable, Mail, Snapshot, MAX_MESSAGES, MAX_PDF_BYTES, _decode,
    _direction, _in_window, _parts, _sender_address, gmail_thread_url,
)
from .models import SourceRef, SourceVerificationState

_THREAD_LIMIT = 100


def _hosted_pdf(url, size):
    if not isinstance(url, str) or not 0 < size <= MAX_PDF_BYTES:
        raise MailUnavailable("The connector returned an invalid PDF download.")
    target = urlsplit(url)
    if (target.scheme != "https" or not re.fullmatch(r"[a-z0-9-]+\.oaiusercontent\.com", target.netloc)
            or not re.fullmatch(r"/files/[a-zA-Z0-9_-]+/raw", target.path) or target.fragment or not target.query):
        raise MailUnavailable("The PDF download location could not be verified.")
    # The connector supplies a short-lived URL. Never forward Gmail credentials or follow redirects.
    connection = HTTPSConnection(target.netloc, timeout=20)
    try:
        connection.request("GET", target.path + "?" + target.query)
        response = connection.getresponse()
        if response.status != 200:
            raise MailUnavailable("The connector's PDF download was unavailable.")
        data = response.read(size + 1)
        if len(data) != size:
            raise MailUnavailable("The PDF bytes do not match the size reported by Gmail.")
        return data
    except (HTTPException, OSError, ValueError):
        raise MailUnavailable("The connector's PDF download did not complete.") from None
    finally:
        connection.close()


async def _with_connector(account, operation, *, allow_draft=False):
    # The transport never starts a model turn or exposes a mail-send method.
    with tempfile.TemporaryDirectory(prefix="okf-reader-") as folder:
        proc = await asyncio.create_subprocess_exec(
            "codex", "app-server", "--stdio", cwd=folder, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024,
        )
        serial = 0

        async def request(method, params):
            nonlocal serial
            serial += 1
            proc.stdin.write((json.dumps({"id": serial, "method": method, "params": params}) + "\n").encode())
            await proc.stdin.drain()
            while line := await proc.stdout.readline():
                msg = json.loads(line)
                if msg.get("id") == serial and ("result" in msg or "error" in msg):
                    if "error" in msg:
                        break
                    return msg["result"]
            raise MailUnavailable("The Gmail connector request did not complete.")

        try:
            await request("initialize", {"clientInfo": {"name": "okf_mail_reader", "version": "1"},
                                         "capabilities": {"experimentalApi": True}})
            proc.stdin.write(b'{"method":"initialized"}\n')
            session = await request("thread/start", {"cwd": folder, "ephemeral": True, "sandbox": "read-only",
                                                     "approvalPolicy": "never"})
            async def call(tool, args):
                allowed = {"gmail.get_profile", "gmail.list_labels", "gmail.batch_read_email_threads",
                           "gmail.read_email_thread", "gmail.read_email", "gmail.read_attachment"}
                if tool not in allowed and not (allow_draft and tool == "gmail.create_draft"):
                    raise MailUnavailable("The Gmail tool is outside this workflow's scope.")
                result = await request("mcpServer/tool/call", {"threadId": session["thread"]["id"],
                                       "server": "codex_apps", "tool": tool, "arguments": args})
                if result.get("isError") or not isinstance(result.get("structuredContent"), dict):
                    raise MailUnavailable("The Gmail connector could not verify the requested source.")
                return result["structuredContent"]

            async def check_account():
                profile = await call("gmail.get_profile", {})
                if profile.get("email", "").casefold() != account:
                    raise BriefConfigError("The connected Gmail account does not match the configuration.")

            async def resource(uri):
                # Resource reads use the installed app ID, distinct from its tool namespace.
                connector_ids = set()
                cursor = None
                for _ in range(10):
                    page = await request("app/list", {"threadId": session["thread"]["id"],
                                                      "limit": 100, "cursor": cursor})
                    connector_ids.update(app["id"] for app in page["data"] if app.get("name") == "Gmail")
                    cursor = page.get("nextCursor")
                    if not cursor:
                        break
                if cursor or len(connector_ids) != 1:
                    raise MailUnavailable("The Gmail app for the PDF resource could not be identified.")
                result = await request("mcpServer/resource/read", {
                    "threadId": session["thread"]["id"], "server": "codex_apps",
                    "connectorId": connector_ids.pop(), "uri": uri,
                })
                entries = result["contents"]
                if len(entries) != 1 or entries[0].get("uri") != uri:
                    raise MailUnavailable("The connector could not verify the original PDF resource.")
                return _decode(entries[0].get("blob"))

            await check_account()
            result = await operation(call, resource)
            await check_account()
            return result
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            # Drain a buffered or oversized RPC response before waiting for exit.
            await proc.communicate()


async def _exclusions(call):
    labels = await call("gmail.list_labels", {"label_names": ["AI Memory / Exclude", "exclude"]})
    return {row["id"] for row in labels["labels"]
            if row["name"].casefold() in {"ai memory / exclude", "exclude"}}


async def _fetch(account, threads):
    async def fetch(call, resource):
        excluded = await _exclusions(call)
        data = await call("gmail.batch_read_email_threads",
                          {"thread_ids": sorted(threads), "max_messages": _THREAD_LIMIT})
        return data["responses"], excluded

    return await _with_connector(account, fetch)


async def _download_pdf(config, message, attachment):
    ref = message.source.ref_id

    async def download(call, resource):
        exclusions = config.exclude_labels | await _exclusions(call)
        parent = await call("gmail.read_email", {"message_id": ref, "format": "full"})
        if (parent.get("id") != ref or parent.get("thread_id") != message.thread
                or message.thread not in config.thread_ids or set(parent["label_ids"]) & exclusions):
            raise MailUnavailable("Gmail could not confirm the parent message is still in scope.")
        parts = list(_parts(parent["payload"]))
        part = parts[int(attachment.locator)]
        if (part.get("read_attachment_supported") is not True or part.get("filename") != attachment.name
                or part.get("mime_type") != "application/pdf" or part["body"].get("size") != attachment.size):
            raise MailUnavailable("Gmail could not confirm the selected PDF part.")
        args = {"message_id": ref}
        identifier = part["body"].get("attachment_id")
        truncated = part.get("attachment_id_truncated") or part["body"].get("attachment_id_truncated")
        if isinstance(identifier, str) and identifier and not truncated and not identifier.endswith(("...", "…")):
            args["attachment_id"] = identifier
        elif sum(p.get("filename") == attachment.name for p in parts) == 1:
            args["filename"] = attachment.name
        else:
            raise MailUnavailable("Gmail could not uniquely identify the PDF by filename.")
        result = await call("gmail.read_attachment", args)
        uri = result.get("file_uri")
        if isinstance(uri, dict):
            if (result.get("message_id") != ref or result.get("filename") != attachment.name
                    or result.get("size_bytes") != attachment.size or result.get("mime_type") != attachment.mime_type
                    or uri.get("file_name") != attachment.name or uri.get("mime_type") != attachment.mime_type
                    or ("attachment_id" in args and result.get("attachment_id") != args["attachment_id"])):
                raise MailUnavailable("The connector's download does not match the selected PDF.")
            return await asyncio.to_thread(_hosted_pdf, uri.get("download_url"), attachment.size)
        if not isinstance(uri, str) or not uri:
            raise MailUnavailable("Gmail did not provide the original PDF resource.")
        return await resource(uri)

    return await _with_connector(config.account, download)


class ConnectorReader:
    def __init__(self, config):
        self.config = config
        self._pdf_bodies = {}

    def read(self, end, selected_case=None, *, retained=None, rebuild=False):
        self._pdf_bodies.clear()
        pdf_bodies = {}
        cfg = self.config
        threads = {t for t in cfg.thread_ids if not selected_case or cfg.thread_cases[t] == selected_case}
        start = end - timedelta(days=cfg.lookback_days)
        if not threads:
            return Snapshot(end, start, end)
        try:
            rows, exclusions = asyncio.run(asyncio.wait_for(_fetch(cfg.account, threads), timeout=75))
            if len(rows) != len(threads) or {t["id"] for t in rows} != threads:
                raise MailUnavailable("Gmail did not return exactly the enrolled threads.")
            messages, seen, verified = [], set(), set()
            for thread in rows:
                items = thread["messages"]
                if not items or len(items) >= _THREAD_LIMIT or len(seen) + len(items) > MAX_MESSAGES:
                    raise MailUnavailable("The connector could not establish complete thread coverage.")
                for item in items:
                    ref, tid = item["id"], item["thread_id"]
                    if tid != thread["id"] or not re.fullmatch(r"[0-9a-f]+", ref) or ref in seen:
                        raise MailUnavailable("Gmail returned an inconsistent message reference.")
                    seen.add(ref)
                    labels = set(item["label_ids"])
                    date = datetime.fromtimestamp(int(item["internal_date"]) / 1000, timezone.utc)
                    if labels & (cfg.exclude_labels | exclusions) or not _in_window(cfg, tid, date, start, end):
                        continue
                    payload = item["payload"]
                    headers = {h["name"].casefold(): h["value"] for h in payload["headers"]}
                    direction = _direction(headers.get("from", ""), [headers.get("to", ""),
                                           headers.get("cc", "")], cfg.identities)
                    if direction == "unknown" or (direction == "outgoing") != ("SENT" in labels):
                        raise MailUnavailable("Gmail could not confirm a message direction.")
                    if retained is not None and ref in retained:
                        previous = retained[ref]
                        if (tid, date, direction) != (previous.thread, previous.date, previous.direction):
                            raise MailUnavailable("Gmail could not verify a retained source against the card.")
                        verified.add(ref)
                        if not rebuild:
                            continue
                    part = next((p for p in _parts(payload) if p.get("mime_type") == "text/plain"
                                 and not p.get("filename")), None)
                    if part is None:
                        raise MailUnavailable("An enrolled message lacks supported plain text.")
                    body = part["body"].get("content")
                    if body is None:
                        body = _decode(part["body"]["base64_url_content"]).decode("utf-8")
                    if not isinstance(body, str) or len(body.encode()) > 256 * 1024:
                        raise MailUnavailable("An enrolled message exceeds the supported text limit.")
                    source = SourceRef(ref, "gmail", date.isoformat(), verification_state=SourceVerificationState.VERIFIED)
                    attachments = []
                    if selected_case:
                        for index, part in enumerate(_parts(payload)):
                            if part.get("mime_type") != "application/pdf" or not part.get("filename"):
                                continue
                            pdf_body = part.get("body") or {}
                            attachment = Attachment(part["filename"], "application/pdf",
                                                    pdf_body.get("size"), str(index))
                            attachments.append(attachment)
                            pdf_bodies[(ref, attachment.locator)] = part
                    messages.append(Mail(source, tid, date, direction, body, gmail_thread_url(cfg.account, tid),
                                         tuple(attachments), sender=_sender_address(headers.get("from", ""))))
            if retained is not None and verified != retained.keys():
                raise MailUnavailable("A retained Gmail source is missing or outside the current scope.")
            self._pdf_bodies = pdf_bodies
            return Snapshot(end, start, end, messages, connector_messages_received=len(seen))
        except BriefConfigError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError, asyncio.TimeoutError):
            raise MailUnavailable("The direct Gmail connector is unavailable or returned incomplete data.") from None

    def attachment(self, message, attachment):
        part = self._pdf_bodies.get((message.source.ref_id, attachment.locator))
        if part is None or attachment not in message.attachments:
            raise MailUnavailable("The PDF is outside the verified case read.")
        if type(attachment.size) is not int or not 0 < attachment.size <= MAX_PDF_BYTES:
            raise MailUnavailable("The PDF size is outside the supported range.")
        body = part["body"]
        content = body.get("base64_url_content")
        if content:
            data = _decode(content)
        elif part.get("read_attachment_supported") is True:
            try:
                data = asyncio.run(asyncio.wait_for(_download_pdf(self.config, message, attachment), timeout=75))
            except BriefConfigError:
                raise
            except (IndexError, KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError, asyncio.TimeoutError):
                raise MailUnavailable("The connector could not read the separately stored PDF.") from None
        elif body.get("attachment_id"):
            raise MailUnavailable("Gmail lists this PDF separately and does not advertise a supported download.")
        else:
            raise MailUnavailable("Gmail listed the PDF but did not supply its bytes.")
        if len(data) != attachment.size:
            raise MailUnavailable("The PDF bytes do not match the size reported by Gmail.")
        return data, message.url
