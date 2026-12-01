// Configuration, text preparation and identifiers for the secretary worker.
// Mail content is untrusted data. Nothing in this file interprets it as instructions.

const WORKER_DEFAULTS = {
  intervalMinutes: 60,
  minConfidence: 0.8,
  excerptChars: 1000,
  maxMessagesPerRun: 20,
  overlapMinutes: 60,
  maxListPages: 5,
  maxAttempts: 3,
  runBudgetMs: 240000,
  folderName: "Claude Secretary",
  labelParent: "Case",
  reviewLabel: "Case/Review",
  excludedLabels: [],
  inboundAddresses: [],
  excludedAddresses: [],
  excludedThreadIds: [],
  maxTrackedThreads: 30,
  model: "gemini-decision-1"
};
const MINUTE_INTERVALS = [1, 5, 10, 15, 30];
const HOUR_INTERVALS = [1, 2, 4, 6, 8, 12];
const EMAIL_PATTERN = /^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$/;
// A correspondent is one address, or "@domain" for every address at exactly that domain (not its subdomains).
const DOMAIN_PATTERN = /^@[a-z0-9-]+(\.[a-z0-9-]+)+$/;
// Public mail domains are refused as whole-domain correspondents: they would sweep in unrelated people's mail.
const PUBLIC_MAIL_DOMAINS = ["gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.jp", "outlook.com", "hotmail.com",
  "live.com", "msn.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com", "gmx.com",
  "mail.com", "zoho.com", "yandex.com", "qq.com", "163.com", "naver.com", "docomo.ne.jp", "ezweb.ne.jp", "softbank.ne.jp"];

function parseWorkerConfig(raw, deferNotifications = false) {
  if (!raw) throw new WorkerError("config", "WORKER_CONFIG is not set.");
  let input;
  try {
    input = JSON.parse(raw);
  } catch (_error) {
    throw new WorkerError("config", "WORKER_CONFIG is not valid JSON.");
  }
  const config = Object.assign({}, WORKER_DEFAULTS, input);
  if (typeof config.account !== "string" || !EMAIL_PATTERN.test(config.account)) {
    throw new WorkerError("config", "account must be the mailbox address.");
  }
  config.correspondents = parseParties(config, "correspondents", true);
  // Intake addresses: the owner's own receiving addresses, such as a website's contact address. Incoming mail
  // sent to one of them is read whoever sent it.
  config.inboundAddresses = parseParties(config, "inboundAddresses", false);
  if (config.inboundAddresses.includes(config.account.toLowerCase())) {
    throw new WorkerError("config", "inboundAddresses must not include the mailbox address itself.");
  }
  // Excluded addresses: mail from or to one of them is skipped before anything is read or judged, even in a
  // tracked thread or from a registered correspondent. For mail that another mailbox handles.
  config.excludedAddresses = parseParties(config, "excludedAddresses", false);
  if (config.excludedAddresses.includes(config.account.toLowerCase())) {
    throw new WorkerError("config", "excludedAddresses must not include the mailbox address itself.");
  }
  if (!Array.isArray(config.excludedThreadIds) ||
      config.excludedThreadIds.some(id => typeof id !== "string" || !/^[a-f0-9]{6,32}$/.test(id))) {
    throw new WorkerError("config", "excludedThreadIds must be a list of exact Gmail thread IDs.");
  }
  config.excludedThreadIds = new Set(config.excludedThreadIds);
  config.startAfterMs = Date.parse(config.startAfter);
  if (!Number.isFinite(config.startAfterMs)) {
    throw new WorkerError("config", "startAfter must be an RFC 3339 time.");
  }
  if (!isAllowedInterval(config.intervalMinutes)) {
    throw new WorkerError("config", "intervalMinutes must be 1, 5, 10, 15, 30 or 60 times 1, 2, 4, 6, 8 or 12.");
  }
  if (!(config.minConfidence > 0 && config.minConfidence <= 1)) {
    throw new WorkerError("config", "minConfidence must be above 0 and at most 1.");
  }
  for (const key of ["excerptChars", "maxMessagesPerRun", "overlapMinutes", "maxListPages", "maxAttempts", "runBudgetMs",
    "maxTrackedThreads"]) {
    if (!Number.isInteger(config[key]) || config[key] < 1) {
      throw new WorkerError("config", key + " must be a positive integer.");
    }
  }
  if (config.runBudgetMs > 300000) throw new WorkerError("config", "runBudgetMs must leave time before the 6-minute limit.");
  if (typeof config.labelParent !== "string" || !config.labelParent || config.labelParent.includes("/")) {
    throw new WorkerError("config", "labelParent must be one top-level label name.");
  }
  if (!isCaseLabel(config, config.reviewLabel)) {
    throw new WorkerError("config", "reviewLabel must be under labelParent.");
  }
  if (!Array.isArray(config.excludedLabels) || config.excludedLabels.some(item => typeof item !== "string")) {
    throw new WorkerError("config", "excludedLabels must be a list of label names.");
  }
  config.notifications = deferNotifications ? input.notifications : parseNotifyConfig(input.notifications);
  parseAttachConfig(config, input);
  return config;
}

function isAllowedInterval(minutes) {
  return MINUTE_INTERVALS.includes(minutes) || (minutes % 60 === 0 && HOUR_INTERVALS.includes(minutes / 60));
}

function isCaseLabel(config, name) {
  return typeof name === "string" && name.startsWith(config.labelParent + "/") &&
    name.length > config.labelParent.length + 1;
}

class WorkerError extends Error {
  constructor(kind, message) {
    super(message);
    this.kind = kind;
  }
}

// Reproduces the common CLI's action ID: sha256(json.dumps([account, case, opening, slot]))[:24].
function requestId(account, caseId, openingId, slot) {
  const key = "[" + [account, caseId, openingId].map(pythonJsonString).join(", ") + ", " + slot + "]";
  return sha256Hex(key).slice(0, 24);
}

function pythonJsonString(value) {
  return JSON.stringify(value).replace(/[\u007f-￿]/g,
    char => "\\u" + char.charCodeAt(0).toString(16).padStart(4, "0"));
}

function sha256Hex(text) {
  const digest = Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, text, Utilities.Charset.UTF_8);
  return digest.map(byte => (byte & 255).toString(16).padStart(2, "0")).join("");
}

// Reproduces the common CLI's conversation link.
function threadLink(account, threadId) {
  return "https://mail.google.com/mail/u/?authuser=" + pythonQuote(account) + "#all/" + pythonQuote(threadId);
}

function pythonQuote(value) {
  return encodeURIComponent(value).replace(/[!'()*]/g,
    char => "%" + char.charCodeAt(0).toString(16).toUpperCase());
}

// Key-like strings are hidden after links and addresses, which are hidden whole, and before phone numbers, so the\n// digits of a bot token are not taken for a phone number and the rest left showing.
// Known formats: private key blocks, JSON web tokens, Telegram bot tokens and common provider prefixes.
const SECRET_PATTERNS = [
  /-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|$)/g,
  /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*/g,
  /\b\d{8,10}:[A-Za-z0-9_-]{30,}/g,
  /\b(sk|pk|rk)-[A-Za-z0-9_-]{16,}/g,
  /\b(sk|pk|rk)_(live|test)_[A-Za-z0-9]{12,}/g,
  /\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}/g,
  /\bglpat-[A-Za-z0-9_-]{16,}/g,
  /\bxox[abeprs]-[A-Za-z0-9-]{10,}/g,
  /\bAIza[A-Za-z0-9_-]{30,}/g,
  /\b(AKIA|ASIA)[A-Z0-9]{16}\b/g,
  /\bya29\.[A-Za-z0-9_-]{20,}/g,
  /\b(AC|SK)[0-9a-f]{32}\b/g
];
// The value after a credential label is hidden, whatever it looks like.
// Any other long run of letters and digits with no spaces, at least 24 characters, mixing letters and digits.
const SECRET_GENERIC = /(?<![A-Za-z0-9_\-+/=.])(?=[A-Za-z0-9_\-+/=.]*[0-9])(?=[A-Za-z0-9_\-+/=.]*[A-Za-z])[A-Za-z0-9_\-+/=.]{24,}/g;

function maskSecrets(text) {
  let masked = text;
  for (const pattern of SECRET_PATTERNS) masked = masked.replace(pattern, "[key]");
  const secretLabel = new RegExp(SECRET_LABEL_PATTERN, "gi");
  return masked.replace(secretLabel, (_match, label) => label + "[key]").replace(SECRET_GENERIC, "[key]");
}

function maskText(text) {
  const linksHidden = text
    .replace(/\bhttps?:\/\/\S+|\bwww\.\S+/gi, "[url]")
    .replace(/[^\s@<>()[\]]+@[^\s@<>()[\]]+\.[A-Za-z]{2,}/g, "[email]");
  return maskSecrets(linksHidden)
    .replace(/\+?\d[\d\s().-]{6,}\d/g, match => {
      const digits = match.replace(/\D/g, "").length;
      return digits >= 9 && digits <= 15 ? "[phone]" : match;
    });
}

// Drops quoted history so the excerpt holds the newly authored text only.
function stripQuoted(text) {
  const localizedHeader = new RegExp(LOCALIZED_QUOTE_HEADER_PATTERN);
  const kept = [];
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (/^On .+wrote:$/.test(trimmed) || /^-{2,}\s*Original Message\s*-{2,}$/i.test(trimmed) ||
        /^-{2,}\s*Forwarded message\s*-{2,}$/i.test(trimmed) ||
        localizedHeader.test(trimmed) || /^From: .+/.test(trimmed) && kept.length) {
      break;
    }
    if (!trimmed.startsWith(">")) kept.push(line);
  }
  return kept.join("\n");
}

function excerptFor(config, text) {
  return maskText(stripQuoted(text).replace(/\s+/g, " ").trim()).slice(0, config.excerptChars);
}

function authoredText(part) {
  const plain = findPart(part, "text/plain");
  if (plain) return decodeBody(plain.body.data);
  const html = findPart(part, "text/html");
  if (!html) return "";
  return decodeBody(html.body.data).replace(/<br\s*\/?>|<\/p>|<\/div>/gi, "\n")
    .replace(/<[^>]+>/g, " ").replace(/&nbsp;/g, " ").replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<").replace(/&gt;/g, ">");
}

function findPart(part, mimeType) {
  if (part.mimeType === mimeType && !part.filename && part.body && part.body.data) return part;
  for (const child of part.parts || []) {
    const found = findPart(child, mimeType);
    if (found) return found;
  }
  return null;
}

function decodeBody(data) {
  const bytes = typeof data === "string"
    ? Utilities.base64DecodeWebSafe(data.padEnd(Math.ceil(data.length / 4) * 4, "="))
    : data;
  return Utilities.newBlob(bytes).getDataAsString("UTF-8");
}

function header(message, name) {
  const found = ((message.payload && message.payload.headers) || [])
    .find(item => item.name.toLowerCase() === name.toLowerCase());
  return found ? found.value : "";
}

// Returns [{name, address}] from an address header.
function parseAddresses(value) {
  const results = [];
  for (const raw of value.split(/,(?=(?:[^"]*"[^"]*")*[^"]*$)/)) {
    const item = raw.trim();
    if (!item) continue;
    const angle = item.match(/^(.*)<([^<>]+)>$/);
    const address = (angle ? angle[2] : item).trim().toLowerCase();
    const name = angle ? angle[1].trim().replace(/^"|"$/g, "").trim() : "";
    results.push({name, address});
  }
  return results;
}

// A list of addresses or "@domain" entries. Public mail domains and the mailbox's own domain are refused as
// whole-domain entries, because they would take in unrelated people's mail.
function parseParties(config, key, required) {
  const list = config[key] === undefined ? [] : config[key];
  const message = key + " must list " + (required ? "at least one" : "only") + " address or @domain entries.";
  if (!Array.isArray(list) || (required && !list.length) || list.some(item => typeof item !== "string")) {
    throw new WorkerError("config", message);
  }
  const parsed = list.map(item => item.trim().toLowerCase());
  for (const item of parsed) {
    const problem = partyProblem(config, item);
    if (problem === "domain") {
      throw new WorkerError("config", key + " must not name a public mail domain or the mailbox's own domain.");
    }
    if (problem) throw new WorkerError("config", message);
  }
  return parsed;
}

// "" for a usable lower-case address or "@domain" entry; "domain" for a public or own domain; "format" otherwise.
function partyProblem(config, item) {
  if (DOMAIN_PATTERN.test(item)) {
    return PUBLIC_MAIL_DOMAINS.includes(item.slice(1)) || item.slice(1) === domainOf(config.account.toLowerCase()) ?
      "domain" : "";
  }
  return !EMAIL_PATTERN.test(item) || item.startsWith("@") ? "format" : "";
}

function matchesParty(entries, address) {
  const value = String(address || "").toLowerCase();
  return Boolean(value) && (entries.includes(value) || entries.includes("@" + domainOf(value)));
}

// True when the address is a registered correspondent, by exact address or by a registered "@domain".
function isCorrespondent(config, address) {
  return matchesParty(config.correspondents, address);
}

// True when any of the addresses is one of the owner's intake addresses.
function isInbound(config, addresses) {
  return addresses.some(address => matchesParty(config.inboundAddresses, address));
}

// True when any of the addresses is excluded.
function isExcludedParty(config, addresses) {
  return addresses.some(address => matchesParty(config.excludedAddresses, address));
}

function domainOf(address) {
  const at = address.lastIndexOf("@");
  return at < 0 ? "" : address.slice(at + 1);
}
