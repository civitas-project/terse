// Terse OpenCode bridge — transport/lifecycle shim only.
//
// All business logic lives in Python (`terse filter-output` /
// `terse worker`). This file only: spawns Python with a bounded deadline,
// forwards the tool-result text, and applies a transformed text when (and
// only when) Python returns one. Any failure — timeout, missing interpreter,
// malformed payload, unexpected result shape, crashed worker — leaves the
// native result unchanged (native fallback).
//
// Two transports, selectable with the `transport` option:
//   - "oneshot" (default): one Python process per tool result.
//   - "worker": one persistent `python -m terse worker --workspace ROOT`
//     child per plugin instance/workspace, speaking the private NDJSON v1
//     protocol over pipes. The workspace is bound once at startup.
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
  transport?: unknown
  adaptiveRendering?: unknown
}

interface FilterReply {
  action?: unknown
  output?: unknown
  recover_ref?: unknown
}

// Private NDJSON v1 bounds (mirrored by terse.core.worker_protocol).
const WORKER_MAX_FRAME_BYTES = 8 * 1024 * 1024
const WORKER_MAX_NESTING = 32
const WORKER_MAX_QUEUE_JOBS = 16
const WORKER_MAX_QUEUE_BYTES = 16 * 1024 * 1024
const WORKER_RESTART_BASE_MS = 250
const WORKER_RESTART_MAX_MS = 5_000
const WORKER_DISPOSE_GRACE_MS = 250
const RECOVER_REF_PATTERN = /^blob:[0-9a-f]{64}$/
// Smallest possible request envelope (id/op/type keys plus an empty payload):
// a strict lower bound used before serializing an arbitrarily large payload.
const WORKER_MIN_ENVELOPE_BYTES = 64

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

function workerTransport(options: BridgeOptions): boolean {
  return options.transport === "worker"
}

function adaptiveRendering(options: BridgeOptions): boolean {
  // Only the literal boolean true enables the renderer; strings and other
  // truthy values are ignored, and tool metadata is never consulted.
  return options.adaptiveRendering === true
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

// ---------------------------------------------------------------------------
// Persistent worker client
// ---------------------------------------------------------------------------

type WorkerOutcome =
  | { kind: "reply"; reply: JsonRecord }
  | { kind: "not_dispatched"; reason: "startup" | "saturated" | "expired" | "oversized" }
  | { kind: "failed" }

interface PendingJob {
  id: string
  data: Buffer
  bytes: number
  deadline: number
  resolve: (outcome: WorkerOutcome) => void
  settled: boolean
  timer?: ReturnType<typeof setTimeout>
}

interface ChildLike {
  stdin: {
    write: (data: Buffer) => boolean
    end: () => void
    on: (event: string, fn: () => void) => void
    once: (event: string, fn: () => void) => void
  } | null
  stdout: { on: (event: string, fn: (chunk: Buffer) => void) => void } | null
  stderr: { on: (event: string, fn: (chunk: Buffer) => void) => void } | null
  on: (event: string, fn: (...args: unknown[]) => void) => void
  once: (event: string, fn: (...args: unknown[]) => void) => void
  kill: () => void
  unref?: () => void
}

function validReply(frame: JsonRecord): boolean {
  if (frame.v !== 1 || frame.type !== "response") return false
  if (typeof frame.id !== "string" || frame.id.length === 0) return false
  const action = frame.action
  if (action === "pass") {
    return Object.keys(frame).length === 4
  }
  if (action === "transform") {
    if (Object.keys(frame).length !== 6) return false
    const output = frame.output
    const recoverRef = frame.recover_ref
    if (typeof output !== "string" || output.length === 0) return false
    if (typeof recoverRef !== "string" || !RECOVER_REF_PATTERN.test(recoverRef)) return false
    return output.includes(recoverRef)
  }
  if (action === "error") {
    if (Object.keys(frame).length !== 5) return false
    return typeof frame.error === "string" && /^[a-z][a-z0-9_]{0,63}$/.test(frame.error)
  }
  return false
}

// Strict JSON-level checks mirrored by terse.core.worker_protocol.
function hasDuplicateKeys(text: string): boolean {
  const stack: Array<Set<string> | null> = []
  let expectKey = false
  let i = 0
  while (i < text.length) {
    const c = text[i]
    if (c === '"') {
      let j = i + 1
      while (j < text.length) {
        if (text[j] === "\\") j += 2
        else if (text[j] === '"') break
        else j += 1
      }
      const top = stack[stack.length - 1]
      if (top !== null && top !== undefined && expectKey) {
        let key: unknown
        try {
          key = JSON.parse(text.slice(i, j + 1))
        } catch {
          return false
        }
        if (typeof key === "string") {
          if (top.has(key)) return true
          top.add(key)
        }
      }
      i = j + 1
      continue
    }
    if (c === "{") {
      stack.push(new Set())
      expectKey = true
    } else if (c === "[") {
      stack.push(null)
    } else if (c === "}" || c === "]") {
      stack.pop()
      expectKey = false
    } else if (c === ",") {
      expectKey = stack[stack.length - 1] !== null && stack[stack.length - 1] !== undefined
    } else if (c === ":") {
      expectKey = false
    }
    i += 1
  }
  return false
}

function unicodeOk(value: unknown): boolean {
  if (typeof value === "string") {
    for (const char of value) {
      const code = char.codePointAt(0) ?? 0
      if (code >= 0xd800 && code <= 0xdfff) return false
    }
    return true
  }
  if (Array.isArray(value)) return value.every(unicodeOk)
  if (isRecord(value)) {
    return Object.entries(value).every(([k, v]) => unicodeOk(k) && unicodeOk(v))
  }
  return true
}

function depthOk(value: unknown, depth = 1): boolean {
  if (depth > WORKER_MAX_NESTING) return false
  if (Array.isArray(value)) return value.every((item) => depthOk(item, depth + 1))
  if (isRecord(value)) {
    return Object.values(value).every((item) => depthOk(item, depth + 1))
  }
  return true
}

function parseLine(rawLine: Buffer): JsonRecord {
  let line = rawLine
  if (line.length > 0 && line[line.length - 1] === 13) line = line.subarray(0, line.length - 1)
  if (line.length === 0) throw new Error("blank_frame")
  if (line.length >= 3 && line[0] === 0xef && line[1] === 0xbb && line[2] === 0xbf) {
    throw new Error("bom")
  }
  let text: string
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(line)
  } catch {
    throw new Error("invalid_utf8")
  }
  if (hasDuplicateKeys(text)) throw new Error("duplicate_key")
  let value: unknown
  try {
    value = JSON.parse(text)
  } catch {
    if (/\b(?:NaN|Infinity)\b/.test(text)) throw new Error("non_finite_number")
    throw new Error("malformed_json")
  }
  if (!isRecord(value)) throw new Error("not_an_object")
  if (!unicodeOk(value)) throw new Error("invalid_unicode")
  if (!depthOk(value)) throw new Error("nesting_too_deep")
  return value
}

class WireReader {
  // Complete lines are only materialized when a LF actually arrives: chunks
  // accumulate without copying the growing prefix (no quadratic concat).
  private buffer: Buffer = Buffer.alloc(0)
  private chunks: Buffer[] = []
  private chunksBytes = 0

  feed(chunk: Buffer): { lines: Buffer[]; overflow: boolean } {
    this.chunks.push(chunk)
    this.chunksBytes += chunk.length
    let hasNewline = this.buffer.includes(10)
    if (!hasNewline) hasNewline = this.chunks.some((part) => part.includes(10))
    if (!hasNewline) {
      return {
        lines: [],
        overflow: this.buffer.length + this.chunksBytes > WORKER_MAX_FRAME_BYTES,
      }
    }
    const joined = Buffer.concat(
      [this.buffer, ...this.chunks],
      this.buffer.length + this.chunksBytes,
    )
    this.chunks = []
    this.chunksBytes = 0
    const lines: Buffer[] = []
    let start = 0
    let index = joined.indexOf(10)
    while (index >= 0) {
      lines.push(joined.subarray(start, index))
      start = index + 1
      index = joined.indexOf(10, start)
    }
    this.buffer = joined.subarray(start)
    // A complete oversized line is a protocol violation, exactly like an
    // unterminated oversized frame (the Python side rejects both).
    const overflow =
      this.buffer.length > WORKER_MAX_FRAME_BYTES ||
      lines.some((line) => line.length > WORKER_MAX_FRAME_BYTES)
    return { lines, overflow }
  }

  get pending(): number {
    return this.buffer.length + this.chunksBytes
  }
}

// Named export for the shared cross-language wire fixtures (tests only).
export const TerseWorkerWire = {
  WireReader,
  parseLine,
  validReply,
  MAX_FRAME_BYTES: WORKER_MAX_FRAME_BYTES,
}

class WorkerClient {
  private readonly options: BridgeOptions
  private readonly workspace: string
  private child: ChildLike | null = null
  private starting: Promise<boolean> | null = null
  private readyResolver: ((ok: boolean) => void) | null = null
  private ready = false
  private generation = 0
  private sequence = 0
  private queue: PendingJob[] = []
  private queuedBytes = 0
  private inflight: PendingJob | null = null
  private reader = new WireReader()
  private failures = 0
  private restartAfter = 0
  private disposed = false

  constructor(options: BridgeOptions, workspace: string) {
    this.options = options
    this.workspace = workspace
  }

  request(payload: JsonRecord, timeout: number): Promise<WorkerOutcome> {
    if (this.disposed) return Promise.resolve({ kind: "not_dispatched", reason: "startup" })
    // The absolute deadline is captured before any serialization work.
    const deadline = Date.now() + timeout
    // Cheap lower bound: JSON escaping can only grow a string, so the raw
    // UTF-8 bytes of the largest payload fields already bound the frame.
    // This rejects multi-megabyte payloads before they are serialized.
    let rawBytes = 0
    for (const key of ["output", "command"]) {
      const value = payload[key]
      if (typeof value === "string") rawBytes += Buffer.byteLength(value, "utf-8")
    }
    if (rawBytes + WORKER_MIN_ENVELOPE_BYTES > WORKER_MAX_FRAME_BYTES) {
      // Rejected before queue admission, timers, worker start or pipe writes.
      return Promise.resolve({ kind: "not_dispatched", reason: "oversized" })
    }
    const id = `w${this.generation}-${this.sequence++}`
    const frame: JsonRecord = { v: 1, type: "request", id, op: "filter", payload }
    // Serialize once. The complete UTF-8 envelope excluding the terminating
    // LF is exactly the unit Python's FrameSplitter bounds.
    const json = JSON.stringify(frame)
    if (Buffer.byteLength(json, "utf-8") > WORKER_MAX_FRAME_BYTES) {
      return Promise.resolve({ kind: "not_dispatched", reason: "oversized" })
    }
    const data = Buffer.from(json + "\n", "utf-8")
    const bytes = data.length
    if (this.queue.length >= WORKER_MAX_QUEUE_JOBS || this.queuedBytes + bytes > WORKER_MAX_QUEUE_BYTES) {
      // Saturation: the native result is returned without dispatching.
      return Promise.resolve({ kind: "not_dispatched", reason: "saturated" })
    }
    return new Promise<WorkerOutcome>((resolve) => {
      const job: PendingJob = { id, data, bytes, deadline, resolve, settled: false }
      job.timer = setTimeout(() => this.onDeadline(job), timeout)
      job.timer.unref?.()
      this.queue.push(job)
      this.queuedBytes += bytes
      void this.advance(job)
    })
  }

  private async advance(job: PendingJob): Promise<void> {
    while (!job.settled && !this.disposed) {
      const wait = this.restartAfter - Date.now()
      if (wait > 0) {
        // Bounded restart backoff, but never past this request's deadline.
        if (Date.now() + wait >= job.deadline) return
        await new Promise<void>((resolve) => {
          const timer = setTimeout(resolve, wait)
          timer.unref?.()
        })
        continue
      }
      if (await this.ensureStarted()) this.pump()
      return
    }
  }

  private settle(job: PendingJob, outcome: WorkerOutcome): void {
    if (job.settled) return
    job.settled = true
    if (job.timer !== undefined) clearTimeout(job.timer)
    job.resolve(outcome)
  }

  private onDeadline(job: PendingJob): void {
    if (job.settled) return
    if (this.inflight === job) {
      // Timeout in flight: settle exactly once, never replay the operation.
      this.failGeneration()
      return
    }
    const index = this.queue.indexOf(job)
    if (index >= 0) {
      this.queue.splice(index, 1)
      this.queuedBytes -= job.bytes
      this.settle(job, { kind: "not_dispatched", reason: "expired" })
    }
  }

  private nextBackoff(): number {
    const exponent = Math.max(0, this.failures - 1)
    return Math.min(WORKER_RESTART_BASE_MS * 2 ** exponent, WORKER_RESTART_MAX_MS)
  }

  private ensureStarted(): Promise<boolean> {
    if (this.disposed) return Promise.resolve(false)
    if (this.child !== null && this.ready) return Promise.resolve(true)
    if (this.starting !== null) return this.starting
    if (Date.now() < this.restartAfter) return Promise.resolve(false)
    this.starting = this.spawn().finally(() => {
      this.starting = null
    })
    return this.starting
  }

  private async spawn(): Promise<boolean> {
    let spawnFn: ((...a: unknown[]) => unknown) | undefined
    try {
      const mod = (await import("node:child_process")) as JsonRecord
      spawnFn = mod.spawn as (...a: unknown[]) => unknown
    } catch {
      return false
    }
    if (typeof spawnFn !== "function") return false
    if (this.disposed) return false
    this.generation += 1
    this.sequence = 0
    this.reader = new WireReader()
    this.ready = false
    let child: ChildLike
    try {
      child = spawnFn(
        pythonCommand(this.options),
        ["-m", "terse", "worker", "--workspace", this.workspace],
        { stdio: ["pipe", "pipe", "pipe"] },
      ) as ChildLike
    } catch {
      this.failures += 1
      this.restartAfter = Date.now() + this.nextBackoff()
      return false
    }
    this.child = child
    // Never keep the host process alive for the worker (V1 has no teardown):
    // the process handle and every stdio pipe handle must be unref'd.
    child.unref?.()
    for (const handle of [child.stdin, child.stdout, child.stderr]) {
      const maybe = handle as { unref?: () => void } | null
      maybe?.unref?.()
    }
    child.stdout?.on("data", (chunk: Buffer) => {
      if (this.child === child) this.onData(Buffer.from(chunk))
    })
    // A stream error (EPIPE when the child dies mid-write, for example) must
    // fail the generation open, never escape as an unhandled error event.
    child.stdin?.on("error", () => {
      if (this.child === child) this.failGeneration()
    })
    child.stdout?.on("error", () => {
      if (this.child === child) this.failGeneration()
    })
    // Stderr is drained continuously and discarded: it can never block the
    // worker and never floods memory.
    child.stderr?.on("data", () => {})
    child.stderr?.on("error", () => {})
    child.on("error", () => {
      if (this.child === child) this.onChildGone()
    })
    child.on("exit", () => {
      if (this.child === child) this.onChildGone()
    })
    return await new Promise<boolean>((resolve) => {
      this.readyResolver = resolve
    })
  }

  private onChildGone(): void {
    if (this.disposed) {
      this.child = null
      return
    }
    if (this.child === null) return
    this.failGeneration()
  }

  private failGeneration(): void {
    this.failures += 1
    this.restartAfter = Date.now() + this.nextBackoff()
    const inflight = this.inflight
    this.inflight = null
    this.ready = false
    this.reader = new WireReader()
    this.readyResolver?.(false)
    this.readyResolver = null
    this.killChild()
    // Dispatched operations are never replayed.
    if (inflight) this.settle(inflight, { kind: "failed" })
    for (const job of this.queue) this.settle(job, { kind: "not_dispatched", reason: "expired" })
    this.queue = []
    this.queuedBytes = 0
  }

  private killChild(): void {
    const child = this.child
    this.child = null
    if (child === null) return
    try {
      child.stdin?.end()
    } catch {
      // already gone
    }
    try {
      child.kill()
    } catch {
      // already reaped
    }
  }

  private onData(chunk: Buffer): void {
    const result = this.reader.feed(chunk)
    for (const line of result.lines) {
      this.onLine(line)
      if (this.child === null) return
    }
    if (result.overflow) this.failGeneration()
  }

  private onLine(rawLine: Buffer): void {
    let frame: JsonRecord
    try {
      frame = parseLine(rawLine)
    } catch {
      this.failGeneration()
      return
    }
    if (frame.v !== 1) {
      this.failGeneration()
      return
    }
    if (frame.type === "ready") {
      if (this.ready || Object.keys(frame).length !== 2) {
        this.failGeneration()
        return
      }
      this.ready = true
      this.failures = 0
      this.restartAfter = 0
      this.readyResolver?.(true)
      this.readyResolver = null
      this.pump()
      return
    }
    if (frame.type === "response") {
      const job = this.inflight
      if (job === null) return // late reply: discarded
      if (frame.id !== job.id) {
        // Mismatched ID: the generation is no longer trustworthy.
        this.failGeneration()
        return
      }
      if (!validReply(frame)) {
        this.failGeneration()
        return
      }
      this.inflight = null
      this.settle(job, { kind: "reply", reply: frame })
      this.pump()
      return
    }
    if (frame.type === "bye") return
    this.failGeneration()
  }

  private pump(): void {
    if (!this.ready || this.inflight !== null || this.queue.length === 0) return
    const job = this.queue.shift()
    if (job === undefined) return
    this.queuedBytes -= job.bytes
    if (job.settled) return
    if (Date.now() > job.deadline) {
      // Expired queued jobs are never dispatched.
      this.settle(job, { kind: "not_dispatched", reason: "expired" })
      return
    }
    this.inflight = job
    void this.writeFrame(job.data).then((ok) => {
      if (!ok && this.inflight === job) this.failGeneration()
    })
  }

  private writeFrame(data: Buffer): Promise<boolean> {
    const stdin = this.child?.stdin
    if (!stdin) return Promise.resolve(false)
    return new Promise<boolean>((resolve) => {
      let done = false
      const finish = (ok: boolean) => {
        if (done) return
        done = true
        resolve(ok)
      }
      try {
        if (stdin.write(data)) finish(true)
        else stdin.once("drain", () => finish(true))
      } catch {
        finish(false)
      }
    })
  }

  async dispose(): Promise<void> {
    this.disposed = true
    this.readyResolver?.(false)
    this.readyResolver = null
    const inflight = this.inflight
    this.inflight = null
    if (inflight) this.settle(inflight, { kind: "failed" })
    for (const job of this.queue) this.settle(job, { kind: "failed" })
    this.queue = []
    this.queuedBytes = 0
    const child = this.child
    if (child === null) return
    try {
      if (this.ready && child.stdin) {
        const id = `w${this.generation}-shutdown`
        child.stdin.write(
          Buffer.from(JSON.stringify({ v: 1, type: "shutdown", id }) + "\n", "utf-8"),
        )
        await new Promise<void>((resolve) => {
          const timer = setTimeout(resolve, WORKER_DISPOSE_GRACE_MS)
          child.once("exit", () => {
            clearTimeout(timer)
            resolve()
          })
        })
      }
    } finally {
      try {
        child.stdin?.end()
      } catch {
        // already gone
      }
      try {
        child.kill()
      } catch {
        // already reaped
      }
      this.child = null
      this.ready = false
    }
  }
}

function extractText(result: unknown): string | null {
  if (typeof result === "string") return result
  if (!isRecord(result)) return null
  if (typeof result.output === "string") return result.output
  if (typeof result.text === "string") return result.text
  if (Array.isArray(result.content)) {
    // Only a single text part is a supported shape: multipart or non-text
    // content passes through untouched instead of being flattened.
    if (result.content.length !== 1) return null
    const part = result.content[0]
    if (isRecord(part) && typeof part.text === "string") return part.text
    return null
  }
  return null
}

function applyText(result: unknown, text: string): unknown {
  if (typeof result === "string") return text
  if (!isRecord(result)) return result
  if (typeof result.output === "string") return { ...result, output: text }
  if (typeof result.text === "string") return { ...result, text: text }
  if (Array.isArray(result.content)) {
    if (result.content.length !== 1) return result
    const part = result.content[0]
    if (!isRecord(part) || typeof part.text !== "string") return result
    return { ...result, content: [{ ...part, text }] }
  }
  return result
}

async function maybeTransform(
  original: unknown,
  payload: JsonRecord,
  options: BridgeOptions,
  client: WorkerClient | null,
): Promise<unknown> {
  const text = extractText(original)
  if (text === null || text.length === 0) return original
  const requestPayload: JsonRecord = {
    ...payload,
    output: text,
    snapshot_original: options.snapshotOriginal === true,
  }
  if (adaptiveRendering(options)) requestPayload.adaptive = true
  if (client !== null) delete requestPayload.workspace
  const limit = timeoutMs(options)
  const started = Date.now()
  let reply: JsonRecord | null = null
  if (client !== null) {
    const outcome = await client.request(requestPayload, limit)
    if (outcome.kind === "reply") {
      reply = outcome.reply
    } else if (outcome.kind === "not_dispatched" && outcome.reason === "startup") {
      // Startup failed before dispatch: one-shot is allowed only within the
      // remaining deadline. Saturated or expired jobs keep the native result.
      const remaining = limit - (Date.now() - started)
      if (remaining > 0) {
        reply = await runTerse(
          ["-m", "terse", "filter-output", "--workspace", String(payload.workspace ?? "")],
          requestPayload,
          { ...options, timeoutMs: remaining },
        )
      }
    }
  } else {
    reply = await runTerse(
      ["-m", "terse", "filter-output", "--workspace", String(payload.workspace ?? "")],
      requestPayload,
      options,
    )
  }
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
  const client = workerTransport(options) ? new WorkerClient(options, directory) : null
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
      }, options, client)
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
  const client = workerTransport(options) ? new WorkerClient(options, directory) : null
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
      }, options, client)
      if (transformed !== source) event.result = transformed
    },
  )
  // Authority isolation: the V2 session "context" hook only exposes the system channel
  // (event.system). Restored checkpoint content is untrusted data and must
  // not acquire system authority, so no session-context hook is
  // registered; checkpoints remain available via explicit CLI/MCP restore.
  if (client !== null) {
    return () => client.dispose()
  }
  return undefined
}

export default {
  id: "terse",
  server: TerseOpenCodePlugin,
  setup,
}
