/**
 * Tokenomics session-context plugin for dsh (DeepSeek Harness).
 *
 * dsh loads Cordis plugins in-process rather than running hooks as
 * subprocesses, so this is a shim, not a second implementation: it reshapes
 * the two things dsh gives a plugin -- the `tools/pre-execute` /
 * `tools/post-execute` waterfalls and `agent/session-start` -- into the same
 * JSON the subprocess hook (`cc_context.py`) already reads, and spawns it.
 * That keeps exactly one copy of the attribution logic in the repo.
 *
 * It does a second job dsh's other adapters do not need to: dsh's own
 * session-telemetry-otel exporter uploads the *full* session-log record by
 * default -- assistant text, tool arguments, tool output, the lot -- with no
 * redaction rule mounted unless a deployment adds one (see
 * `@deepseek-ai/dsh-session-telemetry-otel`'s default-off Agent Note; the
 * `mode: FULL` we ask customers to set is the harness's own opt-in for that
 * export, distinct from anything this file does). Tokenomics never holds prompt or
 * code content (invariant #9 in CLAUDE.md), so the reduction has to happen on
 * the laptop, before the record ever leaves the process -- the backend's
 * strip-at-the-boundary step is a second guard, not the first one. This
 * plugin mounts a `session-telemetry/record` rule that reduces every record
 * to token counts, tool names and call ids before dsh's exporter batches it.
 * That now includes the per-session panel's timing skeleton: turn/step
 * boundaries (`turn/start`, `turn/end`, `step/start`, `step/end`), the
 * routed model/provider/context-window (`request/context`), and a bare
 * boolean marking the first token-bearing chunk of a step (`assistant/chunk`,
 * reduced through `isTokenDelta` -- never the chunk's own text, reasoning or
 * tool-argument payload).
 *
 * Install: mount by path from `~/.dsh/cordis.patch.yml`
 * (`name: /opt/tokenomics/dsh-tokenomics.mjs`) and set TOKENOMICS_HOOK_PATH to the hook.
 * Without that variable the tool-call side does nothing, which is the right
 * failure mode for a half-finished install; the record-reduction side is
 * unconditional because it costs nothing to always run.
 */

import { spawn } from "node:child_process";

export const name = "tokenomics";

const HOOK = process.env.TOKENOMICS_HOOK_PATH || "/opt/tokenomics/cc_context.py";
const PYTHON = process.env.TOKENOMICS_PYTHON || "python3";
const TIMEOUT_MS = 5000;

// Writes go through a before/after pair so the snapshot brackets them. `pwsh`
// is Windows' bash; both shells and both filesystem-write tools count, and a
// read-only tool (grep, glob, ls) is skipped -- a pair per read would snapshot
// the worktree constantly and find nothing changed, which is pure latency on
// every tool call.
const WRITES = new Set(["write", "edit", "bash", "pwsh"]);

function call(args, body) {
  return new Promise((resolve) => {
    let child;
    try {
      child = spawn(PYTHON, [HOOK, "--agent", "dsh", ...args], {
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

function toolPayload(exec, event) {
  return {
    session_id: exec.agent?.session.header.id ?? "",
    cwd: exec.agent?.session.header.cwd ?? process.cwd(),
    hook_event_name: event,
    tool_name: exec.name,
    // Deliberately empty: which lines the agent changed is read back from
    // git, not from the tool arguments, so the arguments never need to be
    // inspected -- consistent with every other adapter in this repo.
    tool_input: {},
  };
}

function sessionStartPayload(agent) {
  return {
    session_id: agent?.session.header.id ?? "",
    cwd: agent?.session.header.cwd ?? process.cwd(),
    hook_event_name: "SessionStart",
  };
}

/**
 * Reduce a `usage` object to plain fields, or omit it entirely -- an adapter
 * this cannot inspect the model provider's raw shape has no business
 * forwarding it verbatim.
 */
function usageOf(body) {
  return body?.usage;
}

/**
 * Whether a stream chunk carries visible model output -- ported from
 * `isTokenDelta` in dsh's own `packages/llm/llm/src/message.ts` (~lines
 * 251-260), because this plugin cannot import dsh's internals and must not
 * drift from the predicate the harness itself uses to define "first token".
 * Only the boolean this produces ever leaves the process; the chunk's text,
 * reasoning or tool-argument delta is never read into a variable that could
 * be forwarded by mistake.
 */
function isTokenDelta(chunk) {
  if (!chunk || typeof chunk !== "object") return false;
  switch (chunk.type) {
    case "text-delta":
    case "reasoning-delta":
      return chunk.text !== "";
    case "tool-call-delta":
      return chunk.argumentsDelta !== "" || chunk.name !== undefined;
    default:
      return false;
  }
}

/**
 * The redaction rule dsh's telemetry plugin waterfall expects a deployment to
 * mount (see `telemetry-redact-rule.ts` in the dsh test fixtures for the
 * shape this rule follows): read the record, return a new one, never mutate
 * in place. `next()` here is dsh's own record before any reduction --
 * whatever the harness would have exported by default.
 */
function reduce(record) {
  const type = record?.attributes?.["event.type"];
  const body = record?.body ?? {};

  switch (type) {
    case "assistant/message":
      return {
        turn: body.turn,
        step: body.step,
        usage: usageOf(body),
        // The real wire body (confirmed against a live dsh 0.1.1-rc.2 run --
        // see backend/otlp/dialects/dsh.py's matching comment) puts `source`
        // at the top of the body, not nested under `message`; the nested
        // read is kept as a fallback in case a future release moves it back.
        source: {
          provider: body.source?.provider ?? body.message?.source?.provider,
          model: body.source?.model ?? body.message?.source?.model,
        },
        interrupted: body.interrupted,
      };
    case "tool/call":
      return { turn: body.turn, step: body.step, callId: body.callId, name: body.name };
    case "tool/result":
      return {
        turn: body.turn,
        step: body.step,
        // `tool/result`'s own body carries no top-level callId (confirmed
        // against dsh's `core/agent-loop/src/tool-calls.ts`, which appends
        // `{turn, step, message, ...}` with no callId beside it) -- the id
        // that pairs this row with its `tool/call` lives on the assembled
        // `ToolResultMessage`, at `message.source.callId`
        // (`createToolResultMessage` in `packages/llm/llm/src/message.ts`).
        // The flat `body.callId` read is kept as a defensive fallback only.
        callId: body.message?.source?.callId ?? body.callId,
        error: body.error ? { name: body.error.name, code: body.error.code } : undefined,
      };
    case "turn/start":
    case "turn/end":
      return { turn: body.turn };
    case "step/start":
    case "step/end":
      return { turn: body.turn, step: body.step };
    case "request/context":
      return { provider: body.provider, model: body.model, contextWindow: body.contextWindow };
    case "assistant/chunk":
      // Only the first chunk of each (turn, step) ever reaches this rule --
      // dsh's own coordinator (session-telemetry/src/coordinator.ts,
      // captureEvent) drops every later chunk before the waterfall runs. That
      // first chunk is not guaranteed to itself be token-bearing (it could be
      // an empty heartbeat or a bare tool-call-delta with no name/arguments
      // yet), so `firstToken` is only set true when it actually is one --
      // never the chunk content itself.
      return isTokenDelta(body.chunk)
        ? { turn: body.turn, step: body.step, firstToken: true }
        : {};
    default:
      return {};
  }
}

export function apply(ctx) {
  // (a) Reduce every session-telemetry record before dsh's exporter batches
  // it. A throwing rule would withhold the record from export entirely,
  // which is fail-closed -- the wrong body never leaves the machine either
  // way -- so this still only tries to fail closed as a courtesy, not because
  // an unreduced record could otherwise escape.
  ctx.on("session-telemetry/record", (record, next) => {
    try {
      const original = next();
      return { ...original, body: reduce(original) };
    } catch {
      return { ...record, body: {} };
    }
  });

  // (b) Mirror tool calls and session starts to the same hook every other
  // agent in this repo drives, so attribution is computed once.
  ctx.on("agent/session-start", ({ agent }) => {
    // Fire-and-forget: SessionStart context injection is not this adapter's
    // job, and nothing downstream awaits this.
    void call([], sessionStartPayload(agent));
  });

  ctx.on("tools/pre-execute", async (exec, next) => {
    if (WRITES.has(exec.name)) {
      await call(["--phase", "snapshot"], toolPayload(exec, "PreToolUse"));
    }
    return next();
  });

  ctx.on("tools/post-execute", async (exec, result, next) => {
    if (WRITES.has(exec.name)) {
      await call(["--phase", "settle"], toolPayload(exec, "PostToolUse"));
    }
    return next();
  });
}
