// Two tabs for people, rebuilt by the worker from its own tabs after each run (reference video 11:40 and 15:03):
// the To-Do List, one row per request with date, project, what to do, contact, address, mail link, due date and
// status; and the Attachment Ledger, one row per saved file with when, from whom, which file and which mail.
// The worker rewrites a view whenever its content changes, so edits made in a view do not last. The ToDo tab's
// task and due_date columns are where a better description and a deadline go; Claude fills them in the daily
// card update. Values are written as plain strings, never as formulas, so a mail subject cannot run in the sheet.

const TODO_VIEW = "To-Do List";
const LEDGER_VIEW = "Attachment Ledger";
const VIEW_DIGESTS = "VIEW_DIGESTS";
const DONE_SHOWN_DAYS = 7;
const TODO_VIEW_HEADERS = ["Added", "Project", "To do", "Contact", "Address", "Email", "Due", "Status"];
const LEDGER_VIEW_HEADERS = ["Received", "Project", "From", "File", "Email", "Status"];
const TODO_VIEW_WIDTHS = [70, 130, 340, 170, 230, 70, 70, 140];
const LEDGER_VIEW_WIDTHS = [90, 130, 190, 300, 340, 160];
const DONE_STATES = ["closed", "no_reply_needed", "withdrawn", "superseded"];
const LEDGER_STATUS = {saved: "Saved", duplicate: "Same file saved earlier", "skipped: type": "Not saved: file type",
  "skipped: size": "Not saved: too large", failed: "Not saved yet: failed"};

function rgb(hex) {
  const value = parseInt(hex.slice(1), 16);
  return {red: (value >> 16 & 255) / 255, green: (value >> 8 & 255) / 255, blue: (value & 255) / 255};
}

const VIEW_STYLE = {
  header: {background: "#e6f4ea", color: "#137333"},
  status: {
    "Not started": {background: "#d93025", color: "#ffffff"},
    "Waiting for reply": {background: "#f9ab00", color: "#ffffff"},
    "Needs review": {background: "#e8f0fe", color: "#1967d2"},
    "Done": {background: "#e6f4ea", color: "#188038"}
  },
  projects: ["#3367d6", "#e8710a", "#12a385", "#8e24aa", "#c5221f", "#5f6368"]
};

// A cell: plain text, optionally a link (https only), bold and colored.
function viewCell(text, options) {
  const opts = options || {};
  const cell = {userEnteredValue: {stringValue: String(text === undefined || text === null ? "" : text)}};
  const format = {};
  if (opts.background) format.backgroundColor = rgb(opts.background);
  if (opts.color || opts.bold) {
    format.textFormat = {bold: Boolean(opts.bold)};
    if (opts.color) format.textFormat.foregroundColor = rgb(opts.color);
  }
  if (opts.center) format.horizontalAlignment = "CENTER";
  format.verticalAlignment = "MIDDLE";
  cell.userEnteredFormat = format;
  if (opts.link && /^https:\/\/[^\s"<>]+$/.test(opts.link) && cell.userEnteredValue.stringValue) {
    cell.textFormatRuns = [{startIndex: 0, format: {link: {uri: opts.link}}}];
  }
  return cell;
}

function projectName(cases, caseId) {
  const found = cases.find(item => item.caseId === caseId);
  return found ? found.label.split("/").slice(1).join("/") : caseId;
}

function projectStyle(cases, caseId) {
  const index = cases.findIndex(item => item.caseId === caseId);
  const background = VIEW_STYLE.projects[(index < 0 ? cases.length : index) % VIEW_STYLE.projects.length];
  return {background, color: "#ffffff", bold: true, center: true};
}

function todoStatus(row) {
  if (row.state === "review") return "Needs review";
  if (DONE_STATES.includes(row.state)) return "Done";
  return row.kind === "awaiting_reply" ? "Waiting for reply" : "Not started";
}

function shortDay(value, timeZone) {
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return Utilities.formatDate(new Date(value + "T12:00:00Z"), "UTC", "MMM d");
  return Number.isFinite(Date.parse(value)) ? Utilities.formatDate(new Date(value), timeZone, "MMM d") : String(value || "");
}

// Open and review requests oldest first, then requests settled in the last week, newest first.
function todoViewRows(todo, cases, now, timeZone) {
  const since = now.getTime() - DONE_SHOWN_DAYS * 86400000;
  const pending = todo.filter(row => row.request_id && !DONE_STATES.includes(row.state))
    .sort((a, b) => String(a.opened_at).localeCompare(String(b.opened_at)));
  const done = todo.filter(row => row.request_id && DONE_STATES.includes(row.state) && Date.parse(row.updated_at) >= since)
    .sort((a, b) => String(b.updated_at).localeCompare(String(a.updated_at)));
  const header = TODO_VIEW_HEADERS.map(title => viewCell(title, Object.assign({bold: true}, VIEW_STYLE.header)));
  return [header].concat(pending.concat(done).map(row => {
    const status = todoStatus(row);
    return [
      viewCell(shortDay(row.opened_at, timeZone)),
      viewCell(projectName(cases, row.case), projectStyle(cases, row.case)),
      viewCell(row.task || row.subject || "(no subject)"),
      viewCell(personOf(row)),
      viewCell(row.counterpart_address),
      viewCell(row.thread_link ? "✉ Open" : "", {link: row.thread_link, center: true}),
      viewCell(row.due_date ? shortDay(row.due_date, timeZone) : ""),
      viewCell(status, Object.assign({bold: true, center: true}, VIEW_STYLE.status[status]))
    ];
  }));
}

// Every ledger row, oldest first, as in the video's ledger.
function ledgerViewRows(ledger, cases, timeZone) {
  const rows = ledger.filter(row => row.file_name)
    .sort((a, b) => String(a.received_at).localeCompare(String(b.received_at)));
  const header = LEDGER_VIEW_HEADERS.map(title => viewCell(title, Object.assign({bold: true}, VIEW_STYLE.header)));
  return [header].concat(rows.map(row => [
    viewCell(shortDay(row.received_at, timeZone)),
    viewCell(projectName(cases, row.case), projectStyle(cases, row.case)),
    viewCell(row.sender_name || row.sender),
    viewCell(row.file_name, {link: row.file_link}),
    viewCell(row.subject || (row.thread_link ? "Open in Gmail" : ""), {link: row.thread_link}),
    viewCell(LEDGER_STATUS[row.status] || row.status)
  ]));
}

function viewDigest(rows) {
  return Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, JSON.stringify(rows), Utilities.Charset.UTF_8)
    .map(byte => (byte & 255).toString(16).padStart(2, "0")).join("").slice(0, 32);
}

function sheetTabs(sheetId) {
  return Sheets.Spreadsheets.get(sheetId, {fields: "sheets.properties(sheetId,title,index,gridProperties)"}).sheets
    .map(item => item.properties);
}

// Writes one view when its content changed or its tab is missing. Returns true when it wrote.
function writeView(sheetId, tabs, digests, title, rows, widths, position) {
  const digest = viewDigest(rows);
  let tab = tabs.find(item => item.title === title);
  if (tab && digests[title] === digest) return false;
  if (!tab) {
    const created = Sheets.Spreadsheets.batchUpdate({requests: [{addSheet: {properties: {title, index: position,
      gridProperties: {frozenRowCount: 1}}}}]}, sheetId);
    const reply = created && created.replies && created.replies[0] && created.replies[0].addSheet;
    tab = reply ? reply.properties : sheetTabs(sheetId).find(item => item.title === title);
    if (!tab) throw new WorkerError("store", "The " + title + " tab could not be made.");
    Sheets.Spreadsheets.batchUpdate({requests: widths.map((pixelSize, index) => ({updateDimensionProperties: {
      range: {sheetId: tab.sheetId, dimension: "COLUMNS", startIndex: index, endIndex: index + 1},
      properties: {pixelSize}, fields: "pixelSize"}}))}, sheetId);
  }
  const rowCount = (tab.gridProperties && tab.gridProperties.rowCount) || 1000;
  const requests = [];
  if (rows.length > rowCount) {
    requests.push({appendDimension: {sheetId: tab.sheetId, dimension: "ROWS", length: rows.length - rowCount}});
  }
  // The whole used grid is rewritten, so rows that left the view are cleared.
  requests.push({updateCells: {
    range: {sheetId: tab.sheetId, startRowIndex: 0, endRowIndex: Math.max(rows.length, rowCount),
      startColumnIndex: 0, endColumnIndex: widths.length},
    rows: rows.map(cells => ({values: cells})),
    fields: "userEnteredValue,userEnteredFormat,textFormatRuns"
  }});
  Sheets.Spreadsheets.batchUpdate({requests}, sheetId);
  digests[title] = digest;
  return true;
}

// Rebuilds both views from the tabs as saved. Returns the number of views written.
function refreshViews(env, cases, now) {
  const sheetId = env.ids.sheetId;
  const timeZone = Session.getScriptTimeZone();
  const digests = JSON.parse(env.props.getProperty(VIEW_DIGESTS) || "{}");
  const tabs = sheetTabs(sheetId);
  let written = 0;
  if (writeView(sheetId, tabs, digests, TODO_VIEW, todoViewRows(readTable(sheetId, "ToDo"), cases, now, timeZone),
    TODO_VIEW_WIDTHS, 0)) written++;
  if (env.config.saveAttachments && attachHeadersReady(readRows(sheetId, "Attachments!A1:" +
      columnName(TABS.Attachments.length) + "1")[0] || [])) {
    if (writeView(sheetId, tabs, digests, LEDGER_VIEW, ledgerViewRows(readTable(sheetId, "Attachments"), cases, timeZone),
      LEDGER_VIEW_WIDTHS, 1)) written++;
  }
  if (written) env.props.setProperties({[VIEW_DIGESTS]: JSON.stringify(digests)});
  return written;
}

// A view problem never stops the mail work: it is logged and reported in RunLog.
function viewsSafely(env, cases, now) {
  try {
    const written = refreshViews(env, cases, now);
    if (written) console.log("Views rewritten: " + written);
    return "";
  } catch (error) {
    console.log("Views not refreshed: " + (error.kind || "unexpected"));
    return "views_error";
  }
}
