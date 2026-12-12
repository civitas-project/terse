// Terse OpenCode bridge — transport/lifecycle shim only.
//
// All business logic lives in Python (`terse filter-output` and
// `terse checkpoint-text`). This file only: spawns Python with a bounded
// timeout, forwards the tool-result text, and applies a transformed text
// when (and only when) Python returns one. Any failure — timeout, missing
// interpreter, malformed payload, unexpected result shape — leaves the
// native result unchanged (native fallback).
//
// Automatic transformation is disabled unless the plugin option
// `enabled` is exactly `true` (no unverified automatic hook).
//
// Dual-compatible with OpenCode V1 and V2:
//   - V1: named export `TerseOpenCodePlugin` (`tool.execute.after` hook)
//   - V2: default export { id, server, setup } (`ctx.tool.hook("execute.after")`)

type JsonRecord = Record<string, unknown>

interface BridgeOptions {
  enabled?: unknown
  pythonCommand?: unknown
  timeoutMs?: unknown
  snapshotOriginal?: unknown
}

interface FilterReply {
  action?: unknown
  output?: unknown
}

function isRecord(value: unknown): value is JsonRecord {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function pythonCommand(options: BridgeOptions): string {
  const cmd = options.pythonCommand
  return typeof cmd === "string" && cmd.length > 0 ? cmd : "python3"
}

function timeoutMs(options: BridgeOptions): number {
  const value = options.timeoutMs
  if (typeof value === "number" && Number.isFinite(value) && value > 0) {
    return Math.min(Math.floor(value), 10_000)
  }
  return 1_000
}

async function runTerse(
  args: string[],
  payload: JsonRecord,
  options: BridgeOptions,
): Promise<JsonRecord | null> {
  let spawnFn: ((...a: unknown[]) => unknown) | undefined
  try {
    const mod = (await import("node:child_process")) as JsonRecord
    spawnFn = mod.spawn as (...a: unknown[]) => unknown
  } catch {
    return null
  }
  if (typeof spawnFn !== "function") return null

  return await new Promise<JsonRecord | null>((resolve) => {
    let settled = false
    let timer: ReturnType<typeof setTimeout> | undefined
    const finish = (value: JsonRecord | null) => {
      if (settled) return
      settled = true
      if (timer !== undefined) clearTimeout(timer)
      resolve(value)
    }
    let child: {
      stdin: { end: (data: string) => void; on: (ev: string, fn: () => void) => void }
      stdout: { on: (ev: string, fn: (chunk: Buffer) => void) => void }
      on: (ev: string, fn: (value: unknown) => void) => void
      kill: () => void
    }
    try {
      child = spawnFn(pythonCommand(options), args, {
        stdio: ["pipe", "pipe", "ignore"],
      }) as typeof child
    } catch {
      finish(null)
      return
    }
    timer = setTimeout(() => {
      try {
        child.kill()
      } catch {
        // already gone
      }
      finish(null)
    }, timeoutMs(options))
    const chunks: Buffer[] = []
    let totalBytes = 0
    child.stdout.on("data", (chunk: Buffer) => {
      const buf = Buffer.from(chunk)
      chunks.push(buf)
      totalBytes += buf.length
      if (totalBytes > 4_194_304) {
        try {
          child.kill()
        } catch {
          // already gone
        }
        finish(null)
      }
    })
    child.on("error", () => finish(null))
    child.on("close", (code: unknown) => {
      if (code !== 0) {
        finish(null)
        return
      }
      try {
        const parsed: unknown = JSON.parse(Buffer.concat(chunks).toString("utf-8"))
        finish(isRecord(parsed) ? parsed : null)
      } catch {
        finish(null)
      }
    })
    try {
      child.stdin.on("error", () => finish(null))
      child.stdin.end(JSON.stringify(payload))
    } catch {
      finish(null)
    }
  })
}

function extractText(result: unknown): string | null {
  if (typeof result === "string") return result
  if (!isRecord(result)) return null
  if (typeof result.output === "string") return result.output
  if (typeof result.text === "string") return result.text
  if (Array.isArray(result.content)) {
    const parts: string[] = []
    for (const part of result.content) {
      if (typeof part === "string") parts.push(part)
      else if (isRecord(part) && typeof part.text === "string") parts.push(part.text)
      else return null // non-text part: do not guess a replacement shape
    }
    return parts.join("")
  }
  return null
}

function applyText(result: unknown, text: string): unknown {
  if (typeof result === "string") return text
  if (!isRecord(result)) return result
  if (typeof result.output === "string") return { ...result, output: text }
  if (typeof result.text === "string") return { ...result, text: text }
  if (Array.isArray(result.content)) {
    return {
      ...result,
      content: [{ type: "text", text }],
    }
  }
  return result
}

async function maybeTransform(
  original: unknown,
  payload: JsonRecord,
  options: BridgeOptions,
): Promise<unknown> {
  const text = extractText(original)
  if (text === null || text.length === 0) return original
  const reply = (await runTerse(
    ["-m", "terse", "filter-output", "--workspace", String(payload.workspace ?? "")],
    { ...payload, output: text, snapshot_original: options.snapshotOriginal === true },
    options,
  )) as FilterReply | null
  if (!reply || reply.action !== "transform" || typeof reply.output !== "string") {
    return original
  }
  return applyText(original, reply.output)
}

function eventKey(event: JsonRecord): string | null {
  for (const field of ["toolCallId", "tool_call_id", "id", "callID"]) {
    const value = event[field]
    if (typeof value === "string" && value.length > 0) return value
  }
  return null
}

// V1 plugin function (named export)
export const TerseOpenCodePlugin = async (
  ctx: unknown,
  options?: BridgeOptions,
): Promise<JsonRecord> => {
  if (!options || options.enabled !== true) return {}
  const directory =
    isRecord(ctx) && typeof ctx.directory === "string" ? ctx.directory : "."
  const seen = new Set<string>()
  return {
    "tool.execute.after": async (input: unknown, output: unknown) => {
      if (!isRecord(output)) return
      const key = isRecord(input) ? eventKey(input) : null
      if (key) {
        if (seen.has(key)) return
        seen.add(key)
        if (seen.size > 256) seen.delete(seen.values().next().value as string)
      }
      const meta = isRecord(output.metadata) ? output.metadata : {}
      const inputArgs = isRecord(input) && isRecord(input.args) ? input.args : {}
      const command =
        typeof inputArgs.command === "string"
          ? inputArgs.command
          : typeof inputArgs.cmd === "string"
            ? inputArgs.cmd
            : undefined
      const exitCode =
        typeof meta.exitCode === "number"
          ? meta.exitCode
          : typeof meta.exit_code === "number"
            ? meta.exit_code
            : undefined
      const transformed = await maybeTransform(output.output, {
        workspace: directory,
        tool: isRecord(input) && typeof input.tool === "string" ? input.tool : "unknown",
        command,
        status:
          exitCode === undefined ? "unknown" : exitCode === 0 ? "success" : "failure",
        exit_code: exitCode,
      }, options)
      if (transformed !== output.output) output.output = transformed
    },
  }
}

// V2 setup function (default.setup)
async function setup(ctx: unknown): Promise<(() => void) | undefined> {
  if (!isRecord(ctx)) return undefined
  const options = (isRecord(ctx.options) ? ctx.options : {}) as BridgeOptions
  if (options.enabled !== true) return undefined
  const directory =
    isRecord(ctx.location) && typeof ctx.location.directory === "string"
      ? ctx.location.directory
      : "."
  const tool = isRecord(ctx.tool) ? ctx.tool : undefined
  if (!tool || typeof tool.hook !== "function") return undefined
  const seen = new Set<string>()
  await (tool.hook as (name: string, fn: (event: JsonRecord) => Promise<void>) => unknown)(
    "execute.after",
    async (event: JsonRecord) => {
      if (event.status !== "completed" && event.status !== "error") return
      const key = eventKey(event)
      if (key) {
        if (seen.has(key)) return
        seen.add(key)
        if (seen.size > 256) seen.delete(seen.values().next().value as string)
      }
      const failed = event.status === "error"
      // Only transform when the result itself carries text we can replace in
      // shape; never rewrite an error object into a bare string.
      if (failed && extractText(event.result) === null) return
      const source = event.result
      const eventInput = isRecord(event.input)
        ? event.input
        : isRecord(event.args)
          ? event.args
          : {}
      const command =
        typeof eventInput.command === "string"
          ? eventInput.command
          : typeof eventInput.cmd === "string"
            ? eventInput.cmd
            : undefined
      const transformed = await maybeTransform(source, {
        workspace: directory,
        tool: typeof event.tool === "string" ? event.tool : "unknown",
        command,
        status: failed ? "failure" : "success",
        exit_code: typeof event.exitCode === "number" ? event.exitCode : undefined,
      }, options)
      if (transformed !== source) event.result = transformed
    },
  )
  // Authority isolation: the V2 session "context" hook only exposes the system channel
  // (event.system). Restored checkpoint content is untrusted data and must
  // not acquire system authority, so no session-context hook is
  // registered; checkpoints remain available via explicit CLI/MCP restore.
  return undefined
}

export default {
  id: "terse",
  server: TerseOpenCodePlugin,
  setup,
}
