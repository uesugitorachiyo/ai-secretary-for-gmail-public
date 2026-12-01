// Notification events, routing and channel adapters (worker v2, gate G5).
// Off unless WORKER_CONFIG.notifications enables it and names at least one destination. Nothing is broadcast by default.
// Notices follow the reference design: who wrote, the case, the original subject as written, the first words of
// the body, a Gmail link and one line to paste into the head agent. The frame is English; the subject and the
// opening words stay in the mail's own language. Key-like strings are hidden, and addresses are never included.
// Every notice is plain text lines, so it reads the same in Slack, Teams, Google Chat or a terminal.

const NOTIFY_TAB = "Notifications";
const NOTIFY_HEADERS = ["delivery_key", "destination", "channel", "event_id", "event_type", "request_id",
  "content_version", "state", "attempts", "http_status", "updated_at"];
const NOTIFY_EVENT_TYPES = ["action_needed", "closed", "digest"];
const NOTIFY_DEFAULTS = {
  enabled: false,
  digestHour: 8,
  quietStartHour: 21,
  quietEndHour: 7,
  remindAfterDays: 3,
  escalateAfterDays: 5,
  maxDeliveriesPerRun: 10,
  maxAttempts: 3,
  maxDigestItems: 30,
  destinations: [],
  replies: null
};
const RESERVED_PROPERTIES = ["WORKER_CONFIG", "NOTIFY_CONFIG", "GEMINI_API_KEY", "SECRETARY_FOLDER_ID", "SECRETARY_SHEET_ID", "ROUTING_CHANGE", "SLACK_REPLIES_CHECKED_TS", "ROUTING_ENROLLED"];
const TERMINAL_STATES = ["closed", "withdrawn", "superseded"];
const DAY_MS = 86400000;

// Each channel: accepted webhook URLs, payload format, and how a response is classified.
// idempotent: a resend after an unknown outcome cannot create a duplicate, so it is reconciled by resending.
const CHANNELS = {
  slack: {
    // Slack incoming webhooks: POST JSON with text; success is HTTP 200 with the body "ok" (docs.slack.dev, checked 2026-11-21).
    url: /^https:\/\/hooks\.slack\.com\/services\/[A-Za-z0-9\/]+$/,
    idempotent: false,
    format: (event, cfg) => ({text: renderLines(noticeLines(event, cfg), slackLink, slackEscape)}),
    accepted: (code, body) => code === 200 && String(body).trim() === "ok"
  },
  teams: {
    // Teams Workflows webhook ("When a Teams webhook request is received"); Office 365 connectors were retired in
    // May 2026 (Microsoft Learn, checked 2026-11-21). Payload: message envelope with an Adaptive Card.
    url: /^https:\/\/[a-z0-9.-]+\.(logic\.azure\.com|api\.powerplatform\.com)(:443)?\/[A-Za-z0-9_\-\/.%?=&]+$/,
    idempotent: false,
    format: (event, cfg) => ({
      type: "message",
      attachments: [{
        contentType: "application/vnd.microsoft.card.adaptive",
        contentUrl: null,
        content: {
          type: "AdaptiveCard", version: "1.2",
          body: noticeLines(event, cfg).map((line, index) => ({type: "TextBlock", wrap: true,
            text: renderLines([line], markdownLink, text => text), weight: index ? "Default" : "Bolder"})),
          actions: event.thread_link ? [{type: "Action.OpenUrl", title: "Open in Gmail", url: event.thread_link}] : []
        }
      }]
    }),
    accepted: code => code >= 200 && code < 300
  },
  zoom: {
    url: /^https:\/\/integrations\.zoom\.us\/chat\/webhooks\/incomingwebhook\/[A-Za-z0-9_-]+$/,
    idempotent: false,
    format: (event, cfg) => renderLines(noticeLines(event, cfg), plainLink, text => text),
    accepted: code => code >= 200 && code < 300
  },
  google_chat: {
    // Google Chat incoming webhooks need a Business or Enterprise Workspace account. requestId makes the call
    // idempotent; thread.threadKey keeps a request's notices in one thread (Google Chat docs, checked 2026-11-21).
    url: /^https:\/\/chat\.googleapis\.com\/v1\/spaces\/[A-Za-z0-9_-]+\/messages\?(?=[^#]*\bkey=)(?=[^#]*\btoken=)[A-Za-z0-9_\-.%=&]+$/,
    idempotent: true,
    format: (event, cfg) => ({text: renderLines(noticeLines(event, cfg), slackLink, text => text),
      thread: {threadKey: event.request_id || event.event_id}}),
    query: key => "&messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD&requestId=" + key,
    accepted: code => code === 200
  }
};

function parseNotifyConfig(input) {
  if (input !== undefined && input !== null && !routingObject(input)) {
    throw new WorkerError("config", "notifications must be an object.");
  }
  const cfg = Object.assign({}, NOTIFY_DEFAULTS, input || {});
  if (typeof cfg.enabled !== "boolean") throw new WorkerError("config", "notifications.enabled must be true or false.");
  for (const key of ["digestHour", "quietStartHour", "quietEndHour"]) {
    if (!Number.isInteger(cfg[key]) || cfg[key] < 0 || cfg[key] > 23) {
      throw new WorkerError("config", "notifications." + key + " must be an hour from 0 to 23.");
    }
  }
  for (const key of ["remindAfterDays", "escalateAfterDays", "maxDeliveriesPerRun", "maxAttempts", "maxDigestItems"]) {
    if (!Number.isInteger(cfg[key]) || cfg[key] < 1) {
      throw new WorkerError("config", "notifications." + key + " must be a positive integer.");
    }
  }
  if (cfg.escalateAfterDays < cfg.remindAfterDays) {
    throw new WorkerError("config", "notifications.escalateAfterDays must be at least remindAfterDays.");
  }
  if (!Array.isArray(cfg.destinations)) throw new WorkerError("config", "notifications.destinations must be a list.");
  const repliesInput = cfg.replies;
  const ids = new Set();
  cfg.destinations = cfg.destinations.map(item => {
    const dest = Object.assign({events: NOTIFY_EVENT_TYPES.slice()}, item);
    if (typeof dest.id !== "string" || !/^[a-z0-9-]{1,40}$/.test(dest.id) || ids.has(dest.id)) {
      throw new WorkerError("config", "Each notification destination must have a unique lowercase id.");
    }
    ids.add(dest.id);
    if (!["slack", "teams", "google_chat"].includes(dest.channel)) {
      throw new WorkerError("config", "Destination " + dest.id + " must use channel slack, teams or google_chat.");
    }
    if (typeof dest.urlProperty !== "string" || !/^[A-Z][A-Z0-9_]{0,60}$/.test(dest.urlProperty) ||
        RESERVED_PROPERTIES.includes(dest.urlProperty)) {
      throw new WorkerError("config", "Destination " + dest.id + " must name its own Script Property for the webhook URL.");
    }
    if (!Array.isArray(dest.events) || !dest.events.length || dest.events.some(type => !NOTIFY_EVENT_TYPES.includes(type))) {
      throw new WorkerError("config", "Destination " + dest.id + " events must be action_needed, closed or digest.");
    }
    return dest;
  });
  cfg.replies = parseRepliesConfig(repliesInput, cfg.destinations);
  return cfg;
}

// Common events built from the ToDo sheet, which the worker has just updated from observed mail.
function buildEvents(todo, now, cfg, timeZone) {
  const checkedThrough = now.toISOString();
  const local = (iso, format) => Number.isFinite(Date.parse(iso)) ? Utilities.formatDate(new Date(iso), timeZone, format) : "";
  const ageDays = row => Math.max(0, Math.floor((now.getTime() - Date.parse(row.opened_at)) / DAY_MS));
  const details = row => ({request_id: row.request_id, case: row.case, kind: row.kind, counterpart: row.counterpart,
    counterpart_address: row.counterpart_address, subject: row.subject, snippet: row.snippet, opened_at: row.opened_at, opened_local: row.routing_hide_date ? "" : local(row.opened_at, "MMM d, HH:mm"),
    opened_day: row.routing_hide_date ? "" : local(row.opened_at, "MMM d"), due_date: row.due_date, thread_link: row.thread_link, thread_id: row.thread_id});
  const events = [];
  for (const row of todo) {
    if (row.kind !== "reply_needed" || !row.request_id) continue;
    // The content version leaves out the subject and opening words, so filling them in later never repeats a notice.
    const base = Object.assign(details(row), {checked_through: checkedThrough});
    if (row.state === "open") {
      events.push(Object.assign({event_id: "notice:" + row.request_id, type: "action_needed", state: "open",
        action_needed: true, content_version: sha256Hex(JSON.stringify([row.state, row.last_evidence_id, row.routing_source_due ?? row.due_date])).slice(0, 16)}, base));
    } else if (TERMINAL_STATES.includes(row.state)) {
      events.push(Object.assign({event_id: "closed:" + row.request_id, type: "closed", state: row.state,
        action_needed: false, content_version: row.routing_fenced ? sha256Hex(JSON.stringify([row.state, row.last_evidence_id])) : row.state, requires: "notice:" + row.request_id}, base));
    }
  }
  if (localHour(now, timeZone) >= cfg.digestHour) {
    const listed = (kind, state) => todo.filter(row => (!kind || row.kind === kind) && row.state === state && row.request_id)
      .sort((a, b) => Number(Boolean(a.routing_hide_age)) - Number(Boolean(b.routing_hide_age)) ||
        (a.routing_hide_age && b.routing_hide_age ? a.request_id.localeCompare(b.request_id) :
          Date.parse(a.opened_at) - Date.parse(b.opened_at)))
      .map(row => Object.assign(details(row), {age_days: row.routing_hide_age ? null : ageDays(row)}));
    const date = Utilities.formatDate(now, timeZone, "yyyy-MM-dd");
    events.push({event_id: "digest:" + date, type: "digest", date, day_label: local(checkedThrough, "EEE, MMM d"),
      content_version: "daily", action_needed: false, checked_through: checkedThrough,
      owed: listed("reply_needed", "open"), awaited: listed("awaiting_reply", "open"), review: listed("", "review")});
  }
  return events;
}

// The Mac writes only bounded reason codes. The worker chooses the destination and renders the text.
const ENGLISH_SCHEDULING_HOLD_REASONS = {dates: "candidate dates or week", weekdays: "candidate weekdays", hours: "time window",
    duration: "interview duration", confirm: "confirm the dates, time window, time zone, and duration"
};

function schedulingHoldEvents(events, journal, account) {
  const open = new Map(events.filter(event => event.type === "action_needed" && event.case === "recruiting")
    .map(event => [event.request_id, event]));
  const unique = new Map();
  for (const row of journal) {
    const base = open.get(row.request_id);
    if (!base || !row.destination || row.state !== "queued" || row.channel !== "slack") continue;
    const key = JSON.stringify([row.destination, row.event_id]);
    const remaining = row.event_type === "scheduling_remaining"
      && row.event_id === "schedule-remaining:" + row.request_id;
    if (unique.has(key) && !remaining) continue;
    if (row.event_type === "scheduling_ready" && row.event_id === "schedule-ready:" + row.request_id
        && /^(en|ja)$/.test(row.content_version) && /^[a-f0-9]{6,32}$/.test(base.thread_id)) {
      unique.set(key, {...base, event_id: row.event_id, only_destination: row.destination, only_channel: "slack",
        requires: "schedule-hold:" + row.request_id, content_version: "schedule-ready-v1",
        ready_locale: row.content_version, thread_link: threadLink(account, base.thread_id)});
      continue;
    }
    if (!remaining && (row.event_type !== "scheduling_hold" || row.event_id !== "schedule-hold:" + row.request_id)) continue;
    const match = /^(en|ja):([a-z,]+)$/.exec(row.content_version);
    if (!match) continue;
    const reasons = match[2].split(",");
    const dictionary = match[1] === "ja" ? NOTICE_TRANSLATIONS_JA.holdReasons : ENGLISH_SCHEDULING_HOLD_REASONS;
    if (reasons.length > 4 || !reasons.every(reason => Object.prototype.hasOwnProperty.call(dictionary, reason))) continue;
    unique.set(key, {...base, event_id: row.event_id, only_destination: row.destination, only_channel: "slack",
      requires: remaining ? "schedule-hold:" + row.request_id : base.event_id,
      content_version: remaining ? row.content_version : "schedule-hold-v1", hold_locale: match[1], remaining,
      hold_reasons: [...new Set(reasons)].map(reason => dictionary[reason])});
  }
  return [...unique.values()];
}

function localHour(now, timeZone) {
  return Number(Utilities.formatDate(now, timeZone, "H"));
}

function inQuietHours(hour, cfg) {
  if (cfg.quietStartHour === cfg.quietEndHour) return false;
  return cfg.quietStartHour < cfg.quietEndHour ? hour >= cfg.quietStartHour && hour < cfg.quietEndHour
    : hour >= cfg.quietStartHour || hour < cfg.quietEndHour;
}

function deliveryKey(eventId, contentVersion, destinationId) {
  return sha256Hex(JSON.stringify([eventId, contentVersion, destinationId])).slice(0, 24);
}

// Decides, per destination, which events to deliver now. The journal is per destination, so a failing channel never
// holds back another one. Returns [{dest, event, key, entry}] plus entries to mark failed.
function routeEvents(events, cfg, journal, quiet) {
  const byKey = new Map(journal.map(row => [row.delivery_key, row]));
  const deliveries = [];
  const exhausted = [];
  for (const dest of cfg.destinations) {
    for (const event of events) {
      if (event.only_destination && (dest.id !== event.only_destination || dest.channel !== event.only_channel)) continue;
      if (!dest.events.includes(event.type)) continue;
      if (quiet && event.type !== "digest") continue;
      if (event.requires && !journal.some(row => row.destination === dest.id && row.event_id === event.requires &&
          row.state === "accepted")) continue;
      const key = deliveryKey(event.event_id, event.content_version, dest.id);
      const entry = byKey.get(key);
      if (!entry || entry.state === "resend" ||
          (entry.state === "unknown" && CHANNELS[dest.channel].idempotent)) {
        deliveries.push({dest, event, key, entry});
      } else if (entry.state === "retry") {
        if ((Number(entry.attempts) || 0) >= cfg.maxAttempts) exhausted.push(entry);
        else deliveries.push({dest, event, key, entry});
      }
      // accepted, rejected and failed are final. An unknown outcome on a non-idempotent channel is held until the
      // owner or head agent checks the channel and sets the row to accepted or resend.
    }
  }
  return {deliveries, exhausted};
}

// A notice is a list of lines. A line is a string or a list of parts, and a part may carry a link. Channels
// draw links their own way; as plain text a link part is its text followed by the URL.
function renderLines(lines, link, escape) {
  return lines.map(line => [].concat(line).map(part => typeof part === "string" ? escape(part)
    : part.link ? link(part.link, escape(part.text)) : escape(part.text)).join("")).join("\n");
}

function slackLink(url, text) {
  return "<" + url + "|" + text + ">";
}

function markdownLink(url, text) {
  return "[" + text.replace(/[\[\]]/g, "") + "](" + url + ")";
}

function plainLink(url, text) {
  return text + " " + url;
}

const SNIPPET_SHOWN = 100;

function subjectOf(event) {
  return String(event.subject || "").trim() || "(no subject)";
}

// The display name, or, when the mail gave none, the part of the address before the @ (never the whole address).
function personOf(event) {
  const name = String(event.counterpart || "").trim();
  if (name && name !== "(no name)") return name;
  const local = String(event.counterpart_address || "").split("@")[0];
  return local || "(no name)";
}

// The line to paste into the head agent. Its request and thread IDs are what the agent's lookup reads.
function pasteLine(event) {
  return "Paste to Claude: About \"" + subjectOf(event) + "\" in " + event.case + " (" + personOf(event) +
    (event.opened_day ? " · " + event.opened_day : "") + " · thread " + event.thread_id + " · request " + event.request_id + ")";
}

function noticeLines(event, cfg) {
  const lines = noticeBodyLines(event, cfg);
  return event.routing_receipt ? lines.concat(["Receipt " + event.routing_receipt]) : lines;
}

function noticeBodyLines(event, cfg) {
  if (event.type === "digest") return digestLines(event, cfg);
  if (event.ready_locale) {
    const ja = event.ready_locale === "ja";
    return [ja ? NOTICE_TRANSLATIONS_JA.ready : "✅ Recruiting hold cleared and reply draft ready",
      event.thread_link ? [{text: ja ? NOTICE_TRANSLATIONS_JA.draftLink : "Review draft in Gmail", link: event.thread_link}]
        : (ja ? NOTICE_TRANSLATIONS_JA.draftFallback : "Review the draft in Gmail."),
      "Request " + event.request_id];
  }
  if (event.hold_reasons) {
    const ja = event.hold_locale === "ja";
    const title = event.remaining
      ? (ja ? NOTICE_TRANSLATIONS_JA.remaining : "⏸ Recruiting scheduling draft is still on hold")
      : (ja ? NOTICE_TRANSLATIONS_JA.held : "⏸ Recruiting scheduling draft held");
    const label = event.remaining
      ? (ja ? NOTICE_TRANSLATIONS_JA.stillNeeded : "Still needed: ")
      : (ja ? NOTICE_TRANSLATIONS_JA.missing : "Missing or needs confirmation: ");
    return [title, label + event.hold_reasons.join(ja ? NOTICE_TRANSLATIONS_JA.listSeparator : ", "),
      "Request " + event.request_id];
  }
  const who = personOf(event);
  const subject = subjectOf(event) + (event.opened_local ? " (" + event.opened_local + ")" : "");
  const gmail = event.thread_link ? [[{text: "Open in Gmail", link: event.thread_link}]] : [];
  if (event.type === "action_needed") {
    const snippet = String(event.snippet || "").trim();
    return ["🔔 From " + who + ": this looks like it needs a reply | " + event.case, subject]
      .concat(snippet ? ["> " + (snippet.length > SNIPPET_SHOWN ? snippet.slice(0, SNIPPET_SHOWN) + "…" : snippet)] : [])
      .concat(event.due_date ? ["Due " + event.due_date] : [])
      .concat(gmail, [pasteLine(event)]);
  }
  const done = {closed: "you replied to " + who, withdrawn: who + " withdrew the request",
    superseded: "a newer request from " + who + " replaced it"}[event.state] || event.state;
  return ["✅ Done: " + done + " | " + event.case, subject].concat(gmail);
}

function dayCount(days) {
  return days + (days === 1 ? " day" : " days");
}

function digestLines(event, cfg) {
  const item = (row, phrase) => {
    const hot = row.age_days >= cfg.escalateAfterDays;
    const subject = subjectOf(row);
    return [(hot ? "🔥 [" : "• [") + row.case + "] ", row.thread_link ? {text: subject, link: row.thread_link} : subject,
      " — " + phrase(row) + (row.due_date ? " · due " + row.due_date : "") + " · request " + row.request_id];
  };
  const owedPhrase = row => "your reply to " + personOf(row) + (row.age_days === null ? "" : ", " + (row.age_days === 0 ? "came in today"
    : (row.age_days >= cfg.remindAfterDays ? "stuck for " : "waiting ") + dayCount(row.age_days)));
  const awaitedPhrase = row => row.age_days === null ? "waiting for " + personOf(row) : row.age_days === 0 ? "sent to " + personOf(row) + " today"
    : "no reply from " + personOf(row) + " for " + dayCount(row.age_days);
  const reviewPhrase = row => personOf(row) + ": decide whether it needs a reply";
  const section = (title, rows, phrase, always) => {
    if (!rows.length && !always) return [];
    const shown = rows.slice(0, cfg.maxDigestItems).map(row => item(row, phrase));
    if (rows.length > shown.length) shown.push("• and " + (rows.length - shown.length) + " more");
    const heading = rows.some(row => row.age_days === null) ? title.replace(", oldest first", "") : title;
    return [heading + " (" + rows.length + ")"].concat(rows.length ? shown : ["• none"]);
  };
  const hot = rows => rows.some(row => row.age_days >= cfg.escalateAfterDays);
  const nudges = [];
  if (hot(event.owed)) nudges.push("🔥 Some replies have waited " + cfg.escalateAfterDays + " days or more. It is time to answer them.");
  if (hot(event.awaited)) nudges.push("🔥 Shall Claude draft a reminder? Paste that line into Claude and ask.");
  return ["🕗 Good morning. Here is the mail to answer today" + (event.day_label ? " (" + event.day_label + ")" : "")]
    .concat(section("Replies you owe, oldest first", event.owed, owedPhrase, true))
    .concat(section("Waiting on others, oldest first", event.awaited, awaitedPhrase, true))
    .concat(section("Needs your decision", event.review || [], reviewPhrase, false))
    .concat(nudges)
    .concat(["Paste any line into Claude to work on it."]);
}

function slackEscape(text) {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

// Returns the URL only when it matches the channel's official webhook form, so a misconfigured property can
// never send notices to another host.
function checkedWebhookUrl(channel, url) {
  if (typeof url !== "string" || !CHANNELS[channel].url.test(url.trim())) {
    throw new WorkerError("notify", "The webhook URL does not match the " + channel + " webhook form.");
  }
  return url.trim();
}

// One delivery attempt. Returns {state, httpStatus}: accepted, retry (429 or 5xx), rejected (other answers) or unknown.
function postNotice(dest, event, key, rawUrl, cfg, token = "", fenced = false) {
  const channel = CHANNELS[dest.channel];
  const checked = {url: checkedWebhookUrl(dest.channel, rawUrl) + (dest.channel === "zoom" ? "?format=message" : channel.query ? channel.query(key) : "")};
  const payload = JSON.stringify(event.type === "fictional_test" ? testNoticePayload(dest.channel, event.reference)
    : channel.format(minimizedRoutingNotice(event), cfg));
  if (fenced && payload.length * 4 > 28000) return {state: "rejected", httpStatus: ""};
  const request = {method: "post", contentType: "application/json; charset=UTF-8",
    payload, muteHttpExceptions: true, followRedirects: false};
  if (token) request.headers = {Authorization: token};
  let response;
  try {
    response = UrlFetchApp.fetch(checked.url, request);
  } catch (_error) {
    return {state: fenced ? "needs_confirmation" : "unknown", httpStatus: ""};
  }
  const code = response.getResponseCode();
  if (channel.accepted(code, response.getContentText())) return {state: "accepted", httpStatus: String(code)};
  if (fenced && dest.channel === "slack" && code === 429) {
    const header = Object.entries(response.getAllHeaders()).find(([name]) => name.toLowerCase() === "retry-after");
    const delay = header && /^[0-9]{1,7}$/.test(String(header[1])) ? Number(header[1]) : 0;
    if (delay > 0) return {state: "retryable", httpStatus: "429", retrySeconds: delay};
  }
  if (fenced && (code < 400 || code === 408 || code === 429 || code >= 500)) {
    return {state: "needs_confirmation", httpStatus: String(code)};
  }
  if (code === 429 || code >= 500) return {state: "retry", httpStatus: String(code)};
  return {state: "rejected", httpStatus: String(code)};
}

// Creates the Notifications tab once, when the owner enables notifications. The worker never creates it on its own.
function setupNotifications() {
  const env = loadEnvironment();
  verifySecretaryFiles(env.ids);
  const titles = Sheets.Spreadsheets.get(env.ids.sheetId).sheets.map(item => item.properties.title);
  if (!titles.includes(NOTIFY_TAB)) {
    Sheets.Spreadsheets.batchUpdate({requests: [{addSheet: {properties: {title: NOTIFY_TAB}}}]}, env.ids.sheetId);
    Sheets.Spreadsheets.Values.batchUpdate({valueInputOption: "RAW",
      data: [{range: NOTIFY_TAB + "!A1", values: [NOTIFY_HEADERS]}]}, env.ids.sheetId);
  }
  console.log("Notifications tab ready. Destinations configured: " + env.config.notifications.destinations.length + ".");
  return env.config.notifications.destinations.length;
}

// Run by hand while setting up. Reports each destination's webhook URL shape without revealing the URL:
// whether it is set, whether it matches the channel's form, the host and first path segment, and its length.
function checkNotifyDestinations() {
  const env = loadEnvironment();
  const report = env.config.notifications.destinations.map(dest => {
    const raw = env.props.getProperty(dest.urlProperty);
    const value = typeof raw === "string" ? raw : "";
    const shape = value.trim().match(/^(https?):\/\/([^\/?#]+)(\/[^\/?#]*)?/);
    return {
      destination: dest.id, channel: dest.channel, property: dest.urlProperty, set: value.length > 0,
      matchesForm: CHANNELS[dest.channel].url.test(value.trim()),
      scheme: shape ? shape[1] : "", host: shape ? shape[2] : "", firstPathSegment: shape && shape[3] ? shape[3] : "",
      length: value.length, surroundingSpace: value !== value.trim(),
      unexpectedCharacters: /[^A-Za-z0-9:\/._\-%?=&]/.test(value.trim())
    };
  });
  console.log(JSON.stringify(report));
  return report;
}

function verifyNotifyTab(sheetId) {
  const titles = Sheets.Spreadsheets.get(sheetId).sheets.map(item => item.properties.title);
  if (!titles.includes(NOTIFY_TAB)) throw new WorkerError("store", "Run setupNotifications first.");
  const row = readRows(sheetId, NOTIFY_TAB + "!A1:" + columnName(NOTIFY_HEADERS.length) + "1")[0] || [];
  if (NOTIFY_HEADERS.some((title, index) => row[index] !== title)) {
    throw new WorkerError("store", "The Notifications tab has unexpected headers.");
  }
}

// Runs after the ToDo update. Returns a summary; never throws for one channel's failure.
function runNotifications(env, now) {
  const cfg = env.config.notifications;
  const summary = {status: "off", accepted: 0, retry: 0, unknown: 0, rejected: 0, failed: 0, held: 0,
    misconfigured: 0, conflicts: 0};
  if (!cfg.enabled || !cfg.destinations.length) return summary;
  const sheetId = env.ids.sheetId;
  verifyNotifyTab(sheetId);
  const timeZone = Session.getScriptTimeZone();
  const journal = readTable(sheetId, NOTIFY_TAB);
  const todo = readTable(sheetId, "ToDo").filter(row => !env.config.excludedThreadIds.has(row.thread_id));
  const events = buildEvents(todo, now, cfg, timeZone);
  events.push(...schedulingHoldEvents(events, journal, env.config.account));
  const quiet = inQuietHours(localHour(now, timeZone), cfg);
  const {deliveries, exhausted} = routeEvents(events, cfg, journal, quiet);
  const added = [];
  const changed = new Set();
  const stamp = () => new Date().toISOString();
  for (const entry of exhausted) {
    Object.assign(entry, {state: "failed", updated_at: stamp()});
    changed.add(entry);
    summary.failed++;
  }
  const lastPost = {};
  let sent = 0;
  for (const {dest, event, key, entry} of deliveries) {
    if (sent >= cfg.maxDeliveriesPerRun) {
      summary.held++;
      continue;
    }
    const url = env.props.getProperty(dest.urlProperty);
    if (typeof url !== "string" || !CHANNELS[dest.channel].url.test(url.trim())) {
      // A missing or malformed webhook URL holds the notice without a journal row, so it goes out once fixed.
      summary.misconfigured++;
      continue;
    }
    let outcome;
    try {
      // Google Chat allows one message per second per space; Teams throttles above four per second.
      if (lastPost[dest.id]) Utilities.sleep(1100);
      outcome = postNotice(dest, event, key, url, cfg);
      lastPost[dest.id] = true;
      sent++;
    } catch (error) {
      console.log("Notification to " + dest.id + " not attempted: " + (error.kind || "unexpected"));
      outcome = {state: "rejected", httpStatus: ""};
    }
    summary[outcome.state]++;
    const fields = {delivery_key: key, destination: dest.id, channel: dest.channel, event_id: event.event_id,
      event_type: event.type, request_id: event.request_id || "", content_version: event.content_version,
      state: outcome.state, attempts: String((entry ? Number(entry.attempts) || 0 : 0) + 1),
      http_status: outcome.httpStatus, updated_at: stamp()};
    if (entry && entry._row) {
      Object.assign(entry, fields);
      changed.add(entry);
    } else {
      added.push(fields);
    }
  }
  appendRows(sheetId, NOTIFY_TAB, added);
  summary.conflicts = updateRows(sheetId, NOTIFY_TAB, [...changed], "delivery_key").length;
  summary.status = "ran";
  return summary;
}

// The RunLog error_kind for a run whose mail work succeeded: empty, or the most serious notification problem.
function notifySafely(env, now) {
  try {
    const summary = runNotifications(env, now);
    if (summary.status === "off") return "";
    console.log("Notifications: " + JSON.stringify(summary));
    if (summary.unknown) return "notify_unknown";
    if (summary.failed || summary.rejected) return "notify_failed";
    if (summary.misconfigured) return "notify_config";
    if (summary.retry) return "notify_retry";
    if (summary.conflicts) return "notify_conflict";
    return "";
  } catch (error) {
    console.log("Notifications stopped: " + (error.kind || "unexpected"));
    return "notify_error";
  }
}
