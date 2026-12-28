// Drives one ACP scenario against an agent through the independent acpx runtime (#748) and records what happened.
// acpx owns the protocol: this file builds and parses no JSON-RPC. It answers a turn's permission requests in order from
// the step's "answers" (a request beyond them is denied), changes modes and config options, cancels at a named point
// ("on_permission": while a request is pending; "in_model_call": while the stub holds this step's delayed reply;
// "in_dependency_read": while the fixture Gateway holds a dependency request), answers a permission late on request
// ("answer_after_run_deadline", Plan 12.17 A2), writes files into the workspace before answering ("write_before_answer",
// Plan 12.17 A2: a bound input changes while permission is pending), and
// records acpx's events and every workspace file (outside .git and .optimus) after each step. Expectations live in the
// scenario file and are checked by the pytest suite (tests/e2e/acp/test_acpx_runtime_scenarios.py), not here.
// Usage: node runner.mjs <scenario.json> <workspace> <agent-launcher> <out-dir>
// Exit codes: 0 recorded (results.json written), 2 driver error (results.json carries the error).
import fs from "node:fs";
import { spawn } from "node:child_process";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { lateWindow } from "./late_release.mjs";

const packageRoot = path.join(import.meta.dirname, "node_modules", "acpx");
const { createAcpRuntime, createAgentRegistry } = await import(pathToFileURL(path.join(packageRoot, "dist", "runtime.js")).href);

const [scenarioPath, workspace, launcher, outDir, lockPython, lockPath, lockHelper] = process.argv.slice(2);
const scenario = JSON.parse(fs.readFileSync(scenarioPath, "utf8"));
fs.mkdirSync(outDir, { recursive: true });
const wire = fs.createWriteStream(path.join(outDir, "wire.ndjson"));
const record = {
  scenario: scenario.name,
  acpxVersion: JSON.parse(fs.readFileSync(path.join(packageRoot, "package.json"), "utf8")).version,
  steps: [],
  error: null,
};

// The suite launches one acpx process per scenario and records its protocol evidence below. Keep that process's
// caller-owned session records in memory: the public AcpSessionStore contract is unchanged, and no session-store
// filesystem rename is needed on this Windows evidence path.
const sessionRecords = new Map();
const sessionStore = {
  async load(sessionId) {
    const sessionRecord = sessionRecords.get(sessionId);
    return sessionRecord === undefined ? undefined : structuredClone(sessionRecord);
  },
  async save(sessionRecord) {
    sessionRecords.set(sessionRecord.acpxRecordId, structuredClone(sessionRecord));
  },
};

// Every entry outside .git and .optimus: a file maps to its text, a directory (empty or not) to "<dir>" under "name/", and
// any other entry type (symlink, junction, device) to "<other>", so nothing in the workspace goes unrecorded.
function workspaceFiles(dir = workspace, prefix = "", files = Object.create(null)) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
    if (!prefix && (entry.name === ".git" || entry.name === ".optimus")) continue;
    const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (entry.isFile()) files[rel] = fs.readFileSync(path.join(dir, entry.name), "utf8");
    else if (entry.isDirectory() && !entry.isSymbolicLink()) {
      files[`${rel}/`] = "<dir>";
      workspaceFiles(path.join(dir, entry.name), rel, files);
    } else files[rel] = "<other>";
  }
  return files;
}

let lockChild;
let lockDone;
let lockError = null;
let lockReleased = false;
let lockStderr = "";
let sessionRequestId;
const refusal = scenario.setup_refusal === "lock_contention";
if (refusal && (!lockPython || !lockPath || !lockHelper)) throw new Error("refusal requires explicit lock helper arguments");
async function acquireLock() {
  if (lockChild) throw new Error("more than one setup permission request");
  lockChild = spawn(lockPython, ["-I", lockHelper, lockPath, "15"], { stdio: ["pipe", "pipe", "pipe"] });
  lockDone = new Promise((resolve) => lockChild.once("close", resolve));
  lockChild.stdin.on("error", (error) => { lockError ??= String(error); });
  lockChild.stderr.on("data", (chunk) => { lockStderr += chunk.toString(); });
  await new Promise((resolve, reject) => {
    let output = "";
    const timer = setTimeout(() => reject(new Error("lock acquisition timed out")), 5000);
    lockChild.once("error", (error) => { clearTimeout(timer); reject(error); });
    lockChild.once("exit", () => { clearTimeout(timer); reject(new Error("lock helper exited before acquisition")); });
    lockChild.stdout.on("data", (chunk) => {
      output += chunk.toString();
      if (output.includes("released")) lockReleased = true;
      if (output.includes("\n")) { clearTimeout(timer); output.trim() === "acquired" ? resolve() : reject(new Error("unexpected lock helper output")); }
    });
  });
  record.lockAcquired = true;
}
const runtime = createAcpRuntime({
  cwd: workspace,
  mcpServers: refusal ? [{ type: "http", name: "tools", url: "https://mcp.example.com/v1", headers: [] }] : [],
  onPermissionRequest: refusal ? async (request) => {
    try {
      await acquireLock();
      const option = request.raw.options.find((item) => item.kind === "allow_once");
      if (!option) throw new Error("no allow_once option");
      return { outcome: "selected", optionId: option.optionId };
    } catch (error) { lockError = String(error); record.lockError = lockError; return undefined; }
  } : undefined,
  sessionStore,
  agentRegistry: createAgentRegistry({ overrides: { agent: [launcher] } }),
  permissionMode: "deny-all", // a request no step scripts is denied
  nonInteractivePermissions: "deny",
  timeoutMs: scenario.timeoutMs ?? 180000,
  onAcpMessage: (direction, message) => {
    wire.write(JSON.stringify({ at: new Date().toISOString(), direction, message }) + "\n");
    if (direction === "outbound" && message.method === "session/new") sessionRequestId = message.id;
    if (refusal && direction === "inbound" && message.id === sessionRequestId && !message.method) {
      record.lockHeldAtReply = lockChild?.exitCode === null && !lockReleased;
      lockChild?.stdin.end();
    }
  },
});

const stubLog = path.join(outDir, "stub-requests.ndjson");
const parse = (line) => { try { return JSON.parse(line); } catch { return null; } }; // the stub may be mid-write
const stubRows = () => (fs.existsSync(stubLog) ? fs.readFileSync(stubLog, "utf8").split("\n").map(parse).filter(Boolean) : []);
// Plan 12.17 Task 6: the fixture Gateway's record (tests/support/gateway_dependency_fixture.py) and Optimus's own debug trace
const rowsOf = (file) => (fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").map(parse).filter(Boolean) : []);
const fixtureRows = () => rowsOf(path.join(outDir, "fixture-gateway.ndjson"));
const traceRows = () => rowsOf(path.join(outDir, "debug-acp.ndjson"));
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// A2 by a real wait: wait for the window lateWindow (late_release.mjs) computes, then answer; outside it answer nothing
async function lateRelease(step, startedMs, signal) {
  const facts = lateWindow(traceRows(), startedMs, step.answer_after_run_deadline);
  if (facts.error) return facts;
  while (Date.now() < facts.release_ms && !signal.aborted) await sleep(Math.min(1000, facts.release_ms - Date.now()));
  if (signal.aborted) return { ...facts, error: "the request was withdrawn before the release" };
  return { ...facts, answered_at_ms: Date.now() };
}

// The reply an "in_model_call" step cancels in: this step's expected call whose scripted reply has a delay, at its position
// in the script (counted over every earlier expected call of the same kind and case).
function heldTarget(stepIndex) {
  const seen = {};
  for (const [index, step] of scenario.steps.entries()) {
    for (const call of step.expect?.calls ?? []) {
      if (call === "answer") continue; // a permission-answer marker, not an upstream call
      const [kind, name] = call.split(" ");
      const position = seen[call] ?? 0;
      seen[call] = position + 1;
      if (index === stepIndex && scenario.stub[name]?.[kind]?.[position]?.delay) return { kind, case: name, index: position };
    }
  }
  return null;
}

// Plan 12.16 Task 5: values a step captured from its text ("capture"), filled into later prompts as {{name}}.
const captured = Object.create(null); // no prototype: {{constructor}} is not a captured name
const pad = (text, size = 0) => text + " .".repeat(Math.max(0, Math.ceil((size - text.length) / 2))); // Plan 12.22 v2
const fill = (text) => text.replace(/\{\{([a-z_]{1,32})\}\}/g, (whole, name) => captured[name] ?? whole);

async function promptStep(handle, step, stepIndex) {
  const permissions = [];
  const answers = [...(step.answers ?? [])];
  let turn;
  let cancelError = null;
  let late = null; // "answer_after_run_deadline": the release facts, or why nothing was answered
  let wrote = null; // "write_before_answer": the paths written, once, when the first request arrived
  const cancelTurn = () => turn.cancel({ reason: "scenario cancel" }).catch((error) => { cancelError = String(error?.stack ?? error); });
  const onPermissionRequest = async (request, { signal }) => {
    const answer = step.cancel === "on_permission" ? "cancel-turn" : answers.shift() ?? null;
    permissions.push({
      title: request.raw.toolCall?.title ?? null,
      options: request.raw.options.map((option) => ({ optionId: option.optionId, kind: option.kind })),
      answered: answer,
    });
    if (step.cancel === "on_permission") {
      // cancel the turn and keep this question open until acpx aborts it: no scripted answer is ever sent
      const aborted = signal.aborted ? Promise.resolve() : new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }));
      await cancelTurn();
      await aborted;
      return undefined;
    }
    if (step.write_before_answer !== undefined && wrote === null) {
      wrote = Object.keys(step.write_before_answer).sort();
      for (const rel of wrote) fs.writeFileSync(path.join(workspace, ...rel.split("/")), step.write_before_answer[rel], "utf8");
    }
    if (answer === null) return undefined;
    if (step.answer_after_run_deadline !== undefined && late === null) {
      late = await lateRelease(step, started, signal);
      if (late.error) return undefined; // never approved outside the window
    }
    // "kind:<kind>" answers with the request's option of that kind (its id carries a fresh nonce); none such is denied
    const chosen = answer.startsWith("kind:") ? request.raw.options.find((option) => option.kind === answer.slice(5))?.optionId : answer;
    return chosen === undefined ? undefined : { outcome: "selected", optionId: chosen };
  };
  const heldCount = () => fixtureRows().filter((row) => row.event === "held").length;
  const heldBefore = heldCount(); // before the turn starts, or its own hold could be counted as an earlier one
  const started = Date.now();
  turn = runtime.startTurn({ handle, text: pad(fill(step.prompt), step.pad_to), mode: "prompt", requestId: `${step.id}-${started}`, onPermissionRequest });
  let ended = false;
  // "in_model_call": cancel only while the stub holds this step's own scripted reply, admitted and not yet delivered
  const target = step.cancel === "in_model_call" ? heldTarget(stepIndex) : null;
  const same = (row) => row.kind === target.kind && row.case === target.case && row.index === target.index;
  const canceller = step.cancel !== "in_model_call" ? null : (async () => {
    if (target === null) { cancelError = "no held reply is scripted for this step"; return; }
    while (!ended && !stubRows().some((row) => row.held && same(row))) await new Promise((resolve) => setTimeout(resolve, 50));
    const rows = stubRows();
    if (!rows.some((row) => row.held && same(row))) cancelError = "the turn ended before the stub held its reply";
    else if (rows.some((row) => row.event && same(row))) cancelError = "the held reply was settled before the cancel"; // the suite re-checks this from the write window
    else await cancelTurn();
  })();
  // "in_dependency_read": cancel once the fixture Gateway holds the scenario's designated dependency request
  const readCanceller = step.cancel !== "in_dependency_read" ? null : (async () => {
    while (!ended && heldCount() === heldBefore) await sleep(50);
    if (heldCount() === heldBefore) cancelError = "the turn ended before the fixture Gateway held its request";
    else await cancelTurn();
  })();
  const text = [];
  const usage = [];
  const tests = [];
  for await (const event of turn.events) {
    if (event.type === "tool_call" && event.title === "test_runner" && event.status === "completed") {
      tests.push(event.content?.[0]?.content?.text ?? "");
    }
    if (event.type === "text_delta" && event.stream !== "thought") text.push(event.text);
    if (event.type === "status" && event.tag === "usage_update") usage.push({ used: event.used ?? null, size: event.size ?? null, cost: event.cost ?? null });
  }
  const result = await turn.result;
  ended = true;
  await canceller;
  await readCanceller;
  return { permissions, text: text.join(""), usage, result, cancelError, late, wrote, tests, seconds: (Date.now() - started) / 1000 };
}

function isMemoryRead(row) {
  return !row.permissions.length && !row.usage.length && row.result.stopReason === "end_turn" && row.result._meta?.outcome == null;
}

async function observePrompt(handle, step, index) {
  const deadline = Date.now() + 30000;
  const observations = [];
  let row = await promptStep(handle, step, index);
  while (step.until_text && !row.text.includes(fill(step.until_text)) && Date.now() < deadline) {
    if (!isMemoryRead(row)) break;
    observations.push(row);
    await sleep(200);
    row = await promptStep(handle, step, index);
  }
  for (const [name, pattern] of Object.entries(step.capture ?? {})) {
    const match = row.text.match(new RegExp(pattern));
    if (match) captured[name] = match[1];
  }
  return { ...row, observations, captured: { ...captured } };
}

// Release only after this prompt returned, then allow the next step once the stub delivered the scripted extraction.
async function settleBackground(call) {
  const [kind, name] = call.split(" ");
  await sleep(2); // Keep the release beyond the reply stamp's whole millisecond.
  fs.writeFileSync(path.join(outDir, `release-${kind}-${name}`), "", { flag: "wx" });
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    const settled = stubRows().find(row => row.event && row.kind === kind && row.case === name && row.index === 0);
    if (settled?.event === "sent" && settled.status === 200) {
      await sleep(2); // Keep the next prompt beyond the settlement's recorded instant.
      return;
    }
    if (settled) throw new Error(`Background call ${call} did not deliver its reply: ${JSON.stringify(settled)}`);
    await sleep(50);
  }
  throw new Error(`No settlement recorded for background call ${call}`);
}

let handle;
try {
  handle = await runtime.ensureSession({ sessionKey: `${scenario.name}-${Date.now()}`, agent: "agent", mode: "persistent", cwd: workspace });
  for (const [index, step] of scenario.steps.entries()) {
    let row;
    if (step.prompt !== undefined) row = await observePrompt(handle, step, index);
    else if (step.set_mode !== undefined) row = (await runtime.setMode({ handle, mode: step.set_mode }), {});
    else if (step.set_config !== undefined) row = (await runtime.setConfigOption({ handle, key: step.set_config.key, value: step.set_config.value }), {});
    else throw new Error(`step ${step.id}: no action`);
    record.steps.push({ id: step.id, ...row, files: workspaceFiles() });
    if (scenario.fresh_project && index === 0 && (!isMemoryRead(row) || !row.text.includes(step.expect.text))) {
      throw new Error(`Step ${step.id}: the fresh project's empty catalogue was not confirmed`);
    }
    if (step.until_text && (
      !isMemoryRead(row) || !row.text.includes(fill(step.until_text)) ||
      Object.keys(step.capture ?? {}).some(name => !(name in row.captured))
    )) {
      throw new Error(`Step ${step.id}: required evidence did not appear in /memory`);
    }
    if (step.expect?.test_exit !== undefined && (
      row.result.stopReason !== step.expect.stop[0] || row.result._meta?.outcome !== step.expect.stop[1] ||
      row.permissions.length !== 1 || row.permissions[0].answered !== "approve" ||
      row.tests.length !== 1 || !row.tests[0].endsWith(` exit=${step.expect.test_exit}`)
    )) {
      throw new Error(`Step ${step.id}: the single approved TEST did not report exit ${step.expect.test_exit}`);
    }
    if (step.expect?.background) await settleBackground(step.expect.background);
  }
} catch (error) {
  record.error = String(error?.stack ?? error);
  record.lockError = lockError;
} finally {
  lockChild?.stdin.end();
  if (lockDone) {
    const waitForClose = (ms) => new Promise((resolve) => {
      const timer = setTimeout(() => resolve(false), ms);
      lockDone.then(() => { clearTimeout(timer); resolve(true); });
    });
    if (!(await waitForClose(17000))) { lockChild.kill(); await waitForClose(2000); }
  }
  if (lockChild) { record.lockExit = lockChild.exitCode; record.lockStderr = lockStderr; record.lockError = lockError; }
  if (handle) await runtime.close({ handle, reason: "scenario done", discardPersistentState: true }).catch(() => {}); // Optimus has no session/close
  await runtime.shutdown?.();
  await new Promise((resolve) => wire.end(resolve));
  fs.writeFileSync(path.join(outDir, "results.json"), JSON.stringify(record, null, 2));
  process.exitCode = record.error ? 2 : 0;
}
