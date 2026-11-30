/**
 * Tokenomics session-context plugin for OpenCode.
 *
 * OpenCode is the one supported agent that does not run hooks as subprocesses:
 * it loads JavaScript plugins in-process. So this is a shim, not a second
 * implementation -- it reshapes the plugin callback into the same JSON the
 * subprocess hook already reads and spawns it, which keeps exactly one copy of
 * the attribution logic in the repo.
 *
 * Install: copy to ~/.config/opencode/plugins/ (or .opencode/plugins/) and set
 * TOKENOMICS_HOOK_PATH to the hook. Without that variable the plugin does nothing,
 * which is the right failure mode for a half-finished install.
 */

import { spawn } from "node:child_process";

const HOOK = process.env.TOKENOMICS_HOOK_PATH;
const PYTHON = process.env.TOKENOMICS_PYTHON || "python3";
const TIMEOUT_MS = 5000;

// Writes go through a before/after pair so the snapshot brackets them. Read-only
// tools are skipped: a pair per grep would snapshot the worktree constantly and
// find nothing changed, which is pure latency on every tool call.
const WRITES = new Set(["edit", "write", "patch", "multiedit", "notebookedit", "bash"]);

function call(phase, body) {
  if (!HOOK) return Promise.resolve();

  return new Promise((resolve) => {
    let child;
    try {
      child = spawn(PYTHON, [HOOK, "--agent", "opencode", "--phase", phase], {
        stdio: ["pipe", "ignore", "ignore"],
      });
    } catch {
      return resolve();
    }

    // Never let telemetry outlive or block the tool call it is measuring.
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve();
    };
    const timer = setTimeout(() => {
      try {
        child.kill();
      } catch {
        /* already gone */
      }
      finish();
    }, TIMEOUT_MS);

    child.on("error", finish);
    child.on("exit", finish);
    try {
      child.stdin.on("error", finish);
      child.stdin.end(JSON.stringify(body));
    } catch {
      finish();
    }
  });
}

function payload(input, event) {
  return {
    session_id: input.sessionID,
    hook_event_name: event,
    tool_name: input.tool,
    // Deliberately empty: which lines the agent changed is read back from git,
    // not from the tool arguments, so the arguments never need to be inspected.
    tool_input: {},
  };
}

export const TokenomicsPlugin = async ({ directory }) => ({
  "tool.execute.before": async (input) => {
    if (!WRITES.has(input.tool)) return;
    await call("snapshot", { ...payload(input, "PreToolUse"), cwd: directory });
  },

  "tool.execute.after": async (input) => {
    if (!WRITES.has(input.tool)) return;
    await call("settle", { ...payload(input, "PostToolUse"), cwd: directory });
  },
});
