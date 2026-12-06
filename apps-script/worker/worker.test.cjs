// Offline tests for the secretary worker with simulated Google services. Run: node worker.test.cjs
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const FILES = ["JapaneseTranslations.gs", "Util.gs", "Judge.gs", "Store.gs", "Worker.gs", "Notify.gs", "Attach.gs", "Replies.gs", "Views.gs",
  "Routing.gs", "RoutingOperator.gs", "RoutingCommands.gs"];
const SOURCE = FILES.map(name => fs.readFileSync(path.join(__dirname, name), "utf8")).join("\n");
const JAPANESE_FIXTURE = JSON.parse(fs.readFileSync(path.join(__dirname, "../../fixtures/locales/ja.json"), "utf8")).worker;
const ACCOUNT = "owner@example.test";
const SENDER = "sender@fictional.test";
const START = Date.parse("2026-11-01T00:00:00Z");

// ---------- Static safety checks ----------
const FORBIDDEN = [/Messages\.send/, /\bDrafts\b/, /GmailApp/, /MailApp/, /\.trash\(/, /untrash/i,
  /Messages\.delete/, /Threads\.delete/, /batchDelete/, /batchModify/, /Permissions/, /\.forward\(/,
  /removeLabelIds/, /Labels\.(delete|update|patch)/, /Files\.(delete|update|copy)/, /setSharing|addEditor|addViewer/];
for (const pattern of FORBIDDEN) assert.equal(pattern.test(SOURCE), false, "forbidden call: " + pattern);
// Three destinations only: the judgment API, a webhook URL that passed the channel's URL check, and Slack's Web API
// at a fixed host with allowlisted methods.
assert.equal((SOURCE.match(/UrlFetchApp\.fetch\(/g) || []).length, 4);
assert.equal((SOURCE.match(/UrlFetchApp\.fetch\(DECISIONS_URL,/g) || []).length, 2);
assert.match(SOURCE, /UrlFetchApp\.fetch\(SLACK_API \+ method \+ query, request\)/);
assert.match(SOURCE, /const SLACK_API = "https:\/\/slack\.com\/api\/";/);
assert.match(SOURCE, /if \(!SLACK_METHODS\.includes\(method\)\) throw/);
assert.match(SOURCE, /const checked = \{url: checkedWebhookUrl\(dest\.channel, rawUrl\)[^\n]*\n[\s\S]{0,800}UrlFetchApp\.fetch\(checked\.url,/);
const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, "appsscript.json"), "utf8"));
assert.deepEqual([...manifest.oauthScopes].sort(), [
  "https://www.googleapis.com/auth/drive.file",
  "https://www.googleapis.com/auth/gmail.modify",
  "https://www.googleapis.com/auth/script.external_request",
  "https://www.googleapis.com/auth/script.scriptapp"
]);

// ---------- Simulated services ----------
function makeWorld(options = {}) {
  const world = {
    props: Object.assign({
      WORKER_CONFIG: JSON.stringify({account: ACCOUNT, correspondents: [SENDER], startAfter: "2026-11-01T00:00:00Z",
        excludedLabels: ["AI Memory / Exclude"]}),
      GEMINI_API_KEY: "test-key"
    }, options.props || {}),
    profile: options.profile || ACCOUNT,
    labels: [{id: "SENT", name: "SENT"}, {id: "INBOX", name: "INBOX"}, {id: "L_EX", name: "AI Memory / Exclude"}],
    messages: [], files: {}, sheets: {}, calls: [], fetches: [], posts: [], sleeps: 0, triggers: [], locked: false,
    webhook: options.webhook || (() => ({code: 200, text: "ok"})),
    decide: options.decide || defaultDecide, nextId: 1, slackCalls: [],
    slackApi: options.slackApi || (() => ({body: {ok: true, messages: []}}))
  };
  const context = {
    console,
    Utilities: {
      DigestAlgorithm: {SHA_256: "sha256"}, Charset: {UTF_8: "utf8"},
      computeDigest: (_alg, value) => Array.from(crypto.createHash("sha256")
        .update(Array.isArray(value) ? Buffer.from(value.map(byte => byte & 255)) : Buffer.from(value, "utf8")).digest())
        .map(byte => byte > 127 ? byte - 256 : byte),
      // Like Apps Script, decoding needs padded input.
      base64DecodeWebSafe: data => {
        if (data.length % 4) throw new Error("Could not decode string.");
        return Array.from(Buffer.from(data, "base64url")).map(byte => byte > 127 ? byte - 256 : byte);
      },
      newBlob: (bytes, mimeType, name) => ({bytes, mimeType, name,
        getDataAsString: () => Buffer.from(bytes.map(byte => byte & 255)).toString("utf8")}),
      sleep: () => { world.sleeps++; },
      formatDate: (date, timeZone, format) => {
        const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US", {timeZone, year: "numeric", month: "2-digit",
          day: "2-digit", hour: "numeric", minute: "2-digit", hourCycle: "h23"}).formatToParts(date).map(part => [part.type, part.value]));
        const named = Object.fromEntries(new Intl.DateTimeFormat("en-US", {timeZone, month: "short", weekday: "short"})
          .formatToParts(date).map(part => [part.type, part.value]));
        const md = named.month + " " + Number(parts.day);
        if (format === "yyyy-MM-dd") return parts.year + "-" + parts.month + "-" + parts.day;
        if (format === "H") return String(Number(parts.hour));
        if (format === "MMM d") return md;
        if (format === "MMM d, HH:mm") return md + ", " + parts.hour.padStart(2, "0") + ":" + parts.minute;
        if (format === "EEE, MMM d") return named.weekday + ", " + md;
        throw new Error("unsupported format " + format);
      }
    },
    Session: {getScriptTimeZone: () => "America/Los_Angeles"},
    PropertiesService: {getScriptProperties: () => ({
      getProperty: key => world.props[key] === undefined ? null : world.props[key],
      setProperties: values => Object.assign(world.props, values)
    })},
    LockService: {getScriptLock: () => ({
      tryLock: () => !world.locked && (world.locked = true), releaseLock: () => { world.locked = false; }
    })},
    ScriptApp: {
      EventType: {CLOCK: "CLOCK"},
      AuthMode: {FULL: "FULL"},
      getProjectTriggers: () => world.triggers.slice(),
      deleteTrigger: trigger => { world.triggers = world.triggers.filter(item => item !== trigger); },
      newTrigger: handler => ({timeBased: () => {
        const spec = {handler};
        const builder = {
          everyMinutes: minutes => { spec.minutes = minutes; return builder; },
          everyHours: hours => { spec.hours = hours; return builder; },
          create: () => { world.triggers.push({spec, getHandlerFunction: () => handler,
            getEventType: () => "CLOCK", getUniqueId: () => "1180012244002211774"}); }
        };
        return builder;
      }})
    },
    UrlFetchApp: {fetch: (url, request) => {
      if (url.startsWith("https://slack.com/api/")) {
        const [method, query] = url.slice("https://slack.com/api/".length).split("?");
        const params = request.payload ? JSON.parse(request.payload) : Object.fromEntries(new URLSearchParams(query || ""));
        world.slackCalls.push({method, params, auth: request.headers.Authorization});
        const answer = world.slackApi(method, params);
        return {getResponseCode: () => answer.code || 200, getContentText: () => JSON.stringify(answer.body)};
      }
      if (!url.startsWith("https://generativelanguage.googleapis.com/")) {
        world.posts.push({url, request, body: JSON.parse(request.payload)});
        const answer = world.webhook(url, request);
        if (answer.throws) throw new Error("network");
        return {getResponseCode: () => answer.code, getContentText: () => answer.text || "",
          getAllHeaders: () => answer.headers || {}};
      }
      const payload = JSON.parse(request.payload);
      world.fetches.push({url, request, payload});
      const result = world.decide(payload, world);
      return {getResponseCode: () => result.code || 200, getContentText: () => JSON.stringify({answers: result.answers || {}})};
    }},
    Drive: {Files: {
      create: (resource, blob) => {
        if (world.driveFails) throw new Error("drive");
        const id = "F" + world.nextId++;
        world.files[id] = Object.assign({id, trashed: false}, resource, blob ? {mimeType: blob.mimeType,
          content: Buffer.from(blob.bytes.map(byte => byte & 255))} : {});
        return {id, webViewLink: "https://drive.example.test/" + id};
      },
      get: id => world.files[id],
      list: options => {
        if (world.driveFails) throw new Error("drive");
        world.calls.push("drive.list");
        const all = options.q.match(/^'([^']+)' in parents and mimeType = '([^']+)' and trashed = false$/);
        const match = options.q.match(/^'([^']+)' in parents and name = '((?:[^'\\]|\\.)*)' and mimeType = '([^']+)' and trashed = false$/);
        assert.ok(match || all, "unexpected Drive query " + options.q);
        const [parent, name, mimeType] = match ? [match[1], match[2].replace(/\\(.)/g, "$1"), match[3]] : [all[1], null, all[2]];
        return {files: Object.values(world.files).filter(file => (file.parents || []).includes(parent) &&
          (name === null || file.name === name) && file.mimeType === mimeType && !file.trashed)
          .map(file => ({id: file.id, name: file.name, parents: file.parents}))};
      }
    }},
    Sheets: makeSheets(world),
    Gmail: makeGmail(world)
  };
  vm.createContext(context);
  vm.runInContext(SOURCE, context);
  world.context = context;
  world.run = code => vm.runInContext(code, context);
  return world;
}

function parseRange(range) {
  const match = range.match(/^(\w+)!([A-Z])(\d+)(?::([A-Z])(\d+)?)?$/);
  return {tab: match[1], col: match[2].charCodeAt(0) - 65, start: Number(match[3]), end: match[5] ? Number(match[5]) : null};
}

function makeSheets(world) {
  const values = (id, tab) => world.sheets[id].tabs[tab];
  return {
    Spreadsheets: {
      get: id => ({sheets: Object.keys(world.sheets[id].tabs).map((title, index) =>
        ({properties: {title, sheetId: index, gridProperties: {rowCount: 1000}}}))}),
      batchUpdate: (body, id) => {
        const sheet = world.sheets[id];
        const replies = [];
        for (const request of body.requests) {
          if (request.updateSheetProperties) {
            const old = Object.keys(sheet.tabs)[request.updateSheetProperties.properties.sheetId];
            sheet.tabs[request.updateSheetProperties.properties.title] = sheet.tabs[old];
            delete sheet.tabs[old];
          } else if (request.addSheet) {
            if (world.viewFails) throw new Error("sheets");
            const title = request.addSheet.properties.title;
            sheet.tabs[title] = [];
            replies.push({addSheet: {properties: {title, sheetId: Object.keys(sheet.tabs).indexOf(title),
              gridProperties: {rowCount: 1000}}}});
          } else if (request.updateCells) {
            // A view keeps its text in the tab, and its links and colors beside it.
            world.viewWrites = (world.viewWrites || 0) + 1;
            const title = Object.keys(sheet.tabs)[request.updateCells.range.sheetId];
            assert.equal(request.updateCells.range.endRowIndex, 1000);
            assert.ok(!JSON.stringify(request.updateCells.rows).includes("formulaValue"));
            sheet.tabs[title] = request.updateCells.rows.map(row => row.values.map(cell => cell.userEnteredValue.stringValue));
            sheet.links = sheet.links || {};
            sheet.links[title] = request.updateCells.rows.map(row => row.values.map(cell =>
              cell.textFormatRuns ? cell.textFormatRuns[0].format.link.uri : ""));
          }
        }
        return {replies};
      },
      Values: {
        get: (id, range) => {
          world.calls.push("sheets.get " + range);
          const {tab, start, end} = parseRange(range);
          const rows = values(id, tab).slice(start - 1, end || undefined);
          return {values: rows.length ? rows.map(row => row.slice()) : undefined};
        },
        append: (body, id, range) => {
          values(id, parseRange(range).tab).push(...body.values.map(row => row.map(String)));
        },
        batchUpdate: (body, id) => {
          for (const item of body.data) {
            const {tab, start, col} = parseRange(item.range);
            item.values.forEach((row, offset) => {
              const old = values(id, tab)[start - 1 + offset] || [];
              const kept = Array.from({length: col}, (_, index) => old[index] === undefined ? "" : old[index]);
              values(id, tab)[start - 1 + offset] = col ? kept.concat(row.map(String)) : row.map(String);
            });
          }
        }
      }
    }
  };
}

function makeGmail(world) {
  const find = id => world.messages.find(message => message.id === id);
  const headersOf = message => [
    {name: "From", value: message.from}, {name: "To", value: message.to}, {name: "Cc", value: message.cc || ""},
    {name: "Delivered-To", value: message.deliveredTo || ""}, {name: "Subject", value: message.subject}];
  return {Users: {
    getProfile: () => ({emailAddress: world.profile}),
    Labels: {
      list: () => ({labels: world.labels.slice()}),
      create: resource => { const label = {id: "L" + world.nextId++, name: resource.name}; world.labels.push(label); return label; }
    },
    Messages: {
      list: (_user, options) => {
        world.calls.push("gmail.list");
        world.lastQuery = options.q;
        const after = Number(options.q.match(/after:(\d+)/)[1]) * 1000;
        // Like Gmail, from:/to:/cc:/deliveredto: match by text, so a domain term also matches look-alikes.
        const terms = [...options.q.matchAll(/(from|to|cc|deliveredto):([^\s()]+)/g)].map(match => [match[1], match[2].toLowerCase()]);
        const field = {from: m => m.from, to: m => m.to, cc: m => m.cc, deliveredto: m => m.deliveredTo};
        const matches = message => terms.some(([key, value]) => String(field[key](message) || "").toLowerCase().includes(value));
        const ids = world.messages.filter(message => message.date >= after && matches(message) &&
          !message.labelIds.some(label => label === "SPAM" || label === "TRASH"))
          .sort((a, b) => b.date - a.date).map(message => ({id: message.id}));
        return {messages: ids};
      },
      get: (_user, id, options) => {
        world.calls.push("gmail." + options.format + " " + id);
        const message = find(id);
        const base = {id, threadId: message.threadId, internalDate: String(message.date), labelIds: message.labelIds.slice()};
        if (options.format === "metadata") return Object.assign(base, {payload: {headers: headersOf(message)}});
        const files = (message.attachments || []).map((file, index) => ({mimeType: file.mimeType, filename: file.name,
          // Gmail's web compose gives every attachment a Content-ID, not only inline images.
          headers: file.headers || [{name: "Content-Disposition", value: "attachment; filename=\"" + file.name + "\""},
            {name: "Content-ID", value: "<f_" + index + ">"}, {name: "X-Attachment-Id", value: "f_" + index}],
          body: {attachmentId: "A" + id + "_" + index, size: file.size === undefined ? file.content.length : file.size}}));
        return Object.assign(base, {payload: {mimeType: "multipart/mixed", headers: headersOf(message), parts: [
          {mimeType: "text/plain", filename: "", body: {data: Buffer.from(message.body).toString("base64url")}}].concat(files)}});
      },
      Attachments: {get: (_user, messageId, attachmentId) => {
        world.calls.push("gmail.attachment " + attachmentId);
        const [, index] = attachmentId.match(/_(\d+)$/);
        const file = find(messageId).attachments[Number(index)];
        // The advanced service returns unpadded web-safe base64, or the bytes themselves.
        const data = file.asBytes ? Array.from(file.content).map(byte => byte > 127 ? byte - 256 : byte)
          : Buffer.from(file.content).toString("base64url");
        return {data, size: file.content.length};
      }}
    },
    Threads: {
      get: (_user, threadId) => ({id: threadId, messages: world.messages.filter(message => message.threadId === threadId)
        .map(message => ({id: message.id, internalDate: String(message.date), labelIds: message.labelIds.slice()}))}),
      modify: (body, _user, threadId) => {
        world.calls.push("gmail.modify " + threadId);
        for (const message of world.messages.filter(item => item.threadId === threadId)) {
          for (const label of body.addLabelIds) if (!message.labelIds.includes(label)) message.labelIds.push(label);
        }
      }
    }
  }};
}

// Decides from fixed markers in the fictional text, standing in for the judgment API.
function defaultDecide(payload) {
  const input = JSON.parse(payload.input);
  const text = input.excerpt;
  const answers = {};
  const confident = choice => ({type: "choice", choice, confidence: 0.95});
  if (payload.questions.case) {
    answers.case = confident(/\[pine\]/.test(text) ? "pine" : /\[maple\]/.test(text) ? "maple"
      : /\[either\]/.test(text) ? "unclear" : "none");
  }
  if (payload.questions.fits) answers.fits = confident(/\[other\]/.test(text) ? "no" : "yes");
  if (payload.questions.action) answers.action = confident(/\[ask\]/.test(text) ? "reply_needed" : "no_reply");
  if (payload.questions.asks_reply) answers.asks_reply = confident(/\[ask\]/.test(text) ? "yes" : "no");
  if (payload.questions.relation) {
    answers.relation = confident(/\[withdraw\]/.test(text) ? "withdraws" : /\[correct\]/.test(text) ? "corrects" : "keeps");
  }
  return {answers};
}

let clock = START;
function addMessage(world, fields) {
  clock += 60000;
  const message = Object.assign({id: "m" + (world.messages.length + 1), date: clock, labelIds: []}, fields);
  if (message.direction === "out") {
    message.from = "Owner <" + ACCOUNT + ">";
    message.to = message.to || "Sam Sender <" + SENDER + ">";
    message.labelIds.push("SENT");
  } else {
    message.from = message.from || "Sam Sender <" + SENDER + ">";
    message.to = message.to || ACCOUNT;
    message.labelIds.push("INBOX");
  }
  message.subject = message.subject || "Fictional " + message.threadId;
  world.messages.push(message);
  return message;
}

function setUp(world) {
  world.sheets = new Proxy(world.sheets, {});
  const realCreate = world.context.Drive.Files.create;
  world.context.Drive.Files.create = (resource, ...rest) => {
    const result = realCreate(resource, ...rest);
    if (resource.mimeType === "application/vnd.google-apps.spreadsheet") {
      world.sheets[result.id] = {tabs: {Sheet1: []}};
      world.files[result.id].parents = resource.parents;
    }
    return result;
  };
  const ids = world.run("setupSecretary()");
  return ids.sheetId;
}

const tab = (world, sheetId, name) => world.sheets[sheetId].tabs[name];
const rowsOf = (world, sheetId, name) => {
  const [headers, ...rows] = tab(world, sheetId, name);
  return rows.filter(row => row.some(Boolean)).map(row => Object.fromEntries(headers.map((title, index) => [title, row[index] || ""])));
};
const labelName = (world, id) => world.labels.find(label => label.id === id)?.name;
const threadLabels = (world, threadId) => [...new Set(world.messages.filter(message => message.threadId === threadId)
  .flatMap(message => message.labelIds))].map(id => labelName(world, id)).filter(name => name.startsWith("Case"));
function register(world, sheetId) {
  tab(world, sheetId, "Index").push(
    ["pine", "Case/Pine", "Pine print job: proofs, quantities and paper for the Pine brochure.", "", "", ""],
    ["maple", "Case/Maple", "Maple sample labels: dimensions, foil and paper thickness.", "", "", ""]);
}
function enable(world, sheetId) {
  tab(world, sheetId, "Control")[1] = ["enabled", "TRUE"];
}

// ---------- Pure helpers ----------
{
  const world = makeWorld();
  assert.equal(world.run(`requestId("owner@example.test", "pine", "18c0ffee12345678", 1)`), "91d207468816ff84b3ff8d78");
  assert.equal(world.run(`requestId("owner@example.test", "caf\\u00e9", "abc", 1)`), "93de6edbcef943de5c9ce3a2");
  assert.equal(world.run(`threadLink("owner@example.test", "t1")`), "https://mail.google.com/mail/u/?authuser=owner%40example.test#all/t1");
  const masked = world.run(`maskText("Write to a.b@c.example or see https://x.example/p?q=1, call +1 (415) 555-0100. Order 120 copies by 2026-11-21.")`);
  assert.equal(masked, "Write to [email] or see [url] call [phone]. Order 120 copies by 2026-11-21.");
  // Key-like strings. The fake keys are built here, piece by piece, so no key-shaped literal sits in the repository.
  const mask = text => world.run(`maskText(${JSON.stringify(text)})`);
  const run = (chars, n) => Array.from({length: n}, (_, i) => chars[(i * 7) % chars.length]).join("");
  const mixed = run("aB3dE5fG7hJ9kL2mN4pQ6rS8tU0vW", 40);
  const hex32 = run("0123456789abcdef", 32);
  const fakes = {
    openai: "s" + "k-" + mixed,
    anthropic: "s" + "k-ant-api03-" + mixed,
    stripe: "s" + "k_live_" + mixed.slice(0, 24),
    github: "gh" + "p_" + mixed.slice(0, 36),
    githubPat: "github" + "_pat_" + mixed.slice(0, 30),
    gitlab: "gl" + "pat-" + mixed.slice(0, 20),
    slack: "xo" + "xb-" + "1234-5678-" + mixed.slice(0, 12),
    google: "AI" + "za" + mixed.slice(0, 35),
    aws: "AK" + "IA" + run("ABCDEFGHJKLMNP234567", 16),
    oauth: "ya" + "29." + mixed.slice(0, 30),
    twilio: "A" + "C" + hex32,
    telegram: "123456789:" + mixed.slice(0, 35),
    jwt: "ey" + "J" + mixed.slice(0, 20) + ".ey" + "J" + mixed.slice(0, 20) + "." + mixed.slice(0, 20),
    generic: mixed.slice(0, 26),
    sha: run("0123456789abcdef", 40)
  };
  for (const [name, fake] of Object.entries(fakes)) {
    const out = mask("Here it is " + fake + " thanks");
    assert.equal(out, "Here it is [key] thanks", name);
  }
  const pem = "-----BEGIN " + "PRIVATE KEY----- " + mixed + " " + mixed + " -----END " + "PRIVATE KEY-----";
  assert.equal(mask("Key: " + pem + " done"), "Key: [key] done");
  assert.equal(mask("-----BEGIN " + "RSA PRIVATE KEY----- " + mixed), "[key]", "a cut-off key block is hidden to the end");
  // A labelled value is hidden even when it looks ordinary.
  assert.equal(mask("password: hunter2, then log in"), "password: [key], then log in");
  assert.equal(mask("API key = abc123 please"), "API key = [key] please");
  assert.equal(mask(JAPANESE_FIXTURE.passwordInput), JAPANESE_FIXTURE.passwordMasked);
  assert.equal(mask(JAPANESE_FIXTURE.tokenInput), JAPANESE_FIXTURE.tokenMasked);
  assert.equal(mask("PIN: 4821"), "PIN: [key]");
  // Ordinary text is left alone: words containing a label, short codes, dates, amounts, plain long words and Japanese.
  for (const plain of ["Shipping: Monday", "Spin: fast", "Tokens: plenty of them", "Order PO-2026-1121 for 120 copies",
    "Total 1,250.00 USD by 2026-11-21", "internationalization-and-localization", JAPANESE_FIXTURE.ordinaryMail,
    "Version v0.5.11 and ao-architecture"]) {
    assert.equal(mask(plain), plain, plain);
  }
  // A key inside a link or an address goes with it; a bot token's digits are not left as a phone number.
  assert.equal(mask("See https://x.example/cb?token=" + mixed), "See [url]");
  assert.equal(mask("Write to " + mixed.slice(0, 26) + "@x.example today"), "Write to [email] today", "an address is hidden whole");
  assert.equal(mask("Bot " + fakes.telegram + " ready"), "Bot [key] ready");
  assert.equal(world.run(`stripQuoted("Thanks, done.\\n\\nOn Mon, Nov 3, 2026 Sam wrote:\\n> old request")`).trim(), "Thanks, done.");
  assert.equal(world.run(`stripQuoted("New text\\n> quoted line\\nmore")`), "New text\nmore");
  assert.equal(world.run(`excerptFor(parseWorkerConfig(JSON.stringify({account: "a@b.test", correspondents: ["c@d.test"], startAfter: "2026-11-01T00:00:00Z", excerptChars: 5})), "abcdefghij")`), "abcde");
  for (const bad of [{intervalMinutes: 45}, {intervalMinutes: 180}, {minConfidence: 0}, {reviewLabel: "Review"}, {correspondents: []}]) {
    assert.throws(() => world.run(`parseWorkerConfig(${JSON.stringify(JSON.stringify(Object.assign(
      {account: "a@b.test", correspondents: ["c@d.test"], startAfter: "2026-11-01T00:00:00Z"}, bad)))})`), /must/);
  }
}

// ---------- Correspondents by address or whole domain ----------
{
  const world = makeWorld();
  const parse = extra => world.run(`parseWorkerConfig(${JSON.stringify(JSON.stringify(Object.assign(
    {account: "owner@example.test", correspondents: ["c@d.test"], startAfter: "2026-11-01T00:00:00Z"}, extra)))}).correspondents`);
  assert.deepEqual([...parse({correspondents: ["@ACME.test", " Pat@Partner.test "]})], ["@acme.test", "pat@partner.test"]);
  for (const bad of [["@gmail.com"], ["@yahoo.co.jp"], ["@example.test"], ["acme.test"], ["@acme"], ["@"], ["pat@"], [""], [7]]) {
    assert.throws(() => parse({correspondents: bad}), /correspondents must/, JSON.stringify(bad));
  }
  assert.equal(world.run(`isCorrespondent({correspondents: ["@acme.test", "pat@partner.test"]}, "Kim@Acme.test")`), true);
  assert.equal(world.run(`isCorrespondent({correspondents: ["@acme.test"]}, "kim@sub.acme.test")`), false, "subdomains are not included");
  assert.equal(world.run(`isCorrespondent({correspondents: ["@acme.test"]}, "kim@notacme.test")`), false);
  assert.equal(world.run(`isCorrespondent({correspondents: ["pat@partner.test"]}, "kim@partner.test")`), false);
  assert.equal(world.run(`isCorrespondent({correspondents: ["@acme.test"]}, "")`), false);
}
{
  // A whole-domain correspondent: everyone at that exact domain is in scope, in either direction; others are not.
  const world = makeWorld({props: {WORKER_CONFIG: JSON.stringify({account: ACCOUNT, correspondents: ["@fictional.test"],
    startAfter: "2026-11-01T00:00:00Z", excludedLabels: ["AI Memory / Exclude"]})}});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  const colleague = addMessage(world, {threadId: "d1", from: "Kim <kim@fictional.test>", body: "[pine] Please confirm the proof. [ask]"});
  const sub = addMessage(world, {threadId: "d2", from: "Lee <lee@sub.fictional.test>", body: "[pine] [ask]"});
  const lookalike = addMessage(world, {threadId: "d3", from: "Max <max@notfictional.test>", body: "[pine] [ask]"});
  const outgoing = addMessage(world, {threadId: "d4", direction: "out", to: "Ana <ana@fictional.test>", body: "[maple] Could you send the file? [ask]"});
  world.run("runWorker()");
  assert.match(world.lastQuery, /^\(from:fictional\.test OR to:fictional\.test OR cc:fictional\.test\) after:\d+$/);
  const outcome = Object.fromEntries(rowsOf(world, sheetId, "WorkerState").map(row => [row.message_id, row.outcome]));
  assert.equal(outcome[colleague.id], "labeled");
  assert.equal(outcome[outgoing.id], "labeled");
  assert.equal(outcome[sub.id], "out_of_scope");
  assert.equal(outcome[lookalike.id], "out_of_scope");
  assert.deepEqual(threadLabels(world, "d1"), ["Case/Pine"]);
  assert.deepEqual(threadLabels(world, "d2"), []);
  // A thread recorded only as out of scope is not tracked: a second message from the look-alike stays out.
  const again = addMessage(world, {threadId: "d3", from: "Max <max@notfictional.test>", body: "[pine] Still me. [ask]"});
  world.run("runWorker()");
  assert.equal(Object.fromEntries(rowsOf(world, sheetId, "WorkerState").map(row => [row.message_id, row.outcome]))[again.id], "out_of_scope");
}

// ---------- Intake addresses and tracked threads ----------
{
  const world = makeWorld();
  const parse = extra => world.run(`parseWorkerConfig(${JSON.stringify(JSON.stringify(Object.assign(
    {account: "owner@example.test", correspondents: ["c@d.test"], startAfter: "2026-11-01T00:00:00Z"}, extra)))})`);
  assert.deepEqual([...parse({}).inboundAddresses], []);
  assert.deepEqual([...parse({inboundAddresses: ["Contact@Biz.test", "@biz2.test"]}).inboundAddresses], ["contact@biz.test", "@biz2.test"]);
  for (const bad of [["@gmail.com"], ["owner@example.test"], ["@example.test"], "contact@biz.test", ["biz.test"], [3]]) {
    assert.throws(() => parse({inboundAddresses: bad}), /inboundAddresses must/, JSON.stringify(bad));
  }
  assert.throws(() => parse({maxTrackedThreads: 0}), /maxTrackedThreads must/);
}
{
  // Mail to the owner's intake address is read whoever sent it; the thread is then followed, in both directions.
  const world = makeWorld({props: {WORKER_CONFIG: JSON.stringify({account: ACCOUNT, correspondents: [SENDER],
    inboundAddresses: ["contact@biz.test"], startAfter: "2026-11-01T00:00:00Z", maxMessagesPerRun: 40})}});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  const enquiry = addMessage(world, {threadId: "i1", from: "Cus <cus@random.test>", to: "contact@biz.test",
    body: "[pine] Can you automate our invoices? [ask]"});
  const forwarded = addMessage(world, {threadId: "i2", from: "Ivy <ivy@random2.test>", to: "list@other.test",
    deliveredTo: "contact@biz.test", body: "[maple] A question about labels. [ask]"});
  const direct = addMessage(world, {threadId: "i3", from: "Cus <cus@random.test>", body: "[pine] A new topic. [ask]"});
  const ccOnly = addMessage(world, {threadId: "i4", from: "Bo <bo@random3.test>", to: "x@random3.test", cc: "contact@biz.test",
    body: "[pine] Copying your contact address. [ask]"});
  world.run("runWorker()");
  assert.match(world.lastQuery, /to:contact@biz\.test OR cc:contact@biz\.test OR deliveredto:contact@biz\.test/);
  let outcome = Object.fromEntries(rowsOf(world, sheetId, "WorkerState").map(row => [row.message_id, row.outcome]));
  assert.equal(outcome[enquiry.id], "labeled");
  assert.equal(outcome[forwarded.id], "labeled");
  assert.equal(outcome[ccOnly.id], "labeled");
  assert.ok([undefined, "out_of_scope"].includes(outcome[direct.id]), "the enquirer writing elsewhere, in a new thread, is not read");
  assert.deepEqual(threadLabels(world, "i3"), []);
  const opened = rowsOf(world, sheetId, "ToDo").find(row => row.thread_id === "i1");
  assert.deepEqual([opened.kind, opened.state, opened.counterpart], ["reply_needed", "open", "Cus"]);
  // The owner answers the enquirer directly: in scope because the thread is tracked, and it closes the request.
  const answer = addMessage(world, {threadId: "i1", direction: "out", to: "Cus <cus@random.test>", body: "Yes, we can. Details attached."});
  // The enquirer writes back to the owner's own address, not the intake address: found through the tracked thread.
  const followUp = addMessage(world, {threadId: "i1", from: "Cus <cus@random.test>", body: "[pine] Great, what does it cost? [ask]"});
  world.run("runWorker()");
  outcome = Object.fromEntries(rowsOf(world, sheetId, "WorkerState").map(row => [row.message_id, row.outcome]));
  assert.equal(outcome[answer.id], "labeled");
  assert.equal(outcome[followUp.id], "labeled");
  const rows = rowsOf(world, sheetId, "ToDo").filter(row => row.thread_id === "i1").map(row => [row.kind, row.state]);
  assert.deepEqual(rows, [["reply_needed", "closed"], ["reply_needed", "open"]]);
  // After the request is closed in one run, a later message from the enquirer is still followed (recent thread).
  const second = addMessage(world, {threadId: "i1", direction: "out", to: "Cus <cus@random.test>", body: "It costs 500."});
  world.run("runWorker()");
  assert.deepEqual(rowsOf(world, sheetId, "ToDo").filter(row => row.thread_id === "i1").map(row => row.state), ["closed", "closed"]);
  const later = addMessage(world, {threadId: "i1", from: "Cus <cus@random.test>", body: "[pine] Can we start next week? [ask]"});
  // A message older than the start point in a followed thread is never read.
  const old = addMessage(world, {threadId: "i1", from: "Cus <cus@random.test>", date: Date.parse("2026-10-01T00:00:00Z"), body: "[pine] Old. [ask]"});
  // An unrelated stranger writing to the owner in a new thread stays out of scope.
  const stranger = addMessage(world, {threadId: "i5", from: "Zed <zed@random.test>", body: "[pine] Hello. [ask]"});
  world.run("runWorker()");
  outcome = Object.fromEntries(rowsOf(world, sheetId, "WorkerState").map(row => [row.message_id, row.outcome]));
  assert.equal(outcome[second.id], "labeled");
  assert.equal(outcome[later.id], "labeled", "a closed but recent thread is still followed");
  assert.equal(outcome[old.id], undefined, "mail before the start point is not even fetched");
  assert.equal(rowsOf(world, sheetId, "ToDo").filter(row => row.thread_id === "i1" && row.state === "open").length, 1);
  assert.ok([undefined, "out_of_scope"].includes(Object.fromEntries(rowsOf(world, sheetId, "WorkerState").map(row => [row.message_id, row.outcome]))[stranger.id]));
  assert.deepEqual(threadLabels(world, "i5"), []);
  assert.equal(rowsOf(world, sheetId, "ToDo").some(row => ["i3", "i5"].includes(row.thread_id)), false);
}

// ---------- Excluded addresses ----------
{
  const world = makeWorld();
  const parse = extra => world.run(`parseWorkerConfig(${JSON.stringify(JSON.stringify(Object.assign(
    {account: "owner@example.test", correspondents: ["c@d.test"], startAfter: "2026-11-01T00:00:00Z"}, extra)))})`);
  assert.deepEqual([...parse({}).excludedAddresses], []);
  assert.deepEqual([...parse({excludedAddresses: ["Biz@Mail.test", "@biz.test"]}).excludedAddresses], ["biz@mail.test", "@biz.test"]);
  for (const bad of [["@gmail.com"], ["owner@example.test"], ["@example.test"], "@biz.test", ["biz.test"], [3]]) {
    assert.throws(() => parse({excludedAddresses: bad}), /excludedAddresses must/, JSON.stringify(bad));
  }
}
{
  // Mail that another mailbox handles is skipped before its body is read or judged, whatever else would bring it in.
  const world = makeWorld({props: {WORKER_CONFIG: JSON.stringify({account: ACCOUNT, correspondents: [SENDER, "@partner.test"],
    inboundAddresses: ["contact@biz.test"], excludedAddresses: ["@biz.test", "biz@mail.test"],
    startAfter: "2026-11-01T00:00:00Z", maxMessagesPerRun: 40})}});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  const kept = addMessage(world, {threadId: "x1", from: "Sam <" + SENDER + ">", body: "[pine] Normal request. [ask]"});
  const intake = addMessage(world, {threadId: "x2", from: "Cus <cus@random.test>", to: "contact@biz.test",
    body: "[pine] Website enquiry. [ask]"});
  const relayed = addMessage(world, {threadId: "x3", from: "Sam <" + SENDER + ">", to: "list@other.test",
    deliveredTo: "biz@mail.test", body: "[pine] Forwarded through the business account. [ask]"});
  const copied = addMessage(world, {threadId: "x4", from: "Pat <pat@partner.test>", cc: "info@biz.test",
    body: "[pine] Copying the business. [ask]"});
  const fromBiz = addMessage(world, {threadId: "x5", from: "Biz <biz@mail.test>", body: "[pine] From the business account. [ask]"});
  const sentToBiz = addMessage(world, {threadId: "x6", direction: "out", to: "Pat <pat@partner.test>, info@biz.test",
    body: "Can you confirm? [ask]"});
  const lookalike = addMessage(world, {threadId: "x7", from: "Pat <pat@partner.test>", cc: "a@sub.biz.test",
    body: "[pine] A subdomain is not the excluded domain. [ask]"});
  world.run("runWorker()");
  const outcome = Object.fromEntries(rowsOf(world, sheetId, "WorkerState").map(row => [row.message_id, row.outcome]));
  assert.equal(outcome[kept.id], "labeled");
  assert.equal(outcome[lookalike.id], "labeled");
  for (const message of [intake, relayed, copied, fromBiz, sentToBiz]) {
    assert.ok([undefined, "excluded"].includes(outcome[message.id]), "excluded: " + message.threadId);
    assert.equal(world.calls.includes("gmail.full " + message.id), false, "not read in full: " + message.threadId);
    assert.deepEqual(threadLabels(world, message.threadId), [], "not labeled: " + message.threadId);
  }
  assert.equal(outcome[intake.id], "excluded");
  assert.equal(rowsOf(world, sheetId, "ToDo").some(row => ["x2", "x3", "x4", "x5", "x6"].includes(row.thread_id)), false);
  // A tracked thread does not bring an excluded message back in, whether the business is copied or is the sender.
  const inThread = addMessage(world, {threadId: "x1", from: "Sam <" + SENDER + ">", cc: "info@biz.test",
    body: "[pine] Now copying the business. [ask]"});
  const bizInThread = addMessage(world, {threadId: "x1", from: "Biz <biz@mail.test>", body: "[pine] The business joins in. [ask]"});
  world.run("runWorker()");
  const later = Object.fromEntries(rowsOf(world, sheetId, "WorkerState").map(row => [row.message_id, row.outcome]));
  assert.equal(later[inThread.id], "excluded");
  assert.equal(later[bizInThread.id], "excluded");
}

// ---------- Setup, disabled switch and triggers ----------
{
  const world = makeWorld();
  const sheetId = setUp(world);
  assert.deepEqual(Object.keys(world.sheets[sheetId].tabs), ["Index", "ToDo", "Attachments", "WorkerState", "RunLog", "Control"]);
  assert.equal(world.files[world.props.SECRETARY_FOLDER_ID].name, "Claude Secretary");
  assert.equal(world.run("setupSecretary().sheetId"), sheetId, "setup is idempotent");
  assert.equal(world.run("runWorker().result"), "disabled");
  assert.equal(world.calls.includes("gmail.list"), false, "a disabled worker reads no mail");
  enable(world, sheetId);
  assert.equal(world.run("runWorker().result"), "no_cases");
  assert.equal(world.run("installTrigger()"), "Installed: every 60 minutes.");
  world.run("installTrigger()");
  assert.equal(world.triggers.length, 1);
  assert.deepEqual(world.triggers[0].spec, {handler: "runWorker", hours: 1});
  assert.equal(world.run("removeTrigger()"), 1);
  assert.equal(world.triggers.length, 0);
}

// ---------- End-to-end routing and reply state ----------
{
  const world = makeWorld({props: {WORKER_CONFIG: JSON.stringify({account: ACCOUNT, correspondents: [SENDER],
    startAfter: "2026-11-01T00:00:00Z", excludedLabels: ["AI Memory / Exclude"], maxMessagesPerRun: 40})}});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  addMessage(world, {threadId: "t1", body: "[pine] Please confirm the proof by Friday. [ask]"});
  addMessage(world, {threadId: "t1", direction: "out", body: "Confirmed, thank you.\n\nOn Mon Sam wrote:\n> [ask]"});
  addMessage(world, {threadId: "t2", body: "Newsletter about something else."});
  addMessage(world, {threadId: "t3", body: "[either] Could this be the label or the brochure? [ask]"});
  addMessage(world, {threadId: "t4", body: "[maple] New thread: what is the paper thickness? [ask]"});
  addMessage(world, {threadId: "t5", body: "[pine] First request: the quantity. [ask]"});
  addMessage(world, {threadId: "t5", body: "[pine] Second request: the paper. [ask]"});
  addMessage(world, {threadId: "t5", direction: "out", body: "The quantity is 180."});
  addMessage(world, {threadId: "t6", direction: "out", body: "[pine] Could you send the final file? [ask]"});
  addMessage(world, {threadId: "t6", body: "Here is the final file."});
  const stranger = addMessage(world, {threadId: "t7", from: "Other <other@elsewhere.test>", body: "[pine] [ask]"});
  const excluded = addMessage(world, {threadId: "t8", body: "[pine] [ask]", labelIds: ["L_EX"]});
  addMessage(world, {threadId: "t9", direction: "out", body: "[pine] Could you send the proof? [ask]"});
  addMessage(world, {threadId: "t9", direction: "out", body: "[pine] Following up: could you send the proof today? [ask]"});
  addMessage(world, {threadId: "t9", body: "Here is the proof."});
  const t10First = addMessage(world, {threadId: "t10", body: "[pine] Please confirm 120 copies. [ask]"});
  addMessage(world, {threadId: "t10", body: "[correct] Correction: please confirm 180 copies, not 120. [ask]"});
  addMessage(world, {threadId: "t10", direction: "out", body: "Confirmed: 180 copies."});
  addMessage(world, {threadId: "t11", direction: "out", body: "[pine] Could you confirm the exhibit scale? [ask]"});
  addMessage(world, {threadId: "t11", direction: "out", body: "[withdraw] No need to confirm the scale after all."});
  addMessage(world, {threadId: "t12", body: "[pine] What pickup time works for you? [ask]"});
  addMessage(world, {threadId: "t12", body: "[withdraw] We arranged the pickup ourselves, so no reply is needed."});
  addMessage(world, {threadId: "t13", body: "[pine] First: the quantity? [ask]"});
  addMessage(world, {threadId: "t13", body: "[pine] Second: the paper? [ask]"});
  addMessage(world, {threadId: "t13", body: "[withdraw] Never mind that question."});

  const result = world.run("runWorker()");
  assert.equal(result.result, "ok");
  assert.equal(result.processed, 24, "the stranger's mail is not even listed by the search");
  assert.deepEqual(threadLabels(world, "t1"), ["Case/Pine"]);
  assert.deepEqual(threadLabels(world, "t2"), [], "mail matching no case stays unlabeled");
  assert.deepEqual(threadLabels(world, "t3"), ["Case/Review"]);
  assert.deepEqual(threadLabels(world, "t4"), ["Case/Maple"], "a new thread in an existing case is picked up");
  assert.deepEqual(threadLabels(world, "t5"), ["Case/Pine"], "one owner reply settles the thread");
  assert.deepEqual(threadLabels(world, "t7"), []);
  assert.deepEqual(threadLabels(world, "t8"), []);
  assert.equal(world.calls.includes("gmail.full " + stranger.id), false, "out-of-scope mail is never read");
  assert.equal(world.calls.includes("gmail.full " + excluded.id), false, "excluded mail is never read");

  const todo = rowsOf(world, sheetId, "ToDo");
  const byThread = threadId => todo.filter(row => row.thread_id === threadId).map(row => [row.kind, row.state]);
  assert.deepEqual(byThread("t1"), [["reply_needed", "closed"]], "an owner reply closes the request; thanks opens no wait");
  assert.deepEqual(byThread("t4"), [["reply_needed", "open"]]);
  assert.deepEqual(byThread("t5"), [["reply_needed", "closed"], ["reply_needed", "closed"]],
    "one owner reply closes every open request in the thread, as in the reference design");
  assert.deepEqual(byThread("t6"), [["awaiting_reply", "closed"]], "a counterpart reply closes the wait");
  assert.deepEqual(byThread("t9"), [["awaiting_reply", "superseded"], ["awaiting_reply", "closed"]],
    "a later owner ask replaces the earlier one, so one counterpart reply closes the wait");
  assert.deepEqual(threadLabels(world, "t9"), ["Case/Pine"], "a replaced ask sends nothing to review");
  assert.deepEqual(byThread("t10"), [["reply_needed", "closed"]], "a correction keeps one request, and one reply closes it");
  assert.equal(todo.find(row => row.thread_id === "t10").request_id, world.run(`requestId("${ACCOUNT}", "pine", "${t10First.id}", 1)`),
    "a corrected request keeps the CLI request ID of its opening message");
  assert.deepEqual(byThread("t11"), [["awaiting_reply", "withdrawn"]], "the owner can withdraw an ask");
  assert.deepEqual(byThread("t12"), [["reply_needed", "withdrawn"]], "the counterpart can withdraw a request");
  for (const thread of ["t10", "t11", "t12"]) assert.deepEqual(threadLabels(world, thread), ["Case/Pine"], thread + " needs no review");
  assert.deepEqual(byThread("t13"), [["reply_needed", "review"], ["reply_needed", "review"]],
    "a withdrawal with two open requests from the sender goes to review");
  assert.deepEqual(threadLabels(world, "t13").sort(), ["Case/Pine", "Case/Review"]);
  const relationAsked = world.fetches.filter(fetch => fetch.payload.questions.relation).length;
  assert.equal(relationAsked, 7, "the relation question is asked only when the sender has an open request");
  assert.equal(byThread("t3").length, 0);
  const t1 = todo.find(row => row.thread_id === "t1");
  assert.equal(t1.request_id, world.run(`requestId("${ACCOUNT}", "pine", "m1", 1)`));
  assert.equal(t1.thread_link, "https://mail.google.com/mail/u/?authuser=owner%40example.test#all/t1");
  assert.equal(t1.counterpart, "Sam Sender");
  assert.equal(t1.counterpart_address, SENDER, "the ToDo row keeps who to answer");
  assert.equal(t1.subject, "Fictional t1", "the subject is kept as written");
  assert.equal(t1.snippet, "[pine] Please confirm the proof by Friday. [ask]");
  assert.equal(JSON.stringify(todo.map(row => Object.assign({}, row, {counterpart_address: ""}))).includes(SENDER), false,
    "the address appears only in its own column");

  for (const fetch of world.fetches) {
    const input = fetch.payload.input;
    assert.equal(/@/.test(input) && /\w@\w/.test(JSON.parse(input).excerpt), false, "no address in the excerpt");
    assert.ok(JSON.parse(input).excerpt.length <= 1000);
    assert.deepEqual(Object.keys(JSON.parse(input)).sort(), ["direction", "excerpt", "sender_domain", "subject"]);
  }
  const ownerReply = world.fetches.find(fetch => JSON.parse(fetch.payload.input).excerpt.startsWith("Confirmed"));
  assert.equal(JSON.parse(ownerReply.payload.input).excerpt, "Confirmed, thank you.", "quoted history is removed");
  assert.ok(ownerReply.payload.questions.fits, "a labeled thread inherits its case");

  const labelsCreated = world.labels.map(label => label.name).filter(name => name.startsWith("Case"));
  assert.deepEqual(labelsCreated.sort(), ["Case", "Case/Maple", "Case/Pine", "Case/Review"]);
  const log = rowsOf(world, sheetId, "RunLog");
  assert.equal(log.at(-1).result, "ok");

  // A quiet rerun reads no bodies and makes no judgment calls.
  const fetchCount = world.fetches.length;
  world.calls.length = 0;
  const quiet = world.run("runWorker()");
  assert.equal(quiet.processed, 0);
  assert.equal(world.fetches.length, fetchCount);
  assert.equal(world.calls.some(call => call.startsWith("gmail.full")), false);
  assert.equal(rowsOf(world, sheetId, "WorkerState").length, 24, "no message is recorded twice");

  // A later counterpart reply in the open Maple thread does not close our own request.
  addMessage(world, {threadId: "t4", body: "Any update?"});
  world.run("runWorker()");
  assert.deepEqual(rowsOf(world, sheetId, "ToDo").filter(row => row.thread_id === "t4").map(row => row.state), ["open"]);

  // A message that seems to belong to another case sends its thread to review.
  addMessage(world, {threadId: "t4", body: "[other] This is about the brochure instead."});
  world.run("runWorker()");
  assert.deepEqual(threadLabels(world, "t4").sort(), ["Case/Maple", "Case/Review"]);
}

// ---------- Routing by a correspondent's address (Index column G) ----------
{
  const OTHER = "pat@partner.test";
  const world = makeWorld({props: {WORKER_CONFIG: JSON.stringify({account: ACCOUNT, correspondents: [SENDER, "@partner.test"],
    startAfter: "2026-11-01T00:00:00Z"})}});
  const asked = [];
  world.decide = payload => { asked.push(Object.keys(payload.questions).sort().join(",")); return defaultDecide(payload); };
  const sheetId = setUp(world);
  register(world, sheetId);
  const index = tab(world, sheetId, "Index");
  // Without the "addresses" header, column G is ignored.
  index[1][6] = SENDER;
  enable(world, sheetId);
  addMessage(world, {threadId: "a0", body: "No marker here. [ask]"});
  world.run("runWorker()");
  assert.deepEqual(threadLabels(world, "a0"), []);
  // With the header, a listed correspondent decides the case, in both directions, and the AI is not asked which case.
  index[0][6] = "addresses";
  index[1][6] = " Sender@Fictional.test ";
  asked.length = 0;
  addMessage(world, {threadId: "a1", body: "Please send the PDF you promised. [ask]"});
  addMessage(world, {threadId: "a2", direction: "out", body: "Did you send the PDF you promised? [ask]"});
  world.run("runWorker()");
  assert.deepEqual([threadLabels(world, "a1"), threadLabels(world, "a2")], [["Case/Pine"], ["Case/Pine"]]);
  assert.deepEqual(asked, ["action", "asks_reply"]);
  const opened = rowsOf(world, sheetId, "ToDo").filter(row => ["a1", "a2"].includes(row.thread_id));
  assert.deepEqual(opened.map(row => [row.thread_id, row.case, row.kind, row.state]),
    [["a1", "pine", "reply_needed", "open"], ["a2", "pine", "awaiting_reply", "open"]]);
  // A company @domain works too; a correspondent listed under two cases goes back to the AI's case question.
  index[2][6] = "@partner.test, " + SENDER;
  asked.length = 0;
  addMessage(world, {threadId: "a3", from: "Pat <" + OTHER + ">", body: "Sample sizes? [ask]"});
  addMessage(world, {threadId: "a4", body: "Unmarked again. [ask]"});
  world.run("runWorker()");
  assert.deepEqual([threadLabels(world, "a3"), threadLabels(world, "a4")], [["Case/Maple"], []]);
  assert.deepEqual(asked, ["action", "action,case"]);
  // A labeled thread keeps its case: the address does not move it.
  asked.length = 0;
  addMessage(world, {threadId: "a1", from: "Pat <" + OTHER + ">", body: "Adding to this thread. [ask]"});
  world.run("runWorker()");
  assert.deepEqual([threadLabels(world, "a1"), asked], [["Case/Pine"], ["action,fits,relation"]]);
  // A public mail domain or a malformed entry stops the run instead of guessing.
  for (const bad of ["@gmail.com", "not-an-address", "@" + ACCOUNT.split("@")[1]]) {
    index[1][6] = bad;
    assert.throws(() => world.run("runWorker()"), /Index row 2 lists an address/, bad);
  }
}

// ---------- Low confidence, retries and failures ----------
{
  const world = makeWorld({decide: payload => {
    const answers = defaultDecide(payload).answers;
    if (answers.case) answers.case.confidence = 0.79;
    return {answers};
  }});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  addMessage(world, {threadId: "u1", body: "[pine] [ask]"});
  world.run("runWorker()");
  assert.deepEqual(threadLabels(world, "u1"), ["Case/Review"], "below 0.8 goes to review");
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 0);
}
{
  let code = 429;
  const world = makeWorld({decide: payload => code === 200 ? defaultDecide(payload) : {code}});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  addMessage(world, {threadId: "r1", body: "[pine] [ask]"});
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "WorkerState")[0].outcome, "retry");
  assert.deepEqual(threadLabels(world, "r1"), [], "a transient failure labels nothing yet");
  code = 200;
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "WorkerState")[0].outcome, "labeled", "the retry succeeds later");
  assert.equal(rowsOf(world, sheetId, "WorkerState").length, 1);
  code = 503;
  addMessage(world, {threadId: "r2", body: "[maple] [ask]"});
  world.run("runWorker()");
  world.run("runWorker()");
  world.run("runWorker()");
  assert.deepEqual(threadLabels(world, "r2"), ["Case/Review"], "repeated failures go to review, never dropped");
  code = 400;
  addMessage(world, {threadId: "r3", body: "[maple] [ask]"});
  world.run("runWorker()");
  assert.deepEqual(threadLabels(world, "r3"), ["Case/Review"]);
}
{
  const world = makeWorld({profile: "someone@else.test"});
  const sheetId = setUp.call(null, Object.assign(world, {profile: ACCOUNT}));
  world.profile = "someone@else.test";
  enable(world, sheetId);
  register(world, sheetId);
  world.calls.length = 0;
  assert.throws(() => world.run("runWorker()"), /does not match/);
  assert.equal(world.calls.includes("gmail.list"), false);
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "account");
  assert.equal(world.locked, false, "the lock is released after an error");
}
{
  const world = makeWorld();
  const sheetId = setUp(world);
  enable(world, sheetId);
  tab(world, sheetId, "Index").push(["pine", "Other/Pine", "Outside the parent label.", "", "", ""]);
  assert.throws(() => world.run("runWorker()"), /Index row 2/);
  assert.equal(world.labels.some(label => label.name === "Other/Pine"), false, "no label is created outside Case/");
}
{
  const world = makeWorld();
  const sheetId = setUp(world);
  world.locked = true;
  assert.equal(world.run("runWorker().result"), "skipped", "an overlapping run does nothing");
  assert.deepEqual(rowsOf(world, sheetId, "RunLog").map(row => [row.result, row.error_kind]), [["skipped", "locked"]],
    "an overlapping run is still counted in RunLog");
  assert.equal(world.calls.includes("gmail.list"), false, "an overlapping run reads no mail");
}

// ---------- Batching and a concurrent ToDo edit ----------
{
  const world = makeWorld({props: {WORKER_CONFIG: JSON.stringify({account: ACCOUNT, correspondents: [SENDER],
    startAfter: "2026-11-01T00:00:00Z", maxMessagesPerRun: 2})}});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  for (let index = 0; index < 5; index++) addMessage(world, {threadId: "b" + index, body: "[pine] [ask]"});
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "WorkerState").length, 2);
  world.run("runWorker()");
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "WorkerState").length, 5, "later runs continue from the checkpoint");
  assert.deepEqual(rowsOf(world, sheetId, "ToDo").map(row => row.thread_id), ["b0", "b1", "b2", "b3", "b4"],
    "oldest messages are processed first");
}
{
  const world = makeWorld();
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  addMessage(world, {threadId: "c1", body: "[pine] [ask]"});
  world.run("runWorker()");
  // While the worker judges the owner's reply, the head agent marks the request "no reply needed" without touching updated_at.
  world.decide = (payload, state) => {
    const rows = state.sheets[sheetId].tabs.ToDo;
    rows[1][3] = "no_reply_needed";
    return defaultDecide(payload);
  };
  addMessage(world, {threadId: "c1", direction: "out", body: "Done."});
  assert.equal(world.run("runWorker().result"), "conflict");
  assert.equal(rowsOf(world, sheetId, "ToDo")[0].state, "no_reply_needed", "the head agent's edit is not overwritten");
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "todo_conflict");
}


// ---------- Notifications (worker v2, G5) ----------
const HOOKS = {
  SLACK_WEBHOOK_URL: "https://hooks.slack.com/services/T000/B000/XXXX",
  TEAMS_WEBHOOK_URL: "https://prod-01.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke?api-version=2016-06-01&sp=%2Ftriggers&sig=xyz",
  CHAT_WEBHOOK_URL: "https://chat.googleapis.com/v1/spaces/AAAA/messages?key=k1&token=t1"
};
const DESTINATIONS = [
  {id: "slack-main", channel: "slack", urlProperty: "SLACK_WEBHOOK_URL"},
  {id: "teams-main", channel: "teams", urlProperty: "TEAMS_WEBHOOK_URL"},
  {id: "chat-main", channel: "google_chat", urlProperty: "CHAT_WEBHOOK_URL"}
];
function notifyWorld(notifications, options = {}) {
  return makeWorld(Object.assign({}, options, {props: Object.assign({WORKER_CONFIG: JSON.stringify({account: ACCOUNT,
    correspondents: [SENDER], startAfter: "2026-11-01T00:00:00Z", excludedLabels: ["AI Memory / Exclude"],
    notifications: Object.assign({enabled: true, digestHour: 8, quietStartHour: 21, quietEndHour: 7,
      destinations: DESTINATIONS}, notifications)})}, HOOKS, options.props || {})}));
}
const at = (world, iso) => world.run(`workerNow = () => new Date("${iso}")`);
const journal = (world, sheetId) => rowsOf(world, sheetId, "Notifications");
const postsTo = (world, prefix) => world.posts.filter(post => post.url.startsWith(prefix));

// Configuration is validated, and nothing is sent by default.
{
  const world = makeWorld();
  const base = {account: ACCOUNT, correspondents: [SENDER], startAfter: "2026-11-01T00:00:00Z"};
  for (const bad of [
    {destinations: [{id: "x", channel: "email", urlProperty: "X_URL"}]},
    {destinations: [{id: "x", channel: "slack", urlProperty: "GEMINI_API_KEY"}]},
    {destinations: [{id: "x", channel: "slack", urlProperty: "A_URL"}, {id: "x", channel: "teams", urlProperty: "B_URL"}]},
    {destinations: [{id: "x", channel: "slack", urlProperty: "A_URL", events: ["everything"]}]},
    {digestHour: 24}, {enabled: "yes"}
  ]) {
    assert.throws(() => world.run(`parseWorkerConfig(${JSON.stringify(JSON.stringify(Object.assign({}, base,
      {notifications: Object.assign({enabled: true}, bad)})))})`), /must/);
  }
  assert.equal(world.run(`parseWorkerConfig(${JSON.stringify(JSON.stringify(base))}).notifications.enabled`), false);
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  addMessage(world, {threadId: "n0", body: "[pine] Please confirm. [ask]"});
  world.run("runWorker()");
  assert.equal(world.posts.length, 0, "notifications are off unless configured");
  assert.equal(Object.keys(world.sheets[sheetId].tabs).includes("Notifications"), false);
}

// A missing Notifications tab never blocks the mail work.
{
  const world = notifyWorld({});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  at(world, "2026-11-02T18:00:00Z");
  addMessage(world, {threadId: "n1", body: "[pine] Please confirm. [ask]"});
  const result = world.run("runWorker()");
  assert.equal(result.result, "ok");
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "notify_error");
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 1, "the ToDo update is kept");
  assert.equal(world.posts.length, 0);
}

// Events, formats, routing, deduplication, closure, quiet hours and the daily digest.
{
  const world = notifyWorld({});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  assert.equal(world.run("setupNotifications()"), 3);
  assert.deepEqual(tab(world, sheetId, "Notifications")[0], world.run("NOTIFY_HEADERS"));
  world.run("setupNotifications()");
  addMessage(world, {threadId: "n2", subject: "Proof approval requested sk-" + "A1b2C3d4E5f6G7h8J9k0", body:
    "[pine] Please confirm the proof by Friday. [ask] Reach me at sam@fictional.test or https://files.example.test/proof."});
  addMessage(world, {threadId: "n3", body: "[maple] What is the thickness? [ask]"});
  addMessage(world, {threadId: "n3", direction: "out", body: "It is 0.4 mm."});

  at(world, "2026-11-02T18:00:00Z"); // 10:00 Pacific
  world.run("runWorker()");
  const pine = rowsOf(world, sheetId, "ToDo").find(row => row.thread_id === "n2");
  assert.equal(world.posts.length, 6, "one notice and one digest per destination");
  const [slack, teams, chat] = ["https://hooks.slack.com/", "https://prod-01.", "https://chat.googleapis.com/"]
    .map(prefix => postsTo(world, prefix));
  assert.equal(slack.length, 2);
  // The reference layout: who and case, the subject as written with its time, the opening words, the Gmail link,
  // and the line to paste into the head agent.
  const notice = slack[0].body.text.split("\n");
  assert.equal(notice[0], "🔔 From Sam Sender: this looks like it needs a reply | pine");
  assert.match(notice[1], /^Proof approval requested \[key\] \([A-Z][a-z]{2} \d{1,2}, \d{2}:\d{2}\)$/,
    "the subject keeps its own language, with key-like strings hidden");
  assert.equal(notice[2], "&gt; [pine] Please confirm the proof by Friday. [ask] Reach me at [email] or [url]");
  assert.doesNotMatch(notice.join("\n"), /authuser|mailto:/i);
  assert.match(notice[3], /^Paste to Claude: About "Proof approval requested \[key\]" in pine \(Sam Sender · [A-Z][a-z]{2} \d{1,2} · thread n2 · request [0-9a-f]{24}\)$/);
  assert.equal(notice.length, 4);
  assert.equal(teams[0].body.type, "message");
  assert.equal(teams[0].body.attachments[0].contentType, "application/vnd.microsoft.card.adaptive");
  assert.equal(teams[0].body.attachments[0].content.version, "1.2");
  assert.deepEqual(teams[0].body.attachments[0].content.actions, []);
  assert.equal(chat[0].body.thread.threadKey, pine.request_id, "a request's notices share one Chat thread");
  const chatKey = journal(world, sheetId).find(row => row.destination === "chat-main" && row.event_type === "action_needed").delivery_key;
  assert.ok(chat[0].url.endsWith("&messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD&requestId=" + chatKey));
  assert.equal(teams[0].body.attachments[0].content.body[0].text, "🔔 From Sam Sender: this looks like it needs a reply | pine");
  assert.match(slack[1].body.text, /^🕗 Good morning\. Here is the mail to answer today \(Mon, Nov 2\)/);
  assert.match(slack[1].body.text, /\nReplies you owe, oldest first \(1\)\n• \[pine\] Proof approval requested \[key\] — your reply to Sam Sender, (came in today|waiting \d+ days?) · request [0-9a-f]{24}\n/);
  assert.match(slack[1].body.text, /\nWaiting on others, oldest first \(0\)\n• none\n/);
  assert.match(slack[1].body.text, /Paste any line into Claude to work on it\.$/);
  const everything = JSON.stringify(world.posts.map(post => post.body));
  assert.equal(everything.includes(SENDER), false, "no address in any notice");
  assert.equal(everything.includes("A1b2C3d4E5f6G7h8J9k0"), false, "no key-like string in any notice");
  assert.equal(everything.includes("maple"), false, "a request closed before any notice gets no closure notice");
  assert.deepEqual(journal(world, sheetId).map(row => row.state), Array(6).fill("accepted"));
  assert.equal(world.sleeps, 3, "posts to one destination are spaced");

  world.run("runWorker()");
  assert.equal(world.posts.length, 6, "a rerun delivers nothing twice");

  // The owner's reply closes the request: each destination that got the notice gets one closure notice.
  addMessage(world, {threadId: "n2", direction: "out", body: "Confirmed."});
  at(world, "2026-11-02T19:00:00Z");
  world.run("runWorker()");
  const closures = world.posts.slice(6);
  assert.equal(closures.length, 3);
  assert.ok(closures.every(post => JSON.stringify(post.body).includes("✅ Done: you replied to Sam Sender | pine")));
  assert.match(closures[0].body.text, /\nProof approval requested \[key\] \(/);
  world.run("runWorker()");
  assert.equal(world.posts.length, 9);

  // Quiet hours hold daytime notices; they go out afterwards, with the next day's digest.
  addMessage(world, {threadId: "n4", body: "[pine] New question about the cover. [ask]"});
  at(world, "2026-11-03T06:00:00Z"); // 22:00 Pacific on November 2
  world.run("runWorker()");
  assert.equal(world.posts.length, 9, "nothing is sent during quiet hours");
  at(world, "2026-11-03T16:30:00Z"); // 08:30 Pacific on November 3
  world.run("runWorker()");
  const morning = world.posts.slice(9);
  assert.equal(morning.length, 6, "held notices and the new digest go out after quiet hours");
  assert.equal(morning.filter(post => JSON.stringify(post.body).includes("Here is the mail to answer today (Tue, Nov 3)")).length, 3);
}

// The digest in the reference layout: subjects, who and how long, stronger wording after escalateAfterDays,
// review rows, and subjects filled in for rows opened before the ToDo tab had them.
{
  const world = notifyWorld({destinations: [DESTINATIONS[0]]});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  world.run("setupNotifications()");
  assert.throws(() => world.run(`parseNotifyConfig({enabled: true, remindAfterDays: 4, escalateAfterDays: 3})`), /at least/);
  addMessage(world, {threadId: "d1", subject: "Interview scheduling", body: "[pine] Which day works for the interview? [ask]"});
  addMessage(world, {threadId: "d2", direction: "out", subject: "Role split", body: "[pine] Could you confirm the role split? [ask]"});
  addMessage(world, {threadId: "d3", subject: "Paper", body: "[pine] First: the quantity? [ask]"});
  addMessage(world, {threadId: "d3", subject: "Paper", body: "[pine] Second: the paper? [ask]"});
  addMessage(world, {threadId: "d3", subject: "Paper", body: "[withdraw] Never mind that question."});
  addMessage(world, {threadId: "d4", subject: "Minutes shared, no reply needed", body: "[pine] Sharing the minutes. Thanks!"});
  at(world, "2026-11-01T16:00:00Z"); // 08:00 Pacific, before any message is a day old
  world.run("runWorker()");
  assert.deepEqual(threadLabels(world, "d4"), ["Case/Pine"], "FYI and thanks mail is labeled, not sent to review");
  assert.equal(rowsOf(world, sheetId, "ToDo").filter(row => row.thread_id === "d4").length, 0);
  const first = world.posts.find(post => /Good morning/.test(post.body.text)).body.text;
  assert.match(first, /• \[pine\] Interview scheduling — your reply to Sam Sender, came in today · request /);
  assert.match(first, /• \[pine\] Role split — sent to Sam Sender today · request /);
  assert.match(first, /\nNeeds your decision \(2\)\n• \[pine\] Paper — Sam Sender: decide whether it needs a reply/);
  assert.equal(first.includes("🔥"), false, "no strong wording before escalateAfterDays");

  // Six days later the same items are stuck: the digest flags them and offers a reminder draft.
  const subjectColumn = world.run("TABS.ToDo").indexOf("subject");
  const todoTab = tab(world, sheetId, "ToDo");
  const d1Row = todoTab.findIndex(row => row[6] === "d1");
  todoTab[d1Row][subjectColumn] = ""; // a row written before the subject column existed
  const before = world.posts.length;
  at(world, "2026-11-07T16:30:00Z");
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "ToDo").find(row => row.thread_id === "d1").subject, "Interview scheduling",
    "a missing subject is filled in from Gmail");
  const later = world.posts.slice(before);
  assert.equal(later.length, 1, "filling in a subject never repeats a notice");
  const digest = later[0].body.text;
  assert.match(digest, /🔥 \[pine\] Interview scheduling — your reply to Sam Sender, stuck for 6 days · request /);
  assert.match(digest, /🔥 \[pine\] Role split — no reply from Sam Sender for 6 days · request /);
  assert.match(digest, /🔥 Some replies have waited 5 days or more\. It is time to answer them\./);
  assert.match(digest, /🔥 Shall Claude draft a reminder\? Paste that line into Claude and ask\./);
  assert.equal(world.run(`personOf({counterpart: "(no name)", counterpart_address: "desk@fictional.test"})`), "desk",
    "with no display name, the part before the @ stands in, never the whole address");
  const plain = world.run(`renderLines(digestLines(buildEvents(readTable("${sheetId}", "ToDo"), new Date("2026-11-04T16:30:00Z"),
    parseNotifyConfig({enabled: true}), "America/Los_Angeles").find(event => event.type === "digest"), parseNotifyConfig({enabled: true})),
    plainLink, text => text)`);
  assert.match(plain, /• \[pine\] Interview scheduling https:\S+#all\/d1 — your reply to Sam Sender, stuck for 3 days/,
    "as plain text, for a terminal, a link is its text and URL");
}

// Owner replies in Slack: "no reply needed" under a notice or the digest stops that item's reminders.
function slackChannel(world) {
  const channel = world.channel = [];
  let seq = 0;
  const base = Date.now() / 1000 + 100;
  world.nextTs = () => (base + (++seq)).toFixed(6);
  return (method, params) => {
    if (method === "conversations.history") {
      const parents = channel.filter(m => !m.thread_ts && Number(m.ts) >= Number(params.oldest)).map(m => {
        const replies = channel.filter(r => r.thread_ts === m.ts);
        return Object.assign({}, m, replies.length ? {reply_count: replies.length, latest_reply: replies.at(-1).ts} : {});
      });
      return {body: {ok: true, messages: parents.reverse()}};
    }
    if (method === "conversations.replies") {
      const parent = channel.find(m => m.ts === params.ts);
      return {body: {ok: true, messages: [parent].concat(channel.filter(r => r.thread_ts === params.ts &&
        Number(r.ts) >= Number(params.oldest)))}};
    }
    if (method === "chat.postMessage") {
      channel.push({ts: world.nextTs(), thread_ts: params.thread_ts, text: params.text, bot_id: "B0APP"});
      return {body: {ok: true}};
    }
    return {code: 200, body: {ok: false, error: "unknown_method"}};
  };
}
function replyDecide(payload, world) {
  const input = JSON.parse(payload.input);
  if (input.owner_reply === undefined) return defaultDecide(payload, world);
  if (world.judgeDown) return {code: 503};
  const text = input.owner_reply;
  const answers = {intent: {type: "choice", choice: (/no reply/i.test(text) || text.includes(JAPANESE_FIXTURE.stopIntent)) ? "stop" : "other",
    confidence: /maybe/.test(text) ? 0.5 : 0.95}};
  if (payload.questions.target) {
    const hit = Object.entries(payload.questions.target.criteria).find(([id, about]) => id !== "unclear" &&
      text.includes(about.split("] ")[1].split(" — ")[0]));
    answers.target = {type: "choice", choice: hit ? hit[0] : "unclear", confidence: 0.95};
  }
  return {answers};
}
const REPLIES = {channelId: "C0TEST123", ownerUserId: "U0OWNER1"};
{
  const world = notifyWorld({destinations: [DESTINATIONS[0]], replies: REPLIES},
    {props: {SLACK_BOT_TOKEN: "xoxb-1-test"}, decide: replyDecide});
  world.slackApi = slackChannel(world);
  for (const bad of [{channelId: "general"}, {ownerUserId: "me"}, {tokenProperty: "SLACK_WEBHOOK_URL"}, {tokenProperty: "GEMINI_API_KEY"}]) {
    assert.throws(() => world.run(`parseNotifyConfig(${JSON.stringify({enabled: true, destinations: [DESTINATIONS[0]],
      replies: Object.assign({}, REPLIES, bad)})})`), /must/);
  }
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  world.run("setupNotifications()");
  addMessage(world, {threadId: "s1", subject: JAPANESE_FIXTURE.replySubject, body: "[pine] Which day works? [ask]"});
  addMessage(world, {threadId: "s2", direction: "out", subject: "Role split", body: "[pine] Could you confirm the role split? [ask]"});
  addMessage(world, {threadId: "s3", subject: "Paper quantity", body: "[pine] How many copies? [ask]"});
  at(world, "2026-11-02T17:00:00Z"); // 09:00 Pacific
  world.run("runWorker()");
  assert.ok(world.props.SLACK_REPLIES_CHECKED_TS, "the first run only sets the starting point");
  assert.equal(world.slackCalls.length, 0, "nothing is read before the starting point exists");
  // What the webhook posted shows in the channel as the app's messages.
  const parentFor = {};
  for (const post of world.posts) {
    const message = {ts: world.nextTs(), text: post.body.text, bot_id: "B0HOOK"};
    world.channel.push(message);
    parentFor[/Good morning/.test(message.text) ? "digest" : (message.text.match(/\n(\S+)/) || [])[1]] = message.ts;
  }
  const reply = (parent, text, user = "U0OWNER1") => world.channel.push({ts: world.nextTs(), thread_ts: parent, user, text});
  reply(parentFor[JAPANESE_FIXTURE.replySubject], JAPANESE_FIXTURE.stopReply);
  reply(parentFor["Paper"], "no reply needed", "U0SOMEONE");
  reply(parentFor["Paper"], "Thanks, I will answer later.");
  reply(parentFor.digest, JAPANESE_FIXTURE.stopDigestReply);
  reply(parentFor.digest, "no reply needed");
  reply(parentFor["Paper"], "maybe no reply needed?");
  // A person's own message that quotes a request line is not the secretary's, so replies under it are ignored.
  const s3Request = rowsOf(world, sheetId, "ToDo").find(row => row.thread_id === "s3").request_id;
  const pasted = {ts: world.nextTs(), user: "U0OWNER1", text: "Paste to Claude: About \"Paper quantity\" (request " + s3Request + ")"};
  world.channel.push(pasted);
  reply(pasted.ts, JAPANESE_FIXTURE.stopQuotedReply);
  const postsBefore = world.posts.length;
  world.run("runWorker()");
  const state = thread => rowsOf(world, sheetId, "ToDo").find(row => row.thread_id === thread).state;
  assert.equal(state("s1"), "no_reply_needed", "the owner's reply under the notice stops it");
  assert.equal(state("s2"), "no_reply_needed", "a digest reply naming an item stops that item");
  assert.equal(state("s3"), "open", "someone else's reply, an ordinary note and an unsure reply change nothing");
  const answers = world.channel.filter(m => m.bot_id === "B0APP").map(m => [m.thread_ts, m.text]);
  assert.deepEqual(answers, [
    [parentFor[JAPANESE_FIXTURE.replySubject], `OK. No more reminders for "${JAPANESE_FIXTURE.replySubject}" (pine).`],
    [parentFor.digest, "OK. No more reminders for \"Role split\" (pine)."],
    [parentFor.digest, "Which item do you mean? Reply under that item's own notice, or paste its line into Claude."],
    [parentFor["Paper"], "Sorry, I could not tell what you meant. To stop reminders for this, reply \"no reply needed\", or tell Claude."]
  ]);
  assert.ok(world.slackCalls.every(call => call.auth === "Bearer xoxb-1-test"));
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "");
  assert.equal(world.posts.length, postsBefore, "a stopped item gets no closure notice");
  const judged = world.fetches.filter(fetch => JSON.parse(fetch.payload.input).owner_reply !== undefined).length;
  assert.equal(judged, 5, "each of the owner's replies is judged once; another member's reply is not read");

  world.run("runWorker()");
  assert.equal(world.channel.filter(m => m.bot_id === "B0APP").length, 4, "a rerun answers nothing twice");
  assert.equal(world.fetches.filter(fetch => JSON.parse(fetch.payload.input).owner_reply !== undefined).length, 5);

  // A judgment outage holds the reply for the next run instead of skipping it.
  reply(parentFor["Paper"], JAPANESE_FIXTURE.stopQuotedReply);
  world.judgeDown = true;
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "replies_retry");
  assert.equal(state("s3"), "open");
  world.judgeDown = false;
  world.run("runWorker()");
  assert.equal(state("s3"), "no_reply_needed");

  at(world, "2026-11-03T16:30:00Z");
  world.run("runWorker()");
  const digest = world.posts.find(post => /Tue, Nov 3/.test(post.body.text)).body.text;
  assert.match(digest, /Replies you owe, oldest first \(0\)\n• none/, "stopped items leave the digest");
  assert.match(digest, /Waiting on others, oldest first \(0\)\n• none/);
}
// A missing or malformed bot token, or a Slack error, never stops the mail work.
{
  const world = notifyWorld({destinations: [DESTINATIONS[0]], replies: REPLIES}, {props: {SLACK_BOT_TOKEN: "not-a-token"}});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  world.run("setupNotifications()");
  addMessage(world, {threadId: "x1", body: "[pine] Please confirm. [ask]"});
  at(world, "2026-11-02T17:00:00Z");
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "replies_config");
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 1);
  world.props.SLACK_BOT_TOKEN = "xoxb-2-test";
  world.props.SLACK_REPLIES_CHECKED_TS = "1.000000";
  world.slackApi = () => ({body: {ok: false, error: "missing_scope", needed: "groups:history", provided: "incoming-webhook,chat:write"}});
  const logged = [];
  const realLog = world.context.console.log;
  world.context.console = Object.assign({}, console, {log: line => logged.push(String(line))});
  addMessage(world, {threadId: "x2", body: "[pine] Another question. [ask]"});
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "replies_error");
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 2, "the mail work is kept");
  assert.ok(logged.includes("Slack replies stopped: Slack conversations.history failed: missing_scope " +
    "(needed groups:history; token has incoming-webhook,chat:write)"), "the log names the missing scope");
  world.context.console = Object.assign({}, console, {log: realLog});
}

// Failure isolation, retries, unknown outcomes and reconciliation.
{
  let mode = {};
  const world = notifyWorld({destinations: DESTINATIONS}, {webhook: url => {
    const channel = url.includes("slack") ? "slack" : url.includes("logic.azure") ? "teams" : "chat";
    return mode[channel] || {code: 200, text: "ok"};
  }});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  world.run("setupNotifications()");
  addMessage(world, {threadId: "f1", body: "[pine] Please confirm. [ask]"});
  at(world, "2026-11-02T15:00:00Z"); // 07:00 Pacific: after quiet hours, before the digest hour
  mode = {slack: {code: 503}, chat: {throws: true}};
  world.run("runWorker()");
  const state = id => journal(world, sheetId).find(row => row.destination === id).state;
  assert.deepEqual(["slack-main", "teams-main", "chat-main"].map(state), ["retry", "accepted", "unknown"],
    "one channel's failure does not hold back another");
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).result, "ok");
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "notify_unknown");

  // Chat is idempotent by requestId, so the unknown outcome is reconciled by resending the same request.
  mode = {slack: {code: 503}};
  const before = world.posts.length;
  world.run("runWorker()");
  const resent = world.posts.slice(before);
  assert.equal(resent.length, 2, "slack retries and chat resends; teams is not repeated");
  const chatPosts = postsTo(world, "https://chat.googleapis.com/");
  assert.equal(chatPosts[0].url, chatPosts[1].url, "the resend reuses the same requestId");
  assert.equal(state("chat-main"), "accepted");
  world.run("runWorker()");
  assert.equal(state("slack-main"), "retry");
  assert.equal(journal(world, sheetId).find(row => row.destination === "slack-main").attempts, "3");
  world.run("runWorker()");
  assert.equal(state("slack-main"), "failed", "retries stop after maxAttempts");
  const count = world.posts.length;
  world.run("runWorker()");
  assert.equal(world.posts.length, count, "a failed delivery is not retried");
}
{
  // Slack has no idempotency key: an unknown outcome is held until someone checks the channel.
  let mode = {throws: true};
  const world = notifyWorld({destinations: [DESTINATIONS[0]]}, {webhook: () => mode});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  world.run("setupNotifications()");
  addMessage(world, {threadId: "u1", body: "[pine] Please confirm. [ask]"});
  at(world, "2026-11-02T15:00:00Z");
  world.run("runWorker()");
  mode = {code: 200, text: "ok"};
  world.run("runWorker()");
  assert.equal(world.posts.length, 1, "an unknown Slack outcome is not resent automatically");
  const row = tab(world, sheetId, "Notifications")[1];
  row[world.run("NOTIFY_HEADERS").indexOf("state")] = "resend";
  world.run("runWorker()");
  assert.equal(world.posts.length, 2, "the owner or head agent can ask for a resend after checking");
  assert.equal(journal(world, sheetId)[0].state, "accepted");
}
{
  // A rejected payload is final; a missing or foreign webhook URL is held without any request.
  const world = notifyWorld({destinations: [DESTINATIONS[0], {id: "teams-main", channel: "teams", urlProperty: "TEAMS_WEBHOOK_URL"},
    {id: "chat-main", channel: "google_chat", urlProperty: "MISSING_URL"}]},
  {props: {TEAMS_WEBHOOK_URL: "https://evil.example/collect"}, webhook: () => ({code: 400, text: "invalid_payload"})});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  world.run("setupNotifications()");
  addMessage(world, {threadId: "r1", body: "[pine] Please confirm. [ask]"});
  at(world, "2026-11-02T15:00:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 1);
  assert.ok(world.posts.every(post => post.url.startsWith("https://hooks.slack.com/")), "no request to a foreign host");
  assert.deepEqual(journal(world, sheetId).map(row => [row.destination, row.state]), [["slack-main", "rejected"]]);
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "notify_failed");
  world.run("runWorker()");
  assert.equal(world.posts.length, 1, "a rejected notice is not retried");
  assert.throws(() => world.run(`checkedWebhookUrl("slack", "https://hooks.slack.com.evil.example/services/x")`), /webhook form/);
  const oddWorld = notifyWorld({}, {webhook: () => ({code: 200, text: "no_text"})});
  const odd = oddWorld.run(`postNotice({id: "s", channel: "slack"}, {type: "action_needed", case: "pine", request_id: "r",
    checked_through: "2026-11-02T00:00:00Z"}, "k", "${HOOKS.SLACK_WEBHOOK_URL}", parseNotifyConfig({}))`);
  assert.equal(odd.state, "rejected", "Slack counts only HTTP 200 with the body ok as delivered");
  assert.throws(() => world.run(`checkedWebhookUrl("google_chat", "https://chat.googleapis.com/v1/spaces/A/messages?token=t")`), /webhook form/);
}
{
  // A correction changes the content version, so the request gets a new notice instead of a repeat.
  const world = notifyWorld({destinations: [DESTINATIONS[0]]});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  world.run("setupNotifications()");
  addMessage(world, {threadId: "c1", body: "[pine] Please confirm 120 copies. [ask]"});
  at(world, "2026-11-02T15:00:00Z");
  world.run("runWorker()");
  world.run("runWorker()");
  assert.equal(world.posts.length, 1);
  addMessage(world, {threadId: "c1", body: "[correct] Correction: 180 copies. [ask]"});
  world.run("runWorker()");
  assert.equal(world.posts.length, 2, "a corrected request is notified again");
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 1, "still one request");
  const [first, second] = journal(world, sheetId);
  assert.equal(first.event_id, second.event_id);
  assert.notEqual(first.content_version, second.content_version);
}
{
  // NOTIFY_CONFIG holds the notification settings apart from WORKER_CONFIG.
  const world = makeWorld({props: Object.assign({NOTIFY_CONFIG: JSON.stringify({enabled: true,
    destinations: [DESTINATIONS[0]]})}, HOOKS)});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  world.run("setupNotifications()");
  addMessage(world, {threadId: "p1", body: "[pine] Please confirm. [ask]"});
  at(world, "2026-11-02T15:00:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 1);
  world.props.NOTIFY_CONFIG = "{";
  assert.equal(world.run("loadEnvironment().notifyError"), "notify_config");
  const both = notifyWorld({}, {props: {NOTIFY_CONFIG: JSON.stringify({enabled: false})}});
  assert.equal(both.run("loadEnvironment().notifyError"), "notify_config");
}
{
  // The setup check describes the webhook URL without revealing it.
  const world = notifyWorld({}, {props: {TEAMS_WEBHOOK_URL: " https://example.test/hooks/abc "}});
  const report = JSON.parse(JSON.stringify(world.run("checkNotifyDestinations()")));
  assert.deepEqual(report.map(item => [item.destination, item.set, item.matchesForm]),
    [["slack-main", true, true], ["teams-main", true, false], ["chat-main", true, true]]);
  assert.equal(report[1].host, "example.test");
  assert.equal(report[1].firstPathSegment, "/hooks");
  assert.equal(report[1].surroundingSpace, true);
  assert.equal(JSON.stringify(report).includes("XXXX") || JSON.stringify(report).includes("abc") || JSON.stringify(report).includes("t1"), false,
    "no secret part of a URL is reported");
}
{
  // A destination receives only the event types it selects.
  const world = notifyWorld({destinations: [Object.assign({}, DESTINATIONS[0], {events: ["digest"]})]});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  world.run("setupNotifications()");
  addMessage(world, {threadId: "d1", body: "[pine] Please confirm. [ask]"});
  at(world, "2026-11-02T18:00:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 1);
  assert.match(world.posts[0].body.text, /^🕗 Good morning/);
}

// ---------- Attachments (worker v2, approval 7) ----------
function attachWorld(extra = {}) {
  return makeWorld({props: {WORKER_CONFIG: JSON.stringify(Object.assign({account: ACCOUNT, correspondents: [SENDER],
    startAfter: "2026-11-01T00:00:00Z", excludedLabels: ["AI Memory / Exclude"], maxMessagesPerRun: 40,
    saveAttachments: true}, extra))}});
}
const pdf = (name, content) => ({name, mimeType: "application/pdf", content: Buffer.from(content)});
const sha = content => crypto.createHash("sha256").update(Buffer.from(content)).digest("hex");
const laDay = ms => new Intl.DateTimeFormat("en-CA", {timeZone: "America/Los_Angeles"}).format(new Date(ms));
const savedFiles = world => Object.values(world.files).filter(file => file.content);
const folderPath = (world, id) => {
  const names = [];
  for (let file = world.files[id]; file; file = file.parents ? world.files[file.parents[0]] : null) names.unshift(file.name);
  return names.join("/");
};
{
  const world = attachWorld();
  const sheetId = setUp(world);
  assert.deepEqual([...tab(world, sheetId, "Attachments")[0]], ["case", "file_link", "source_message_id", "sender", "received_at",
    "sha256", "file_name", "status", "sender_name", "subject", "thread_link"]);
  assert.equal(world.run("setupAttachments()"), true);
  register(world, sheetId);
  enable(world, sheetId);
  const photo = Buffer.alloc(40 * 1024, 7);
  const first = addMessage(world, {threadId: "a1", body: "[pine] Here is the quotation. [ask]", attachments: [
    pdf("quote.pdf", "PDF quotation A!"),
    {name: "logo.png", mimeType: "image/png", content: Buffer.alloc(5000, 1), headers: [{name: "Content-ID", value: "<logo>"}]},
    {name: "small.gif", mimeType: "image/gif", content: Buffer.alloc(2000, 2)},
    {name: "big.pdf", mimeType: "application/pdf", content: Buffer.from("x"), size: 30 * 1024 * 1024},
    {name: "files.zip", mimeType: "application/zip", content: Buffer.from("PK")},
    {name: "site.jpg", mimeType: "image/jpeg", content: photo, asBytes: true},
    {name: "banner.png", mimeType: "image/png", content: Buffer.alloc(60 * 1024, 3),
     headers: [{name: "Content-Disposition", value: "inline; filename=\"banner.png\""}]}]});
  const again = addMessage(world, {threadId: "a2", body: "[pine] The same quotation again.", attachments: [pdf("quote-copy.pdf", "PDF quotation A!")]});
  const maple = addMessage(world, {threadId: "a3", body: "[maple] Quotation for the labels. [ask]", attachments: [pdf("quote.pdf", "PDF quotation A!")]});
  addMessage(world, {threadId: "a4", body: "Newsletter with a flyer.", attachments: [pdf("flyer.pdf", "flyer")]});
  addMessage(world, {threadId: "a5", body: "[either] Which job is this for? [ask]", attachments: [pdf("q.pdf", "unclear")]});
  addMessage(world, {threadId: "a1", direction: "out", body: "Thanks, see my markup.", attachments: [pdf("markup.pdf", "owner file")]});
  assert.equal(world.run("runWorker().result"), "ok");

  const ledger = rowsOf(world, sheetId, "Attachments");
  assert.deepEqual(ledger.map(row => [row.case, row.file_name, row.status]), [
    ["pine", "quote.pdf", "saved"], ["pine", "big.pdf", "skipped: size"], ["pine", "files.zip", "skipped: type"],
    ["pine", "site.jpg", "saved"], ["pine", "quote-copy.pdf", "duplicate"], ["maple", "quote.pdf", "saved"]],
    "signature images, unlabeled, review and owner-sent mail add no row");
  const [quote, big, zip, site, copy, mapleQuote] = ledger;
  assert.equal(quote.source_message_id, first.id);
  assert.equal(quote.sender, SENDER);
  assert.equal(quote.received_at, new Date(first.date).toISOString());
  assert.equal(quote.sha256, sha("PDF quotation A!"));
  // The ledger says when, from whom and in which mail each file came (reference video 15:03).
  assert.equal(quote.sender_name, "Sam Sender");
  assert.equal(quote.subject, "Fictional a1");
  assert.equal(quote.thread_link, rowsOf(world, sheetId, "ToDo").find(row => row.thread_id === "a1").thread_link);
  assert.equal(copy.file_link, quote.file_link, "a duplicate points at the saved file");
  assert.equal(copy.source_message_id, again.id);
  assert.notEqual(mapleQuote.file_link, quote.file_link, "duplicates are per case");
  assert.equal(mapleQuote.source_message_id, maple.id);
  assert.equal(big.file_link + zip.file_link + big.sha256 + zip.sha256, "", "skipped files are not read or stored");
  assert.deepEqual(world.calls.filter(call => call.startsWith("gmail.attachment A" + first.id + "_")),
    ["gmail.attachment A" + first.id + "_0", "gmail.attachment A" + first.id + "_5"], "skipped and signature files are never downloaded");
  const files = savedFiles(world);
  assert.deepEqual(files.map(file => [folderPath(world, file.id), file.content.toString("latin1") === photo.toString("latin1") ? "photo" : file.content.toString()]),
    [["Claude Secretary/pine/Attachments/" + laDay(first.date) + "_quote.pdf", "PDF quotation A!"],
     ["Claude Secretary/pine/Attachments/" + laDay(first.date) + "_site.jpg", "photo"],
     ["Claude Secretary/maple/Attachments/" + laDay(maple.date) + "_quote.pdf", "PDF quotation A!"]]);
  assert.equal(quote.file_link, "https://drive.example.test/" + files[0].id);
  assert.equal(files[0].mimeType, "application/pdf");
  const folders = Object.values(world.files).filter(file => file.mimeType === "application/vnd.google-apps.folder");
  assert.deepEqual(folders.map(file => folderPath(world, file.id)).sort(), ["Claude Secretary", "Claude Secretary/maple",
    "Claude Secretary/maple/Attachments", "Claude Secretary/pine", "Claude Secretary/pine/Attachments"]);

  // Processing the same mail again (lost state) adds no row and no file.
  tab(world, sheetId, "WorkerState").splice(1);
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "Attachments").length, 6);
  assert.equal(savedFiles(world).length, 3);
  // A later file in the same case reuses the folders.
  addMessage(world, {threadId: "a1", body: "[pine] Revised quotation attached.", attachments: [pdf("quote-v2.pdf", "PDF quotation B")]});
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "Attachments").at(-1).status, "saved");
  assert.equal(Object.values(world.files).filter(file => file.mimeType === "application/vnd.google-apps.folder").length, 5);
  assert.equal(world.fetches.some(fetch => fetch.request.payload.includes("PDF quotation")), false,
    "the judgment API never receives attachment content");
}
{
  // Off by default: nothing is downloaded, stored or recorded.
  const world = makeWorld({props: {WORKER_CONFIG: JSON.stringify({account: ACCOUNT, correspondents: [SENDER],
    startAfter: "2026-11-01T00:00:00Z"})}});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  addMessage(world, {threadId: "b1", body: "[pine] Quotation. [ask]", attachments: [pdf("quote.pdf", "Q")]});
  assert.equal(world.run("runWorker().result"), "ok");
  assert.equal(world.calls.some(call => call.startsWith("gmail.attachment")), false);
  assert.equal(savedFiles(world).length, 0);
  assert.equal(rowsOf(world, sheetId, "Attachments").length, 0);
}
{
  // Older ledgers (worker v1 with six columns, and v2 with eight) get the missing headers from the worker itself.
  for (const width of [6, 8]) {
    const world = attachWorld();
    const sheetId = setUp(world);
    tab(world, sheetId, "Attachments")[0] = tab(world, sheetId, "Attachments")[0].slice(0, width);
    register(world, sheetId);
    enable(world, sheetId);
    addMessage(world, {threadId: "c1", body: "[pine] Quotation. [ask]", attachments: [pdf("quote.pdf", "Q")]});
    assert.equal(world.run("runWorker().result"), "ok");
    assert.equal(tab(world, sheetId, "Attachments")[0].length, 11);
    assert.equal(rowsOf(world, sheetId, "Attachments")[0].status, "saved");
    world.run("setupAttachments()");
    assert.equal(tab(world, sheetId, "Attachments")[0].length, 11, "setup is idempotent");
  }
  {
    // Headers the worker did not write stop the run instead of being overwritten.
    const world = attachWorld();
    const sheetId = setUp(world);
    tab(world, sheetId, "Attachments")[0] = tab(world, sheetId, "Attachments")[0].slice(0, 8).concat(["notes"]);
    register(world, sheetId);
    enable(world, sheetId);
    assert.throws(() => world.run("runWorker()"), /unexpected headers/);
    assert.equal(tab(world, sheetId, "Attachments")[0][8], "notes");
  }
  const legacy = makeWorld();
  const legacySheet = setUp(legacy);
  tab(legacy, legacySheet, "Attachments")[0] = ["case", "file_link", "source_message_id", "sender", "received_at", "sha256"];
  enable(legacy, legacySheet);
  assert.equal(legacy.run("runWorker().result"), "no_cases", "a v1 sheet still verifies while saving is off");
}
{
  // Per-run limits: the rest waits for the next run, and nothing is lost.
  const world = attachWorld({attachMaxFilesPerRun: 2});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  for (const n of [1, 2, 3]) addMessage(world, {threadId: "d" + n, body: "[pine] File " + n, attachments: [pdf("f" + n + ".pdf", "content " + n)]});
  const first = world.run("runWorker()");
  assert.equal(first.result, "partial");
  assert.equal(first.processed, 2);
  assert.equal(savedFiles(world).length, 2);
  assert.equal(world.run("runWorker().result"), "ok");
  assert.deepEqual(rowsOf(world, sheetId, "Attachments").map(row => row.file_name), ["f1.pdf", "f2.pdf", "f3.pdf"]);
}
{
  // A Drive failure is recorded and does not stop the mail work.
  const world = attachWorld();
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  addMessage(world, {threadId: "e1", body: "[pine] Quotation. [ask]", attachments: [pdf("quote.pdf", "Q")]});
  world.driveFails = true;
  assert.equal(world.run("runWorker().result"), "ok");
  world.driveFails = false;
  assert.deepEqual(rowsOf(world, sheetId, "Attachments").map(row => [row.file_name, row.status, row.file_link]), [["quote.pdf", "failed", ""]]);
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "attach_failed");
  assert.equal(rowsOf(world, sheetId, "WorkerState")[0].outcome, "labeled");
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 1);
}
{
  // refileAttachments retries failed rows in place and files mail processed while saving was off.
  const world = attachWorld();
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  addMessage(world, {threadId: "r1", body: "[pine] Quotation. [ask]", attachments: [pdf("quote.pdf", "Quote R1")]});
  world.driveFails = true;
  world.run("runWorker()");
  world.driveFails = false;
  world.props.WORKER_CONFIG = JSON.stringify(Object.assign(JSON.parse(world.props.WORKER_CONFIG), {saveAttachments: false}));
  addMessage(world, {threadId: "r2", body: "[pine] Photo. [ask]", attachments: [{name: "photo.jpg", mimeType: "image/jpeg", content: Buffer.alloc(50000, 9)}]});
  addMessage(world, {threadId: "r3", direction: "out", body: "[pine] Our file.", attachments: [pdf("ours.pdf", "owner")]});
  world.run("runWorker()");
  assert.deepEqual(rowsOf(world, sheetId, "Attachments").map(row => row.status), ["failed"]);
  assert.throws(() => world.run("refileAttachments()"), /saveAttachments/);
  world.props.WORKER_CONFIG = JSON.stringify(Object.assign(JSON.parse(world.props.WORKER_CONFIG), {saveAttachments: true}));
  const result = JSON.parse(JSON.stringify(world.run("refileAttachments(60)")));
  assert.deepEqual(result, {messages: 2, saved: 2, failed: 0, budgetUsed: false});
  assert.deepEqual(rowsOf(world, sheetId, "Attachments").map(row => [row.file_name, row.status, Boolean(row.file_link)]),
    [["quote.pdf", "saved", true], ["photo.jpg", "saved", true]], "the failed row is rewritten, not duplicated");
  assert.equal(savedFiles(world).length, 2);
  world.run("refileAttachments(60)");
  assert.equal(rowsOf(world, sheetId, "Attachments").length, 2, "refiling again changes nothing");
  assert.equal(savedFiles(world).length, 2);
}
{
  // Refiling honours a whole-domain correspondent too.
  const world = attachWorld({correspondents: ["@fictional.test"], saveAttachments: false});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  addMessage(world, {threadId: "rd1", from: "Kim <kim@fictional.test>", body: "[pine] Quotation. [ask]", attachments: [pdf("kim.pdf", "Kim")]});
  world.run("runWorker()");
  world.props.WORKER_CONFIG = JSON.stringify(Object.assign(JSON.parse(world.props.WORKER_CONFIG), {saveAttachments: true}));
  world.run("setupAttachments()");
  assert.equal(JSON.parse(JSON.stringify(world.run("refileAttachments(60)"))).saved, 1);
  assert.deepEqual(rowsOf(world, sheetId, "Attachments").map(row => [row.file_name, row.status]), [["kim.pdf", "saved"]]);
}
{
  // Two folders with one case's name stop the save instead of guessing; the mail work goes on.
  const world = attachWorld();
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  for (const id of ["X1", "X2"]) {
    world.files[id] = {id, name: "pine", mimeType: "application/vnd.google-apps.folder", parents: [world.props.SECRETARY_FOLDER_ID], trashed: false};
  }
  addMessage(world, {threadId: "g1", body: "[pine] Quotation. [ask]", attachments: [pdf("quote.pdf", "Q")]});
  assert.equal(world.run("runWorker().result"), "ok");
  assert.equal(rowsOf(world, sheetId, "Attachments")[0].status, "failed");
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 1);
  assert.equal(savedFiles(world).length, 0);
}
{
  // Every case gets its own folder, made by the worker even with saving off, once; the head agent's card goes there.
  const world = makeWorld();
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  world.run("runWorker()");
  world.run("runWorker()");
  const folders = Object.values(world.files).filter(file => file.mimeType === "application/vnd.google-apps.folder");
  assert.deepEqual(folders.map(file => folderPath(world, file.id)).sort(),
    ["Claude Secretary", "Claude Secretary/maple", "Claude Secretary/pine"]);
  assert.equal(world.calls.filter(call => call === "drive.list").length, 2, "one Drive query per run");
  // A Drive outage leaves the mail work alone.
  world.driveFails = true;
  addMessage(world, {threadId: "g2", body: "[pine] Paper? [ask]"});
  assert.equal(world.run("runWorker().result"), "ok");
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 1);
}
{
  // Settings are checked.
  const world = makeWorld();
  const config = extra => `parseWorkerConfig(${JSON.stringify(JSON.stringify(Object.assign(
    {account: "a@b.test", correspondents: ["c@d.test"], startAfter: "2026-11-01T00:00:00Z"}, extra)))})`;
  assert.equal(world.run(config({}) + ".saveAttachments"), false);
  assert.equal(world.run(config({}) + ".attachMaxBytes"), 25 * 1024 * 1024);
  for (const bad of [{saveAttachments: "yes"}, {attachMaxBytes: 26 * 1024 * 1024}, {attachMaxFilesPerRun: 0}, {attachMinImageBytes: 1.5}]) {
    assert.throws(() => world.run(config(bad)), /must/);
  }
}

console.log("Passed attachment checks.");

// ---------- To-Do List and Attachment Ledger tabs (reference video 11:40 and 15:03) ----------
{
  const world = attachWorld();
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  const day = ms => new Intl.DateTimeFormat("en-US", {timeZone: "America/Los_Angeles", month: "short", day: "numeric"}).format(new Date(ms));
  const asked = addMessage(world, {threadId: "v1", from: "Ichiro Tanaka <" + SENDER + ">", subject: "=1+2 Approval route proposal",
    body: "[pine] Which route do we take? [ask]", attachments: [pdf("plan.pdf", "Plan A and B")]});
  const sent = addMessage(world, {threadId: "v2", direction: "out", body: "[maple] Could you confirm the foil? [ask]"});
  const answered = addMessage(world, {threadId: "v3", body: "[maple] Paper thickness? [ask]"});
  world.run("runWorker()");
  addMessage(world, {threadId: "v3", direction: "out", body: "Answered: 300 gsm."});
  assert.equal(world.run("runWorker().result"), "ok");
  const todo = rowsOf(world, sheetId, "ToDo");
  const link = thread => todo.find(row => row.thread_id === thread).thread_link;
  // The views are written inside the script's realm, so they are copied before comparing.
  const view = () => JSON.parse(JSON.stringify(tab(world, sheetId, "To-Do List")));
  const links = title => JSON.parse(JSON.stringify(world.sheets[sheetId].links[title]));
  assert.deepEqual(view(), [
    ["Added", "Project", "To do", "Contact", "Address", "Email", "Due", "Status"],
    [day(asked.date), "Pine", "=1+2 Approval route proposal", "Ichiro Tanaka", SENDER, "✉ Open", "", "Not started"],
    [day(sent.date), "Maple", "Fictional v2", "Sam Sender", SENDER, "✉ Open", "", "Waiting for reply"],
    [day(answered.date), "Maple", "Fictional v3", "Sam Sender", SENDER, "✉ Open", "", "Done"]],
    "open requests oldest first, then settled ones; a subject that looks like a formula stays text");
  assert.deepEqual(links("To-Do List").slice(1).map(row => row[5]), [link("v1"), link("v2"), link("v3")]);
  assert.deepEqual(JSON.parse(JSON.stringify(tab(world, sheetId, "Attachment Ledger"))), [
    ["Received", "Project", "From", "File", "Email", "Status"],
    [day(asked.date), "Pine", "Ichiro Tanaka", "plan.pdf", "=1+2 Approval route proposal", "Saved"]]);
  const saved = rowsOf(world, sheetId, "Attachments")[0];
  assert.deepEqual(links("Attachment Ledger")[1].slice(3, 5), [saved.file_link, link("v1")]);

  // Nothing changed, nothing is written.
  const writes = world.viewWrites;
  world.run("runWorker()");
  assert.equal(world.viewWrites, writes);

  // Claude's task and due date (ToDo columns task and due_date) replace the subject; a week-old settled row leaves.
  const rows = tab(world, sheetId, "ToDo");
  const header = rows[0];
  const at = name => header.indexOf(name);
  const v1 = rows.find(row => row[at("thread_id")] === "v1");
  v1[at("task")] = "Choose the approval route and reply";
  v1[at("due_date")] = "2026-11-25";
  rows.find(row => row[at("thread_id")] === "v3")[at("updated_at")] = new Date(Date.now() - 8 * 86400000).toISOString();
  world.run("runWorker()");
  assert.deepEqual(view().slice(1).map(row => [row[2], row[6], row[7]]), [
    ["Choose the approval route and reply", "Nov 25", "Not started"], ["Fictional v2", "", "Waiting for reply"]]);

  // A settled row from before the subject column gets its subject too, without staying on the list longer.
  const subjectAt = header.indexOf("subject");
  const v3row = rows.find(row => row[at("thread_id")] === "v3");
  v3row[at("updated_at")] = new Date(Date.now() - 2 * 86400000).toISOString();
  v3row[subjectAt] = "";
  const keptStamp = v3row[at("updated_at")];
  world.run("runWorker()");
  const filled = rowsOf(world, sheetId, "ToDo").find(row => row.thread_id === "v3");
  assert.deepEqual([filled.subject, filled.updated_at], ["Fictional v3", keptStamp]);
  assert.equal(view().find(row => row[2] === "Fictional v3")[7], "Done");
  tab(world, sheetId, "ToDo").find(row => row[at("thread_id")] === "v3")[at("updated_at")] =
    new Date(Date.now() - 8 * 86400000).toISOString();
  world.run("runWorker()");

  // A deleted view comes back on the next run; edits made in a view do not last.
  delete world.sheets[sheetId].tabs["To-Do List"];
  world.run("runWorker()");
  assert.equal(view().length, 3);

  // A view problem never stops the mail work.
  delete world.sheets[sheetId].tabs["To-Do List"];
  world.viewFails = true;
  addMessage(world, {threadId: "v4", body: "[pine] Proof date? [ask]"});
  assert.equal(world.run("runWorker().result"), "ok");
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "views_error");
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 4);
  world.viewFails = false;
  world.run("runWorker()");
  assert.equal(view().length, 4);
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "");
}
{
  // With saving off there is no ledger view; the To-Do List still appears.
  const world = makeWorld();
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  addMessage(world, {threadId: "w1", body: "[pine] Proofs? [ask]"});
  world.run("runWorker()");
  assert.equal(tab(world, sheetId, "To-Do List").length, 2);
  assert.equal(Object.keys(world.sheets[sheetId].tabs).includes("Attachment Ledger"), false);
}
console.log("Passed view checks.");

console.log("Passed static safety, helper, setup, routing, reply-state, failure, batching, conflict and notification checks.");

{
  const world = makeWorld();
  const output = world.run(`JSON.stringify((() => {
    const original = {event_id: "notice:r1", type: "action_needed", case: "recruiting", request_id: "r1"};
    const row = {request_id: "r1", event_id: "schedule-hold:r1", event_type: "scheduling_hold",
      channel: "slack", destination: "private", content_version: "ja:hours,duration", state: "queued"};
    const holds = schedulingHoldEvents([original], [row, row, {...row, content_version: "en:raw-email"}]);
    const config = {destinations: ["private", "other"].map(id => ({id, channel: "slack", events: ["action_needed"]}))};
    const before = routeEvents(holds, config, [], false).deliveries.length;
    const accepted = {destination: "private", event_id: original.event_id, state: "accepted"};
    const after = routeEvents(holds, config, [accepted], false).deliveries;
    const repeated = routeEvents(holds, config, [
      accepted, {delivery_key: after[0].key, state: "accepted"}
    ], false).deliveries.length;
    return {before, destinations: after.map(delivery => delivery.dest.id), repeated, lines: noticeLines(holds[0], {})};
  })())`);
  assert.deepEqual(JSON.parse(output), {
    before: 0, destinations: ["private"], repeated: 0,
    lines: [JAPANESE_FIXTURE.holdTitle, JAPANESE_FIXTURE.holdDetails, "Request r1"],
  });
}

{
  const world = makeWorld();
  const output = world.run(`JSON.stringify((() => {
    const notice = {event_id: "notice:fictional", request_id: "fictional", type: "action_needed",
      case: "recruiting", thread_id: "abcdef123456", thread_link: "https://example.test/untrusted"};
    const ready = {request_id: "fictional", event_id: "schedule-ready:fictional", event_type: "scheduling_ready",
      channel: "slack", destination: "private", content_version: "en", state: "queued"};
    const cfg = {destinations: ["private", "other"].map(id => ({id, channel: "slack", events: ["action_needed"]}))};
    const events = schedulingHoldEvents([notice], [ready, ready], "owner@example.test");
    const acceptedHold = {event_id: "schedule-hold:fictional", destination: "private", state: "accepted"};
    const delivery = routeEvents(events, cfg, [acceptedHold], false).deliveries;
    const previous = {delivery_key: delivery[0].key, state: "accepted"};
    return {
      beforeHold: routeEvents(events, cfg, [], false).deliveries.length,
      destinations: delivery.map(item => item.dest.id),
      replay: routeEvents(events, cfg, [acceptedHold, previous], false).deliveries.length,
      link: noticeLines(events[0], cfg)[1][0],
    };
  })())`);
  assert.deepEqual(JSON.parse(output), {
    beforeHold: 0, destinations: ["private"], replay: 0,
    link: {text: "Review draft in Gmail", link: "https://mail.google.com/mail/u/?authuser=owner%40example.test#all/abcdef123456"},
  });
}

for (const [locale, expected] of [
  ["en", "Still needed: interview duration"],
  ["ja", JAPANESE_FIXTURE.remainingDuration],
]) {
  const world = makeWorld();
  const result = world.run(`JSON.stringify((() => {
    const original = {event_id: "notice:r1", type: "action_needed", case: "recruiting", request_id: "r1"};
    const row = {request_id: "r1", event_id: "schedule-remaining:r1", event_type: "scheduling_remaining",
      channel: "slack", destination: "private", content_version: "${locale}:duration", state: "queued"};
    const events = schedulingHoldEvents([original], [{...row, content_version: "${locale}:hours,duration"}, row, row]);
    const cfg = {destinations: ["private", "other"].map(id => ({id, channel: "slack", events: ["action_needed"]}))};
    const accepted = {event_id: "schedule-hold:r1", destination: "private", state: "accepted"};
    const delivery = routeEvents(events, cfg, [accepted], false).deliveries;
    return {
      beforeHold: routeEvents(events, cfg, [], false).deliveries.length,
      destinations: delivery.map(item => item.dest.id),
      replay: routeEvents(events, cfg, [accepted, {delivery_key: delivery[0].key, state: "accepted"}], false).deliveries.length,
      reasons: noticeLines(events[0], cfg)[1],
    };
  })())`);
  assert.deepEqual(JSON.parse(result), {beforeHold: 0, destinations: ["private"], replay: 0, reasons: expected});
}

{
  const world = makeWorld({props: {WORKER_CONFIG: JSON.stringify({
    account: ACCOUNT, correspondents: [SENDER], startAfter: "2026-11-01T00:00:00Z",
  })}});
  const sheetId = setUp(world);
  register(world, sheetId);
  enable(world, sheetId);
  addMessage(world, {threadId: "abcdef123456", body: "[pine] Initial request. [ask]"});
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 1);
  const config = JSON.parse(world.props.WORKER_CONFIG);
  config.excludedThreadIds = ["abcdef123456"];
  world.props.WORKER_CONFIG = JSON.stringify(config);
  const retired = addMessage(world, {threadId: "abcdef123456", body: "[pine] Follow-up. [ask]"});
  const active = addMessage(world, {threadId: "abcdef123457", body: "[pine] New request. [ask]"});
  world.run("runWorker()");
  const outcomes = Object.fromEntries(rowsOf(world, sheetId, "WorkerState").map(row => [row.message_id, row.outcome]));
  assert.equal(outcomes[retired.id], "excluded");
  assert.equal(outcomes[active.id], "labeled");
  assert.equal(world.calls.includes("gmail.full " + retired.id), false);
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 2);
}

// Selectable routing uses the normal worker and a fictional provider for every outbound effect.
{
  const urls = {
    ZOOM_URL: "https://integrations.zoom.us/chat/webhooks/incomingwebhook/FictionalRoute",
    OTHER_SLACK_URL: "https://hooks.slack.com/services/T001/B001/YYYY"
  };
  const properties = {...urls, ZOOM_TOKEN: "fictionalVerification", SLACK_BOT_TOKEN: "xoxb-fictional"};
  let insidePost = null;
  let result = {code: 200, text: "ok"};
  const world = notifyWorld({destinations: DESTINATIONS, replies: REPLIES}, {props: properties, webhook: () => {
    if (insidePost) insidePost();
    return result;
  }});
  const sheetId = setUp(world);
  register(world, sheetId);
  const change = data => {
    world.props.ROUTING_CHANGE = JSON.stringify(data);
    return world.run("routingOperator()");
  };
  const step = iso => at(world, iso);
  const attempts = () => rowsOf(world, sheetId, "RoutingAttempts");
  const view = () => world.run("routingStatus()");
  const posts = () => world.posts.map(post => JSON.stringify(post.body));
  const binding = (channel, urlProperty, tokenProperty) => ({
    channel, urlProperty, tokenProperty, connection: channel, workspace: "fictional-workspace",
    conversation: urlProperty, version: "one"
  });
  const group = selection => ({approved: ["person-a"], recipients: ["person-a"], selection,
    membershipEvidence: "fictional-enrollment", membershipUntil: "2027-01-01T00:00:00Z"});
  const slack = group(binding("slack", "SLACK_WEBHOOK_URL"));
  const teams = group(binding("teams", "TEAMS_WEBHOOK_URL"));
  const zoom = group(binding("zoom", "ZOOM_URL", "ZOOM_TOKEN"));
  const legacy = group(binding("slack", "OTHER_SLACK_URL"));
  const certify = (audience, entry, reference, retained = false, expected = 1) => {
    assert.equal(change({action: "test", expected, audience, group: entry, reference, legacy: retained}).state, "accepted");
    assert.equal(change({action: "observe", expected, audience, group: entry, reference,
      observation: reference + "-seen", legacy: retained}).state, "observed");
  };
  const add = (threadId, date, body, options = {}) => addMessage(world,
    {threadId, date: Date.parse(date), body, ...options});
  const policy = {timezone: "America/Los_Angeles", audiences: {first: slack, second: zoom}, legacy: {retained: legacy},
    cases: {pine: {mode: "enrolled", grants: {first: ["subject", "counterpart", "age", "snippet"], second: ["subject", "age"]}},
      maple: {mode: "legacy", grants: {retained: ["subject"]}}}};

  step("2026-11-01T06:00:00Z");
  assert.equal(change({action: "preview"}).mode, "legacy");
  assert.throws(() => change({action: "enroll", expected: 0, fenceEvidence: "fictional-fence"}), /attested/);
  assert.equal(change({action: "enroll", expected: 0, fenceEvidence: "fictional-fence", writersDrained: true}).revision, 1);
  certify("first", slack, "test-slack");
  certify("first", teams, "test-teams");
  certify("first", zoom, "test-zoom");
  certify("second", zoom, "second-zoom");
  certify("retained", legacy, "test-retained", true);
  const zoomFixture = world.posts.find(post => post.url.includes("zoom.us"));
  assert.match(zoomFixture.url, /\?format=message$/);
  assert.equal(zoomFixture.request.headers.Authorization, properties.ZOOM_TOKEN);
  assert.match(zoomFixture.body, /^TEST/);
  assert.equal(world.posts.find(post => post.url.includes("logic.azure")).body.attachments[0].content.type, "AdaptiveCard");
  assert.equal(change({action: "apply", expected: 1, reference: "initial", policy}).revision, 2);
  enable(world, sheetId);
  world.posts.length = 0;
  add("01abcde", "2026-11-02T15:02:00Z", "[pine] Phone +1 (415) 555-0100; ops@example.test. [ask]",
    {subject: "Pine alpha%40example.test / +1 (415) 555-0100", from: '"alerts@example.test" <' + SENDER + '>'});
  add("02abcde", "2026-11-02T15:03:00Z", "[maple] Restricted snippet. [ask]", {subject: "Maple private"});
  step("2026-11-02T16:20:00Z");
  insidePost = () => {
    assert.equal(attempts().filter(row => row.state === "in_flight").length, 1);
    assert.equal(world.run("runWorker().result"), "skipped", "competing worker cannot dispatch");
    assert.throws(() => change({action: "off", expected: 2, reference: "busy", audience: "first"}), /active/);
  };
  assert.equal(world.run("runWorker().result"), "ok");
  insidePost = null;
  assert.equal(attempts().length, 6);
  assert.equal(world.posts.length, 6);
  assert.equal(world.posts.filter(post => post.url === HOOKS.SLACK_WEBHOOK_URL).length, 2);
  assert.equal(world.posts.filter(post => post.url.startsWith(urls.ZOOM_URL)).length, 2);
  assert.equal(world.posts.filter(post => post.url === urls.OTHER_SLACK_URL).length, 2);
  assert.ok(world.posts.filter(post => post.url !== urls.OTHER_SLACK_URL).every(post => !JSON.stringify(post.body).includes("Maple")));
  assert.ok(world.posts.filter(post => post.url === urls.OTHER_SLACK_URL).every(post => !JSON.stringify(post.body).includes("Pine")));
  assert.ok(world.posts.every(post => !/example\.test|555-0100|authuser|action.openurl|restricted snippet/i.test(JSON.stringify(post.body))));
  assert.equal(world.slackCalls.length, 0, "legacy polling is fenced");
  world.run("runWorker()");
  assert.equal(world.posts.length, 6);
  assert.throws(() => change({action: "off", expected: 1, reference: "stale", audience: "first"}), /revision/);

  policy.audiences.first = teams;
  assert.equal(change({action: "apply", expected: 2, reference: "switch", policy}).revision, 3);
  world.run("runWorker()");
  assert.equal(world.posts.length, 6, "switch does not replay the accepted task or digest");
  step("2026-11-09T17:30:00Z");
  world.run("runWorker()");
  const teamsPosts = world.posts.filter(post => post.url === HOOKS.TEAMS_WEBHOOK_URL);
  assert.equal(teamsPosts.length, 1, "later digest routes to the new primary");
  assert.match(JSON.stringify(teamsPosts[0].body), /stuck for 7 days/);
  assert.doesNotMatch(posts().at(-1), /stuck for|waited \d days/);

  add("01abcde", "2026-11-09T18:01:00Z", "[pine] Sent the proofs.", {direction: "out"});
  step("2026-11-09T18:30:00Z");
  world.run("runWorker()");
  assert.equal(attempts().filter(row => row.event_type === "closed" && row.audience === "first").length, 1);
  assert.match(posts().findLast(post => post.includes("you replied")), /Done/);

  const priorCount = world.posts.length;
  result = {code: 503};
  add("03abcde", "2026-11-09T18:40:00Z", "[pine] Another correction [ask]");
  step("2026-11-09T19:00:00Z");
  world.run("runWorker()");
  assert.equal(view().unresolved.length, 2);
  assert.equal(world.posts.length, priorCount + 2);
  assert.equal(change({action: "off", expected: 3, reference: "off", audience: "first"}).revision, 4);
  policy.audiences.first = slack;
  step("2026-11-09T19:05:00Z");
  add("04abcde", "2026-11-09T19:02:00Z", "[pine] During Off. [ask]");
  result = {code: 200, text: "ok"};
  world.run("runWorker()");
  assert.equal(world.posts.length, priorCount + 3, "only the other approved audience sends");
  step("2026-11-09T19:10:00Z");
  assert.equal(change({action: "apply", expected: 4, reference: "resume", policy}).revision, 5);
  world.run("runWorker()");
  assert.equal(world.posts.length, priorCount + 3, "no backlog from Off or unresolved delivery");

  world.props.SLACK_WEBHOOK_URL = "https://hooks.slack.com/services/T002/B002/ZZZZ";
  assert.equal(view().scopes.first.selection, "held", "mutating a secret cannot redirect the active selection");
  certify("first", slack, "rotated", false, 5);
  assert.equal(view().scopes.first.selection, "held", "even verified rotation needs separate activation");
  const afterProbe = world.posts.length;
  step("2026-11-09T19:20:00Z");
  add("05abcde", "2026-11-09T19:15:00Z", "[pine] Continues for the other audience. [ask]");
  world.run("runWorker()");
  assert.equal(world.posts.length, afterProbe + 1);
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "notify_unknown");
  world.props.NOTIFY_CONFIG = "{";
  add("06abcde", "2026-11-09T19:21:00Z", "[pine] Normal mail work. [ask]");
  step("2026-11-09T19:25:00Z");
  assert.equal(world.run("runWorker().result"), "ok");
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "notify_config");
  assert.ok(rowsOf(world, sheetId, "ToDo").some(row => row.thread_id === "06abcde"));
  assert.equal(world.posts.length, afterProbe + 1);
}

function fencedFixture(options = {}) {
  const world = notifyWorld({destinations: options.baseline ? [DESTINATIONS[0]] : [], maxAttempts: 2}, options);
  const sheetId = setUp(world);
  register(world, sheetId);
  const change = data => {
    world.props.ROUTING_CHANGE = JSON.stringify(data);
    return world.run("routingOperator()");
  };
  const group = urlProperty => ({
    approved: ["owner"], recipients: ["owner"], membershipEvidence: "fictional-evidence",
    membershipUntil: "2026-12-01T00:00:00Z", selection: {
      channel: "slack", urlProperty, connection: "slack", workspace: "fictional",
      conversation: urlProperty, version: "r1"
    }
  });
  const first = group("SLACK_WEBHOOK_URL");
  const second = group("SECOND_SLACK_URL");
  world.props.SECOND_SLACK_URL = "https://hooks.slack.com/services/T000/B001/TTTT";
  const policy = {timezone: "America/Los_Angeles", audiences: {owner: first}, legacy: {},
    cases: {pine: {mode: "enrolled", grants: {owner: ["subject", "age"]}}}};
  if (options.baseline) options.baseline(world, sheetId);
  at(world, options.enrollmentAt || "2026-11-01T05:00:00Z");
  change({action: "enroll", expected: 0, fenceEvidence: "fictional-fence", writersDrained: true});
  for (const [index, entry] of [first, second].entries()) {
    const fields = {expected: 1, audience: "owner", group: entry, reference: "test-" + index};
    change({...fields, action: "test"});
    change({...fields, action: "observe", observation: "observed-" + index});
  }
  change({action: "apply", expected: 1, reference: "fictitious-activation", policy});
  enable(world, sheetId);
  world.posts.length = 0;
  return {world, sheetId, change, first, second, policy};
}

for (const fault of ["after_reservation", "after_remote_acceptance"]) {
  const {world, sheetId, change, second, policy} = fencedFixture();
  const sheetValues = world.context.Sheets.Spreadsheets.Values;
  const oldAppend = sheetValues.append;
  const oldBatch = sheetValues.batchUpdate;
  sheetValues.append = (body, id, range, opts) => {
    const result = oldAppend(body, id, range, opts);
    if (fault === "after_reservation" && range.startsWith("RoutingAttempts!")) throw new Error("process stopped");
    return result;
  };
  sheetValues.batchUpdate = (body, id) => {
    if (fault === "after_remote_acceptance" && body.data.some(item => item.range.startsWith("RoutingAttempts!"))) {
      throw new Error("process stopped");
    }
    return oldBatch(body, id);
  };
  addMessage(world, {threadId: "10abcde", date: Date.parse("2026-11-02T15:01:00Z"), body: "[pine] Confirm. [ask]"});
  at(world, "2026-11-02T15:15:00Z");
  assert.equal(world.run("runWorker().result"), "ok");
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts")[0].state, "in_flight");
  const expectedPosts = Number(fault === "after_remote_acceptance");
  assert.equal(world.posts.length, expectedPosts);
  sheetValues.append = oldAppend;
  sheetValues.batchUpdate = oldBatch;
  policy.audiences.owner = second;
  change({action: "apply", expected: 2, reference: "rotated-after-crash", policy});
  assert.equal(world.run("runWorker().result"), "ok");
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts")[0].state, "needs_confirmation");
  assert.equal(world.posts.length, expectedPosts);
}

{
  let throttled = false;
  const {world, sheetId, change, second, policy} = fencedFixture({
    webhook: () => throttled ? {code: 429, headers: {"Retry-After": "120"}} : {code: 200, text: "ok"}
  });
  throttled = true;
  addMessage(world, {threadId: "20abcde", date: Date.parse("2026-11-02T15:01:00Z"), body: "[pine] Confirm. [ask]"});
  at(world, "2026-11-02T15:15:00Z");
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts")[0].state, "retryable");
  at(world, "2026-11-02T15:16:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 1, "a documented Retry-After blocks early reposting");
  at(world, "2026-11-02T15:18:00Z");
  world.run("runWorker()");
  assert.deepEqual(rowsOf(world, sheetId, "RoutingAttempts").map(row => row.state), ["retryable", "exhausted"]);
  assert.equal(world.posts.length, 2);
  addMessage(world, {threadId: "21abcde", date: Date.parse("2026-11-02T15:19:00Z"), body: "[pine] New item. [ask]"});
  at(world, "2026-11-02T15:20:00Z");
  world.run("runWorker()");
  policy.audiences.owner = second;
  change({action: "apply", expected: 2, reference: "switch-after-retry", policy});
  throttled = false;
  at(world, "2026-11-02T15:24:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 3, "the old route cannot retry after cutover");
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts").at(-1).state, "cancelled");

  const controls = tab(world, sheetId, "Control");
  controls.splice(controls.findIndex(row => row[0] === "notification_writer"), 1);
  delete world.props.ROUTING_ENROLLED; // The remaining routing sheets independently fence legacy.
  assert.equal(world.run("routingStatus().mode"), "invalid");
  tab(world, sheetId, "Control")[1][1] = "FALSE";
  assert.throws(() => change({action: "enroll", expected: 0, fenceEvidence: "fictional-fence",
    writersDrained: true}), /Already enrolled/);
  assert.equal(world.run("routingStatus().mode"), "invalid");
  enable(world, sheetId);
  addMessage(world, {threadId: "22abcde", date: Date.parse("2026-11-02T15:25:00Z"), body: "[pine] Continue mail. [ask]"});
  at(world, "2026-11-02T15:28:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 3);
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "notify_config");
  assert.ok(rowsOf(world, sheetId, "ToDo").some(row => row.thread_id === "22abcde"));
}

{
  const {world, sheetId, change, policy} = fencedFixture();
  const wrongProperty = {...policy.audiences.owner, selection: {
    ...policy.audiences.owner.selection, channel: "zoom", urlProperty: "ZOOM_URL", tokenProperty: "ZOOM_TOKEN"
  }};
  world.props.ZOOM_URL = "https://integrations.zoom.us/chat/webhooks/incomingwebhook/FictionalRoute";
  world.props.ZOOM_TOKEN = "xoxb-test-access-token";
  assert.throws(() => change({action: "test", expected: 2, audience: "owner", group: wrongProperty,
    reference: "invalid-credential"}), /complete binding/);
  const extraneous = JSON.parse(JSON.stringify(policy));
  extraneous.audiences.owner.selection.unexpected = "fictional-private-value";
  assert.throws(() => change({action: "apply", expected: 2, reference: "schema", policy: extraneous}), /field/);
  assert.equal(world.posts.length, 0);
  const ccConfig = JSON.parse(world.props.WORKER_CONFIG);
  ccConfig.excludedAddresses = ["omit@example.test"];
  world.props.WORKER_CONFIG = JSON.stringify(ccConfig);
  addMessage(world, {threadId: "30abcde", date: Date.parse("2026-11-02T15:01:00Z"), body: "[pine] Quiet. [ask]"});
  at(world, "2026-11-02T15:02:00Z");
  // A late exclusion after ingestion has to affect aggregate visibility too.
  world.messages[0].date = Date.parse("2026-11-02T14:58:00Z");
  at(world, "2026-11-02T14:59:00Z");
  world.run("runWorker()");
  const request = rowsOf(world, sheetId, "ToDo")[0];
  assert.ok(request);
  world.messages[0].cc = "Omit <omit@example.test>";
  at(world, "2026-11-02T16:05:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 0, "a currently excluded Cc cannot enter a notice or digest");
  assert.equal(world.run("routingStatus().holds[0].reason"), "source_excluded_or_unconfirmed");
  const payload = "{}";
  const command = crypto.createHash("sha256").update(JSON.stringify(["suppress", request.request_id, request.updated_at, payload])).digest("hex");
  tab(world, sheetId, "RoutingCommands").push([command, "suppress", request.request_id, request.updated_at, payload, "queued", ""]);
  at(world, "2026-11-02T16:15:00Z");
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "RoutingCommands")[0].state, "applied");
  assert.equal(rowsOf(world, sheetId, "ToDo")[0].state, "no_reply_needed");
  assert.equal(world.posts.length, 0);
}
console.log("Passed selectable notification routing and crash, fence, scope and retry checks.");

{
  let expire = false;
  let work;
  work = fencedFixture({webhook: () => {
    if (expire) at(work.world, "2026-12-01T00:00:01Z");
    return {code: 200, text: "ok"};
  }});
  const {world, sheetId} = work;
  for (const [i, id] of ["40abcde", "41abcde"].entries()) {
    addMessage(world, {threadId: id, date: Date.parse("2026-11-30T16:00:00Z") + i * 1000,
      body: "[pine] Check this. [ask]"});
  }
  expire = true;
  at(world, "2026-11-30T23:59:59Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 1, "a membership expiring during dispatch holds every later post");
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts").length, 1);
}

{
  const {world, sheetId, change, second, policy} = fencedFixture();
  const shared = "50abcde";
  const ownerOnly = "51abcde";
  const secondOnly = "52abcde";
  world.props.OTHER_PRIVATE_URL = "https://hooks.slack.com/services/T000/B777/ZZZZ";
  const other = {...second, recipients: ["second"], approved: ["second"],
    selection: {...second.selection, urlProperty: "OTHER_PRIVATE_URL", conversation: "other"}};

  const proof = {expected: 2, audience: "second", group: other, reference: "second-audience"};
  change({...proof, action: "test"});
  change({...proof, action: "observe", observation: "second-saw-test"});
  tab(world, sheetId, "Index").push(["cedar", "Case/Cedar", "Cedar proofs", "", "", ""]);
  world.decide = (payload, ctx) => {
    const answer = defaultDecide(payload);
    const shaped = JSON.parse(payload.input);
    if (payload.questions.case && /\[cedar\]/.test(shaped.excerpt || "")) {
      answer.answers.case = {type: "choice", choice: "cedar", confidence: 0.99};
    }
    return answer;
  };
  policy.audiences.second = other;
  policy.cases.pine.grants.second = ["subject"];
  policy.cases.maple = {mode: "enrolled", grants: {owner: ["subject", "subject"]}};
  policy.cases.cedar = {mode: "enrolled", grants: {second: ["subject", "age"]}};
  change({action: "apply", expected: 2, reference: "isolated-audiences", policy});
  world.posts.length = 0;
  const add = (threadId, subject, body, time) => addMessage(world, {threadId, subject, body, date: Date.parse(time)});
  add(shared, "Shared Pine", "[pine] Shared. [ask]", "2026-11-01T08:30:00Z"); // First 01:30 before the DST fold
  add(ownerOnly, "Private Maple", "[maple] Owner. [ask]", "2026-11-01T09:30:00Z"); // Second 01:30 after the fold
  add(secondOnly, "Private Cedar", "[cedar] Second. [ask]", "2026-11-01T10:00:00Z");
  at(world, "2026-11-01T10:30:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 0);
  policy.audiences.owner = second;
  at(world, "2026-11-01T11:30:00Z");
  change({action: "apply", expected: 3, reference: "quiet-hours-switch", policy});
  at(world, "2026-11-01T16:30:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 6, "each audience receives its private case, shared case and one digest");
  assert.equal(world.posts.filter(post => post.url === world.props.SECOND_SLACK_URL).length, 3);
  assert.equal(world.posts.filter(post => post.url === world.props.OTHER_PRIVATE_URL).length, 3);
  assert.ok(world.posts.filter(post => post.url === world.props.SECOND_SLACK_URL)
    .every(post => !post.body.text.includes("Private Cedar")));
  assert.ok(world.posts.filter(post => post.url === world.props.OTHER_PRIVATE_URL)
    .every(post => !post.body.text.includes("Private Maple")));
  const digests = world.posts.filter(post => /Good morning/.test(post.body.text));
  assert.equal(digests.length, 2);
  assert.ok(digests.every(post => /Replies you owe.*\(2\)/.test(post.body.text) &&
    post.body.text.includes("Shared Pine") && post.body.text.includes("Private Maple") !== post.body.text.includes("Private Cedar")));
  at(world, "2026-11-01T23:30:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 6);
  at(world, "2026-11-02T16:30:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.filter(post => /Good morning/.test(post.body.text)).length, 4, "two local dates get two digests per audience");
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts").filter(row => row.event_type === "digest").length, 4);
}
console.log("Passed audience isolation, quiet-hour transfer, membership expiry and local-day checks.");

{
  let oldReceipt;
  const {world, sheetId, change, policy} = fencedFixture({enrollmentAt: "2026-11-02T15:20:00Z", baseline: (w, id) => {
    enable(w, id);
    w.run("setupNotifications()");
    addMessage(w, {threadId: "60abcde", date: Date.parse("2026-11-02T15:01:00Z"), body: "[pine] Existing notice. [ask]"});
    at(w, "2026-11-02T15:15:00Z");
    w.run("runWorker()");
    const ledger = tab(w, id, "Notifications");
    ledger[1][ledger[0].indexOf("updated_at")] = "2026-11-02T15:15:00Z";
    oldReceipt = journal(w, id)[0];
    const ambiguous = ledger[1].slice();
    ambiguous[ledger[0].indexOf("delivery_key")] = "e".repeat(24);
    ambiguous[ledger[0].indexOf("state")] = "unknown";
    ledger.push(ambiguous);
    tab(w, id, "Control")[1][1] = "FALSE";
  }});
  const preview = change({action: "preview", policy});
  assert.equal(preview.legacy_acceptances, 1);
  assert.equal(preview.legacy_ambiguous, 1);
  assert.equal(preview.proposed_cases.enrolled, 1);
  at(world, "2026-11-02T15:25:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 0, "older case notices cannot replay at cutover");
  const map = {action: "map_legacy_predecessor", expected: 2, audience: "owner", destination: "slack-main",
    recipientMappingConfirmed: true, reference: "historical-recipient-proof"};
  assert.throws(() => change({...map, legacyDelivery: "e".repeat(24)}), /could not be established/);
  assert.equal(change({...map, legacyDelivery: oldReceipt.delivery_key}).state, "mapped");
  addMessage(world, {threadId: "60abcde", date: Date.parse("2026-11-02T15:26:00Z"), direction: "out", body: "[pine] Done."});
  at(world, "2026-11-02T15:30:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 1);
  assert.match(world.posts[0].body.text, /Done/);
  change({action: "pause_all", expected: 2, reference: "rollback-pause"});
  assert.equal(world.run("routingStatus().mode"), "fenced");
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts").length, 1);
  assert.deepEqual(journal(world, sheetId).map(row => row.state), ["accepted", "unknown"]);
  tab(world, sheetId, "RoutingAttempts").push(["broken"]);
  addMessage(world, {threadId: "61abcde", date: Date.parse("2026-11-02T15:31:00Z"), body: "[pine] Mail continues. [ask]"});
  at(world, "2026-11-02T15:35:00Z");
  assert.equal(world.run("runWorker().result"), "ok");
  assert.equal(world.posts.length, 1);
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).error_kind, "notify_error");
  assert.ok(rowsOf(world, sheetId, "ToDo").some(row => row.thread_id === "61abcde"));
}
console.log("Passed migration, ambiguous history, retained journal and paused rollback checks.");

for (const first of ["confirm_acceptance", "confirm_non_delivery"]) {
  let uncertain = false;
  const {world, sheetId, change} = fencedFixture({
    webhook: () => uncertain ? {throws: true} : {code: 200, text: "ok"}
  });
  uncertain = true;
  addMessage(world, {threadId: "70abcde", date: Date.parse("2026-11-02T15:01:00Z"),
    subject: "[click](outside.example) and www.outside.example plus custom://outside.example/url",
    body: "[pine] Review. [ask]"});
  at(world, "2026-11-02T15:10:00Z");
  world.run("runWorker()");
  const row = rowsOf(world, sheetId, "RoutingAttempts")[0];
  assert.equal(row.state, "needs_confirmation");
  assert.doesNotMatch(world.posts[0].body.text, /outside\.example|custom:/);
  const sheetValues = world.context.Sheets.Spreadsheets.Values;
  const oldBatch = sheetValues.batchUpdate;
  sheetValues.batchUpdate = (body, id) => {
    if (body.data.some(item => item.range.startsWith("RoutingAttempts!"))) throw new Error("process stopped");
    return oldBatch(body, id);
  };
  const evidence = {expected: 2, attempt: row.attempt_id, observation: "fictional-reconciliation"};
  assert.throws(() => change({...evidence, action: first}), /process stopped/);
  sheetValues.batchUpdate = oldBatch;
  const contrary = first === "confirm_acceptance" ? "confirm_non_delivery" : "confirm_acceptance";
  assert.throws(() => change({...evidence, action: contrary}), /reference conflicts/);
  world.run("runWorker()");
  assert.equal(world.posts.length, 1, "an interrupted or conflicting decision never triggers a post");
  assert.equal(change({...evidence, action: first}).state, first === "confirm_acceptance" ? "accepted" : "retryable");
}
console.log("Passed contradictory recovery and mail-authored link tests.");

{
  const {world, sheetId} = fencedFixture();
  const values = world.context.Sheets.Spreadsheets.Values;
  const append = values.append;
  values.append = (body, id, range, options) => {
    const result = append(body, id, range, options);
    if (range.startsWith("RoutingAttempts!")) at(world, "2026-12-01T00:00:01Z");
    return result;
  };
  addMessage(world, {threadId: "80abcde", date: Date.parse("2026-11-30T16:00:00Z"), body: "[pine] Confirm. [ask]"});
  at(world, "2026-11-30T23:59:59Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 0, "expiration during reservation stops the post");
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts")[0].state, "cancelled");
}
console.log("Passed final authorization after durable reservation.");

{
  const {world, sheetId, change, policy} = fencedFixture();
  assert.equal(change({action: "enable_chat_controls", expected: 2, reference: "enable-local-fixture"}).revision, 3);
  policy.cases.maple = {mode: "enrolled", grants: {owner: ["subject", "age"]}};
  assert.equal(change({action: "apply", expected: 3, reference: "two-fictional-cases", policy}).revision, 4);
  const queue = (action, target, rev) => {
    const fields = [action, target, String(rev), "{}"];
    const id = crypto.createHash("sha256").update(JSON.stringify(fields)).digest("hex");
    tab(world, sheetId, "RoutingCommands").push([id, ...fields, "queued", ""]);
    return id;
  };
  const command = id => rowsOf(world, sheetId, "RoutingCommands").find(row => row.command_id === id)?.state;
  const mail = (threadId, subject, date, body, cc) => addMessage(world,
    {threadId, subject, date: Date.parse(date), body, cc});
  const control = () => world.run("routingStatus()");
  const excluded = JSON.parse(world.props.WORKER_CONFIG);
  excluded.excludedAddresses = ["blocked@example.test"];
  world.props.WORKER_CONFIG = JSON.stringify(excluded);
  mail("111abcde", "Pine held", "2026-11-02T15:00:01Z", "[pine] Is the proof ready? [ask]");
  mail("222abcde", "Maple during case pause", "2026-11-02T15:00:02Z", "[maple] Can you confirm? [ask]");
  const beforeCase = queue("pause_reminders", "pine", 4);
  const stale = queue("resume_reminders", "pine", 4);
  at(world, "2026-11-02T15:05:00Z");
  assert.equal(world.run("runWorker().result"), "ok");
  assert.equal(command(beforeCase), "applied");
  assert.equal(command(stale), "stale_routing_revision");
  assert.equal(control().reminders.cases.pine.paused, true);
  assert.equal(world.posts.length, 1);
  assert.match(world.posts[0].body.text, /Maple during case pause/);
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 2, "case pause does not block mail intake");
  const allPause = queue("pause_reminders", "", 5);
  mail("333abcde", "Maple held", "2026-11-02T15:14:01Z", "[maple] Can you confirm new scope? [ask]");
  at(world, "2026-11-02T15:15:00Z");
  world.run("runWorker()");
  assert.equal(command(allPause), "applied");
  assert.equal(control().reminders.global.paused, true);
  assert.equal(world.posts.length, 1);
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 3, "global pause does not block mail intake");
  const allResume = queue("resume_reminders", "", 6);
  at(world, "2026-11-02T15:30:00Z");
  world.run("runWorker()");
  assert.equal(command(allResume), "applied");
  assert.equal(control().reminders.global.paused, false);
  assert.equal(control().reminders.cases.pine.paused, true, "global resume preserves exact case pause");
  assert.equal(world.posts.length, 1, "global resume does not replay paused task events");
  mail("444abcde", "Excluded case mail", "2026-11-02T15:35:00Z", "[maple] Excluded sender in Cc. [ask]", "Blocked <blocked@example.test>");
  mail("555abcde", "Pine still paused", "2026-11-02T15:35:01Z", "[pine] Is the proof ready? [ask]");
  mail("666abcde", "Maple new", "2026-11-02T15:35:02Z", "[maple] Confirm again. [ask]");
  at(world, "2026-11-02T15:45:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 2);
  assert.match(world.posts.at(-1).body.text, /Maple new/);
  const pineResume = queue("resume_reminders", "pine", 7);
  at(world, "2026-11-02T15:50:00Z");
  world.run("runWorker()");
  assert.equal(command(pineResume), "applied");
  assert.equal(world.posts.length, 2, "case resume does not replay paused task events");
  mail("777abcde", "Pine after resume", "2026-11-02T15:55:00Z", "[pine] Please confirm. [ask]");
  at(world, "2026-11-02T15:59:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 3);
  assert.match(world.posts.at(-1).body.text, /Pine after resume/);
  at(world, "2026-11-02T16:10:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 4);
  assert.doesNotMatch(world.posts.at(-1).body.text, /Excluded case mail/);
  assert.match(world.posts.at(-1).body.text, /Pine after resume/);
  assert.match(world.posts.at(-1).body.text, /Maple new/);
  assert.equal(control().scopes.owner.selection, "slack", "pauses preserve route selection");
  queue("resume_reminders", "", 6);
  at(world, "2026-11-02T16:15:00Z");
  world.run("runWorker()");
  assert.equal(control().revision, 8, "duplicate control produces no revision");
  console.log("Passed chat case and global reminders, exclusions, stale requests and digest continuity.");
}

{
  const {world, sheetId, change, first} = fencedFixture();
  const teams = {...first, selection: {...first.selection, connection: "teams-private", channel: "teams",
    urlProperty: "TEAMS_WEBHOOK_URL", conversation: "fictional-private"}};
  change({action: "enable_chat_controls", expected: 2, reference: "enable-chat-route-fixture"});
  const register = {action: "register_approved_route", expected: 3, audience: "owner",
    reference: "fixture-route-approval", group: teams};
  assert.throws(() => change(register), /matching observed fictional proof/);
  change({action: "test", expected: 3, audience: "owner", group: teams, reference: "fixture-message"});
  change({action: "observe", expected: 3, audience: "owner", group: teams,
    reference: "fixture-message", observation: "fixture-visible"});
  assert.equal(change(register).revision, 4);
  assert.equal(world.run("routingStatus().scopes.owner.selection"), "slack", "registration does not switch");
  world.posts.length = 0;
  const queue = (connection, revision) => {
    const fields = ["select_route", "owner", String(revision), JSON.stringify({connection})];
    const id = crypto.createHash("sha256").update(JSON.stringify(fields)).digest("hex");
    tab(world, sheetId, "RoutingCommands").push([id, ...fields, "queued", ""]);
    return id;
  };
  const states = id => rowsOf(world, sheetId, "RoutingCommands").filter(row => row.command_id === id)
    .map(row => row.state);
  const mail = (threadId, subject, date) => addMessage(world,
    {threadId, subject, date: Date.parse(date), body: "[pine] Confirm. [ask]"});
  mail("ab01abcd", "Originally delivered to Slack", "2026-11-02T15:00:01Z");
  at(world, "2026-11-02T15:05:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 1);
  assert.equal(world.posts[0].url, HOOKS.SLACK_WEBHOOK_URL);
  mail("ab02abcd", "Unattempted quiet-hours notice", "2026-11-03T14:45:00Z");
  at(world, "2026-11-03T14:55:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 1);
  const invalid = queue("not-approved", 4);
  const switched = queue("teams-private", 4);
  at(world, "2026-11-03T15:10:00Z");
  world.run("runWorker()");
  assert.deepEqual(states(invalid), ["connection_unverified"]);
  assert.deepEqual(states(switched), ["applied"]);
  assert.equal(world.run("routingStatus().scopes.owner.selection"), "teams");
  assert.equal(world.posts.length, 2, "cutover delivers the unattempted event without replaying the accepted one");
  assert.equal(world.posts[1].url, HOOKS.TEAMS_WEBHOOK_URL);
  assert.match(JSON.stringify(world.posts[1].body), /Unattempted quiet-hours notice/);
  mail("ab03abcd", "New message after cutover", "2026-11-03T15:11:00Z");
  at(world, "2026-11-03T15:15:00Z");
  assert.equal(queue("teams-private", 4), switched);
  world.run("runWorker()");
  assert.deepEqual(states(switched), ["applied", "applied"]);
  assert.equal(world.run("routingStatus().revision"), 5);
  assert.equal(world.posts.length, 3, "a new message has one destination");
  assert.equal(world.posts[2].url, HOOKS.TEAMS_WEBHOOK_URL);
  assert.match(JSON.stringify(world.posts[2].body), /New message after cutover/);
  const off = queue(null, 5);
  at(world, "2026-11-03T15:20:00Z");
  world.run("runWorker()");
  assert.deepEqual(states(off), ["applied"]);
  assert.equal(world.run("routingStatus().scopes.owner.selection"), "off");
  mail("ab04abcd", "New message while Off", "2026-11-03T15:21:00Z");
  at(world, "2026-11-03T15:25:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 3);
  const resume = queue("teams-private", 6);
  at(world, "2026-11-03T15:29:00Z");
  world.run("runWorker()");
  assert.deepEqual(states(resume), ["applied"]);
  assert.equal(world.posts.length, 3, "Off-period occurrences remain suppressed after route selection");
  console.log("Passed approved chat route selection, replay, Slack-to-Teams cutover and Off.");
}

const clockCases = ["slack", "teams"].flatMap(channel =>
  ["accepted", "unknown", "off", "expired", "expires_during_final_check"].map(scenario => [channel, scenario]));
clockCases.push(["slack", "rate_limited"], ["slack", "quiet_hours"],
  ["slack", "quiet_before_reservation"], ["slack", "quiet_during_final_check"]);
for (const [channel, scenario] of clockCases) {
  let response = {code: 200, text: "ok"};
  const {world, sheetId, change, first, policy} = fencedFixture({
    webhook: () => response
  });
  const crossesQuietHours = ["quiet_before_reservation", "quiet_during_final_check"].includes(scenario);
  const initialTime = scenario === "quiet_hours" ? "2026-11-02T14:55:00Z" : "2026-11-02T15:00:00Z";
  at(world, crossesQuietHours ? "2026-11-03T04:59:59Z" : initialTime);
  if (channel === "teams") {
    const teams = {...first, selection: {...first.selection, connection: "teams-private", channel: "teams",
      urlProperty: "TEAMS_WEBHOOK_URL", conversation: "fictional-private"}};
    change({action: "test", expected: 2, audience: "owner", group: teams, reference: "verify-test"});
    change({action: "observe", expected: 2, audience: "owner", group: teams,
      reference: "verify-test", observation: "verify-visible"});
    policy.audiences.owner = teams;
    change({action: "apply", expected: 2, policy, reference: "select-teams"});
  }
  world.posts.length = 0;
  const expectedRevision = channel === "slack" ? 2 : 3;
  const arm = {action: "arm_scheduled_test", channel, expected: expectedRevision, audience: "owner",
    reference: "scheduled-fixture", expires: crossesQuietHours ? "2026-11-03T16:00:00Z" : "2026-11-02T17:00:00Z"};
  assert.throws(() => change(arm), /one existing clock trigger/);
  world.run("installTrigger()");
  assert.throws(() => change({...arm, channel: undefined}), /Slack or Teams channel/);
  assert.throws(() => change({...arm, channel: channel === "slack" ? "teams" : "slack"}), /selected channel/);
  assert.equal(change(arm).state, "scheduled_test_armed");
  assert.equal(world.triggers.length, 1, "arming adds no trigger");
  assert.equal(world.run("routingStatus().scheduled_test.state"), "armed");
  assert.equal(world.run("routingStatus().scheduled_test.channel"), channel);
  assert.equal(world.posts.length, 0, "arming does not post");
  world.run("runWorker()");
  world.run('runWorker({triggerUid: "123", authMode: ScriptApp.AuthMode.FULL})');
  assert.equal(world.posts.length, 0, "manual invocation and an unrelated event do not post");
  if (scenario === "off") {
    change({action: "off", expected: expectedRevision + 1, audience: "owner", reference: "stop-before-clock"});
  }
  if (scenario === "expired") at(world, "2026-11-02T17:00:00Z");
  if (scenario === "expires_during_final_check" || scenario === "quiet_during_final_check") {
    const values = world.context.Sheets.Spreadsheets.Values;
    const get = values.get;
    values.get = (id, range, options) => {
      const result = get(id, range, options);
      if (range.startsWith("Control!") && rowsOf(world, sheetId, "RoutingAttempts").length) {
        at(world, crossesQuietHours ? "2026-11-03T05:00:01Z" : "2026-11-02T17:00:00Z");
      }
      return result;
    };
  }
  if (scenario === "unknown") response = {throws: true};
  if (scenario === "rate_limited") response = {code: 429, headers: {"Retry-After": "10"}};
  const triggerUid = world.run("ScriptApp.getProjectTriggers()[0].getUniqueId()");
  if (scenario === "quiet_before_reservation") {
    const script = world.context.ScriptApp;
    const getTriggers = script.getProjectTriggers;
    script.getProjectTriggers = () => {
      const triggers = getTriggers();
      at(world, "2026-11-03T05:00:01Z");
      return triggers;
    };
  }
  const clock = `runWorker({triggerUid: ${JSON.stringify(triggerUid)}, authMode: ScriptApp.AuthMode.FULL})`;
  if (scenario === "quiet_hours") {
    world.run(clock);
    assert.equal(world.posts.length, 0, "the existing schedule follows quiet hours");
    at(world, "2026-11-02T15:05:00Z");
  }
  world.run(clock);
  world.run(clock);
  const posted = ["accepted", "unknown", "rate_limited", "quiet_hours"].includes(scenario);
  assert.equal(world.posts.length, posted ? 1 : 0);
  if (posted) {
    assert.equal(world.posts[0].url, channel === "slack" ? HOOKS.SLACK_WEBHOOK_URL : HOOKS.TEAMS_WEBHOOK_URL);
    assert.match(JSON.stringify(world.posts[0].body), /Fictional receipt scheduled-fixture/);
    assert.equal(rowsOf(world, sheetId, "RoutingAttempts")[0].event_type, "scheduled_fictional");
    assert.throws(() => change({...arm, expected: expectedRevision + 1}), /already used/);
  }
  const expected = {accepted: "accepted", unknown: "needs_confirmation", off: "superseded",
    expired: "expired", expires_during_final_check: "cancelled", rate_limited: "exhausted", quiet_hours: "accepted",
    quiet_before_reservation: "armed", quiet_during_final_check: "cancelled"};
  assert.equal(world.run("routingStatus().scheduled_test.state"), expected[scenario]);
}
console.log("Passed pinned one-shot Slack and Teams fixtures with quiet hours, Off, expiry and no retries.");

{
  const owner = "UOWNER001";
  const bot = "UBOT00001";
  const workspace = "TTEST0001";
  const conversation = "CTEST0001";
  const privateChannel = {id: conversation, is_private: true, is_archived: false, is_shared: false,
    is_ext_shared: false, is_org_shared: false, context_team_id: workspace, shared_team_ids: [workspace]};
  let auth = {team_id: workspace, user_id: bot, bot_id: "BBOT00001"};
  let channel = privateChannel;
  let members = [owner, bot];
  let cursor = "";
  let apiDenied = false;
  let verifyCount = 0;
  let changeAtReservation = false;
  let onMembership = () => {};
  const replyParents = [];
  const threadReplies = new Map();
  const answers = [];
  const {world, sheetId, first, change, policy} = fencedFixture({
    props: {SLACK_BOT_TOKEN: "xoxb-fictional"},
    slackApi(method, params) {
      if (method === "auth.test") return {body: {ok: true, ...auth}};
      assert.equal(params.channel, conversation);
      if (method === "conversations.info") return apiDenied
        ? {body: {ok: false, error: "missing_scope"}}
        : {body: {ok: true, channel}};
      if (method === "conversations.history") return {body: {ok: true, messages: replyParents}};
      if (method === "conversations.replies") {
        return {body: {ok: true, messages: threadReplies.get(params.ts) || []}};
      }
      if (method === "chat.postMessage") {
        answers.push(params);
        return {body: {ok: true}};
      }
      assert.equal(method, "conversations.members");
      verifyCount++;
      onMembership();
      const returned = changeAtReservation && verifyCount === 2 ? [...members, "UOTHER001"] : members;
      return {body: {ok: true, members: returned, response_metadata: {next_cursor: cursor}}};
    }
  });
  const exact = {...first, approved: [owner], recipients: [owner], membershipUntil: "2026-11-03T00:00:00Z",
    selection: {...first.selection, workspace, conversation}};
  const qualify = {expected: 2, audience: "owner", group: exact, reference: "owner-channel-test"};
  change({...qualify, action: "test"});
  change({...qualify, action: "observe", observation: "owner-channel-observed"});
  policy.audiences.owner = exact;
  change({action: "apply", expected: 2, reference: "owner-channel-selected", policy});
  change({action: "enable_chat_controls", expected: 3, reference: "chat-controls"});
  change({action: "register_approved_route", expected: 4, reference: "owner-channel-registered", audience: "owner", group: exact});
  world.posts.length = 0;
  at(world, "2026-11-03T15:05:00Z");
  const enableLive = {action: "enable_slack_membership", expected: 5, audience: "owner", reference: "live-membership"};
  assert.equal(world.run("routingStatus().scopes.owner.selection"), "held");
  assert.equal(world.slackCalls.length, 0);

  apiDenied = true;
  assert.throws(() => change(enableLive), /could not verify/);
  apiDenied = false;
  members = [owner, bot, "UOTHER001"];
  assert.throws(() => change(enableLive), /could not verify/);
  members = [owner];
  cursor = "incomplete";
  assert.throws(() => change(enableLive), /could not verify/);
  cursor = "";
  const old = JSON.parse(rowsOf(world, sheetId, "RoutingPolicy").at(-1).policy);
  assert.equal(change(enableLive).state, "slack_membership_enabled");
  assert.equal(change({...enableLive, expected: 6}).state, "slack_membership_verified");
  assert.equal(world.posts.length, 0, "enabling performs only read-only Slack requests");
  let current = JSON.parse(rowsOf(world, sheetId, "RoutingPolicy").at(-1).policy);
  assert.equal(current.audiences.owner.route, old.audiences.owner.route);
  assert.equal(current.audiences.owner.since, old.audiences.owner.since);
  assert.equal(current.audiences.owner.bindingRevision, old.audiences.owner.bindingRevision);
  assert.equal(current.connections.owner.slack.slackMembership, bot);
  assert.equal(world.run("routingStatus().scopes.owner.verification"), "slack_membership_verified");
  assert.ok(world.slackCalls.every(call => call.auth === "Bearer xoxb-fictional"));
  assert.throws(() => change({action: "apply", expected: 6, reference: "unapproved-pin",
    policy: {...policy, audiences: {owner: {...exact, slackMembership: "UOTHER001"}}}}), /Unexpected routing/);
  change({action: "apply", expected: 6, reference: "retain-live-membership", policy});
  current = JSON.parse(rowsOf(world, sheetId, "RoutingPolicy").at(-1).policy);
  assert.equal(current.audiences.owner.slackMembership, bot, "an edit retains the exact checked binding");

  for (const badChannel of [{is_private: false}, {is_archived: true}, {is_shared: true},
    {is_ext_shared: true}, {is_pending_ext_shared: true}, {pending_connected_team_ids: ["TOTHER001"]},
    {id: "COTHER001"}, {context_team_id: "TOTHER001"}]) {
    channel = {...privateChannel, ...badChannel};
    assert.equal(world.run("routingStatus().scopes.owner.selection"), "held");
  }
  channel = privateChannel;
  auth = {...auth, user_id: "UOTHER001"};
  assert.equal(world.run("routingStatus().scopes.owner.selection"), "held");
  auth = {...auth, user_id: bot, team_id: "TOTHER001"};
  assert.equal(world.run("routingStatus().scopes.owner.selection"), "held");
  auth = {...auth, team_id: workspace};
  members = [bot];
  assert.equal(world.run("routingStatus().scopes.owner.selection"), "held");
  members = [owner, bot];

  const add = (threadId, time) => addMessage(world,
    {threadId, date: Date.parse(time), body: "[pine] Fictional request. [ask]"});
  add("ac01abcd", "2026-11-03T15:06:00Z");
  at(world, "2026-11-03T15:10:00Z");
  apiDenied = true;
  assert.equal(world.run("runWorker().result"), "ok");
  assert.equal(world.posts.length, 0);
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts").length, 0);
  assert.ok(rowsOf(world, sheetId, "RoutingHolds").at(-1).holds.includes("slack_membership_unconfirmed"));
  assert.equal(rowsOf(world, sheetId, "ToDo").length, 1, "Gmail processing continues when Slack cannot be verified");
  apiDenied = false;
  verifyCount = 0;
  changeAtReservation = true;
  world.run("runWorker()");
  assert.equal(world.posts.length, 0, "a membership change at dispatch prevents the webhook call");
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts").at(-1).state, "retryable");
  changeAtReservation = false;
  apiDenied = true;
  at(world, "2026-11-03T15:11:00Z");
  world.run("runWorker()");
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts").at(-1).state, "retryable",
    "a Slack lookup outage does not cancel a safely unposted attempt");
  apiDenied = false;
  add("ac02abcd", "2026-11-03T15:11:00Z");
  at(world, "2026-11-03T16:05:00Z");
  world.run("runWorker()");
  world.run("runWorker()");
  assert.equal(world.posts.length, 3, "one recovered notice, one new notice and one digest after the former expiry");
  assert.ok(world.posts.every(post => post.url === HOOKS.SLACK_WEBHOOK_URL));

  const queue = (connection, revision) => {
    const fields = ["select_route", "owner", String(revision), JSON.stringify({connection})];
    const id = crypto.createHash("sha256").update(JSON.stringify(fields)).digest("hex");
    tab(world, sheetId, "RoutingCommands").push([id, ...fields, "queued", ""]);
  };
  queue(null, 7);
  world.run("runWorker()");
  assert.equal(world.run("routingStatus().scopes.owner.selection"), "off");
  queue("slack", 8);
  world.run("runWorker()");
  assert.equal(world.run("routingStatus().scopes.owner.verification"), "slack_membership_verified");
  assert.equal(world.posts.length, 3);
  world.run("installTrigger()");
  change({action: "arm_scheduled_test", expected: 9, audience: "owner", channel: "slack",
    reference: "live-membership-clock", expires: "2026-11-03T17:00:00Z"});
  const trigger = world.run("ScriptApp.getProjectTriggers()[0].getUniqueId()");
  const clock = `runWorker({triggerUid: ${JSON.stringify(trigger)}, authMode: ScriptApp.AuthMode.FULL})`;
  world.run(clock);
  world.run(clock);
  assert.equal(world.posts.length, 4);
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts").at(-1).event_type, "scheduled_fictional");

  const hook = world.props.SLACK_WEBHOOK_URL;
  add("ac03abcd", "2026-11-03T16:11:00Z");
  at(world, "2026-11-03T16:12:00Z");
  verifyCount = 0;
  onMembership = () => {
    if (verifyCount === 2) world.props.SLACK_WEBHOOK_URL = world.props.SECOND_SLACK_URL;
  };
  world.run("runWorker()");
  assert.equal(world.posts.length, 4, "a changed webhook during membership verification receives nothing");
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts").at(-1).state, "cancelled");
  world.props.SLACK_WEBHOOK_URL = hook;

  add("ac04abcd", "2026-11-04T04:50:00Z");
  at(world, "2026-11-04T04:59:59Z");
  verifyCount = 0;
  onMembership = () => {
    if (verifyCount === 2) at(world, "2026-11-04T05:00:01Z");
  };
  world.run("runWorker()");
  assert.equal(world.posts.length, 4, "the final check respects the quiet-hour boundary");
  assert.equal(rowsOf(world, sheetId, "RoutingAttempts").at(-1).state, "retryable");
  onMembership = () => {};
  at(world, "2026-11-04T15:05:00Z");
  world.run("runWorker()");
  assert.equal(world.posts.length, 5, "the safely unposted notice can go out after quiet hours");

  change({action: "arm_scheduled_test", expected: 10, audience: "owner", channel: "slack",
    reference: "live-membership-changed-webhook", expires: "2026-11-04T17:00:00Z"});
  verifyCount = 0;
  onMembership = () => {
    if (verifyCount === 3) world.props.SLACK_WEBHOOK_URL = world.props.SECOND_SLACK_URL;
  };
  world.run(clock);
  assert.equal(world.posts.length, 5, "the one-shot test cannot post to a webhook unpinned during the final read");
  assert.equal(world.run("routingStatus().scheduled_test.state"), "cancelled");

  onMembership = () => {};
  world.props.SLACK_WEBHOOK_URL = hook;
  world.props.SLACK_FENCED_REPLIES_CHANNEL = conversation;
  const webhookBot = "BHOOK0001";
  world.props.SLACK_FENCED_REPLIES_WEBHOOK_BOT = webhookBot;
  at(world, "2026-11-04T15:12:00Z");
  world.run(clock);
  const issued = rowsOf(world, sheetId, "RoutingAttempts").find(row =>
    row.state === "accepted" && row.event_type === "action_needed" &&
    row.request_id === rowsOf(world, sheetId, "ToDo").find(row => row.thread_id === "ac04abcd").request_id);
  const original = world.posts.find(post => post.body.text?.includes("Receipt " + issued.attempt_id.slice(0, 16)));
  assert.ok(original, "the notice carries its accepted delivery receipt");
  const ts = (Date.parse(issued.reserved_at) / 1000).toFixed(6);
  const replyTs = (Date.parse("2026-11-04T15:13:00Z") / 1000).toFixed(6);
  const parent = {ts, bot_id: webhookBot, text: original.body.text, reply_count: 1, latest_reply: replyTs};
  replyParents.push({...parent, bot_id: auth.bot_id});
  threadReplies.set(ts, [{ts: replyTs, user: owner, text: "No reply needed"}]);
  at(world, "2026-11-04T15:14:00Z");
  world.run(clock);
  assert.equal(answers.length, 0, "the acknowledgement bot alone cannot authorize closure");
  replyParents.splice(0, 1, parent);
  threadReplies.set(ts, [{ts: replyTs, user: "UOTHER001", text: "No reply needed"}]);
  world.run(clock);
  assert.equal(answers.length, 0, "another user cannot authorize closure");
  threadReplies.set(ts, [{ts: replyTs, user: owner, text: "No reply needed"}]);
  world.run(clock);
  const saved = rowsOf(world, sheetId, "ToDo").find(row => row.request_id === issued.request_id);
  assert.equal(saved.state, "no_reply_needed");
  assert.equal(saved.last_evidence_id, "slack:" + replyTs);
  assert.deepEqual(answers, [{channel: conversation, thread_ts: ts, text: "Marked as no reply needed."}]);
  world.run(clock);
  assert.equal(answers.length, 1, "the next scheduled run does not post or close twice");
  assert.equal(rowsOf(world, sheetId, "RunLog").at(-1).result, "ok");

  at(world, "2026-11-04T16:02:00Z");
  world.run(clock);
  world.run(clock);
  const todayDigests = rowsOf(world, sheetId, "RoutingAttempts").filter(row =>
    row.event_type === "digest" && row.state === "accepted" && row.reserved_at.startsWith("2026-11-04"));
  assert.equal(todayDigests.length, 1, "reply polling preserves the normal one-per-day digest");
  const [digestAttempt] = todayDigests;
  const digestPost = world.posts.find(post => post.body.text?.includes("Receipt " + digestAttempt.attempt_id.slice(0, 16)));
  const digestTs = (Date.parse(digestAttempt.reserved_at) / 1000).toFixed(6);
  const digestReplyTs = (Date.parse("2026-11-04T16:03:00Z") / 1000).toFixed(6);
  const ids = [...digestPost.body.text.matchAll(/request ([a-f0-9]{24})/g)].map(match => match[1]);
  assert.ok(ids.length > 1);
  const digestParent = {ts: digestTs, bot_id: webhookBot, text: digestPost.body.text,
    reply_count: 1, latest_reply: digestReplyTs};
  replyParents.push(digestParent);
  threadReplies.set(digestTs, [{ts: digestReplyTs, user: owner, text: "No reply needed"}]);
  at(world, "2026-11-04T16:04:00Z");
  world.run(clock);
  assert.match(answers.at(-1).text, /Which item/);
  assert.ok(ids.every(id => rowsOf(world, sheetId, "ToDo").find(row => row.request_id === id).state === "open"));
  digestParent.latest_reply = (Number(digestReplyTs) + 60).toFixed(6);
  threadReplies.set(digestTs, [{ts: digestParent.latest_reply, user: owner, text: "No reply needed for " + ids[0]}]);
  at(world, "2026-11-04T16:05:00Z");
  world.run(clock);
  assert.equal(rowsOf(world, sheetId, "ToDo").find(row => row.request_id === ids[0]).state, "no_reply_needed");
  assert.ok(ids.slice(1).every(id => rowsOf(world, sheetId, "ToDo").find(row => row.request_id === id).state === "open"));
  assert.equal(answers.at(-1).thread_ts, digestTs);

  const priorId = ids[1];
  const anotherId = ids[2] || "ffffffffffffffffffffffff";
  const previousBinding = "e".repeat(64);
  const previousBot = "BPREV0001";
  const previousReceipt = "8933aaddee445566";
  const priorAt = Date.parse("2026-11-04T16:06:00Z");
  const priorTs = (priorAt / 1000).toFixed(6);
  const priorReplyTs = (priorAt / 1000 + 120).toFixed(6);
  const cutoverAt = priorAt + 60000;
  const group = JSON.parse(rowsOf(world, sheetId, "RoutingPolicy").at(-1).policy).audiences.owner;
  world.props.SLACK_FENCED_REPLIES_PREVIOUS = JSON.stringify({audience: "owner", channel: conversation,
    currentBinding: group.bindingRevision, route: "prior-route", binding: previousBinding, botId: previousBot,
    cutover: cutoverAt});
  const history = [{ts: priorTs, bot_id: previousBot, text: "request " + priorId + " request " + anotherId +
    "\nReceipt " + previousReceipt, reply_count: 1, latest_reply: priorReplyTs}];
  replyParents.splice(0, replyParents.length, ...history);
  threadReplies.set(priorTs, [{ts: priorReplyTs, user: owner,
    text: "No reply required for [pine] Demo — awaiting a reply · request " + priorId}]);
  at(world, "2026-11-04T16:09:00Z");
  const receipt = {attempt_id: previousReceipt + "f".repeat(48), state: "accepted", audience: "owner",
    event_type: "digest", binding_revision: previousBinding, route_revision: "prior-route",
    reserved_at: new Date(priorAt - 1000).toISOString(), updated_at: new Date(priorAt + 100).toISOString()};
  const countBefore = answers.length;
  const runPrevious = row => world.run(`(() => {
    const env = loadEnvironment();
    const {policy} = routingPolicy(env.ids.sheetId);
    const group = policy.audiences.owner;
    const scope = {...routingScope(env, "owner", group, checkedRoutingTab(env.ids.sheetId, ROUTING_PROOFS)),
      namespace: "enrolled"};
    return fencedSlackReplies(env, [scope], policy, [${JSON.stringify(row)}],
      () => readTable(env.ids.sheetId, "ToDo"), Date.now());
  })()`);
  runPrevious({...receipt, route_revision: "unrelated-route"});
  assert.equal(answers.length, countBefore, "an unrelated previous route is ignored");
  runPrevious(receipt);
  assert.equal(rowsOf(world, sheetId, "ToDo").find(row => row.request_id === priorId).state, "no_reply_needed");
  assert.equal(answers.at(-1).thread_ts, priorTs);
  runPrevious(receipt);
  assert.equal(answers.length, countBefore + 1, "the prior binding has its own replay checkpoint");


}
console.log("Passed owner-only Slack membership enrollment, dispatch recheck, former expiry and one scheduled receipt.");
