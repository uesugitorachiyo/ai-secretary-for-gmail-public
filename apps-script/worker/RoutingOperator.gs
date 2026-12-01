// Revision-checked enrollment, connection qualification and recovery.
function ensureRoutingTabs(sheetId) {
  const present = Sheets.Spreadsheets.get(sheetId).sheets.map(item => item.properties.title);
  const missing = Object.keys(ROUTING_TABS).filter(name => !present.includes(name));
  if (missing.length) {
    Sheets.Spreadsheets.batchUpdate({requests: missing.map(title => ({addSheet: {properties: {title}}}))}, sheetId);
  }
  for (const name of Object.keys(ROUTING_TABS)) {
    const row = readRows(sheetId, name + "!A1:" + columnName(ROUTING_TABS[name].length) + "1")[0] || [];
    if (!row.length) {
      Sheets.Spreadsheets.Values.batchUpdate({valueInputOption: "RAW",
        data: [{range: name + "!A1", values: [ROUTING_TABS[name]]}]}, sheetId);
    }
    checkedRoutingTab(sheetId, name);
  }
}

function routingOperator() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(1000)) throw new WorkerError("notify", "A worker is active. Try again after it settles.");
  try {
    const env = loadEnvironment();
    verifySecretaryFiles(env.ids);
    verifyAccount(env.config);
    const input = JSON.parse(env.props.getProperty("ROUTING_CHANGE") || "{}");
    const result = applyRoutingOperator(env, input, workerNow());
    console.log(JSON.stringify(result));
    return result;
  } finally {
    lock.releaseLock();
  }
}

function routingStatus() {
  const env = loadEnvironment();
  verifySecretaryFiles(env.ids);
  verifyAccount(env.config);
  const mode = routingMode(env.ids.sheetId);
  if (mode !== "fenced") return {mode, notification_config: env.notifyError || "ok"};
  try {
    const {revision, policy} = routingPolicy(env.ids.sheetId);
    const attempts = checkedRoutingAttemptRows(env.ids.sheetId);
    const proofs = checkedRoutingTab(env.ids.sheetId, ROUTING_PROOFS);
    const scopes = Object.create(null);
    for (const [legacy, groups] of [[false, policy.audiences], [true, policy.legacy]]) {
      for (const [id, group] of Object.entries(groups)) {
        const scope = routingScope(env, id, group, proofs, legacy);
        scopes[id] = {selection: scope?.off ? "off" : scope?.binding?.channel || "held",
          verification: scope?.off ? "off" : scope?.membershipUntil === Infinity ? "slack_membership_verified"
            : scope ? "observed" : "needs_attention"};
      }
    }
    const test = policy.scheduledTest;
    const attempt = test && attempts.find(row => row.occurrence === scheduledRoutingOccurrence(test));
    const scheduledTest = test ? {audience: test.audience, channel: test.channel ?? "teams",
      reference: test.reference, expires: test.expires,
      state: attempt?.state || (test.revision !== revision ? "superseded" :
        Date.parse(test.expires) <= workerNow().getTime() ? "expired" : "armed"),
      attempt_id: attempt?.attempt_id || null} : null;
    return {mode, revision, scopes, chat_controls_enabled: Boolean(policy.reminders), reminders: policy.reminders || {global: null, cases: {}}, notification_config: env.notifyError || "ok",
      scheduled_test: scheduledTest,
      interactions: "Legacy Slack replies and recruiting are held.",
      holds: JSON.parse(checkedRoutingTab(env.ids.sheetId, ROUTING_HOLDS)[0]?.holds || "[]"),
      outstanding: [...new Map(attempts.map(row => [row.occurrence, row])).values()]
        .filter(row => ["rejected", "retryable", "exhausted", "cancelled"].includes(row.state))
        .map(({attempt_id, audience, state, retry_after}) => ({attempt_id, audience, state, retry_after})),
      unresolved: attempts.filter(row => ["in_flight", "needs_confirmation"].includes(row.state))
        .map(({attempt_id, audience, state}) => ({attempt_id, audience, state})),
      fictional_tests: proofs.filter(row => ["in_flight", "needs_confirmation", "exhausted", "retryable", "rejected"].includes(row.state))
        .map(({audience, state, reference}) => ({audience, state, reference}))};
  } catch (_error) {
    return {mode, state: "held", issue: "Routing data is incomplete or invalid."};
  }
}

function routingMigrationPreview(env, proposed, now) {
  const sheetId = env.ids.sheetId;
  const rows = readTable(sheetId, "ToDo");
  const present = Sheets.Spreadsheets.get(sheetId).sheets.map(item => item.properties.title);
  if (present.includes(NOTIFY_TAB)) verifyNotifyTab(sheetId);
  const journal = present.includes(NOTIFY_TAB) ? readTable(sheetId, NOTIFY_TAB) : [];
  const current = routingMode(sheetId);
  const policy = proposed ? checkedPolicyInput(proposed) : current === "fenced" ? routingPolicy(sheetId).policy : null;
  const proposedScopes = policy ? Object.entries(policy.audiences).concat(Object.entries(policy.legacy)) : [];
  const dispositions = {legacy: 0, enrolled: 0, review: 0, ambiguous: 0};
  const cases = new Set(rows.map(row => row.case));
  for (const id of cases) {
    const rule = policy ? routingOwn(policy.cases, id) : null;
    const groups = rule?.mode === "legacy" ? policy.legacy : rule?.mode === "enrolled" ? policy.audiences : {};
    if (!rule || rule.mode === "review") dispositions.review++;
    else if (!Object.keys(rule.grants).length || Object.keys(rule.grants).some(id => !routingOwn(groups, id))) {
      dispositions.ambiguous++;
    } else dispositions[rule.mode]++;
  }
  return {mode: current, existing_tasks: rows.length, proposed_cases: dispositions,
    proposed_scope_count: proposedScopes.length,
    membership_unproven: proposedScopes.filter(([, group]) => group.selection !== null &&
      (!routingMembership(group) || !routingId(group.membershipEvidence) ||
        (group.slackMembership === undefined && !(Date.parse(group.membershipUntil) > now.getTime())))).length,
    unidentifiable_task_sources: rows.filter(row => !row.opening_message_id || !row.last_evidence_id).length,
    existing_destinations: env.config.notifications.destinations.length,
    legacy_acceptances: journal.filter(row => row.state === "accepted").length,
    legacy_ambiguous: journal.filter(row => row.state !== "accepted").length,
    history: "Original rows retained. Historical task replay and the cutover-day digest are held."};
}

function applyRoutingOperator(env, input, now) {
  const sheetId = env.ids.sheetId;
  const mode = routingMode(sheetId);
  const stamp = now.toISOString();
  if (input.action === "preview") return routingMigrationPreview(env, input.policy, now);
  if (input.action === "status") return routingStatus();
  if (input.action === "enroll") {
    if ((mode === "invalid" && readTable(sheetId, "Control").some(row => row.key === ROUTING_MARKER)) ||
        input.expected !== 0 || !routingId(input.fenceEvidence) || input.writersDrained !== true || isEnabled(sheetId)) {
      throw new WorkerError("notify", "Enrollment requires the worker off and an attested writer fence.");
    }
    const titles = Sheets.Spreadsheets.get(sheetId).sheets.map(item => item.properties.title);
    if (titles.includes(ROUTING_POLICY) &&
        readRows(sheetId, ROUTING_POLICY + "!A2:E").some(row => row.some(cell => cell !== ""))) {
      throw new WorkerError("notify", "Already enrolled. Preserve the paused writer fence and reconcile history.");
    }
    env.props.setProperties({[ROUTING_STICKY]: sheetId});
    if (mode !== "fenced") appendRows(sheetId, "Control", [{key: ROUTING_MARKER, value: ROUTING_FENCED}]);
    if (routingMode(sheetId) !== "fenced") throw new WorkerError("notify", "The writer fence did not read back.");
    ensureRoutingTabs(sheetId);
    appendRows(sheetId, ROUTING_POLICY, [{revision: "1", activated_at: stamp, cutoff: stamp,
      audit: input.fenceEvidence, policy: JSON.stringify({timezone: Session.getScriptTimeZone(),
        cases: {}, audiences: {}, legacy: {}})}]);
    return {revision: routingPolicy(sheetId).revision, state: "enrolled_off"};
  }
  if (mode !== "fenced") throw new WorkerError("notify", "Enrollment is required.");
  const current = routingPolicy(sheetId);
  if (input.expected !== current.revision) throw new WorkerError("notify", "Routing revision changed.");
  if (input.action === "enable_chat_controls") {
    if (!routingId(input.reference)) throw new WorkerError("notify", "An operator reference is required.");
    if (current.policy.reminders) return {revision: current.revision, state: "chat_controls_enabled"};
    current.policy.reminders = {global: null, cases: {}};
    appendRows(sheetId, ROUTING_POLICY, [{revision: String(current.revision + 1), activated_at: stamp,
      cutoff: current.cutoff, audit: input.reference, policy: JSON.stringify(current.policy)}]);
    return {revision: routingPolicy(sheetId).revision, state: "chat_controls_enabled"};
  }
  if (input.action === "register_approved_route") {
    return registerApprovedRoutingConnection(env, current, input, now);
  }
  if (input.action === "enable_slack_membership") return enableSlackRoutingMembership(env, current, input, now);
  if (input.action === "arm_scheduled_test") {
    return armScheduledRoutingTest(env, current, input, now);
  }
  if (["test", "retry_test", "observe"].includes(input.action)) return qualifyRoutingBinding(env, input, stamp);
  if (input.action === "map_legacy_predecessor") return mapLegacyPredecessor(env, current, input, stamp);
  if (["confirm_acceptance", "confirm_non_delivery"].includes(input.action)) {
    if (!routingId(input.observation)) throw new WorkerError("notify", "Observation reference is required.");
    const row = checkedRoutingAttemptRows(sheetId).find(item => item.attempt_id === input.attempt);
    if (!row || !["in_flight", "needs_confirmation"].includes(row.state)) {
      throw new WorkerError("notify", "No unresolved attempt matches.");
    }
    // Preserve the old HTTP evidence while recording the operator's observation separately.
    const accepted = input.action === "confirm_acceptance";
    const proof = "reconciliation-" + row.attempt_id;
    const verdict = accepted ? "delivery_observed" : "non_delivery_confirmed";
    const evidence = checkedRoutingTab(sheetId, ROUTING_PROOFS).filter(item => item.proof === proof);
    if (evidence.length && (evidence.length !== 1 || evidence[0].reference !== input.observation || evidence[0].state !== verdict)) {
      throw new WorkerError("notify", "Reconciliation reference conflicts.");
    }
    if (!evidence.length) appendRows(sheetId, ROUTING_PROOFS, [{proof, audience: row.audience,
      binding_revision: row.binding_revision, state: verdict, reference: input.observation,
      http_status: row.http_status, updated_at: stamp}]);
    const state = accepted ? "accepted" : row.event_type === "scheduled_fictional" ||
      Number(row.sequence) >= env.config.notifications.maxAttempts ? "exhausted" : "retryable";
    Object.assign(row, {state, updated_at: stamp, retry_after: state === "retryable" ? stamp : ""});
    if (updateRows(sheetId, ROUTING_ATTEMPTS, [row], "attempt_id").length) {
      throw new WorkerError("notify", "Could not reconcile the attempt.");
    }
    return {attempt: row.attempt_id, state};
  }
  if (!["apply", "off", "pause_all"].includes(input.action) || !routingId(input.reference)) {
    throw new WorkerError("notify", "An explicit routing operation and reference are required.");
  }
  const policy = input.action === "apply" ? checkedPolicyInput(input.policy) : current.policy;
  if (!routingObject(policy) || !routingObject(policy.audiences) || !routingObject(policy.legacy) ||
      !routingObject(policy.cases) || policy.timezone !== current.policy.timezone) {
    throw new WorkerError("notify", "Malformed routing policy.");
  }
  if (input.action === "off") {
    const group = routingOwn(policy.audiences, input.audience) || routingOwn(policy.legacy, input.audience);
    if (!group) throw new WorkerError("notify", "Unknown audience.");
    group.selection = null;
  }
  const previous = current.policy;
  if (input.action === "apply" && previous.reminders) policy.reminders = previous.reminders;
  if (input.action === "apply" && previous.connections) policy.connections = previous.connections;
  if (input.action === "apply" && previous.scheduledTest) policy.scheduledTest = previous.scheduledTest;
  const proofs = checkedRoutingTab(sheetId, ROUTING_PROOFS);
  const destinations = new Map();
  for (const [legacy, groups] of [[false, policy.audiences], [true, policy.legacy]]) {
    const old = legacy ? previous.legacy : previous.audiences;
    for (const [id, group] of Object.entries(groups)) {
      if (!routingId(id) || !routingObject(group) || (input.action === "apply" && (!routingMembership(group) ||
          routingOwn(legacy ? policy.audiences : policy.legacy, id)))) {
        throw new WorkerError("notify", "Invalid audience membership or duplicate identifier.");
      }
      if (input.action === "pause_all") group.selection = null;
      const was = routingOwn(old, id);
      group.bindingRevision = group.selection === null ? "" : input.action === "apply"
        ? routingBinding(env, group.selection, legacy)?.revision || "" : was?.bindingRevision || "";
      const unchanged = was && JSON.stringify([was.selection, was.approved, was.recipients, was.bindingRevision]) ===
        JSON.stringify([group.selection, group.approved, group.recipients, group.bindingRevision]);
      group.route = unchanged ? was.route : "r" + (current.revision + 1);
      group.since = was && was.selection ? was.since : stamp;
      if (input.action === "apply") {
        if (!legacy) preserveSlackMembership(previous, id, group);
        const scope = routingScope(env, id, group, proofs, legacy, now);
        if (!scope) throw new WorkerError("notify", "Selection lacks matching observed fictional proof.");
        if (!scope.off) {
          const membership = JSON.stringify(routingMembership(group));
          const target = JSON.stringify([group.selection.channel, group.selection.workspace, group.selection.conversation]);
          for (const key of [target, scope.binding.url]) {
            if (destinations.has(key) && destinations.get(key) !== membership) {
              throw new WorkerError("notify", "A destination has conflicting verified recipient sets.");
            }
            destinations.set(key, membership);
          }
        }
      }
    }
  }
  appendRows(sheetId, ROUTING_POLICY, [{revision: String(current.revision + 1), activated_at: stamp,
    cutoff: current.cutoff, audit: input.reference, policy: JSON.stringify(policy)}]);
  return {revision: routingPolicy(sheetId).revision, state: input.action};
}

function preserveSlackMembership(policy, audience, group) {
  if (group.selection?.channel !== "slack") return;
  const connections = routingOwn(policy.connections || {}, audience) || {};
  const prior = [routingOwn(policy.audiences, audience), routingOwn(connections, group.selection.connection)]
    .find(candidate => candidate?.slackMembership !== undefined && candidate.bindingRevision === group.bindingRevision &&
      sameRoutingRecipients(candidate, group));
  if (prior) group.slackMembership = prior.slackMembership;
}

function enableSlackRoutingMembership(env, current, input, now) {
  requireRoutingKeys(input, ["action", "expected", "audience", "reference"]);
  const {audience, reference} = input;
  const policy = current.policy;
  const group = routingOwn(policy.audiences, audience);
  if (!routingId(audience) || !routingId(reference) || !group || routingOwn(policy.legacy, audience)) {
    throw new WorkerError("notify", "Identify the existing owner-only Slack audience.");
  }
  const sheetId = env.ids.sheetId;
  const proofs = checkedRoutingTab(sheetId, ROUTING_PROOFS);
  const scope = observedRoutingScope(env, audience, group, proofs, false);
  if (scope?.binding?.channel !== "slack" || !validSlackMembershipBinding(group)) {
    throw new WorkerError("notify", "The existing owner-only Slack binding needs observed delivery proof.");
  }
  const alias = group.selection.connection;
  const registered = routingOwn(routingOwn(policy.connections || {}, audience) || {}, alias);
  if (registered && (registered.bindingRevision !== group.bindingRevision || !sameRoutingRecipients(group, registered) ||
      (registered.slackMembership !== undefined && registered.slackMembership !== group.slackMembership))) {
    throw new WorkerError("notify", "The registered connection conflicts with the selected Slack binding.");
  }
  const bot = verifiedSlackMembership(env, group);
  if (!bot || !observedRoutingScope(env, audience, group, proofs, false)) {
    throw new WorkerError("notify", "Slack could not verify the installed bot and exact owner-only channel.");
  }
  if (group.slackMembership === bot) return {revision: current.revision, state: "slack_membership_verified"};
  group.slackMembership = bot;
  if (registered) registered.slackMembership = bot;
  const revision = current.revision + 1;
  appendRows(sheetId, ROUTING_POLICY, [{revision: String(revision), activated_at: now.toISOString(),
    cutoff: current.cutoff, audit: reference, policy: JSON.stringify(policy)}]);
  if (routingPolicy(sheetId).revision !== revision) {
    throw new WorkerError("notify", "Slack membership verification did not read back.");
  }
  return {revision, state: "slack_membership_enabled"};
}

function registerApprovedRoutingConnection(env, current, input, now) {
  const policy = current.policy;
  if (!policy.reminders || !routingId(input.audience) || !routingId(input.reference)) {
    throw new WorkerError("notify", "Chat controls and an audience and operator reference are required.");
  }
  checkedRoutingGroupInput(input.group);
  const currentGroup = routingOwn(policy.audiences, input.audience);
  const selection = input.group.selection;
  if (!selection || !["slack", "teams"].includes(selection.channel) ||
      !sameRoutingRecipients(currentGroup, input.group)) {
    throw new WorkerError("notify", "Only a Slack or Teams binding for the existing recipient set can be registered.");
  }
  const stamp = now.toISOString();
  const group = {...input.group, route: "registered", since: stamp,
    bindingRevision: routingBinding(env, selection)?.revision || ""};
  preserveSlackMembership(policy, input.audience, group);
  const sheetId = env.ids.sheetId;
  if (!routingScope(env, input.audience, group, checkedRoutingTab(sheetId, ROUTING_PROOFS), false, now)) {
    throw new WorkerError("notify", "The route lacks matching observed fictional proof.");
  }
  const registered = policy.connections || {};
  const audience = routingOwn(registered, input.audience) || {};
  policy.connections = {...registered, [input.audience]: {...audience, [selection.connection]: group}};
  appendRows(sheetId, ROUTING_POLICY, [{revision: String(current.revision + 1), activated_at: stamp,
    cutoff: current.cutoff, audit: input.reference, policy: JSON.stringify(policy)}]);
  return {revision: routingPolicy(sheetId).revision, state: "route_registered"};
}

function armScheduledRoutingTest(env, current, input, now) {
  const sheetId = env.ids.sheetId;
  const {policy} = current;
  const stamp = now.toISOString();
  const {channel} = input;
  if (!SCHEDULED_ROUTING_CHANNELS.includes(channel) || !routingId(input.audience) ||
      !routingId(input.reference) || !isEnabled(sheetId) ||
      env.notifyError || !env.config.notifications.enabled || reminderControl(policy)?.paused ||
      typeof input.expires !== "string" || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?Z$/.test(input.expires)) {
    throw new WorkerError("notify", "An enabled worker, Slack or Teams channel, audience, fictional reference and UTC expiry are required.");
  }
  const group = routingOwn(policy.audiences, input.audience);
  const scope = !routingOwn(policy.legacy, input.audience) &&
    routingScope(env, input.audience, group, checkedRoutingTab(sheetId, ROUTING_PROOFS), false, now);
  const expires = Date.parse(input.expires);
  const triggers = routingClockTriggers();
  if (scope?.binding?.channel !== channel || !Array.isArray(group.recipients) ||
      group.recipients.length !== 1 || expires <= now.getTime() || expires > scope.membershipUntil ||
      expires - now.getTime() > 24 * 60 * 60 * 1000 || triggers.length !== 1) {
    throw new WorkerError("notify", "Use one verified private recipient on the selected channel, one existing clock trigger and a current 24-hour-or-shorter window.");
  }
  const test = {audience: input.audience, channel, reference: input.reference, route: scope.route,
    bindingRevision: scope.binding.revision, triggerUid: triggers[0].getUniqueId(),
    expires: input.expires, revision: current.revision + 1};
  const attempts = checkedRoutingAttemptRows(sheetId);
  if (!validScheduledRoutingTest(test) ||
      attempts.some(row => row.occurrence === scheduledRoutingOccurrence(test)) ||
      checkedRoutingTab(sheetId, ROUTING_POLICY).some(row => {
        const previous = JSON.parse(row.policy).scheduledTest;
        return previous?.audience === test.audience && previous?.reference === test.reference;
      }) || (policy.scheduledTest?.revision === current.revision &&
        Date.parse(policy.scheduledTest.expires) > now.getTime() &&
        !attempts.some(row => row.occurrence === scheduledRoutingOccurrence(policy.scheduledTest)))) {
    throw new WorkerError("notify", "The fictional reference was already used or another test is armed.");
  }
  policy.scheduledTest = test;
  appendRows(sheetId, ROUTING_POLICY, [{revision: String(test.revision), activated_at: stamp,
    cutoff: current.cutoff, audit: input.reference, policy: JSON.stringify(policy)}]);
  if (routingPolicy(sheetId).revision !== test.revision) {
    throw new WorkerError("notify", "Scheduled test configuration did not read back.");
  }
  return {revision: test.revision, state: "scheduled_test_armed"};
}

function sameRoutingRecipients(left, right) {
  const recipients = routingMembership(left);
  const proposed = routingMembership(right);
  return Boolean(recipients && proposed && JSON.stringify(recipients) === JSON.stringify(proposed) &&
    JSON.stringify([...new Set(left.approved)].sort()) === JSON.stringify([...new Set(right.approved)].sort()));
}

function qualifyRoutingBinding(env, input, stamp) {
  const sheetId = env.ids.sheetId;
  const recipients = routingMembership(input.group);
  const binding = routingBinding(env, input.group?.selection, input.legacy === true);
  if (!routingId(input.audience) || !recipients || !binding || !routingId(input.reference)) {
    throw new WorkerError("notify", "A complete binding, recipients and fictional reference are required.");
  }
  const proof = routingProof(input.audience, recipients, binding);
  const matches = checkedRoutingTab(sheetId, ROUTING_PROOFS).filter(row => row.proof === proof);
  const saved = matches[matches.length - 1];
  if (input.action === "observe") {
    if (!saved || !["accepted", "needs_confirmation", "in_flight"].includes(saved.state) ||
        saved.reference !== input.reference || !routingId(input.observation)) {
      throw new WorkerError("notify", "A fictional test reservation and separate observation are required.");
    }
    Object.assign(saved, {state: "observed", reference: input.observation, updated_at: stamp});
    if (updateRows(sheetId, ROUTING_PROOFS, [saved], "proof").length) {
      throw new WorkerError("notify", "Observation could not be recorded.");
    }
    return {state: "observed", audience: input.audience};
  }
  if (input.action === "retry_test") {
    if (!saved || matches.length >= env.config.notifications.maxAttempts || !routingId(input.nonDeliveryEvidence) ||
        !["in_flight", "needs_confirmation", "rejected", "retryable"].includes(saved.state) ||
        matches.some(row => row.reference === input.reference)) {
      throw new WorkerError("notify", "Retry requires bounded, separately established proof of non-delivery.");
    }
    const historyKey = "test-retry-" + sha256Hex(JSON.stringify([proof, input.reference]));
    const evidence = checkedRoutingTab(sheetId, ROUTING_PROOFS).filter(row => row.proof === historyKey);
    if (evidence.length && (evidence.length !== 1 || evidence[0].reference !== input.nonDeliveryEvidence)) {
      throw new WorkerError("notify", "Test retry evidence conflicts.");
    }
    if (!evidence.length) appendRows(sheetId, ROUTING_PROOFS, [{proof: historyKey, audience: input.audience,
      binding_revision: binding.revision, state: "non_delivery_confirmed", reference: input.nonDeliveryEvidence,
      http_status: saved.http_status, updated_at: stamp}]);
  } else if (saved) {
    throw new WorkerError("notify", "A test already exists for this binding and recipient set.");
  }
  appendRows(sheetId, ROUTING_PROOFS, [{proof, audience: input.audience, state: "in_flight",
    binding_revision: binding.revision, reference: input.reference, updated_at: stamp}]);
  const reservation = checkedRoutingTab(sheetId, ROUTING_PROOFS).find(row => row.proof === proof && row.state === "in_flight" && row.reference === input.reference);
  if (!reservation) throw new WorkerError("notify", "Test reservation did not read back.");
  const outcome = postNotice({channel: binding.channel}, {type: "fictional_test", reference: input.reference},
    proof, binding.url, env.config.notifications, binding.token, true);
  Object.assign(reservation, {state: outcome.state, http_status: outcome.httpStatus, updated_at: stamp});
  if (updateRows(sheetId, ROUTING_PROOFS, [reservation], "proof").length) {
    throw new WorkerError("notify", "Fictional test delivery needs confirmation.");
  }
  return {state: reservation.state, audience: input.audience};
}

function legacyPredecessorProof(audience, id) {
  return "legacy-" + sha256Hex(JSON.stringify([audience, id]));
}

function mapLegacyPredecessor(env, current, input, stamp) {
  const sheetId = env.ids.sheetId;
  if (!routingId(input.reference) || input.recipientMappingConfirmed !== true ||
      !routingId(input.audience) || !routingId(input.destination) ||
      typeof input.legacyDelivery !== "string" || !/^[a-f0-9]{24}$/.test(input.legacyDelivery)) {
    throw new WorkerError("notify", "An exact, independently reviewed legacy receipt mapping is required.");
  }
  verifyNotifyTab(sheetId);
  const receipts = readTable(sheetId, NOTIFY_TAB).filter(row => row.delivery_key === input.legacyDelivery);
  const receipt = receipts[0];
  const rows = receipt ? readTable(sheetId, "ToDo").filter(row => row.request_id === receipt.request_id) : [];
  if (receipts.length !== 1 || rows.length !== 1 || !receipt.request_id || receipt.state !== "accepted" ||
      receipt.event_type !== "action_needed" || receipt.event_id !== "notice:" + receipt.request_id ||
      receipt.destination !== input.destination || !(Date.parse(receipt.updated_at) <= Date.parse(current.cutoff))) {
    throw new WorkerError("notify", "Historical acceptance could not be established.");
  }
  const rule = routingOwn(current.policy.cases, rows[0].case);
  if (!routingObject(rule) || !routingObject(rule.grants) ||
      !Array.isArray(routingOwn(rule.grants, input.audience)) ||
      !routingOwn(rule.mode === "enrolled" ? current.policy.audiences : current.policy.legacy, input.audience)) {
    throw new WorkerError("notify", "The existing policy grants no matching audience.");
  }
  const proof = legacyPredecessorProof(input.audience, receipt.request_id);
  const prior = checkedRoutingTab(sheetId, ROUTING_PROOFS).filter(row => row.proof === proof);
  const reference = input.legacyDelivery + ":" + input.reference;
  if (prior.length === 1 && prior[0].reference === reference) return {state: "mapped"};
  if (prior.length) throw new WorkerError("notify", "The predecessor was already mapped with different evidence.");
  appendRows(sheetId, ROUTING_PROOFS, [{proof, audience: input.audience, state: "legacy_predecessor",
    reference, http_status: receipt.http_status, updated_at: stamp}]);
  if (!checkedRoutingTab(sheetId, ROUTING_PROOFS).some(row => row.proof === proof && row.reference === reference)) {
    throw new WorkerError("notify", "Legacy mapping could not be read back.");
  }
  return {state: "mapped"};
}


function requireRoutingKeys(value, allowed) {
  if (!routingObject(value) || Object.keys(value).some(key => !allowed.includes(key))) {
    throw new WorkerError("notify", "Unexpected routing configuration field.");
  }
}

function checkedRoutingGroupInput(group) {
  requireRoutingKeys(group, ["approved", "recipients", "selection", "membershipEvidence", "membershipUntil"]);
  if (group.selection !== null) requireRoutingKeys(group.selection,
    ["connection", "channel", "workspace", "conversation", "version", "urlProperty", "tokenProperty"]);
  if ((group.membershipEvidence !== undefined && !routingId(group.membershipEvidence)) ||
      (group.membershipUntil !== undefined && (typeof group.membershipUntil !== "string" ||
        !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?Z$/.test(group.membershipUntil)))) {
    throw new WorkerError("notify", "Use only opaque membership evidence and a UTC expiry.");
  }
  if (group.selection !== null && (group.selection.channel !== "zoom" && group.selection.tokenProperty !== undefined)) {
    throw new WorkerError("notify", "A token property is only allowed for Zoom.");
  }
}

function checkedPolicyInput(policy) {
  requireRoutingKeys(policy, ["timezone", "audiences", "legacy", "cases"]);
  if (!routingObject(policy.audiences) || !routingObject(policy.legacy) || !routingObject(policy.cases)) {
    throw new WorkerError("notify", "Routing policy sections must be objects.");
  }
  for (const group of Object.values(policy.audiences).concat(Object.values(policy.legacy))) {
    checkedRoutingGroupInput(group);
  }
  for (const [id, rule] of Object.entries(policy.cases)) {
    requireRoutingKeys(rule, ["mode", "grants"]);
    if (!routingId(id) || !["enrolled", "legacy", "review"].includes(rule.mode) || !routingObject(rule.grants) ||
        Object.entries(rule.grants).some(([audience, fields]) => !routingId(audience) || !Array.isArray(fields) ||
          fields.some(field => !ROUTING_FIELDS.includes(field)))) {
      throw new WorkerError("notify", "Invalid case disposition or fields.");
    }
  }
  return policy;
}
