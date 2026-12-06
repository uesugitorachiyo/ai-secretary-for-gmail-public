// Selectable notification delivery. Every mutating entry point runs under the worker's script lock.
const ROUTING_MARKER = "notification_writer";
const ROUTING_FENCED = "worker_v2";
const ROUTING_STICKY = "ROUTING_ENROLLED";
const ROUTING_POLICY = "RoutingPolicy";
const ROUTING_ATTEMPTS = "RoutingAttempts";
const ROUTING_PROOFS = "RoutingProofs";
const ROUTING_COMMANDS = "RoutingCommands";
const ROUTING_HOLDS = "RoutingHolds";
const ROUTING_TABS = {
  [ROUTING_POLICY]: ["revision", "activated_at", "cutoff", "audit", "policy"],
  [ROUTING_ATTEMPTS]: ["attempt_id", "occurrence", "audience", "event_type", "request_id", "route_revision",
    "binding_revision", "state", "http_status", "reserved_at", "updated_at", "sequence", "retry_after"],
  [ROUTING_PROOFS]: ["proof", "audience", "binding_revision", "state", "reference", "http_status", "updated_at"],
  [ROUTING_COMMANDS]: ["command_id", "action", "request_id", "expected", "payload", "state", "updated_at"],
  [ROUTING_HOLDS]: ["checked_at", "holds"]
};
const ROUTING_FIELDS = ["subject", "counterpart", "snippet", "age", "due"];
const ROUTING_CHANNELS = ["slack", "teams", "zoom"];
const SCHEDULED_ROUTING_CHANNELS = ["slack", "teams"];

function routingObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function routingId(value) {
  return typeof value === "string" && /^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$/.test(value);
}

function routingOwn(object, key) {
  return Object.prototype.hasOwnProperty.call(object, key) ? object[key] : undefined;
}

function routingMode(sheetId) {
  const rows = readTable(sheetId, "Control").filter(row => row.key === ROUTING_MARKER);
  if (!rows.length) {
    const sticky = PropertiesService.getScriptProperties().getProperty(ROUTING_STICKY);
    const present = Sheets.Spreadsheets.get(sheetId).sheets.map(item => item.properties.title);
    return sticky !== null || present.some(name => routingOwn(ROUTING_TABS, name)) ? "invalid" : "legacy";
  }
  if (rows.length !== 1 || rows[0].value !== ROUTING_FENCED) return "invalid";
  return "fenced";
}

function checkedRoutingTab(sheetId, name) {
  const headers = ROUTING_TABS[name];
  const row = readRows(sheetId, name + "!A1:" + columnName(headers.length) + "1")[0] || [];
  if (row.length !== headers.length || headers.some((title, i) => row[i] !== title)) {
    throw new WorkerError("notify", "Unexpected routing table header.");
  }
  return readTable(sheetId, name);
}

function routingPolicy(sheetId) {
  const history = checkedRoutingTab(sheetId, ROUTING_POLICY);
  if (!history.length) throw new WorkerError("notify", "Routing enrollment is incomplete.");
  const current = history[history.length - 1];
  const first = history[0];
  if (history.some((row, i) => row.revision !== String(i + 1) || row.cutoff !== first.cutoff ||
      !Number.isFinite(Date.parse(row.activated_at))) || first.cutoff !== first.activated_at) {
    throw new WorkerError("notify", "Routing revision history is invalid.");
  }
  const policy = JSON.parse(current.policy);
  if (!routingObject(policy) || !routingObject(policy.audiences) || !routingObject(policy.legacy) ||
      !routingObject(policy.cases) || policy.timezone !== Session.getScriptTimeZone()) {
    throw new WorkerError("notify", "Routing policy is invalid or the scheduling timezone changed.");
  }
  if (policy.reminders !== undefined && !validReminderControls(policy.reminders)) {
    throw new WorkerError("notify", "Reminder controls are invalid.");
  }
  if (policy.connections !== undefined && (!routingObject(policy.connections) ||
      !Object.entries(policy.connections).every(([audience, connections]) => routingId(audience) &&
        routingObject(connections) && Object.entries(connections).every(([id, group]) =>
          routingId(id) && routingObject(group) && routingObject(group.selection) &&
          group.selection.connection === id && ["slack", "teams"].includes(group.selection.channel))))) {
    throw new WorkerError("notify", "Registered routes are invalid.");
  }
  if (policy.scheduledTest !== undefined && !validScheduledRoutingTest(policy.scheduledTest)) {
    throw new WorkerError("notify", "The scheduled fictional test is invalid.");
  }
  return {revision: Number(current.revision), cutoff: first.cutoff, policy};
}

function validScheduledRoutingTest(test) {
  return routingObject(test) && [test.audience, test.reference, test.route].every(routingId) &&
    SCHEDULED_ROUTING_CHANNELS.includes(test.channel ?? "teams") &&
    /^[a-f0-9]{64}$/.test(test.bindingRevision) && typeof test.triggerUid === "string" &&
    /^\d{1,30}$/.test(test.triggerUid) && Number.isSafeInteger(test.revision) && test.revision > 0 &&
    typeof test.expires === "string" && Number.isFinite(Date.parse(test.expires));
}

function routingClockTriggers() {
  return ScriptApp.getProjectTriggers().filter(trigger =>
    trigger.getHandlerFunction() === RUN_HANDLER && trigger.getEventType() === ScriptApp.EventType.CLOCK);
}

function scheduledRoutingOccurrence(test) {
  return sha256Hex(JSON.stringify([test.audience, "scheduled_fictional", test.reference]));
}

function runScheduledRoutingTest(env, current, attempts, proofs, now, event) {
  const test = current.policy.scheduledTest;
  if (!test || test.revision !== current.revision || !(Date.parse(test.expires) > now.getTime()) ||
      String(event?.triggerUid) !== test.triggerUid || event.authMode !== ScriptApp.AuthMode.FULL ||
      !routingClockTriggers().some(trigger => trigger.getUniqueId() === test.triggerUid)) return null;
  const group = routingOwn(current.policy.audiences, test.audience);
  const scope = routingScope(env, test.audience, group, proofs, false, now);
  const channel = test.channel ?? "teams";
  if (scope?.binding?.channel !== channel || scope.route !== test.route ||
      scope.binding.revision !== test.bindingRevision) return null;
  const occurrence = scheduledRoutingOccurrence(test);
  if (attempts.has(occurrence)) return null;
  const validThrough = Math.min(Date.parse(test.expires), scope.membershipUntil);
  const reservationTime = workerNow();
  if (!(validThrough > reservationTime.getTime()) ||
      inQuietHours(localHour(reservationTime, current.policy.timezone), env.config.notifications)) return null;
  const sheetId = env.ids.sheetId;
  const stamp = reservationTime.toISOString();
  const attempt = {attempt_id: sha256Hex(JSON.stringify([occurrence, 1])), occurrence, sequence: "1",
    audience: test.audience, event_type: "scheduled_fictional", request_id: "", route_revision: scope.route,
    binding_revision: test.bindingRevision, state: "in_flight", http_status: "", reserved_at: stamp, updated_at: stamp};
  const outcome = persistRoutingAttempt(sheetId, attempt, () => {
    const fresh = loadEnvironment();
    if (fresh.notifyError || !fresh.config.notifications.enabled || fresh.ids.sheetId !== sheetId ||
        routingMode(sheetId) !== "fenced" || !isEnabled(sheetId) ||
        fresh.config.account !== env.config.account) return {state: "cancelled", httpStatus: ""};
    const finalScope = routingScope(fresh, test.audience, group, proofs, false, workerNow());
    const finalTime = workerNow();
    if (finalScope?.binding?.channel !== channel || finalScope.binding.revision !== test.bindingRevision ||
        !(Math.min(validThrough, finalScope.membershipUntil) > finalTime.getTime()) ||
        inQuietHours(localHour(finalTime, current.policy.timezone), fresh.config.notifications)) {
      return {state: "cancelled", httpStatus: ""};
    }
    const result = postNotice({channel}, {type: "fictional_test", reference: test.reference},
      occurrence, finalScope.binding.url, fresh.config.notifications, finalScope.binding.token, true);
    return result.state === "retryable" ? {...result, state: "exhausted"} : result;
  });
  return {state: outcome.state, url: scope.binding.url};
}

function validReminderControls(controls) {
  const valid = entry => routingObject(entry) && typeof entry.paused === "boolean" &&
    typeof entry.changed_at === "string" && Number.isFinite(Date.parse(entry.changed_at));
  return routingObject(controls) && (controls.global === null || valid(controls.global)) &&
    routingObject(controls.cases) && Object.entries(controls.cases).every(([id, entry]) => routingId(id) && valid(entry));
}

function reminderControl(policy, caseId = "") {
  const controls = policy.reminders;
  return caseId ? controls && routingOwn(controls.cases, caseId) : controls?.global;
}

function reminderResumeTime(policy, caseId = "") {
  const entry = reminderControl(policy, caseId);
  return entry && !entry.paused ? Date.parse(entry.changed_at) : 0;
}

function digestPassedWhenResumed(date, since, timeZone, hour) {
  if (!since) return false;
  const resumed = new Date(since);
  return date === Utilities.formatDate(resumed, timeZone, "yyyy-MM-dd") && localHour(resumed, timeZone) >= hour;
}

function routingMembership(group) {
  if (!routingObject(group) || !Array.isArray(group.approved) || !group.approved.length ||
      !Array.isArray(group.recipients) || !group.recipients.length ||
      !group.approved.every(routingId) || !group.recipients.every(id => group.approved.includes(id))) return null;
  return [...new Set(group.recipients)].sort();
}

function routingBinding(env, binding, legacy = false) {
  if (!routingObject(binding) || ![binding.connection, binding.workspace, binding.conversation, binding.version].every(routingId) ||
      !(legacy ? ROUTING_CHANNELS.concat("google_chat") : ROUTING_CHANNELS).includes(binding.channel) ||
      typeof binding.urlProperty !== "string" || !/^[A-Z][A-Z0-9_]{0,60}$/.test(binding.urlProperty) ||
      RESERVED_PROPERTIES.includes(binding.urlProperty)) return null;
  try {
    const url = checkedWebhookUrl(binding.channel, env.props.getProperty(binding.urlProperty));
    let token = "";
    if (binding.channel === "zoom") {
      if (typeof binding.tokenProperty !== "string" || binding.tokenProperty === binding.urlProperty ||
          !/^ZOOM_(?:[A-Z0-9_]+_)?TOKEN$/.test(binding.tokenProperty) ||
          binding.tokenProperty === env.config.notifications.replies?.tokenProperty ||
          RESERVED_PROPERTIES.includes(binding.tokenProperty)) return null;
      token = env.props.getProperty(binding.tokenProperty);
      if (typeof token !== "string" || /^xox/i.test(token) || !/^[A-Za-z0-9._~+\/-]{10,256}={0,2}$/.test(token)) return null;
    }
    const revision = sha256Hex(JSON.stringify([binding.connection, binding.channel, binding.workspace,
      binding.conversation, binding.version, url, token]));
    return {revision, url, token, channel: binding.channel};
  } catch (_error) {
    return null;
  }
}

function routingProof(audience, recipients, binding) {
  return sha256Hex(JSON.stringify([audience, recipients, binding.revision]));
}

function observedRoutingScope(env, id, group, proofs, legacy) {
  const recipients = routingMembership(group);
  if (!recipients || !routingId(id) || !routingId(group.route) || !Number.isFinite(Date.parse(group.since))) return null;
  if (group.selection === null) return {off: true};
  const binding = routingBinding(env, group.selection, legacy);
  if (!binding || binding.revision !== group.bindingRevision || !routingId(group.membershipEvidence)) return null;
  const proof = routingProof(id, recipients, binding);
  const records = proofs.filter(row => row.proof === proof);
  const observed = records[records.length - 1];
  if (!observed || observed.state !== "observed" || observed.audience !== id ||
      observed.binding_revision !== binding.revision) return null;
  return {id, binding, route: group.route, since: group.since};
}

function validSlackMembershipBinding(group) {
  const selection = group.selection;
  const recipients = routingMembership(group);
  return selection?.channel === "slack" && /^T[A-Z0-9]{6,20}$/.test(selection.workspace) &&
    /^[CG][A-Z0-9]{6,20}$/.test(selection.conversation) && recipients?.length === 1 &&
    group.approved.length === 1 && group.recipients.length === 1 && /^[UW][A-Z0-9]{6,20}$/.test(recipients[0]);
}

function verifiedSlackMembership(env, group) {
  if (!validSlackMembershipBinding(group)) return null;
  const raw = env.props.getProperty("SLACK_BOT_TOKEN");
  if (typeof raw !== "string" || !/^xoxb-[A-Za-z0-9-]+$/.test(raw.trim())) return null;
  const token = raw.trim();
  const {workspace, conversation} = group.selection;
  const [recipient] = group.recipients;
  try {
    const auth = slackCall(token, "auth.test", {});
    if (auth.team_id !== workspace || !/^B[A-Z0-9]{6,20}$/.test(auth.bot_id) ||
        !/^[UW][A-Z0-9]{6,20}$/.test(auth.user_id) || auth.user_id === recipient ||
        (group.slackMembership !== undefined && group.slackMembership !== auth.user_id)) return null;
    const {channel} = slackCall(token, "conversations.info", {channel: conversation});
    const noPending = value => value === undefined || (Array.isArray(value) && value.length === 0);
    if (!channel || channel.id !== conversation || channel.is_private !== true || channel.is_archived !== false ||
        channel.is_shared !== false ||
        ["is_ext_shared", "is_org_shared", "is_pending_ext_shared"].some(key =>
          channel[key] !== undefined && channel[key] !== false) ||
        !noPending(channel.pending_shared) || !noPending(channel.pending_connected_team_ids) ||
        (channel.context_team_id !== undefined && channel.context_team_id !== workspace) ||
        (channel.shared_team_ids !== undefined && (!Array.isArray(channel.shared_team_ids) ||
          channel.shared_team_ids.some(team => team !== workspace)))) return null;
    const {members, response_metadata: meta} = slackCall(token, "conversations.members", {channel: conversation, limit: 100});
    // This route admits one person and the pinned bot only. An incomplete result cannot establish this.
    if (!Array.isArray(members) || new Set(members).size !== members.length ||
        (meta != null && !routingObject(meta)) || (meta?.next_cursor != null && meta.next_cursor !== "") ||
        !members.includes(recipient) || members.some(member => member !== recipient && member !== auth.user_id)) return null;
    return auth.user_id;
  } catch (_error) {
    return null;
  }
}

function routingScope(env, id, group, proofs, legacy = false, now = workerNow(), verifyLive = true) {
  let scope = observedRoutingScope(env, id, group, proofs, legacy);
  if (!scope || scope.off) return scope;
  if (group.slackMembership !== undefined) {
    if (legacy || !validSlackMembershipBinding(group) || !/^[UW][A-Z0-9]{6,20}$/.test(group.slackMembership)) return null;
    if (verifyLive) {
      if (!verifiedSlackMembership(env, group)) return null;
      // The webhook can change while Slack's read calls are in progress.
      scope = observedRoutingScope(env, id, group, proofs, legacy);
      if (!scope || scope.off) return null;
    }
    return {...scope, membershipUntil: Infinity};
  }
  const membershipUntil = Date.parse(group.membershipUntil);
  return membershipUntil > now.getTime() ? {...scope, membershipUntil} : null;
}

function routingCases(todo, registered, policy, namespace, id) {
  return todo.flatMap(row => {
    if (!registered.has(row.case)) return [];
    const rule = routingOwn(policy.cases, row.case);
    if (!routingObject(rule) || rule.mode !== namespace || !routingObject(rule.grants)) return [];
    const competing = Object.keys(rule.grants).some(key =>
      routingOwn(namespace === "enrolled" ? policy.legacy : policy.audiences, key) !== undefined);
    if (competing) return [];
    const fields = routingOwn(rule.grants, id);
    if (!Array.isArray(fields) || fields.some(field => !ROUTING_FIELDS.includes(field))) return [];
    const allows = name => fields.includes(name);
    return [{...row, subject: allows("subject") ? row.subject : "",
      counterpart: allows("counterpart") ? row.counterpart : "", counterpart_address: "",
      snippet: allows("snippet") ? row.snippet : "", due_date: allows("due") ? row.due_date : "",
      thread_link: "", routing_fenced: true, routing_source_due: row.due_date, routing_hide_age: !allows("age"), routing_hide_date: !allows("age")}];
  });
}

function routingOccurrence(id, event) {
  return sha256Hex(JSON.stringify([id, event.event_id, event.content_version]));
}

function sourceEventTime(row, state, dueChanges) {
  if (!row) return NaN;
  const evidence = String(row.last_evidence_id || "").replace(/^card:/, "");
  const sourceTime = state.get(evidence);
  const original = Number.isFinite(sourceTime) ? sourceTime
    : row.last_evidence_id && row.last_evidence_id === row.opening_message_id ? Date.parse(row.opened_at) : NaN;
  const due = dueChanges.get(row.request_id);
  // Only an explicitly applied due-date revision contributes a new action time.
  return due?.value === row.due_date && row.state === "open" && Number.isFinite(original) ? Math.max(original, due.at) : original;
}

function slackDigestWithCalendarEnds(scope, event, meetingEnds, now) {
  if (event.type !== "digest" || scope.namespace !== "enrolled" || scope.binding.channel !== "slack" || !meetingEnds.size) {
    return event;
  }
  const upcoming = row => (meetingEnds.get(row.request_id) ?? Infinity) > now.getTime();
  return {...event, owed: event.owed.filter(upcoming), awaited: event.awaited.filter(upcoming), review: event.review.filter(upcoming)};
}

function routeCandidates(todo, registered, policy, scopes, now, cfg, meetingEnds = new Map()) {
  return scopes.map(scope => {
    const rows = routingCases(todo, registered, policy, scope.namespace, scope.id);
    const events = buildEvents(rows, now, cfg, policy.timezone)
      .map(event => slackDigestWithCalendarEnds(scope, event, meetingEnds, now)).filter(event => {
      if (event.type !== "digest") return true;
      for (const name of ["owed", "awaited", "review"]) {
        event[name] = event[name].filter(row => !digestPassedWhenResumed(event.date,
          reminderResumeTime(policy, row.case), policy.timezone, cfg.digestHour));
      }
      return event.owed.length + event.awaited.length + event.review.length > 0;
    });
    return {scope, events};
  });
}

function recoverRoutingAttempts(sheetId, attempts, now) {
  const stale = attempts.filter(row => row.state === "in_flight");
  for (const row of stale) Object.assign(row, {state: "needs_confirmation", updated_at: now});
  if (updateRows(sheetId, ROUTING_ATTEMPTS, stale, "attempt_id").length) {
    throw new WorkerError("notify", "Could not reconcile a routing reservation.");
  }
}

function checkedRoutingAttemptRows(sheetId) {
  const attempts = checkedRoutingTab(sheetId, ROUTING_ATTEMPTS);
  const latest = new Map();
  for (const row of attempts) {
    const prior = latest.get(row.occurrence);
    const sequence = prior ? Number(prior.sequence) + 1 : 1;
    if (!/^[a-f0-9]{64}$/.test(row.occurrence) || row.sequence !== String(sequence) ||
        row.attempt_id !== sha256Hex(JSON.stringify([row.occurrence, sequence])) ||
        (prior && (prior.state !== "retryable" || prior.binding_revision !== row.binding_revision ||
          prior.route_revision !== row.route_revision)) ||
        !["in_flight", "needs_confirmation", "accepted", "rejected", "retryable", "exhausted", "cancelled"].includes(row.state)) {
      throw new WorkerError("notify", "Routing attempt history needs reconciliation.");
    }
    latest.set(row.occurrence, row);
  }
  return attempts;
}

function persistRoutingAttempt(sheetId, attempt, posting) {
  appendRows(sheetId, ROUTING_ATTEMPTS, [attempt]);
  const saved = checkedRoutingAttemptRows(sheetId).find(row => row.attempt_id === attempt.attempt_id);
  if (!saved || saved.state !== "in_flight" || saved.binding_revision !== attempt.binding_revision ||
      saved.route_revision !== attempt.route_revision) {
    throw new WorkerError("notify", "Reservation could not be read back.");
  }
  const outcome = posting();
  Object.assign(saved, {state: outcome.state, http_status: outcome.httpStatus, updated_at: new Date().toISOString(),
    retry_after: outcome.retryAfter || ""});
  if (updateRows(sheetId, ROUTING_ATTEMPTS, [saved], "attempt_id").length) {
    throw new WorkerError("notify", "Delivery outcome could not be recorded.");
  }
  return outcome;
}

function cancelRoutingRetries(sheetId, rows, stamp, shouldCancel) {
  const cancelled = rows.filter(row => row.state === "retryable" && shouldCancel(row));
  for (const row of cancelled) Object.assign(row, {state: "cancelled", updated_at: stamp});
  if (updateRows(sheetId, ROUTING_ATTEMPTS, cancelled, "attempt_id").length) {
    throw new WorkerError("notify", "Retired retries could not be cancelled.");
  }
  return cancelled.length;
}

function routingExcluded(config, row) {
  return row.state === NO_REPLY_NEEDED || config.excludedThreadIds.has(row.thread_id) ||
    isExcludedParty(config, [row.counterpart_address || ""]);
}

function runFencedNotifications(env, now, cases, started, event) {
  const sheetId = env.ids.sheetId;
  const cfg = env.config.notifications;
  const currentPolicy = routingPolicy(sheetId);
  const {cutoff, policy} = currentPolicy;
  const attempts = checkedRoutingAttemptRows(sheetId);
  recoverRoutingAttempts(sheetId, attempts, now.toISOString());
  const attempted = new Map(attempts.map(row => [row.occurrence, row]));
  const proofs = checkedRoutingTab(sheetId, ROUTING_PROOFS);
  const report = {accepted: 0, rejected: 0, needs_confirmation: 0, cancelled: 0, retryable: 0, exhausted: 0,
    unknown: attempts.filter(row => row.state === "needs_confirmation").length, held: 0, invalid: 0};
  if (!cfg.enabled) return report;
  if (reminderControl(policy)?.paused) {
    report.paused = true;
    report.cancelled = cancelRoutingRetries(sheetId, [...attempted.values()], now.toISOString(), () => true);
    return report;
  }
  const holds = new Map();
  const hold = (reason, row, audience = "") => {
    if (holds.size < 100) holds.set(JSON.stringify([reason, row.case, row.request_id, audience]),
      {reason, request: row.request_id || "", audience});
  };
  const active = new Map();
  const criteria = [["enrolled", policy.audiences], ["legacy", policy.legacy]];
  const scopes = criteria.flatMap(([namespace, groups]) => Object.entries(groups).flatMap(([key, group]) => {
    if (routingOwn(namespace === "legacy" ? policy.audiences : policy.legacy, key) !== undefined) {
      report.invalid++;
      return [];
    }
    const legacy = namespace === "legacy";
    const configured = routingScope(env, key, group, proofs, legacy, now, false);
    if (configured && !configured.off) active.set(key, configured);
    const scope = configured?.membershipUntil === Infinity ? routingScope(env, key, group, proofs, legacy, now) : configured;
    if (!scope) {
      report.invalid++;
      if (group?.selection && group.slackMembership !== undefined) {
        hold("slack_membership_unconfirmed", {}, key);
      }
    } else if (scope.membershipUntil === Infinity) {
      report.slack_membership_verified = (report.slack_membership_verified || 0) + 1;
    }
    return scope && !scope.off ? [{...scope, namespace}] : [];
  }));
  const labels = new Map((Gmail.Users.Labels.list("me").labels || []).map(label => [label.name, label.id]));
  const labelsByCase = new Map(cases.map(item => [item.caseId, labels.get(item.label)]));
  const caseLabels = new Set(labelsByCase.values());
  const registered = new Set(labelsByCase.keys());
  const eligible = (config, within = null, rows = readTable(sheetId, "ToDo")) => {
    const counts = new Map();
    const threadLabels = new Map();
    const metadata = new Map();
    const excludedLabels = new Set(SYSTEM_EXCLUDED.concat(config.excludedLabels.map(name => labels.get(name)).filter(Boolean)));
    rows.forEach(row => counts.set(row.request_id, (counts.get(row.request_id) || 0) + 1));
    return rows.filter(row => {
      if ((within && !within.has(row.request_id)) || routingExcluded(config, row) || reminderControl(policy, row.case)?.paused) return false;
      if (Date.now() - started >= env.config.runBudgetMs) {
        throw new WorkerError("notify", "Notification eligibility budget used.");
      }
      const rule = routingOwn(policy.cases, row.case);
      if (counts.get(row.request_id) !== 1 || !registered.has(row.case) || !routingObject(rule) ||
          !routingObject(rule.grants) || !["legacy", "enrolled"].includes(rule.mode) ||
          !Object.entries(rule.grants).some(([id, fields]) => Array.isArray(fields) &&
            fields.every(field => ROUTING_FIELDS.includes(field)) &&
            routingOwn(rule.mode === "legacy" ? policy.legacy : policy.audiences, id)) ||
          Object.keys(rule.grants).some(id => routingOwn(rule.mode === "legacy" ? policy.audiences : policy.legacy, id))) {
        hold("case_or_grant_needs_review", row);
        return false;
      }
      if (!threadLabels.has(row.thread_id)) {
        try {
          const thread = Gmail.Users.Threads.get("me", row.thread_id, {format: "minimal"});
          threadLabels.set(row.thread_id, new Set((thread.messages || []).filter(message => !(message.labelIds || []).includes("DRAFT"))
            .flatMap(message => message.labelIds || [])));
        } catch (_error) {
          threadLabels.set(row.thread_id, null);
        }
      }
      const observed = threadLabels.get(row.thread_id);
      if (!observed || !observed.has(labelsByCase.get(row.case))) {
        hold("source_scope_unconfirmed", row);
        return false;
      }
      if ([...observed].some(label => excludedLabels.has(label) ||
          (caseLabels.has(label) && label !== labelsByCase.get(row.case)))) return false;
      const evidence = String(row.last_evidence_id || "").replace(/^card:/, "");
      const sources = [...new Set([row.opening_message_id, evidence])];
      if (!sources.every(id => checkedRoutingSource(id, row.thread_id, config, excludedLabels, metadata))) {
        hold("source_excluded_or_unconfirmed", row);
        return false;
      }
      return true;
    });
  };
  const savedTasks = readTable(sheetId, "ToDo");
  const rows = eligible(env.config, null, savedTasks);
  const state = new Map(readTable(sheetId, "WorkerState").map(row => [row.message_id, Number(row.internal_date)]));
  const commands = checkedRoutingTab(sheetId, ROUTING_COMMANDS);
  const meetingEnds = calendarMeetingEnds(commands);
  const dueChanges = new Map(commands.filter(row => row.state === "due_changed")
    .map(row => [row.request_id, {value: JSON.parse(row.payload).due_date, at: Date.parse(row.updated_at)}]));
  const quiet = inQuietHours(localHour(now, policy.timezone), cfg);
  let sent = 0;
  const lastPost = new Set();
  if (!quiet && Date.now() - started < env.config.runBudgetMs && cfg.maxDeliveriesPerRun > 0) {
    const fixture = runScheduledRoutingTest(env, currentPolicy, attempted, proofs, now, event);
    if (fixture) {
      report.scheduled_test = fixture.state;
      report[fixture.state]++;
      lastPost.add(fixture.url);
      sent++;
    }
  }
  const hasPredecessor = (id, event) => attempts.some(row => row.audience === id &&
    row.request_id === event.request_id && row.event_type === "action_needed" && row.state === "accepted") ||
    proofs.some(row => row.proof === legacyPredecessorProof(id, event.request_id) && row.audience === id &&
      row.state === "legacy_predecessor");
  const requestCases = new Map(savedTasks.map(row => [row.request_id, row.case]));
  report.cancelled = cancelRoutingRetries(sheetId, [...attempted.values()], now.toISOString(), row => {
    const scope = active.get(row.audience);
    return !scope || scope.route !== row.route_revision ||
      scope.binding.revision !== row.binding_revision || Boolean(reminderControl(policy, requestCases.get(row.request_id))?.paused);
  });
  for (const {scope, events} of routeCandidates(rows, registered, policy, scopes, now, cfg, meetingEnds)) {
    const group = routingOwn(scope.namespace === "legacy" ? policy.legacy : policy.audiences, scope.id);
    const since = Math.max(Date.parse(cutoff), Date.parse(scope.since), reminderResumeTime(policy));
    for (const event of events) {
      const occurrence = routingOccurrence(scope.id, event);
      const prior = attempted.get(occurrence);
      if ((prior && (prior.state !== "retryable" || !(Date.parse(prior.retry_after) <= now.getTime()))) ||
          (quiet && event.type !== "digest")) continue;
      if (event.type === "digest") {
        if (event.date <= Utilities.formatDate(new Date(cutoff), policy.timezone, "yyyy-MM-dd") ||
            digestPassedWhenResumed(event.date, since, policy.timezone, cfg.digestHour)) continue;
      } else if (!(sourceEventTime(rows.find(row => row.request_id === event.request_id), state, dueChanges) >
          Math.max(since, reminderResumeTime(policy, event.case)))) {
        if (!Number.isFinite(sourceEventTime(rows.find(row => row.request_id === event.request_id), state, dueChanges))) {
          hold("source_time_unconfirmed", event, scope.id);
        }
        continue;
      }
      if ((event.requires && !hasPredecessor(scope.id, event)) || sent >= cfg.maxDeliveriesPerRun ||
          Date.now() - started >= env.config.runBudgetMs) {
        if (event.requires && !hasPredecessor(scope.id, event)) hold("closure_predecessor_unconfirmed", event, scope.id);
        report.held++;
        continue;
      }
      // The same lock owns policy, task eligibility and reservation. Revalidate the current credential
      // and rebuild the intended event from saved rows immediately before reserving.
      if (lastPost.has(scope.binding.url)) Utilities.sleep(1100);
      const currentEnv = loadEnvironment();
      const candidateIds = new Set(event.type === "digest"
        ? event.owed.concat(event.awaited, event.review).map(item => item.request_id) : [event.request_id]);
      const latest = !currentEnv.notifyError && currentEnv.config.notifications.enabled &&
        currentEnv.config.account === env.config.account && currentEnv.ids.sheetId === sheetId &&
        routeCandidates(eligible(currentEnv.config, candidateIds), registered, policy, [scope], now, cfg, meetingEnds)[0].events
          .find(item => routingOccurrence(scope.id, item) === occurrence);
      const current = routingScope(currentEnv, scope.id, group, proofs, scope.namespace === "legacy", workerNow(), false);
      if (!current || current.off || current.binding.revision !== scope.binding.revision || !latest) {
        report.held++;
        continue;
      }
      const sequence = prior ? Number(prior.sequence) + 1 : 1;
      const attempt = {attempt_id: sha256Hex(JSON.stringify([occurrence, sequence])), occurrence,
        sequence: String(sequence), audience: scope.id, event_type: latest.type,
        request_id: latest.request_id || "", route_revision: current.route, binding_revision: current.binding.revision,
        state: "in_flight", http_status: "", reserved_at: now.toISOString(), updated_at: now.toISOString()};
      const outcome = persistRoutingAttempt(sheetId, attempt, () => {
        const checkLive = group.slackMembership !== undefined;
        const membershipVerified = !checkLive || verifiedSlackMembership(currentEnv, group);
        const finalTime = workerNow();
        const finalScope = routingScope(currentEnv, scope.id, group, proofs, scope.namespace === "legacy", finalTime, false);
        if (!finalScope || finalScope.off || finalScope.binding.revision !== current.binding.revision) {
          return {state: "cancelled", httpStatus: ""};
        }
        const quietNow = checkLive && latest.type !== "digest" && inQuietHours(localHour(finalTime, policy.timezone), cfg);
        if (!membershipVerified || quietNow) {
          if (!membershipVerified) hold("slack_membership_unconfirmed", {}, scope.id);
          return sequence >= cfg.maxAttempts ? {state: "exhausted", httpStatus: ""}
            : {state: "retryable", httpStatus: "", retryAfter: new Date(finalTime.getTime() + 60000).toISOString()};
        }
        const finalEvent = slackDigestWithCalendarEnds(scope, latest, meetingEnds, finalTime);
        if (finalEvent.type === "digest" && finalEvent.owed.length + finalEvent.awaited.length + finalEvent.review.length === 0) {
          return {state: "cancelled", httpStatus: ""};
        }
        const receipt = postNotice({channel: finalScope.binding.channel},
          {...finalEvent, routing_receipt: attempt.attempt_id.slice(0, 16)}, occurrence,
          finalScope.binding.url, cfg, finalScope.binding.token, true);
        lastPost.add(finalScope.binding.url);
        if (receipt.state !== "retryable") return receipt;
        if (sequence >= cfg.maxAttempts) return {...receipt, state: "exhausted"};
        return {...receipt, retryAfter: new Date(workerNow().getTime() + receipt.retrySeconds * 1000).toISOString()};
      });
      sent++;
      attempted.set(occurrence, {...attempt, state: outcome.state});
      report[outcome.state]++;
    }
  }
  if (holds.size) report.held += holds.size;
  checkedRoutingTab(sheetId, ROUTING_HOLDS);
  Sheets.Spreadsheets.Values.batchUpdate({valueInputOption: "RAW",
    data: [{range: ROUTING_HOLDS + "!A2:B2", values: [[now.toISOString(), JSON.stringify([...holds.values()])]]}]}, sheetId);
  // Deliveries run first. An inbound Slack failure must not hold up Gmail or the digest.
  if (Date.now() - started < env.config.runBudgetMs) {
    try {
      report.replies_error_kind = fencedSlackReplies(env, scopes, policy, attempts,
        scope => routingCases(eligible(env.config), registered, policy, scope.namespace, scope.id), started);
    } catch (_error) {
      report.replies_error_kind = "replies_error";
    }
  }
  return report;
}

function checkedRoutingSource(id, threadId, config, excludedLabels, cache) {
  if (!id) return false;
  if (!cache.has(id)) {
    try {
      cache.set(id, Gmail.Users.Messages.get("me", id, {format: "metadata",
        metadataHeaders: ["From", "To", "Cc", "Delivered-To"]}));
    } catch (_error) {
      cache.set(id, null);
    }
  }
  const item = cache.get(id);
  if (!item || item.id !== id || item.threadId !== threadId ||
      (item.labelIds || []).some(label => excludedLabels.has(label))) return false;
  const headers = item.payload?.headers || [];
  const addresses = names => headers.filter(field => names.includes(String(field.name).toLowerCase()))
    .flatMap(field => parseAddresses(field.value));
  const sender = addresses(["from"]);
  const recipients = addresses(["to", "cc", "delivered-to"]);
  return sender.length > 0 && recipients.length > 0 &&
    !isExcludedParty(config, sender.concat(recipients).map(person => person.address));
}

function minimizedRoutingText(value) {
  let decoded = String(value || "");
  for (let i = 0; i < 2; i++) {
    decoded = decoded.replace(/(?:%[0-9a-f]{2})+/gi, part => {
      try { return decodeURIComponent(part); } catch (_error) { return "[encoded]"; }
    });
  }
  const text = decoded.normalize("NFKC").replace(/[\u200B-\u200D\u2060\uFEFF]/g, "")
    .replace(/&(?:amp|colon|sol|commat|period);/gi, part =>
      ({"&amp;": "&", "&colon;": ":", "&sol;": "/", "&commat;": "@", "&period;": "."})[part.toLowerCase()])
    .replace(/&#(x[0-9a-f]+|[0-9]+);/gi, (_match, code) => {
      const point = code[0].toLowerCase() === "x" ? Number.parseInt(code.slice(1), 16) : Number(code);
      return point > 0 && point <= 0x10ffff ? String.fromCodePoint(point) : "";
    });
  return maskText(text.replace(/\bmailto:[^\s]+/gi, "[email]"))
    .replace(/[^\s@<>()[\]]+@[^\s@<>()[\]]+/g, "[email]")
    .replace(/(?:[A-Za-z][A-Za-z0-9+.-]*:)?\/\/[^\s<>)\]]+/g, "[url]")
    .replace(/\b(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?:[\/:?#][^\s<>)\]]*)?/g, "[url]")
    .replace(/\]\s*\([^)]*\)/g, "] [url]")
    .replace(/\+?\d[\d\s().-]{5,}\d/g, match => match.replace(/\D/g, "").length >= 7 ? "[phone]" : match)
    .replace(/[<>\`]/g, "").slice(0, 200);
}

function minimizedRoutingNotice(event) {
  const safe = row => ({...row, subject: minimizedRoutingText(row.subject), counterpart: minimizedRoutingText(row.counterpart),
    snippet: minimizedRoutingText(row.snippet), case: minimizedRoutingText(row.case),
    due_date: /^\d{4}-\d{2}-\d{2}$/.test(row.due_date) ? row.due_date : "",
    thread_id: /^[A-Za-z0-9_-]{1,64}$/.test(row.thread_id) ? row.thread_id : "",
    request_id: /^[a-f0-9]{24}$/.test(row.request_id) ? row.request_id : "", counterpart_address: "", thread_link: ""});
  if (event.type !== "digest") return safe(event);
  return {...event, owed: event.owed.map(safe), awaited: event.awaited.map(safe), review: event.review.map(safe)};
}

function testNoticePayload(channel, reference) {
  const message = "TEST — AI Secretary for Gmail. Fictional receipt " + reference;
  if (channel === "zoom") return message;
  if (channel === "teams") {
    return {type: "message", attachments: [{contentType: "application/vnd.microsoft.card.adaptive",
      contentUrl: null, content: {type: "AdaptiveCard", version: "1.2", body: [{type: "TextBlock", text: message}]}}]};
  }
  return {text: message};
}
