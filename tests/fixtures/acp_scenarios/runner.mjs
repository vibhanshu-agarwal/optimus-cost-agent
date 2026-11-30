// Drives one ACP scenario against an agent through the independent acpx runtime (#748) and records what happened.
// acpx owns the protocol: this file builds and parses no JSON-RPC. It scripts the answer to each permission request,
// mode/config changes and cancels, and records acpx's events and every workspace file (outside .git and .optimus) after
// each step. Expectations live in the pytest suite (tests/e2e/acp/test_acpx_runtime_scenarios.py), not here.
// Usage: node runner.mjs <scenario.json> <workspace> <agent-launcher> <out-dir>
// Exit codes: 0 recorded (results.json written), 2 driver error (results.json carries the error).
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const packageRoot = path.join(import.meta.dirname, "node_modules", "acpx");
const { createAcpRuntime, createAgentRegistry, createFileSessionStore } = await import(pathToFileURL(path.join(packageRoot, "dist", "runtime.js")).href);

const [scenarioPath, workspace, launcher, outDir] = process.argv.slice(2);
const scenario = JSON.parse(fs.readFileSync(scenarioPath, "utf8"));
fs.mkdirSync(outDir, { recursive: true });
const wire = fs.createWriteStream(path.join(outDir, "wire.ndjson"));
const record = {
  scenario: scenario.name,
  acpxVersion: JSON.parse(fs.readFileSync(path.join(packageRoot, "package.json"), "utf8")).version,
  steps: [],
  error: null,
};

// Every entry outside .git and .optimus: a file maps to its text, a directory (empty or not) to null under "name/", and any
// other entry type (symlink, junction, device) to "<other>", so nothing in the workspace goes unrecorded.
function workspaceFiles(dir = workspace, prefix = "", files = Object.create(null)) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
    if (!prefix && (entry.name === ".git" || entry.name === ".optimus")) continue;
    const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (entry.isFile()) files[rel] = fs.readFileSync(path.join(dir, entry.name), "utf8");
    else if (entry.isDirectory() && !entry.isSymbolicLink()) {
      files[`${rel}/`] = null;
      workspaceFiles(path.join(dir, entry.name), rel, files);
    } else files[rel] = "<other>";
  }
  return files;
}

const runtime = createAcpRuntime({
  cwd: workspace,
  sessionStore: createFileSessionStore({ stateDir: path.join(outDir, "acpx-state") }),
  agentRegistry: createAgentRegistry({ overrides: { agent: [launcher] } }),
  permissionMode: "deny-all", // a request no step scripts is denied
  nonInteractivePermissions: "deny",
  timeoutMs: scenario.timeoutMs ?? 180000,
  onAcpMessage: (direction, message) => wire.write(JSON.stringify({ at: new Date().toISOString(), direction, message }) + "\n"),
});

async function promptStep(handle, step) {
  const permissions = [];
  let turn;
  let cancelError = null;
  const onPermissionRequest = async (request, { signal }) => {
    permissions.push({
      title: request.raw.toolCall?.title ?? null,
      options: request.raw.options.map((option) => ({ optionId: option.optionId, kind: option.kind })),
      answered: step.cancel === "on_permission" ? "cancel-turn" : step.answer ?? null,
    });
    if (step.cancel === "on_permission") {
      // cancel the turn and keep this question open until acpx aborts it: no scripted answer is ever sent
      const aborted = signal.aborted ? Promise.resolve() : new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }));
      await turn.cancel({ reason: "scenario cancel" }).catch((error) => { cancelError = String(error?.stack ?? error); });
      await aborted;
      return undefined;
    }
    return step.answer === undefined ? undefined : { outcome: "selected", optionId: step.answer };
  };
  const started = Date.now();
  turn = runtime.startTurn({ handle, text: step.prompt, mode: "prompt", requestId: `${step.id}-${started}`, onPermissionRequest });
  const text = [];
  const usage = [];
  for await (const event of turn.events) {
    if (event.type === "text_delta" && event.stream !== "thought") text.push(event.text);
    if (event.type === "status" && event.tag === "usage_update") usage.push({ used: event.used ?? null, size: event.size ?? null, cost: event.cost ?? null });
  }
  const result = await turn.result;
  return { permissions, text: text.join(""), usage, result, cancelError, seconds: (Date.now() - started) / 1000 };
}

let handle;
try {
  handle = await runtime.ensureSession({ sessionKey: `${scenario.name}-${Date.now()}`, agent: "agent", mode: "persistent", cwd: workspace });
  for (const step of scenario.steps) {
    let row;
    if (step.prompt !== undefined) row = await promptStep(handle, step);
    else if (step.set_mode !== undefined) row = (await runtime.setMode({ handle, mode: step.set_mode }), {});
    else if (step.set_config !== undefined) row = (await runtime.setConfigOption({ handle, key: step.set_config.key, value: step.set_config.value }), {});
    else throw new Error(`step ${step.id}: no action`);
    record.steps.push({ id: step.id, ...row, files: workspaceFiles() });
  }
} catch (error) {
  record.error = String(error?.stack ?? error);
} finally {
  if (handle) await runtime.close({ handle, reason: "scenario done", discardPersistentState: true }).catch(() => {}); // Optimus has no session/close
  await runtime.shutdown?.();
  await new Promise((resolve) => wire.end(resolve));
  fs.writeFileSync(path.join(outDir, "results.json"), JSON.stringify(record, null, 2));
  process.exitCode = record.error ? 2 : 0;
}
