// An MCP client for interceptor servers, over stdio (a child the mod holds open) or
// Streamable HTTP. It speaks only what an invoker needs: initialize, interceptors/list and
// interceptor/invoke.
import type { Child, ChildPiece } from 'claude-code'

/**
 * What the client needs from Claude Code. A hooks module may not pass `$` around (every
 * engine call is spelled $.noun.event(...) where it is made), so each hook builds these
 * closures over its own `$`.
 */
export type Host = {
  fetch: (url: string, init: { method: string; headers: Record<string, string>; body: string }) =>
    Promise<{ status: number; ok: boolean; headers: Record<string, string>; text: string }>
  open: (request: { argv: string[]; cwd?: string; env?: Record<string, string> }) => Promise<{ token: Child }>
  send: (token: Child, text: string) => Promise<void>
  read: (token: Child) => Promise<ChildPiece>
  close: (token: Child) => Promise<void>
  after: (ms: number, fn: () => void) => { cancel(): void }
  sessionId: () => Promise<string>
  cwd: () => Promise<string>
  env: () => Promise<string | undefined>
  exists: (path: string) => Promise<boolean>
  readFile: (path: string) => Promise<string>
}

export type StdioSpec = { command: string; args?: string[]; env?: Record<string, string>; cwd?: string }
export type HttpSpec = { url: string; headers?: Record<string, string> }
export type ServerSpec = StdioSpec | HttpSpec

export type Descriptor = {
  name: string
  type: 'validation' | 'mutation' | 'sink'
  hooks: { events: string[]; phase: 'request' | 'response' }[]
  mode?: 'active' | 'audit'
  failOpen?: boolean
  priorityHint?: number | { request?: number; response?: number }
}

type JsonRpcMessage = { id?: number; method?: string; result?: unknown; error?: { code: number; message: string } }

const PROTOCOL_VERSION = '2025-11-25'
const DISCOVERY_TTL_MS = 60_000
const CONNECT_TIMEOUT_MS = 30_000
const MAX_DISCOVERY_PAGES = 100

const reason = (err: unknown) => (err instanceof Error ? err.message : String(err))

/** The connection is gone (the child exited, the HTTP session expired): connect again. */
class Disconnected extends Error {}

interface Transport {
  request(host: Host, id: number, method: string, params: unknown): Promise<JsonRpcMessage>
  notify(host: Host, method: string): Promise<void>
  /** Stops waiting for a response that timed out. */
  cancel(id: number): void
  /** The protocol version the server chose in its initialize result. */
  negotiated(version: string): void
  /** Drops the connection, so the next request opens a new one. */
  reset(host: Host): void
}

class HttpTransport implements Transport {
  private sessionId: string | undefined
  private version = PROTOCOL_VERSION

  constructor(private readonly spec: HttpSpec) {}

  async request(host: Host, id: number, method: string, params: unknown): Promise<JsonRpcMessage> {
    const response = await this.post(host, { jsonrpc: '2.0', id, method, params })
    // A Streamable HTTP reply is one JSON message or an SSE stream of them.
    const messages: JsonRpcMessage[] = (response.headers['content-type'] ?? '').includes('text/event-stream')
      ? response.text
          .split(/\r?\n\r?\n/)
          .map(event => event.split(/\r?\n/).filter(l => l.startsWith('data:')).map(l => l.slice(5).trimStart()).join('\n'))
          .filter(data => data !== '')
          .map(data => JSON.parse(data))
      : response.text.trim() === '' ? [] : [JSON.parse(response.text)]
    const message = messages.find(m => m.id === id)
    if (message === undefined) throw new Error(`${method}: no JSON-RPC response in the reply`)
    return message
  }

  async notify(host: Host, method: string): Promise<void> {
    await this.post(host, { jsonrpc: '2.0', method })
  }

  cancel(): void {}

  negotiated(version: string): void {
    this.version = version
  }

  reset(): void {
    this.sessionId = undefined
    this.version = PROTOCOL_VERSION
  }

  private async post(host: Host, body: object) {
    const headers: Record<string, string> = {
      ...this.spec.headers,
      'content-type': 'application/json',
      accept: 'application/json, text/event-stream',
      'mcp-protocol-version': this.version,
    }
    if (this.sessionId !== undefined) headers['mcp-session-id'] = this.sessionId
    const response = await host.fetch(this.spec.url, { method: 'POST', headers, body: JSON.stringify(body) })
    if (response.status === 404 && this.sessionId !== undefined) throw new Disconnected('the server no longer has this session')
    if (!response.ok) throw new Error(`HTTP ${response.status} from ${this.spec.url}`)
    this.sessionId = response.headers['mcp-session-id'] ?? this.sessionId
    return response
  }
}

/**
 * One child process and everything read from it. A restart makes a new pipe, so a read that
 * finishes late can only touch the child it belongs to.
 */
type Pipe = {
  token: Promise<Child>
  exited: string | undefined
  buffer: string
  stderr: string
  reading: Promise<void> | undefined
  readonly inbox: Map<number, JsonRpcMessage>
  /** The requests awaiting a response, each with the call that ends its wait. */
  readonly waiting: Map<number, () => void>
}

class StdioTransport implements Transport {
  private pipe: Pipe | undefined

  constructor(private readonly spec: StdioSpec) {}

  async request(host: Host, id: number, method: string, params: unknown): Promise<JsonRpcMessage> {
    const pipe = this.open(host)
    const released = new Promise<void>(resolve => pipe.waiting.set(id, resolve))
    try {
      const token = await pipe.token
      await this.write(host, pipe, token, { jsonrpc: '2.0', id, method, params })
      // Responses arrive in any order, and several requests may be waiting. Whoever waits pulls
      // the next piece of output; there is one read in flight at a time.
      for (;;) {
        const message = pipe.inbox.get(id)
        if (message !== undefined) return message
        if (!pipe.waiting.has(id)) throw new Error(`${method}: abandoned`)
        if (this.pipe !== pipe) throw new Disconnected(`${this.spec.command} was restarted`)
        if (pipe.exited !== undefined) throw new Disconnected(pipe.exited)
        const isMine = pipe.reading === undefined
        pipe.reading ??= this.pull(host, pipe, token).finally(() => { pipe.reading = undefined })
        try {
          await Promise.race([pipe.reading, released])
        } catch (err) {
          // A read another hook started may be cut short with that hook; only our own failing is final.
          if (isMine) pipe.exited = `reading from ${this.spec.command} failed: ${reason(err)}`
        }
      }
    } finally {
      pipe.waiting.delete(id)
      pipe.inbox.delete(id)
    }
  }

  async notify(host: Host, method: string): Promise<void> {
    const pipe = this.open(host)
    await this.write(host, pipe, await pipe.token, { jsonrpc: '2.0', method })
  }

  cancel(id: number): void {
    const release = this.pipe?.waiting.get(id)
    this.pipe?.waiting.delete(id)
    release?.()
  }

  negotiated(): void {}

  reset(host: Host): void {
    const old = this.pipe
    this.pipe = undefined
    if (old === undefined) return
    // Usually the old child has exited; close it in case it is only unresponsive.
    old.token.then(token => host.close(token)).catch(() => {})
    // Requests still waiting on it wake up, see it replaced, and are retried.
    for (const release of old.waiting.values()) release()
  }

  /** The current child, started on first use. */
  private open(host: Host): Pipe {
    if (this.pipe !== undefined) return this.pipe
    const token = host
      .open({ argv: [this.spec.command, ...(this.spec.args ?? [])], cwd: this.spec.cwd, env: this.spec.env })
      .then(opened => opened.token)
    const pipe: Pipe = { token, exited: undefined, buffer: '', stderr: '', reading: undefined, inbox: new Map(), waiting: new Map() }
    this.pipe = pipe
    // A child that could not be started is tried again by the next request.
    token.catch(() => {
      if (this.pipe === pipe) this.pipe = undefined
    })
    return pipe
  }

  private async write(host: Host, pipe: Pipe, token: Child, message: object): Promise<void> {
    try {
      await host.send(token, JSON.stringify(message) + '\n')
    } catch (err) {
      // The pipe is gone: the child exited since it last answered.
      pipe.exited ??= `writing to ${this.spec.command} failed: ${reason(err)}`
      throw new Disconnected(pipe.exited)
    }
  }

  private async pull(host: Host, pipe: Pipe, token: Child): Promise<void> {
    const piece = await host.read(token)
    if ('exit' in piece) {
      const tail = pipe.stderr.trim().split('\n').at(-1)
      pipe.exited = `${this.spec.command} exited (code ${piece.exit.code ?? piece.exit.signal})${tail ? `: ${tail}` : ''}`
      return
    }
    if (!('text' in piece)) return
    if (piece.stream === 'stderr') {
      pipe.stderr = (pipe.stderr + piece.text).slice(-2000)
      return
    }
    pipe.buffer += piece.text
    for (let end = pipe.buffer.indexOf('\n'); end >= 0; end = pipe.buffer.indexOf('\n')) {
      const line = pipe.buffer.slice(0, end).trim()
      pipe.buffer = pipe.buffer.slice(end + 1)
      if (line === '') continue
      let message: JsonRpcMessage
      try {
        message = JSON.parse(line)
      } catch {
        continue // not a JSON-RPC line: a server that logs to stdout
      }
      if (typeof message.id !== 'number') continue
      if (message.method !== undefined) {
        // A request from the server (ping, roots/list): this client serves none.
        const refusal = { jsonrpc: '2.0', id: message.id, error: { code: -32601, message: 'Method not found' } }
        await host.send(token, JSON.stringify(refusal) + '\n')
      } else if (pipe.waiting.has(message.id)) {
        // A response nobody waits for any more (its request timed out) is dropped.
        pipe.inbox.set(message.id, message)
      }
    }
  }
}

/** One interceptor server: connects on first use, and caches discovery for a minute as the C# SDK does. */
export class InterceptorServer {
  private readonly transport: Transport
  private ready: Promise<void> | undefined
  private listing: { at: number; items: Promise<Descriptor[]> } | undefined
  private nextId = 1
  /** Counts reconnects, so requests that failed on the same connection share one. */
  private connection = 0

  constructor(readonly name: string, spec: ServerSpec) {
    this.transport = 'url' in spec ? new HttpTransport(spec) : new StdioTransport(spec)
  }

  list(host: Host): Promise<Descriptor[]> {
    const now = Date.now()
    if (this.listing === undefined || now - this.listing.at > DISCOVERY_TTL_MS) {
      const items = this.listAll(host)
      this.listing = { at: now, items }
      items.catch(() => { this.listing = undefined })
    }
    return this.listing.items
  }

  invoke(host: Host, params: Record<string, unknown>, timeoutMs: number): Promise<unknown> {
    return this.request(host, 'interceptor/invoke', params, timeoutMs)
  }

  /** Every page of interceptors/list: an interceptor on a later page must not be skipped. */
  private async listAll(host: Host): Promise<Descriptor[]> {
    const all: Descriptor[] = []
    let cursor: string | undefined
    for (let page = 0; page < MAX_DISCOVERY_PAGES; page++) {
      const result = (await this.request(host, 'interceptors/list', cursor === undefined ? {} : { cursor }, CONNECT_TIMEOUT_MS)) as
        | { interceptors?: unknown; nextCursor?: unknown }
        | undefined
      if (!Array.isArray(result?.interceptors)) throw new Error(`interceptors/list: ${this.name} answered no list of interceptors`)
      for (const listed of result.interceptors) all.push(descriptor(listed, this.name))
      if (typeof result.nextCursor !== 'string' || result.nextCursor === '') return all
      cursor = result.nextCursor
    }
    throw new Error(`interceptors/list: ${this.name} answered more than ${MAX_DISCOVERY_PAGES} pages`)
  }

  private async request(host: Host, method: string, params: unknown, timeoutMs: number): Promise<unknown> {
    let connection = this.connection
    const attempt = async () => {
      // Send on the connection that is current once the handshake is done.
      do {
        connection = this.connection
        await this.connect(host)
      } while (connection !== this.connection)
      return this.send(host, method, params, timeoutMs)
    }
    try {
      return await attempt()
    } catch (err) {
      if (!(err instanceof Disconnected)) throw err
      // Parallel requests see the same dead connection. The first one replaces it; the others
      // retry on the replacement rather than replacing it again.
      if (connection === this.connection) {
        this.connection++
        this.transport.reset(host)
        this.ready = undefined
        this.listing = undefined
      }
      return attempt()
    }
  }

  private connect(host: Host): Promise<void> {
    this.ready ??= (async () => {
      const result = (await this.send(host, 'initialize', {
        protocolVersion: PROTOCOL_VERSION,
        capabilities: {},
        clientInfo: { name: 'claude-code-mcp-interceptors', version: '0.1.0' },
      }, CONNECT_TIMEOUT_MS)) as { protocolVersion?: unknown } | undefined
      // Later requests carry the version the server chose. This client uses only initialize
      // and the two interceptor methods, so it can follow any version.
      if (typeof result?.protocolVersion !== 'string') throw new Error(`initialize: ${this.name} answered no protocolVersion`)
      this.transport.negotiated(result.protocolVersion)
      await this.within(host, CONNECT_TIMEOUT_MS, 'notifications/initialized', this.transport.notify(host, 'notifications/initialized'))
    })()
    this.ready.catch(() => { this.ready = undefined })
    return this.ready
  }

  private async send(host: Host, method: string, params: unknown, timeoutMs: number): Promise<unknown> {
    const id = this.nextId++
    const message = await this.within(host, timeoutMs, method, this.transport.request(host, id, method, params), () => this.transport.cancel(id))
    if (message.error !== undefined) throw new Error(`${method}: ${message.error.message} (${message.error.code})`)
    return message.result
  }

  /** `work`, or a rejection once `ms` have passed: a server that stalls must not hold a call open. */
  private within<T>(host: Host, ms: number, what: string, work: Promise<T>, onTimeout?: () => void): Promise<T> {
    return new Promise<T>((resolve, reject) => {
      const timer = host.after(ms, () => {
        onTimeout?.()
        reject(new Error(`${what}: no answer from ${this.name} within ${ms} ms`))
      })
      work.then(
        value => {
          timer.cancel()
          resolve(value)
        },
        err => {
          timer.cancel()
          reject(err)
        },
      )
    })
  }
}

/**
 * Checks one entry of interceptors/list. An entry the mod could not run (an unknown type,
 * hooks it cannot read) is refused here: accepted, it would satisfy policy.include and then
 * never be invoked.
 */
function descriptor(value: unknown, server: string): Descriptor {
  const listed = (typeof value === 'object' && value !== null ? value : {}) as Partial<Descriptor>
  if (typeof listed.name !== 'string' || listed.name === '') throw new Error(`interceptors/list: ${server} listed an interceptor without a name`)
  if (listed.type !== 'validation' && listed.type !== 'mutation' && listed.type !== 'sink') {
    throw new Error(`interceptors/list: ${server} listed ${listed.name} with the unsupported type ${JSON.stringify(listed.type)}`)
  }
  const isHook = (hook: unknown) => {
    const h = (typeof hook === 'object' && hook !== null ? hook : {}) as { events?: unknown; phase?: unknown }
    return Array.isArray(h.events) && h.events.every(event => typeof event === 'string') && (h.phase === 'request' || h.phase === 'response')
  }
  if (!Array.isArray(listed.hooks) || !listed.hooks.every(isHook)) throw new Error(`interceptors/list: ${server} listed ${listed.name} with hooks the mod cannot read`)
  return listed as Descriptor
}
