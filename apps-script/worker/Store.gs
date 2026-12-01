// The worker's spreadsheet in the secretary folder. The worker creates it, so drive.file covers it.

const SPREADSHEET_MIME = "application/vnd.google-apps.spreadsheet";
const FOLDER_MIME = "application/vnd.google-apps.folder";
const TABS = {
  Index: ["case_id", "label", "routing_description", "card_link", "card_updated_at", "mail_checked_through"],
  ToDo: ["request_id", "case", "kind", "state", "counterpart", "thread_link", "thread_id",
    "opening_message_id", "opened_at", "due_date", "last_evidence_id", "updated_at",
    "subject", "counterpart_address", "snippet", "task"],
  Attachments: ["case", "file_link", "source_message_id", "sender", "received_at", "sha256", "file_name", "status",
    "sender_name", "subject", "thread_link"],
  WorkerState: ["message_id", "thread_id", "internal_date", "outcome", "attempts", "processed_at"],
  RunLog: ["started_at", "result", "candidates", "processed", "labeled", "review",
    "todo_opened", "todo_closed", "elapsed_ms", "error_kind"],
  Control: ["key", "value"]
};
const RESERVED_CASE_IDS = ["none", "unclear", "yes", "no"];
const INDEX_ADDRESS_COLUMN = 7;

// The Notifications tab is optional: setupNotifications creates it when the owner enables notifications.
function headersFor(name) {
  if (TABS[name]) return TABS[name];
  if (name === NOTIFY_TAB) return NOTIFY_HEADERS;
  if (ROUTING_TABS[name]) return ROUTING_TABS[name];
  throw new WorkerError("store", "Unknown tab " + name + ".");
}

function createSecretaryFiles(config) {
  const folder = Drive.Files.create({name: config.folderName, mimeType: FOLDER_MIME});
  const file = Drive.Files.create({name: "Secretary", mimeType: SPREADSHEET_MIME, parents: [folder.id]});
  const sheet = Sheets.Spreadsheets.get(file.id);
  const firstId = sheet.sheets[0].properties.sheetId;
  const names = Object.keys(TABS);
  const requests = [{updateSheetProperties: {properties: {sheetId: firstId, title: names[0]}, fields: "title"}}]
    .concat(names.slice(1).map(title => ({addSheet: {properties: {title}}})));
  Sheets.Spreadsheets.batchUpdate({requests}, file.id);
  Sheets.Spreadsheets.Values.batchUpdate({
    valueInputOption: "RAW",
    data: names.map(name => ({range: name + "!A1", values: [TABS[name]]}))
      .concat([{range: "Control!A2", values: [["enabled", "FALSE"]]}])
  }, file.id);
  return {folderId: folder.id, sheetId: file.id};
}

function verifySecretaryFiles(ids) {
  const file = Drive.Files.get(ids.sheetId, {fields: "id,mimeType,parents,trashed"});
  if (file.mimeType !== SPREADSHEET_MIME || file.trashed || !(file.parents || []).includes(ids.folderId)) {
    throw new WorkerError("store", "The secretary spreadsheet is missing, trashed or moved.");
  }
  const titles = Sheets.Spreadsheets.get(ids.sheetId).sheets.map(item => item.properties.title);
  for (const [name, allHeaders] of Object.entries(TABS)) {
    if (!titles.includes(name)) throw new WorkerError("store", "The " + name + " tab is missing.");
    // A worker v1 Attachments tab lacks the last two columns until setupAttachments adds them.
    const headers = name === "Attachments" ? allHeaders.slice(0, ATTACH_V1_COLUMNS) : allHeaders;
    const row = readRows(ids.sheetId, name + "!A1:" + columnName(headers.length) + "1")[0] || [];
    if (headers.some((title, index) => row[index] !== title)) {
      throw new WorkerError("store", "The " + name + " tab has unexpected headers.");
    }
  }
}

function columnName(count) {
  return String.fromCharCode(64 + count);
}

function readRows(sheetId, range) {
  return Sheets.Spreadsheets.Values.get(sheetId, range).values || [];
}

function readTable(sheetId, name) {
  const headers = headersFor(name);
  return readRows(sheetId, name + "!A2:" + columnName(headers.length)).map((values, index) => {
    const row = {_row: index + 2};
    headers.forEach((title, column) => { row[title] = values[column] === undefined ? "" : String(values[column]); });
    row._readUpdatedAt = row.updated_at;
    row._readState = row.state;
    return row;
  });
}

function isEnabled(sheetId) {
  const row = readTable(sheetId, "Control").find(item => item.key === "enabled");
  return Boolean(row) && row.value.trim().toLowerCase() === "true";
}

// Index rows registered by the head agent. A malformed row stops the run instead of guessing.
// An optional column G headed "addresses" lists the correspondents whose mail always belongs to that case, as
// addresses or company "@domain" entries separated by commas or spaces (reference video 09:52: what the sender
// decides is routed before asking AI). It routes only mail already in scope; it never widens what the worker reads.
function readCases(config, sheetId) {
  const seen = new Set();
  const cases = [];
  const grid = readRows(sheetId, "Index!A1:" + columnName(INDEX_ADDRESS_COLUMN));
  const withAddresses = ((grid[0] || [])[INDEX_ADDRESS_COLUMN - 1] || "").trim() === "addresses";
  for (const row of readTable(sheetId, "Index")) {
    if (!row.case_id && !row.label && !row.routing_description) continue;
    const caseId = row.case_id.trim();
    if (!/^[A-Za-z0-9][A-Za-z0-9_-]*$/.test(caseId) || RESERVED_CASE_IDS.includes(caseId.toLowerCase()) ||
        seen.has(caseId) || !isCaseLabel(config, row.label) || row.label === config.reviewLabel ||
        !row.routing_description.trim()) {
      throw new WorkerError("index", "Index row " + row._row + " is incomplete or invalid.");
    }
    seen.add(caseId);
    const cell = withAddresses ? String((grid[row._row - 1] || [])[INDEX_ADDRESS_COLUMN - 1] || "") : "";
    const addresses = cell.split(/[\s,;]+/).map(item => item.trim().toLowerCase()).filter(Boolean);
    if (addresses.some(item => partyProblem(config, item))) {
      throw new WorkerError("index", "Index row " + row._row + " lists an address that is not an address or a company @domain.");
    }
    cases.push({caseId, label: row.label, routing: row.routing_description.trim(), addresses});
  }
  if (new Set(cases.map(item => item.label)).size !== cases.length) {
    throw new WorkerError("index", "Two index rows use the same label.");
  }
  return cases;
}

function appendRows(sheetId, name, rows) {
  if (!rows.length) return;
  const headers = headersFor(name);
  Sheets.Spreadsheets.Values.append({values: rows.map(row => headers.map(title => row[title] === undefined ? "" : row[title]))},
    sheetId, name + "!A1", {valueInputOption: "RAW", insertDataOption: "INSERT_ROWS"});
}

// Rewrites changed rows only, after checking that nobody changed them since they were read.
function updateRows(sheetId, name, rows, keyField) {
  if (!rows.length) return [];
  const headers = headersFor(name);
  const current = new Map(readTable(sheetId, name).map(row => [row._row, row]));
  const conflicts = [];
  const data = [];
  for (const row of rows) {
    const now = current.get(row._row);
    if (!now || now[keyField] !== row[keyField] || now.updated_at !== row._readUpdatedAt ||
        now.state !== row._readState) {
      conflicts.push(row[keyField]);
      continue;
    }
    data.push({range: name + "!A" + row._row + ":" + columnName(headers.length) + row._row,
      values: [headers.map(title => row[title] === undefined ? "" : row[title])]});
  }
  if (data.length) Sheets.Spreadsheets.Values.batchUpdate({valueInputOption: "RAW", data}, sheetId);
  return conflicts;
}

function updateStateRows(sheetId, rows) {
  if (!rows.length) return;
  const headers = TABS.WorkerState;
  Sheets.Spreadsheets.Values.batchUpdate({valueInputOption: "RAW", data: rows.map(row => ({
    range: "WorkerState!A" + row._row + ":" + columnName(headers.length) + row._row,
    values: [headers.map(title => row[title] === undefined ? "" : row[title])]
  }))}, sheetId);
}
