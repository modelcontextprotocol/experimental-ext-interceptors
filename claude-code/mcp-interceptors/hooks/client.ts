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
  after: (ms: number, fn: () => void) => { cancel(): void }
  sessionId: () => Promise<string>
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

const reason = (err: unknown) => (err instanceof Error ? err.message : String(err))

/** The connection is gone (the child exited, the HTTP session expired): connect again. */
class Disconnected extends Error {}

interface Transport {
  request(host: Host, id: number, method: string, params: unknown): Promise<JsonRpcMessage>
  notify(host: Host, method: string): Promise<void>
  /** Stops waiting for a response that timed out. */
  cancel(id: number): void
  reset(): void
}

class HttpTransport implements Transport {
  private sessionId: string | undefined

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

  reset(): void {
    this.sessionId = undefined
  }

  private async post(host: Host, body: object) {
    const headers: Record<string, string> = {
      ...this.spec.headers,
      'content-type': 'application/json',
      accept: 'application/json, text/event-stream',
      'mcp-protocol-version': PROTOCOL_VERSION,
    }
    if (this.sessionId !== undefined) headers['mcp-session-id'] = this.sessionId
    const response = await host.fetch(this.spec.url, { method: 'POST', headers, body: JSON.stringify(body) })
    if (response.status === 404 && this.sessionId !== undefined) throw new Disconnected('the server no longer has this session')
    if (!response.ok) throw new Error(`HTTP ${response.status} from ${this.spec.url}`)
    this.sessionId = response.headers['mcp-session-id'] ?? this.sessionId
    return response
  }
}

class StdioTransport implements Transport {
  private child: Promise<Child> | undefined
  private exited: string | undefined
  private buffer = ''
  private stderr = ''
  private reading: Promise<void> | undefined
  private readonly inbox = new Map<number, JsonRpcMessage>()
  private readonly abandoned = new Set<number>()

  constructor(private readonly spec: StdioSpec) {}

  async request(host: Host, id: number, method: string, params: unknown): Promise<JsonRpcMessage> {
    const started = this.start(host)
    const token = await started
    await this.write(host, token, { jsonrpc: '2.0', id, method, params })
    // Responses arrive in any order, and several requests may be waiting. Whoever waits pulls
    // the next piece of output; there is one read in flight at a time.
    for (;;) {
      const message = this.inbox.get(id)
      if (message !== undefined) {
        this.inbox.delete(id)
        return message
      }
      if (this.abandoned.has(id)) throw new Error(`${method}: abandoned`)
      if (this.child !== started) throw new Disconnected(`${this.spec.command} was restarted`)
      if (this.exited !== undefined) throw new Disconnected(this.exited)
      const isMine = this.reading === undefined
      this.reading ??= this.pull(host, token).finally(() => { this.reading = undefined })
      try {
        await this.reading
      } catch (err) {
        // A read another hook started may be cut short with that hook; only our own failing is final.
        if (isMine && this.child === started) this.exited = `reading from ${this.spec.command} failed: ${reason(err)}`
      }
    }
  }

  async notify(host: Host, method: string): Promise<void> {
    await this.write(host, await this.start(host), { jsonrpc: '2.0', method })
  }

  cancel(id: number): void {
    this.abandoned.add(id)
  }

  reset(): void {
    this.child = undefined
    this.exited = undefined
    this.buffer = ''
    this.stderr = ''
    this.inbox.clear()
  }

  /** The child, started on first use and started again after it has exited. */
  private start(host: Host): Promise<Child> {
    if (this.exited !== undefined) this.reset()
    this.child ??= host
      .open({ argv: [this.spec.command, ...(this.spec.args ?? [])], cwd: this.spec.cwd, env: this.spec.env })
      .then(opened => opened.token)
    this.child.catch(() => { this.child = undefined })
    return this.child
  }

  private async write(host: Host, token: Child, message: object): Promise<void> {
    try {
      await host.send(token, JSON.stringify(message) + '\n')
    } catch (err) {
      // The pipe is gone: the child exited since it last answered.
      this.exited ??= `writing to ${this.spec.command} failed: ${reason(err)}`
      throw new Disconnected(this.exited)
    }
  }

  private async pull(host: Host, token: Child): Promise<void> {
    const piece = await host.read(token)
    if ('exit' in piece) {
      const tail = this.stderr.trim().split('\n').at(-1)
      this.exited = `${this.spec.command} exited (code ${piece.exit.code ?? piece.exit.signal})${tail ? `: ${tail}` : ''}`
      return
    }
    if (!('text' in piece)) return
    if (piece.stream === 'stderr') {
      this.stderr = (this.stderr + piece.text).slice(-2000)
      return
    }
    this.buffer += piece.text
    for (let end = this.buffer.indexOf('\n'); end >= 0; end = this.buffer.indexOf('\n')) {
      const line = this.buffer.slice(0, end).trim()
      this.buffer = this.buffer.slice(end + 1)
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
      } else if (!this.abandoned.delete(message.id)) {
        this.inbox.set(message.id, message)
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

  constructor(readonly name: string, spec: ServerSpec) {
    this.transport = 'url' in spec ? new HttpTransport(spec) : new StdioTransport(spec)
  }

  list(host: Host): Promise<Descriptor[]> {
    const now = Date.now()
    if (this.listing === undefined || now - this.listing.at > DISCOVERY_TTL_MS) {
      const items = this.request(host, 'interceptors/list', {}, CONNECT_TIMEOUT_MS)
        .then(result => (result as { interceptors: Descriptor[] }).interceptors)
      this.listing = { at: now, items }
      items.catch(() => { this.listing = undefined })
    }
    return this.listing.items
  }

  invoke(host: Host, params: Record<string, unknown>, timeoutMs: number): Promise<unknown> {
    return this.request(host, 'interceptor/invoke', params, timeoutMs)
  }

  private async request(host: Host, method: string, params: unknown, timeoutMs: number): Promise<unknown> {
    try {
      await this.connect(host)
      return await this.send(host, method, params, timeoutMs)
    } catch (err) {
      if (!(err instanceof Disconnected)) throw err
      this.transport.reset()
      this.ready = undefined
      this.listing = undefined
      await this.connect(host)
      return this.send(host, method, params, timeoutMs)
    }
  }

  private connect(host: Host): Promise<void> {
    this.ready ??= (async () => {
      await this.send(host, 'initialize', {
        protocolVersion: PROTOCOL_VERSION,
        capabilities: {},
        clientInfo: { name: 'claude-code-mcp-interceptors', version: '0.1.0' },
      }, CONNECT_TIMEOUT_MS)
      await this.transport.notify(host, 'notifications/initialized')
    })()
    this.ready.catch(() => { this.ready = undefined })
    return this.ready
  }

  private send(host: Host, method: string, params: unknown, timeoutMs: number): Promise<unknown> {
    const id = this.nextId++
    return new Promise((resolve, reject) => {
      const timer = host.after(timeoutMs, () => {
        this.transport.cancel(id)
        reject(new Error(`${method}: no answer from ${this.name} within ${timeoutMs} ms`))
      })
      this.transport.request(host, id, method, params).then(
        message => {
          timer.cancel()
          if (message.error === undefined) resolve(message.result)
          else reject(new Error(`${method}: ${message.error.message} (${message.error.code})`))
        },
        err => {
          timer.cancel()
          reject(err)
        },
      )
    })
  }
}
