// Attachment saving (worker v2, approval 7). Off unless WORKER_CONFIG sets saveAttachments to true.
// Incoming mail from a correspondent, once its case is known, has its eligible attachments saved under
// <secretary folder>/<case>/Attachments/ (reference video 14:30), named with the day they came, with one ledger row
// per file: when, from whom, which mail, which file. The worker never deletes or shares files.
// The case folders belong to the worker: under drive.file it sees only folders it made, so it makes one for every
// case (ensureCaseFolders), and the head agent puts the case card in that same folder.

const ATTACH_FOLDER = "Attachments";
// The ledger columns are TABS.Attachments in Store.gs. Worker v1 sheets have the first six only, and sheets made
// before the ledger named the mail have the first eight; the worker adds the missing headers itself.
const ATTACH_V1_COLUMNS = 6;
const ATTACH_V2_COLUMNS = 8;
const ATTACH_TYPES = {
  pdf: "PDF", doc: "Word", docx: "Word", xls: "Excel", xlsx: "Excel", csv: "CSV", ppt: "PowerPoint",
  pptx: "PowerPoint", png: "image", jpg: "image", jpeg: "image", gif: "image", webp: "image", heic: "image", txt: "text"
};
const ATTACH_DEFAULTS = {
  saveAttachments: false,
  attachMaxBytes: 25 * 1024 * 1024,
  attachMaxFilesPerRun: 20,
  attachMaxBytesPerRun: 100 * 1024 * 1024,
  attachMinImageBytes: 30 * 1024
};

function parseAttachConfig(config, input) {
  Object.assign(config, ATTACH_DEFAULTS, pick(input, Object.keys(ATTACH_DEFAULTS)));
  if (typeof config.saveAttachments !== "boolean") throw new WorkerError("config", "saveAttachments must be true or false.");
  for (const key of ["attachMaxBytes", "attachMaxFilesPerRun", "attachMaxBytesPerRun", "attachMinImageBytes"]) {
    if (!Number.isInteger(config[key]) || config[key] < 1) throw new WorkerError("config", key + " must be a positive integer.");
  }
  if (config.attachMaxBytes > ATTACH_DEFAULTS.attachMaxBytes) {
    throw new WorkerError("config", "attachMaxBytes must be at most 25 MB.");
  }
}

function pick(object, keys) {
  return Object.fromEntries(keys.filter(key => object && Object.prototype.hasOwnProperty.call(object, key))
    .map(key => [key, object[key]]));
}

// Can be run by hand; the worker also does it before saving. Adds the columns an older Attachments tab lacks.
function setupAttachments() {
  const env = loadEnvironment();
  verifySecretaryFiles(env.ids);
  ensureAttachHeaders(env.ids.sheetId);
  console.log("Attachments ledger ready. Saving is " + (env.config.saveAttachments ? "on." : "off."));
  return env.config.saveAttachments;
}

function attachHeadersReady(row) {
  return TABS.Attachments.every((title, index) => row[index] === title);
}

// Only headers the worker wrote earlier are extended: anything else in the header row stops the save.
function ensureAttachHeaders(sheetId) {
  const range = "Attachments!A1:" + columnName(TABS.Attachments.length) + "1";
  const row = readRows(sheetId, range)[0] || [];
  if (attachHeadersReady(row)) return;
  const known = [ATTACH_V2_COLUMNS, ATTACH_V1_COLUMNS].find(count =>
    TABS.Attachments.slice(0, count).every((title, index) => row[index] === title) && !row.slice(count).some(Boolean));
  if (!known) throw new WorkerError("store", "The Attachments tab has unexpected headers.");
  Sheets.Spreadsheets.Values.batchUpdate({valueInputOption: "RAW", data: [{range: "Attachments!" +
    columnName(known + 1) + "1", values: [TABS.Attachments.slice(known)]}]}, sheetId);
}

function attachContext(env) {
  if (!env.config.saveAttachments) return null;
  ensureAttachHeaders(env.ids.sheetId);
  return {rootId: env.ids.folderId, ledger: readTable(env.ids.sheetId, "Attachments"), added: [], changed: new Set(),
    folders: {}, files: 0, bytes: 0, failed: 0};
}

// Each case has a folder in the secretary folder, named by its case ID and made by the worker, so that the worker
// can see it under drive.file. One Drive query per run finds them; missing ones are made. Two worker folders with
// one case's name stop the run's folder work rather than guess.
function ensureCaseFolders(rootId, cases) {
  const query = "'" + rootId + "' in parents and mimeType = '" + FOLDER_MIME + "' and trashed = false";
  const found = [];
  let pageToken = "";
  do {
    const page = Drive.Files.list(Object.assign({q: query, fields: "nextPageToken,files(id,name,parents)", pageSize: 100},
      pageToken ? {pageToken} : {}));
    found.push(...(page.files || []).filter(item => (item.parents || []).includes(rootId)));
    pageToken = page.nextPageToken || "";
  } while (pageToken);
  const folders = {};
  for (const item of cases) {
    const same = found.filter(file => file.name === item.caseId);
    if (same.length > 1) throw new WorkerError("store", "Two folders share one case's name.");
    folders[item.caseId] = same.length ? same[0].id
      : Drive.Files.create({name: item.caseId, mimeType: FOLDER_MIME, parents: [rootId]}).id;
  }
  return folders;
}

// A Drive problem with the case folders never stops the mail work; attachments then find their folder one by one.
function caseFoldersSafely(rootId, cases) {
  try {
    return ensureCaseFolders(rootId, cases);
  } catch (error) {
    console.log("Case folders not checked: " + (error.kind || "unexpected"));
    return null;
  }
}

// True when this run has saved as many files or bytes as one run may.
function attachBudgetUsed(ctx) {
  const attach = ctx.attach;
  return Boolean(attach) && (attach.files >= ctx.config.attachMaxFilesPerRun || attach.bytes >= ctx.config.attachMaxBytesPerRun);
}

function attachmentParts(part, found) {
  found = found || [];
  if (!part) return found;
  if (part.filename && part.body && (part.body.attachmentId || part.body.data)) found.push(part);
  for (const child of part.parts || []) attachmentParts(child, found);
  return found;
}

function partHeader(part, name) {
  const item = (part.headers || []).find(entry => String(entry.name).toLowerCase() === name.toLowerCase());
  return item ? String(item.value) : "";
}

function extensionOf(name) {
  const match = String(name).toLowerCase().match(/\.([a-z0-9]+)$/);
  return match ? match[1] : "";
}

// Small or inline images are signatures and logos: they are skipped without a ledger row.
function isSignatureImage(config, part) {
  const ext = extensionOf(part.filename);
  const image = String(part.mimeType || "").startsWith("image/") || ATTACH_TYPES[ext] === "image";
  if (!image) return false;
  const disposition = partHeader(part, "Content-Disposition");
  // Gmail's web compose gives ordinary attachments a Content-ID too, so an explicit "attachment" disposition wins.
  const inline = /^\s*inline/i.test(disposition) || (Boolean(partHeader(part, "Content-ID")) && !/^\s*attachment/i.test(disposition));
  return inline || Number(part.body.size || 0) < config.attachMinImageBytes;
}

function saveAttachments(ctx, full, message, sender) {
  const attach = ctx.attach;
  const config = ctx.config;
  for (const part of attachmentParts(full.payload)) {
    const name = String(part.filename);
    // A message processed again (after a retry or an interrupted run) never adds a second row for the same file.
    // A row that failed earlier is retried in place.
    const earlier = attach.ledger.concat(attach.added)
      .find(row => row.source_message_id === message.id && row.file_name === name);
    if ((earlier && earlier.status !== "failed") || isSignatureImage(config, part)) continue;
    const mail = {sender_name: sender.name || "", subject: message.subject || "",
      thread_link: threadLink(config.account, message.threadId)};
    const row = earlier || Object.assign({case: message.caseId, file_name: name, file_link: "", source_message_id: message.id,
      sender: sender.address, received_at: new Date(message.date).toISOString(), sha256: "", status: ""}, mail);
    if (earlier) {
      if (earlier._row) attach.changed.add(earlier);
      Object.assign(row, {file_link: "", sha256: "", status: ""}, mail);
    }
    const size = Number(part.body.size || 0);
    if (!ATTACH_TYPES[extensionOf(name)]) {
      row.status = "skipped: type";
    } else if (size > config.attachMaxBytes) {
      row.status = "skipped: size";
    } else {
      try {
        storeAttachment(ctx, part, message, row);
      } catch (error) {
        console.log("Attachment not saved: " + (error.kind || "unexpected"));
        row.status = "failed";
        attach.failed++;
      }
    }
    if (!earlier) attach.added.push(row);
  }
}

function storeAttachment(ctx, part, message, row) {
  const attach = ctx.attach;
  const data = part.body.attachmentId
    ? Gmail.Users.Messages.Attachments.get("me", message.id, part.body.attachmentId).data
    : part.body.data;
  // The advanced Gmail service may return the bytes themselves or unpadded web-safe base64.
  const bytes = typeof data === "string"
    ? Utilities.base64DecodeWebSafe(data.padEnd(Math.ceil(data.length / 4) * 4, "="))
    : data;
  if (bytes.length > ctx.config.attachMaxBytes) throw new WorkerError("attachments", "Attachment larger than reported.");
  row.sha256 = Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, bytes)
    .map(byte => (byte & 255).toString(16).padStart(2, "0")).join("");
  const original = attach.ledger.concat(attach.added).find(item => item.case === message.caseId &&
    item.sha256 === row.sha256 && item.status === "saved");
  if (original) {
    row.file_link = original.file_link;
    row.status = "duplicate";
    return;
  }
  const folderId = caseFolder(ctx, message.caseId);
  const day = Utilities.formatDate(new Date(message.date), Session.getScriptTimeZone(), "yyyy-MM-dd");
  const blob = Utilities.newBlob(bytes, part.mimeType || "application/octet-stream", row.file_name);
  const file = Drive.Files.create({name: day + "_" + row.file_name, parents: [folderId]}, blob, {fields: "id,webViewLink"});
  if (!file || !file.id) throw new WorkerError("attachments", "Drive did not return the saved file.");
  row.file_link = file.webViewLink || "https://drive.google.com/file/d/" + file.id + "/view";
  row.status = "saved";
  attach.files++;
  attach.bytes += bytes.length;
}

// <secretary>/<case>/Attachments. The case folder usually comes from ensureCaseFolders at the start of the run.
function caseFolder(ctx, caseId) {
  const attach = ctx.attach;
  const known = ctx.caseFolders && ctx.caseFolders[caseId];
  if (!attach.folders[caseId]) attach.folders[caseId] = known || childFolder(attach.rootId, caseId);
  const key = caseId + "/" + ATTACH_FOLDER;
  if (!attach.folders[key]) attach.folders[key] = childFolder(attach.folders[caseId], ATTACH_FOLDER);
  return attach.folders[key];
}

// Finds or creates one folder by name. Two folders with the same name stop the save rather than guess.
function childFolder(parentId, name) {
  const query = "'" + parentId + "' in parents and name = '" + name.replace(/['\\]/g, "\\$&") +
    "' and mimeType = '" + FOLDER_MIME + "' and trashed = false";
  const found = (Drive.Files.list({q: query, fields: "files(id,parents)", pageSize: 10}).files || [])
    .filter(item => (item.parents || []).includes(parentId));
  if (found.length > 1) throw new WorkerError("attachments", "Two attachment folders share one name.");
  if (found.length === 1) return found[0].id;
  return Drive.Files.create({name, mimeType: FOLDER_MIME, parents: [parentId]}).id;
}

// Writes the ledger: new rows are appended, retried rows are rewritten in place.
function flushAttachments(ctx) {
  const attach = ctx.attach;
  appendRows(ctx.sheetId, "Attachments", attach.added.splice(0));
  const headers = TABS.Attachments;
  const rows = [...attach.changed];
  attach.changed.clear();
  if (!rows.length) return;
  Sheets.Spreadsheets.Values.batchUpdate({valueInputOption: "RAW", data: rows.map(row => ({
    range: "Attachments!A" + row._row + ":" + columnName(headers.length) + row._row,
    values: [headers.map(title => row[title] === undefined ? "" : row[title])]
  }))}, ctx.sheetId);
}

// Run by hand. Files the attachments of mail already processed in the last `days` days, for example after a
// fix: rows that failed are retried in place, and files with no row yet are added. Existing rows are kept.
// Only incoming mail the worker labeled or held for review, in a thread with exactly one case label, is considered.
function refileAttachments(days) {
  const env = loadEnvironment();
  verifySecretaryFiles(env.ids);
  verifyAccount(env.config);
  const cases = readCases(env.config, env.ids.sheetId);
  const ctx = buildContext(env, cases, {candidates: 0, processed: 0, labeled: 0, review: 0, todo_opened: 0, todo_closed: 0},
    Date.now());
  if (!ctx.attach) throw new WorkerError("config", "Turn saveAttachments on before refiling.");
  const since = Date.now() - (days || 7) * 86400000;
  let messages = 0;
  for (const state of ctx.state) {
    if (attachBudgetUsed(ctx)) break;
    if (!["labeled", "review"].includes(state.outcome) || Number(state.internal_date) < since) continue;
    const meta = Gmail.Users.Messages.get("me", state.message_id, {format: "metadata", metadataHeaders: ["From", "Subject"]});
    if ((meta.labelIds || []).includes("SENT")) continue;
    // Scope was settled when the message was processed: only labeled or review messages are considered.
    const sender = parseAddresses(header(meta, "From"))[0];
    if (!sender) continue;
    const thread = Gmail.Users.Threads.get("me", meta.threadId, {format: "minimal"});
    const threadCases = new Set();
    for (const item of thread.messages || []) {
      for (const label of item.labelIds || []) if (ctx.caseByLabelId.has(label)) threadCases.add(ctx.caseByLabelId.get(label));
    }
    if (threadCases.size !== 1) continue;
    const full = Gmail.Users.Messages.get("me", state.message_id, {format: "full"});
    saveAttachments(ctx, full, {id: meta.id, threadId: meta.threadId, date: Number(meta.internalDate),
      caseId: [...threadCases][0], subject: shownDetails(meta, "").subject}, sender);
    messages++;
  }
  flushAttachments(ctx);
  const result = {messages, saved: ctx.attach.files, failed: ctx.attach.failed, budgetUsed: attachBudgetUsed(ctx)};
  console.log("Refiled attachments: " + JSON.stringify(result));
  return result;
}
