// #772. The Python launcher gives fd 0 only the bounded handle. acpx owns ACP and all agent I/O.
import { readFileSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const [modulePath, workspace, flag, timeout, prompt, executable, ...agentArguments] = process.argv.slice(2);
const patterns = {
  "--launch-approval-id": /^p996_[A-Za-z0-9_-]{43}$/,
  "--diagnostic-grant-id": /^diag_[0-9a-f]{24}$/,
};
const agent = "optimus-one-shot";
let runtime;
let attempts = 0;
let promptId;
let sawStop = false;
let leaked = false;
const fail = () => {
  process.exitCode = 2;
};
const samePath = (left, right) => {
  const canonical = (value) => {
    const normalized = path.resolve(value);
    return process.platform === "win32" ? normalized.toLowerCase() : normalized;
  };
  return canonical(left) === canonical(right);
};

// Invalid protocol lines and startup exceptions can include child-supplied text. Only export the
// observed ACP records below and our fixed failure indication.
console.error = () => {};
console.warn = () => {};

try {
  const handle = readFileSync(0, "utf8");
  if (!Object.hasOwn(patterns, flag) || !patterns[flag].test(handle) || handle.length !== (flag === "--launch-approval-id" ? 48 : 29)) {
    throw new Error("Invalid one-shot handoff");
  }
  const args = [...agentArguments, flag, handle];
  const { createAcpRuntime, createAgentRegistry } = await import(pathToFileURL(modulePath).href);
  const records = new Map();
  runtime = createAcpRuntime({
    cwd: workspace,
    agentRegistry: createAgentRegistry({ overrides: { [agent]: [executable, ...args] } }),
    // Retain only this client's fresh session, in memory, through its single turn.
    sessionStore: {
      async load(id) { return records.get(id); },
      async save(record) { records.set(record.acpxRecordId, record); },
    },
    permissionMode: "approve-all",
    verbose: false,
    timeoutMs: Number(timeout),
    processLifecycle: {
      onBeforeSpawn(launch) {
        if (++attempts !== 1 || launch.scope.kind !== "runtime-session" || !samePath(launch.command, executable) || !samePath(launch.cwd, workspace) ||
            launch.args.length !== args.length || launch.args.some((arg, index) => arg !== args[index])) {
          throw new Error("Unexpected one-shot launch");
        }
      },
    },
    onAcpMessage(direction, message) {
      const row = JSON.stringify(message);
      if (row.includes(handle)) {
        leaked = true;
        return;
      }
      if (direction === "outbound" && message.method === "session/prompt") promptId = message.id;
      if (direction === "inbound" && Number.isInteger(promptId) && message.id === promptId &&
          typeof message.result?.stopReason === "string") sawStop = true;
      process.stdout.write(row + "\n");
    },
  });
  const session = await runtime.ensureSession({ agent, sessionKey: agent, mode: "oneshot" });
  const turn = runtime.startTurn({ handle: session, text: prompt, mode: "prompt", requestId: agent });
  for await (const _event of turn.events) {
    // ACPX may apply backpressure until the owner drains the turn's event stream.
  }
  const outcome = await turn.result;
  if (outcome.status !== "completed" || !outcome.stopReason || !sawStop || attempts !== 1 || leaked) fail();
} catch {
  fail();
} finally {
  try {
    await runtime?.shutdown();
  } catch {
    fail();
  }
}

if (process.exitCode) process.stderr.write("acpx one-shot session failed\n");
