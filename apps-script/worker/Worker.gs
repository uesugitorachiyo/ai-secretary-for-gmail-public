// Secretary worker: detects new in-scope mail, labels it by case, keeps ToDo reply state, makes one Drive folder per
// case and, when enabled, saves attachments there (Attach.gs). It keeps the To-Do List and Attachment Ledger tabs
// (Views.gs). It never sends, drafts, forwards, trashes, deletes or shares anything.

const SYSTEM_EXCLUDED = ["SPAM", "TRASH", "DRAFT"];
const RUN_HANDLER = "runWorker";

// Run once by hand. Creates the folder and spreadsheet, or verifies the existing ones.
// It is the first function in the first file so that the editor selects it by default.
function setupSecretary() {
  const env = loadEnvironment();
  verifyAccount(env.config);
  if (env.ids.folderId && env.ids.sheetId) {
    verifySecretaryFiles(env.ids);
    console.log("Secretary files verified.");
    return env.ids;
  }
  if (env.ids.folderId || env.ids.sheetId) {
    throw new WorkerError("store", "Only one secretary file ID is set. Fix Script Properties before setup.");
  }
  const ids = createSecretaryFiles(env.config);
  env.props.setProperties({SECRETARY_FOLDER_ID: ids.folderId, SECRETARY_SHEET_ID: ids.sheetId});
  console.log("Secretary folder and spreadsheet created. The Control switch is off.");
  return ids;
}

function loadEnvironment() {
  const props = PropertiesService.getScriptProperties();
  const config = parseWorkerConfig(props.getProperty("WORKER_CONFIG"), true);
  let notifyError = "";
  try {
    const inline = parseNotifyConfig(config.notifications);
    const separate = props.getProperty("NOTIFY_CONFIG");
    if (separate !== null && (inline.enabled || inline.destinations.length)) {
      throw new WorkerError("config", "Set notifications in WORKER_CONFIG or NOTIFY_CONFIG, not both.");
    }
    config.notifications = separate === null ? inline : parseNotifyConfig(JSON.parse(separate));
  } catch (_error) {
    config.notifications = parseNotifyConfig(null);
    notifyError = "notify_config";
  }
  const key = props.getProperty("GEMINI_API_KEY");
  const ids = {folderId: props.getProperty("SECRETARY_FOLDER_ID"), sheetId: props.getProperty("SECRETARY_SHEET_ID")};
  return {props, config, key, ids, notifyError};
}

function verifyAccount(config) {
  const address = Gmail.Users.getProfile("me").emailAddress;
  if (!address || address.toLowerCase() !== config.account.toLowerCase()) {
    throw new WorkerError("account", "The connected Gmail account does not match the configuration.");
  }
}

function installTrigger() {
  const env = loadEnvironment();
  removeTrigger();
  const minutes = env.config.intervalMinutes;
  const builder = ScriptApp.newTrigger(RUN_HANDLER).timeBased();
  (minutes < 60 ? builder.everyMinutes(minutes) : builder.everyHours(minutes / 60)).create();
  return "Installed: every " + minutes + " minutes.";
}

function removeTrigger() {
  let removed = 0;
  for (const trigger of ScriptApp.getProjectTriggers()) {
    if (trigger.getHandlerFunction() === RUN_HANDLER) {
      ScriptApp.deleteTrigger(trigger);
      removed++;
    }
  }
  return removed;
}

function runWorker(event) {
  const started = Date.now();
  const lock = LockService.getScriptLock();
  const stats = {candidates: 0, processed: 0, labeled: 0, review: 0, todo_opened: 0, todo_closed: 0};
  if (!lock.tryLock(1000)) {
    // A run that overlaps another still leaves a RunLog row, so every trigger firing can be counted.
    try {
      const env = loadEnvironment();
      if (env.ids.sheetId) finishRun(env, started, "skipped", stats, "locked");
    } catch (_error) {
      // Nothing else to do: the run that holds the lock continues.
    }
    return {result: "skipped"};
  }
  let env = null;
  let ctx = null;
  try {
    env = loadEnvironment();
    if (!env.key) throw new WorkerError("config", "GEMINI_API_KEY is not set.");
    if (!env.ids.folderId || !env.ids.sheetId) throw new WorkerError("store", "Run setupSecretary first.");
    verifySecretaryFiles(env.ids);
    if (!isEnabled(env.ids.sheetId)) return finishRun(env, started, "disabled", stats, "");
    verifyAccount(env.config);
    const cases = readCases(env.config, env.ids.sheetId);
    if (!cases.length) return finishRun(env, started, "no_cases", stats, "");
    ctx = buildContext(env, cases, stats, started);
    const candidates = findCandidates(ctx);
    stats.candidates = candidates.length;
    let result = "ok";
    for (const id of candidates) {
      if (Date.now() - started > env.config.runBudgetMs || attachBudgetUsed(ctx)) {
        result = "partial";
        break;
      }
      processMessage(ctx, id);
      stats.processed++;
    }
    if (Date.now() - started <= env.config.runBudgetMs) fillDetails(ctx);
    const conflicts = flush(ctx);
    let notifyKind = env.notifyError;
    let repliesKind = "";
    try {
      const mode = routingMode(env.ids.sheetId);
      if (mode === "fenced") {
        // The fenced regime owns task writes, including approved Slack replies.
        applyRoutingCommands(env, cases, started);
        if (!notifyKind) {
          const report = runFencedNotifications(env, workerNow(), cases, started, event);
          repliesKind = report.replies_error_kind || "";
          console.log("Notification routing: " + JSON.stringify(report));
          notifyKind = report.unknown || report.needs_confirmation ? "notify_unknown"
            : (report.rejected || report.exhausted) ? "notify_failed" : report.invalid ? "notify_config" : report.held ? "notify_held"
              : report.retryable ? "notify_retry" : "";
        }
      } else if (mode === "legacy" && !notifyKind) {
        repliesKind = repliesSafely(ctx, env);
        notifyKind = notifySafely(env, workerNow());
      } else if (mode === "invalid") {
        notifyKind = "notify_config";
      }
    } catch (_error) {
      notifyKind = "notify_error";
    }
    // The To-Do List and Attachment Ledger tabs are rebuilt from the saved tabs, last.
    const viewsKind = viewsSafely(env, cases, workerNow());
    const errorKind = conflicts.length ? "todo_conflict" : notifyKind || repliesKind || viewsKind ||
      (ctx.attach && ctx.attach.failed ? "attach_failed" : "");
    return finishRun(env, started, conflicts.length ? "conflict" : result, stats, errorKind);
  } catch (error) {
    if (ctx) {
      try {
        flush(ctx);
      } catch (_flushError) {
        // The next run reprocesses unrecorded messages; labels and request IDs are idempotent.
      }
    }
    if (env && env.ids.sheetId) {
      try {
        finishRun(env, started, "error", stats, error.kind || "unexpected");
      } catch (_logError) {
        // Google's trigger-failure email still reports the thrown error.
      }
    }
    throw error;
  } finally {
    lock.releaseLock();
  }
}

// The clock for notification timing; tests replace it.
function workerNow() {
  return new Date();
}

function finishRun(env, started, result, stats, errorKind) {
  appendRows(env.ids.sheetId, "RunLog", [Object.assign({
    started_at: new Date(started).toISOString(), result, elapsed_ms: Date.now() - started, error_kind: errorKind
  }, stats)]);
  return Object.assign({result}, stats);
}

function buildContext(env, cases, stats, started) {
  const labels = ensureLabels(env.config, cases);
  const caseByLabelId = new Map(cases.map(item => [labels.byName.get(item.label), item.caseId]));
  const excluded = new Set(SYSTEM_EXCLUDED.concat(env.config.excludedLabels
    .map(name => labels.byName.get(name)).filter(Boolean)));
  return {
    config: env.config, key: env.key, sheetId: env.ids.sheetId, cases, stats, started,
    labels, caseByLabelId, excluded, reviewLabelId: labels.byName.get(env.config.reviewLabel),
    state: readTable(env.ids.sheetId, "WorkerState"), stateNew: [], stateChanged: new Set(),
    todo: readTable(env.ids.sheetId, "ToDo"), todoNew: [], todoChanged: new Set(),
    caseFolders: caseFoldersSafely(env.ids.folderId, cases),
    attach: attachContext(env)
  };
}

// Creates missing labels for the parent, the review label and registered cases only.
function ensureLabels(config, cases) {
  const byName = new Map((Gmail.Users.Labels.list("me").labels || []).map(item => [item.name, item.id]));
  const needed = [config.labelParent, config.reviewLabel].concat(cases.map(item => item.label));
  for (const name of needed) {
    if (byName.has(name)) continue;
    if (name !== config.labelParent && !isCaseLabel(config, name)) {
      throw new WorkerError("labels", "Refusing to create a label outside " + config.labelParent + "/.");
    }
    const created = Gmail.Users.Labels.create({name, labelListVisibility: "labelShow", messageListVisibility: "show"}, "me");
    byName.set(name, created.id);
  }
  return {byName};
}

function findCandidates(ctx) {
  const config = ctx.config;
  const known = new Set(ctx.state.map(row => row.message_id));
  const retries = ctx.state.filter(row => row.outcome === "retry").map(row => row.message_id);
  const latest = ctx.state.reduce((max, row) => Math.max(max, Number(row.internal_date) || 0), 0);
  const afterMs = Math.max(config.startAfterMs, latest - config.overlapMinutes * 60000);
  // A domain entry searches by the bare domain; isCorrespondent and isInbound then keep exact matches only.
  const bare = entry => entry.startsWith("@") ? entry.slice(1) : entry;
  const parties = config.correspondents.map(bare).map(address =>
    "from:" + address + " OR to:" + address + " OR cc:" + address)
    .concat(config.inboundAddresses.map(bare).map(address =>
      "to:" + address + " OR cc:" + address + " OR deliveredto:" + address)).join(" OR ");
  const query = "(" + parties + ") after:" + Math.floor(afterMs / 1000);
  const fresh = [];
  let pageToken;
  for (let page = 0; page < config.maxListPages; page++) {
    const response = Gmail.Users.Messages.list("me", {q: query, maxResults: 100, pageToken, includeSpamTrash: false});
    for (const item of response.messages || []) {
      if (!known.has(item.id) && !fresh.includes(item.id)) fresh.push(item.id);
    }
    pageToken = response.nextPageToken;
    if (!pageToken) break;
  }
  // The list is newest first; process the oldest first so reply state follows the conversation order.
  const found = fresh.reverse();
  // Follow-ups in threads with a request that is open, or changed in the last 14 days, are read even when nobody
  // in them is registered: for example a website enquirer writing back to the owner's own address.
  const followUps = [];
  const recent = Date.now() - 14 * 86400000;
  const openThreads = [...new Set(ctx.todo
    .filter(row => ["open", "review"].includes(row.state) || Date.parse(row.updated_at) >= recent)
    .sort((x, y) => String(y.updated_at).localeCompare(String(x.updated_at)))
    .map(row => row.thread_id).filter(id => id && !config.excludedThreadIds.has(id)))].slice(0, config.maxTrackedThreads);
  for (const threadId of openThreads) {
    for (const item of Gmail.Users.Threads.get("me", threadId, {format: "minimal"}).messages || []) {
      if (!known.has(item.id) && !found.includes(item.id) && !followUps.some(entry => entry.id === item.id) &&
          Number(item.internalDate) >= afterMs) {
        followUps.push({id: item.id, date: Number(item.internalDate)});
      }
    }
  }
  const ordered = found.concat(followUps.sort((a, b) => a.date - b.date).map(entry => entry.id));
  return retries.concat(ordered).slice(0, config.maxMessagesPerRun);
}

function processMessage(ctx, id) {
  const config = ctx.config;
  const meta = Gmail.Users.Messages.get("me", id, {format: "metadata",
    metadataHeaders: ["From", "To", "Cc", "Delivered-To", "Subject"]});
  if (meta.id !== id || !meta.threadId) throw new WorkerError("gmail", "Unexpected message metadata.");
  const date = Number(meta.internalDate);
  const labelIds = meta.labelIds || [];
  if (!Number.isFinite(date)) throw new WorkerError("gmail", "Message without a date.");
  if (date < config.startAfterMs) return record(ctx, meta, "before_start");
  if (config.excludedThreadIds.has(meta.threadId) || labelIds.some(label => ctx.excluded.has(label))) return record(ctx, meta, "excluded");

  const direction = labelIds.includes("SENT") ? "outgoing" : "incoming";
  const sender = parseAddresses(header(meta, "From"))[0] || {name: "", address: ""};
  const recipients = parseAddresses([header(meta, "To"), header(meta, "Cc")].filter(Boolean).join(", "));
  const delivered = parseAddresses(header(meta, "Delivered-To")).map(item => item.address);
  if (isExcludedParty(config, [sender.address].concat(recipients.map(item => item.address), delivered))) {
    return record(ctx, meta, "excluded");
  }
  const counterpartParty = counterpartFor(ctx, meta, direction, sender, recipients);
  if (!counterpartParty) return record(ctx, meta, "out_of_scope");

  const thread = Gmail.Users.Threads.get("me", meta.threadId, {format: "minimal"});
  const threadCases = new Set();
  for (const message of thread.messages || []) {
    for (const label of message.labelIds || []) {
      if (ctx.caseByLabelId.has(label)) threadCases.add(ctx.caseByLabelId.get(label));
    }
  }
  if (threadCases.size > 1) return review(ctx, meta, "conflicting case labels");
  const inheritedCase = threadCases.size ? [...threadCases][0] : null;
  // A correspondent listed under exactly one case decides the case, as a Gmail filter would; the AI then judges only
  // whether a reply is needed. A labeled thread keeps its case, and a correspondent listed under two cases is judged.
  const listedCases = inheritedCase ? [] :
    ctx.cases.filter(row => matchesParty(row.addresses || [], counterpartParty.address)).map(row => row.caseId);
  const addressCase = listedCases.length === 1 ? listedCases[0] : null;

  const full = Gmail.Users.Messages.get("me", id, {format: "full"});
  if (full.id !== id || full.threadId !== meta.threadId) throw new WorkerError("gmail", "Message changed during the read.");
  // The sender's own open requests: incoming mail opens "reply needed", mail the owner sent opens "awaiting reply".
  const ownKind = direction === "incoming" ? "reply_needed" : "awaiting_reply";
  const ownOpen = openRows(ctx, meta.threadId, ownKind, date);
  const text = authoredText(full.payload);
  const item = {
    direction, inheritedCase, addressCase, senderHasOpenRequest: ownOpen.length > 0,
    subject: maskText(header(meta, "Subject")).slice(0, 200),
    senderDomain: domainOf(sender.address),
    excerpt: excerptFor(config, text)
  };
  const decision = judge(config, ctx.key, item, ctx.cases);
  if (decision.status === "retry") return retryLater(ctx, meta);
  if (decision.status === "review") return review(ctx, meta, decision.reason);

  const answers = decision.answers;
  let caseId = inheritedCase || addressCase;
  if (inheritedCase) {
    if (answers.fits !== "yes") return review(ctx, meta, "may belong to another case");
  } else if (!addressCase && answers.case === "none") {
    return record(ctx, meta, "no_case");
  } else if (!addressCase && !ctx.cases.some(row => row.caseId === answers.case)) {
    return review(ctx, meta, "case unclear");
  } else {
    caseId = addressCase || answers.case;
    const label = ctx.cases.find(row => row.caseId === caseId).label;
    Gmail.Users.Threads.modify({addLabelIds: [ctx.labels.byName.get(label)]}, "me", meta.threadId);
    ctx.stats.labeled++;
  }

  const message = Object.assign({id, threadId: meta.threadId, date, caseId,
    counterpart: counterpartParty.name || "(no name)", address: counterpartParty.address}, shownDetails(meta, text));
  // A reply from one side closes what that side owed: the counterpart answers our wait, we answer their request.
  // As in the reference design, one reply closes every open request in the thread: whoever replies has read it.
  const closingKind = direction === "incoming" ? "awaiting_reply" : "reply_needed";
  for (const row of openRows(ctx, message.threadId, closingKind, date)) closeRow(ctx, row, id);
  let held = "";
  // A correction keeps the earlier request and its request ID, as the CLI does. A withdrawal ends it.
  // With several open requests from the sender, the target cannot be told, so they go to review.
  const relation = answers.relation;
  let settled = false;
  if (relation === "uncertain") {
    held = "relation to the earlier request uncertain";
    settled = true;
  } else if (relation === "corrects" || relation === "withdraws") {
    if (ownOpen.length === 1) {
      if (relation === "corrects") {
        changeRow(ctx, ownOpen[0], {last_evidence_id: id});
        settled = true;
      } else {
        withdrawRow(ctx, ownOpen[0], id);
      }
    } else {
      for (const row of ownOpen) changeRow(ctx, row, {state: "review", last_evidence_id: id});
      held = relation + " with several open requests from the sender";
      settled = true;
    }
  }
  const opening = direction === "incoming" ? answers.action : answers.asks_reply;
  if (settled) {
    // A corrected request stays the open row. An unclear relation opens nothing new.
  } else if (opening === "uncertain") {
    held = "reply need uncertain";
  } else if (opening === "reply_needed" || opening === "yes") {
    // The owner's latest ask replaces earlier open asks in the thread, so one counterpart reply can close the wait.
    // Requests from the counterpart are not replaced: each one still needs its own answer.
    if (direction === "outgoing") {
      for (const row of openRows(ctx, message.threadId, "awaiting_reply", date)) supersedeRow(ctx, row, id);
    }
    openRow(ctx, message, direction === "incoming" ? "reply_needed" : "awaiting_reply");
  }
  // The case is known here, even when reply state is held for review, so the attachments can be filed.
  if (ctx.attach && direction === "incoming") saveAttachments(ctx, full, message, sender);
  if (held) return review(ctx, meta, held);
  return record(ctx, meta, "labeled");
}

// Who the message is with, or null when it is out of scope. In scope: mail with a registered correspondent;
// incoming mail sent to one of the owner's intake addresses; and any mail in a thread the worker already tracks.
function counterpartFor(ctx, meta, direction, sender, recipients) {
  const config = ctx.config;
  const tracked = trackedThread(ctx, meta.threadId);
  if (direction === "incoming") {
    const delivered = parseAddresses(header(meta, "Delivered-To")).map(item => item.address);
    const inbound = isInbound(config, recipients.map(item => item.address).concat(delivered));
    return sender.address && (isCorrespondent(config, sender.address) || inbound || tracked) ? sender : null;
  }
  return recipients.find(item => isCorrespondent(config, item.address)) ||
    (tracked ? recipients.find(item => item.address && item.address !== config.account.toLowerCase()) : null) || null;
}

// A thread the worker already labeled or holds a request for.
function trackedThread(ctx, threadId) {
  return ctx.todo.concat(ctx.todoNew).some(row => row.thread_id === threadId) ||
    ctx.state.concat(ctx.stateNew).some(row => row.thread_id === threadId && ["labeled", "review"].includes(row.outcome));
}

function openRows(ctx, threadId, kind, beforeMs) {
  return ctx.todo.concat(ctx.todoNew).filter(row => row.thread_id === threadId && row.kind === kind &&
    row.state === "open" && Date.parse(row.opened_at) < beforeMs);
}

function openRow(ctx, message, kind) {
  const id = requestId(ctx.config.account, message.caseId, message.id, 1);
  if (ctx.todo.concat(ctx.todoNew).some(row => row.request_id === id)) return;
  const now = new Date().toISOString();
  ctx.todoNew.push({
    request_id: id, case: message.caseId, kind, state: "open", counterpart: message.counterpart,
    thread_link: threadLink(ctx.config.account, message.threadId), thread_id: message.threadId,
    opening_message_id: message.id, opened_at: new Date(message.date).toISOString(), due_date: "",
    last_evidence_id: message.id, updated_at: now,
    subject: message.subject, counterpart_address: message.address || "", snippet: message.snippet
  });
  ctx.stats.todo_opened++;
}

// What the owner sees in notices and the ToDo tab: the subject as written and the first words of the body.
// Key-like strings are hidden in both; the opening words also hide links, addresses and phone numbers.
function shownDetails(meta, text) {
  return {subject: maskSecrets(header(meta, "Subject").replace(/\s+/g, " ").trim()).slice(0, 200) || "(no subject)",
    snippet: maskText(stripQuoted(text).replace(/\s+/g, " ").trim()).slice(0, 140)};
}

// Rows opened before the ToDo tab had these columns get them from Gmail once, a few per run: open and review rows,
// and rows settled within the To-Do List's window, so that list never shows a blank subject.
function fillDetails(ctx) {
  const since = Date.now() - DONE_SHOWN_DAYS * 86400000;
  const missing = ctx.todo.filter(row => !row.subject && row.opening_message_id && (["open", "review"].includes(row.state) ||
    (DONE_STATES.includes(row.state) && Date.parse(row.updated_at) >= since)));
  for (const row of missing.slice(0, 20)) {
    const full = Gmail.Users.Messages.get("me", row.opening_message_id, {format: "full"});
    if (full.id !== row.opening_message_id) continue;
    const party = row.kind === "reply_needed" ? parseAddresses(header(full, "From"))[0]
      : parseAddresses([header(full, "To"), header(full, "Cc")].filter(Boolean).join(", "))
        .find(item => item.address && item.address !== ctx.config.account.toLowerCase());
    const fields = Object.assign(shownDetails(full, authoredText(full.payload)),
      {counterpart_address: row.counterpart_address || (party ? party.address : "")});
    if (["open", "review"].includes(row.state)) {
      changeRow(ctx, row, fields);
    } else {
      // A settled row keeps its updated_at, so filling it in never keeps it on the list longer.
      Object.assign(row, fields);
      if (row._row) ctx.todoChanged.add(row);
    }
  }
}

function closeRow(ctx, row, evidenceId) {
  changeRow(ctx, row, {state: "closed", last_evidence_id: evidenceId});
  ctx.stats.todo_closed++;
}

// Superseded and withdrawn rows are counted with closed rows in RunLog, so the RunLog columns stay unchanged.
function withdrawRow(ctx, row, evidenceId) {
  changeRow(ctx, row, {state: "withdrawn", last_evidence_id: evidenceId});
  ctx.stats.todo_closed++;
}

function supersedeRow(ctx, row, evidenceId) {
  changeRow(ctx, row, {state: "superseded", last_evidence_id: evidenceId});
  ctx.stats.todo_closed++;
}

function changeRow(ctx, row, fields) {
  Object.assign(row, fields, {updated_at: new Date().toISOString()});
  if (row._row) ctx.todoChanged.add(row);
}

// The reason is a fixed phrase or an HTTP status, never mail content. It appears in the execution log.
function review(ctx, meta, reason) {
  console.log("Review: " + reason);
  Gmail.Users.Threads.modify({addLabelIds: [ctx.reviewLabelId]}, "me", meta.threadId);
  ctx.stats.review++;
  return record(ctx, meta, "review");
}

function retryLater(ctx, meta) {
  const existing = ctx.state.find(row => row.message_id === meta.id);
  const attempts = (existing ? Number(existing.attempts) || 0 : 0) + 1;
  if (attempts >= ctx.config.maxAttempts) return review(ctx, meta, "judgment unavailable");
  return record(ctx, meta, "retry", attempts);
}

function record(ctx, meta, outcome, attempts) {
  const fields = {message_id: meta.id, thread_id: meta.threadId, internal_date: String(Number(meta.internalDate)),
    outcome, attempts: String(attempts || 0), processed_at: new Date().toISOString()};
  const existing = ctx.state.find(row => row.message_id === meta.id);
  if (existing) {
    Object.assign(existing, fields);
    ctx.stateChanged.add(existing);
  } else {
    ctx.stateNew.push(fields);
  }
}

function flush(ctx) {
  if (ctx.attach) flushAttachments(ctx);
  appendRows(ctx.sheetId, "WorkerState", ctx.stateNew.splice(0));
  updateStateRows(ctx.sheetId, [...ctx.stateChanged]);
  ctx.stateChanged.clear();
  appendRows(ctx.sheetId, "ToDo", ctx.todoNew.splice(0));
  const conflicts = updateRows(ctx.sheetId, "ToDo", [...ctx.todoChanged], "request_id");
  ctx.todoChanged.clear();
  return conflicts;
}
