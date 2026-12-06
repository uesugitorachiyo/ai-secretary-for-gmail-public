// Durable requests from the head agent. Only the Apps Script worker applies them.
function applyRoutingCommands(env, cases, started) {
  const sheetId = env.ids.sheetId;
  const recorded = checkedRoutingTab(sheetId, ROUTING_COMMANDS);
  const finished = new Map(recorded.filter(row => row.state !== "queued").map(row => [row.command_id, row]));
  const toDo = readTable(sheetId, "ToDo");
  const caseIds = new Set(cases.map(item => item.caseId));
  for (const command of recorded.filter(row => row.state === "queued").slice(0, 50)) {
    if (Date.now() - started >= env.config.runBudgetMs) break;
    const stamp = workerNow().toISOString();
    const same = finished.get(command.command_id);
    const matching = toDo.filter(row => row.request_id === command.request_id);
    const row = matching.length === 1 ? matching[0] : null;
    const data = [];
    let result = "rejected";
    if (same) {
      const fields = ["action", "request_id", "expected", "payload"];
      result = fields.every(key => same[key] === command[key]) ? same.state : "rejected";
    } else if (validRoutingCommandId(command) && ["pause_reminders", "resume_reminders"].includes(command.action)) {
      result = applyReminderCommand(sheetId, command, caseIds, stamp);
    } else if (command.action === "select_route" && validRoutingCommandId(command)) {
      result = applyRouteCommand(env, command, new Date(stamp));
    } else if (/^[a-f0-9]{24}$/.test(command.request_id) && validRoutingCommandId(command)) {
      let fields = null;
      try { fields = JSON.parse(command.payload); } catch (_error) { /* Invalid commands are recorded. */ }
      if (routingObject(fields)) {
        if (command.action === "add" && !matching.length && fields.request_id === command.request_id &&
            !command.expected && caseIds.has(fields.case) && fields.state === "open" &&
            ["reply_needed", "awaiting_reply"].includes(fields.kind) &&
            /^[a-f0-9]{6,32}$/.test(fields.thread_id) && /^[a-f0-9]{6,32}$/.test(fields.opening_message_id) &&
            Number.isFinite(Date.parse(fields.opened_at)) &&
            TABS.ToDo.every(key => typeof fields[key] === "string" && !/^[=+@-]/.test(fields[key]))) {
          appendRows(sheetId, "ToDo", [fields]);
          const added = readTable(sheetId, "ToDo").filter(item => item.request_id === command.request_id);
          if (added.length !== 1) throw new WorkerError("notify", "New task command did not read back.");
          toDo.push(added[0]);
          result = "applied";
        } else if (row && command.action === "add" &&
            TABS.ToDo.every(key => row[key] === fields[key])) {
          result = "applied";
        } else if (row && ["open", "review"].includes(row.state) && row.updated_at === command.expected &&
            !routingExcluded(env.config, row)) {
          // A calendar link lives in the applied command ledger. Only the row revision changes.
          const changes = command.action === "calendar_meeting"
            ? (caseIds.has(row.case) && calendarMeetingFields(fields) ? {} : null)
            : routingCommandChanges(command.action, fields, command.command_id);
          if (changes) {
            const effectiveDueChange = command.action === "set_task" && changes.due_date !== row.due_date;
            const next = {...row, ...changes, updated_at: stamp};
            data.push({range: "ToDo!A" + row._row + ":P" + row._row, values: [TABS.ToDo.map(key => next[key])]});
            Object.assign(row, next);
            result = effectiveDueChange ? "due_changed" : "applied";
          }
        }
      }
    }
    data.push({range: ROUTING_COMMANDS + "!F" + command._row + ":G" + command._row, values: [[result, stamp]]});
    Sheets.Spreadsheets.Values.batchUpdate({valueInputOption: "RAW", data}, sheetId);
    finished.set(command.command_id, {...command, state: result});
  }
}

function validRoutingCommandId(command) {
  return command.command_id === sha256Hex(JSON.stringify([command.action, command.request_id, command.expected, command.payload]));
}

function calendarMeetingFields(fields) {
  if (!routingObject(fields) || Object.keys(fields).length !== 2) return false;
  if (fields.event_key === null && fields.ends_at === null) return true;
  if (typeof fields.event_key !== "string" || !/^[a-f0-9]{64}$/.test(fields.event_key) ||
      typeof fields.ends_at !== "string" ||
      !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(fields.ends_at)) return false;
  const end = new Date(fields.ends_at);
  return Number.isFinite(end.getTime()) && end.toISOString() === fields.ends_at;
}

function calendarMeetingEnds(commands) {
  const ends = new Map();
  const applied = new Set();
  for (const command of commands) {
    if (command.action !== "calendar_meeting" || command.state !== "applied" ||
        applied.has(command.command_id) || !/^[a-f0-9]{24}$/.test(command.request_id) ||
        !validRoutingCommandId(command)) continue;
    applied.add(command.command_id);
    let fields;
    try { fields = JSON.parse(command.payload); } catch (_error) { /* Keep the item visible. */ }
    if (calendarMeetingFields(fields) && fields.ends_at !== null) {
      ends.set(command.request_id, Date.parse(fields.ends_at));
    } else {
      ends.delete(command.request_id);
    }
  }
  return ends;
}

function applyReminderCommand(sheetId, command, caseIds, stamp) {
  const id = command.request_id;
  if ((id && !caseIds.has(id)) || command.payload !== "{}" || !/^[1-9][0-9]*$/.test(command.expected)) return "rejected";
  const audit = "reminder-" + command.command_id;
  const history = checkedRoutingTab(sheetId, ROUTING_POLICY);
  const current = routingPolicy(sheetId);
  // If the process stopped after appending the policy, confirm that same command instead of appending again.
  if (history.some(row => row.audit === audit && Number(row.revision) === Number(command.expected) + 1)) return "applied";
  if (!current.policy.reminders) return "controls_unavailable";
  if (String(current.revision) !== command.expected) return "stale_routing_revision";
  const paused = command.action === "pause_reminders";
  const old = reminderControl(current.policy, id);
  if (Boolean(old?.paused) === paused) return "unchanged";
  const policy = current.policy;
  const controls = policy.reminders;
  const entry = {paused, changed_at: stamp};
  if (id) controls.cases = {...controls.cases, [id]: entry};
  else controls.global = entry;
  policy.reminders = controls;
  appendRows(sheetId, ROUTING_POLICY, [{revision: String(current.revision + 1), activated_at: stamp,
    cutoff: current.cutoff, audit, policy: JSON.stringify(policy)}]);
  if (routingPolicy(sheetId).revision !== current.revision + 1) {
    throw new WorkerError("notify", "Reminder control did not read back.");
  }
  return "applied";
}

function applyRouteCommand(env, command, now) {
  const id = command.request_id;
  let fields;
  try { fields = JSON.parse(command.payload); } catch (_error) { return "rejected"; }
  if (!routingId(id) || !/^[1-9][0-9]*$/.test(command.expected) || !routingObject(fields) ||
      Object.keys(fields).length !== 1 || !(fields.connection === null || routingId(fields.connection))) {
    return "rejected";
  }
  const sheetId = env.ids.sheetId;
  const audit = "route-command-" + command.command_id;
  const current = routingPolicy(sheetId);
  if (checkedRoutingTab(sheetId, ROUTING_POLICY).some(row => row.audit === audit &&
      Number(row.revision) === Number(command.expected) + 1)) return "applied";
  if (!current.policy.reminders) return "controls_unavailable";
  if (String(current.revision) !== command.expected) return "stale_routing_revision";
  const policy = current.policy;
  const old = routingOwn(policy.audiences, id);
  if (!old || routingOwn(policy.legacy, id) || !routingMembership(old)) return "rejected";
  const stamp = now.toISOString();
  let next = {...old, selection: null, bindingRevision: ""};
  if (fields.connection !== null) {
    const connections = routingOwn(policy.connections || {}, id);
    const group = connections && routingOwn(connections, fields.connection);
    if (!group || !sameRoutingRecipients(old, group)) return "connection_unverified";
    const scope = routingScope(env, id, group, checkedRoutingTab(sheetId, ROUTING_PROOFS), false, now);
    if (!scope || scope.off) return "connection_unverified";
    for (const [otherId, other] of Object.entries(policy.audiences).concat(Object.entries(policy.legacy))) {
      if (otherId === id || !other?.selection || sameRoutingRecipients(group, other)) continue;
      const target = selection => JSON.stringify([selection.channel, selection.workspace, selection.conversation]);
      const isLegacy = Boolean(routingOwn(policy.legacy, otherId));
      if (target(group.selection) === target(other.selection) ||
          scope.binding.url === routingBinding(env, other.selection, isLegacy)?.url) return "connection_conflict";
    }
    const {selection, bindingRevision, membershipEvidence, membershipUntil, slackMembership} = group;
    next = {...old, selection, bindingRevision, membershipEvidence, membershipUntil, slackMembership};
  }
  const changed = next.bindingRevision !== old.bindingRevision ||
    JSON.stringify(next.selection) !== JSON.stringify(old.selection);
  if (!changed && next.membershipEvidence === old.membershipEvidence &&
      next.membershipUntil === old.membershipUntil && next.slackMembership === old.slackMembership) return "unchanged";
  if (changed) {
    next.route = "r" + (current.revision + 1);
    next.since = old.selection && next.selection ? old.since : stamp;
  }
  policy.audiences = {...policy.audiences, [id]: next};
  appendRows(sheetId, ROUTING_POLICY, [{revision: String(current.revision + 1), activated_at: stamp,
    cutoff: current.cutoff, audit, policy: JSON.stringify(policy)}]);
  if (routingPolicy(sheetId).revision !== current.revision + 1) {
    throw new WorkerError("notify", "Selected route did not read back.");
  }
  return "applied";
}

function routingCommandChanges(action, fields, id) {
  if (action === "suppress") return {state: NO_REPLY_NEEDED, last_evidence_id: "command:" + id};
  if (action === "close" && typeof fields.evidence === "string" && /^[A-Za-z0-9_-]{6,64}$/.test(fields.evidence)) {
    return {state: "closed", last_evidence_id: "card:" + fields.evidence};
  }
  if (action === "set_task" && typeof fields.task === "string" && /^[^=+@-][^\r\n]{0,119}$/.test(fields.task) &&
      typeof fields.due_date === "string" && (!fields.due_date || /^\d{4}-\d{2}-\d{2}$/.test(fields.due_date))) {
    return {task: fields.task, due_date: fields.due_date};
  }
  return null;
}
