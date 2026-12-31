// Inert ACP responder for the #772 transport test. Its reports contain booleans only.
import readline from "node:readline";
import { spawnSync } from "node:child_process";

const [mode, flag, value] = process.argv.slice(2);
const expected = flag === "--diagnostic-grant-id" ? "diag_" + "a".repeat(24) : "p996_" + "A".repeat(43);
const inherited = Object.values(process.env).some((item) => item.includes(expected));
const grandchild = spawnSync(process.execPath, ["-e", [
  "const parts = [...process.argv, ...Object.values(process.env)];",
  "process.exit(parts.some(s => /p996_[A-Z0-9_-]{43}|diag_[0-9a-f]{24}/.test(s)) ? 8 : 0);",
].join("\n")], { windowsHide: true });
const lines = readline.createInterface({ input: process.stdin });
if (mode === "agent-stderr") process.stderr.write(value + "\n");

for await (const line of lines) {
  const { method, id, params } = JSON.parse(line);
  const send = (result, done) => process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result }) + "\n", done);
  if (method === "initialize") send({ protocolVersion: 1, agentCapabilities: {} });
  if (method === "session/new") {
    send({
      sessionId: "synthetic-session",
      transportChecks: {
        intended: value === expected,
        inherited,
        grandchildExit: grandchild.status,
        workspace: params.cwd === process.cwd(),
      },
    }, mode === "disconnect" ? () => process.exit(0) : undefined);
  }
  if (method === "session/prompt") {
    send({ stopReason: "end_turn", ...(mode === "echo" ? { untrustedEcho: value } : {}) });
  }
}
