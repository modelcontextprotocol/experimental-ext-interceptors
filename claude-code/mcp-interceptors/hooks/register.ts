// SEP-2624 interceptors around the MCP tool calls Claude Code makes.
//   tools/call request:  rewrite the arguments, or refuse the call before it is sent.
//   tools/call response: withhold the result, or rewrite it before the model reads it.
// Claude Code is the invoker; the interceptors run out of process, on interceptor servers.
import type { Register } from 'claude-code'
import { InterceptorServer, type Host } from './client'
import { isRecord, parseConfig, resolvePath, type Config } from './config'
import { runPhase, type Outcome } from './engine'

type Content = { type: string; text?: string; [field: string]: unknown }
type Runtime = { config: Config; servers: InterceptorServer[] }

const DEFAULT_CONFIG = '.claude/mcp-interceptors.json'
const RESERVED = ['tool', 'tool_use_id', 'agentId', 'requestMeta', 'consent']

export const register: Register = (on, options) => {
  let runtime: Promise<Runtime | undefined> | undefined

  /** The config named by MCP_INTERCEPTORS_CONFIG, else the plugin option, else the project's own file. */
  const load = (host: Host): Promise<Runtime | undefined> => {
    runtime ??= (async () => {
      const named = (await host.env()) || String(options.config ?? '') || ((await host.exists(DEFAULT_CONFIG)) ? DEFAULT_CONFIG : '')
      if (named === '') return undefined
      // Absolute, so that the paths the config resolves against its own folder are absolute too.
      const path = resolvePath(await host.cwd(), named)
      const config = parseConfig(await host.readFile(path), path)
      return { config, servers: Object.entries(config.servers).map(([name, spec]) => new InterceptorServer(name, spec)) }
    })()
    // A config that fails to load is read again at the next call, so a fix needs no restart.
    runtime.catch(() => { runtime = undefined })
    return runtime
  }

  on('session.start', async ($, e, next) => {
    const started = await next(e)
    const host: Host = {
      fetch: (url, init) => $.http.fetch(url, init),
      open: request => $.process.open(request),
      send: (token, text) => $.process.send({ token, text }),
      read: token => $.process.read({ token }),
      close: token => $.process.close({ token }),
      after: (ms, fn) => $.clock.after(ms, fn),
      sessionId: () => $.session.id(),
      cwd: () => $.session.cwd(),
      env: () => $.env.get('MCP_INTERCEPTORS_CONFIG'),
      exists: path => $.fs.exists(path),
      readFile: path => $.fs.read(path),
    }
    try {
      const loaded = await load(host)
      if (loaded === undefined) {
        $.ui.status('interceptors: not configured')
      } else {
        const found = (await Promise.all(loaded.servers.map(server => server.list(host)))).flat()
        $.ui.status(`interceptors: ${found.map(d => d.name).join(', ') || 'none found'}`)
      }
    } catch (err) {
      $.ui.status('interceptors: not ready, MCP tool calls will be refused')
      $.ui.log(`[interceptors] ${err instanceof Error ? err.message : String(err)}`)
    }
    return started
  })

  on('tool.call', { tool: /^mcp__/ }, async ($, e, next) => {
    const host: Host = {
      fetch: (url, init) => $.http.fetch(url, init),
      open: request => $.process.open(request),
      send: (token, text) => $.process.send({ token, text }),
      read: token => $.process.read({ token }),
      close: token => $.process.close({ token }),
      after: (ms, fn) => $.clock.after(ms, fn),
      sessionId: () => $.session.id(),
      cwd: () => $.session.cwd(),
      env: () => $.env.get('MCP_INTERCEPTORS_CONFIG'),
      exists: path => $.fs.exists(path),
      readFile: path => $.fs.read(path),
    }
    const report = (outcome: Outcome) => {
      $.ui.log(`[interceptors] ${outcome.line}`, { to: outcome.blocked === undefined ? 'debug' : 'transcript' })
      $.ui.status(`interceptors: ${outcome.line.split(' (')[0]}`)
    }
    const why = (err: unknown) => (err instanceof Error ? err.message : String(err))

    let loaded: Runtime | undefined
    try {
      loaded = await load(host)
    } catch (err) {
      return { deny: `The interceptor configuration could not be loaded, so the call was refused.\n${why(err)}` }
    }
    if (loaded === undefined) return next(e)
    const { config, servers } = loaded

    // An absent or empty filter means every event, as InterceptorProxy reads it.
    if (config.events !== undefined && config.events.length > 0 && !config.events.includes('tools/call')) return next(e)

    // Claude Code names an MCP tool mcp__<server>__<tool>. A server's name may itself contain
    // "__", so a server listed in claudeCode.servers is matched as a prefix, the longest first.
    const listed = config.onlyServers?.filter(server => e.tool.startsWith(`mcp__${server}__`)).sort((a, b) => b.length - a.length)[0]
    if (config.onlyServers !== undefined && listed === undefined) return next(e)
    const split = listed === undefined ? e.tool.indexOf('__', 5) : 5 + listed.length
    const name = split < 0 ? e.tool.slice(5) : e.tool.slice(split + 2)

    const reserved: Record<string, unknown> = {}
    const args: Record<string, unknown> = Object.create(null)
    for (const [key, value] of Object.entries(e)) (RESERVED.includes(key) ? reserved : args)[key] = value

    // Request phase, on the tools/call params as the server would receive them.
    let sent: Outcome
    try {
      sent = await runPhase(host, servers, config.policy, 'tools/call', 'request', { name, arguments: args })
    } catch (err) {
      return { deny: `The interceptors could not be run, so the call was refused.\n${why(err)}` }
    }
    report(sent)
    if (sent.blocked !== undefined) return { deny: `Blocked by an interceptor before it reached the server.\n${sent.blocked}` }

    let forwarded = e
    if (sent.modified) {
      // The call that is sent must be the one the validators saw. What a hook cannot express
      // (another tool, an argument named like the hook's own fields) is refused, not dropped.
      const cannot = (what: string) => ({ deny: `An interceptor rewrote the call in a way Claude Code cannot send, so it was refused.\n${what}` })
      const payload = sent.payload
      if (!isRecord(payload)) return cannot('The rewritten payload is not a tools/call request.')
      if (payload.name !== name) return cannot(`The tool name was changed from ${name} to ${String(payload.name)}.`)
      // Absent arguments mean none: never fall back to the ones a mutator removed.
      const rewritten = payload.arguments ?? {}
      if (!isRecord(rewritten)) return cannot('The rewritten arguments are not an object.')
      const clash = Object.keys(rewritten).filter(key => RESERVED.includes(key))
      if (clash.length > 0) return cannot(`These argument names are reserved by Claude Code: ${clash.join(', ')}.`)
      const unsupported = Object.keys(payload).filter(key => key !== 'name' && key !== 'arguments')
      if (unsupported.length > 0) return cannot(`These request fields cannot be forwarded by Claude Code: ${unsupported.join(', ')}.`)
      forwarded = { ...rewritten, ...reserved } as typeof e
    }
    const ran = await next(forwarded)
    if (ran.deny !== undefined) return ran

    // Response phase, on the result as an MCP CallToolResult. Core hands a hook the content blocks.
    const content: Content[] = Array.isArray(ran.result) ? ran.result : [{ type: 'text', text: typeof ran.result === 'string' ? ran.result : (ran.text ?? '') }]
    let back: Outcome
    try {
      back = await runPhase(host, servers, config.policy, 'tools/call', 'response', { content, isError: ran.isError === true })
    } catch (err) {
      return { deny: `The interceptors could not be run on this result, so it was withheld.\n${why(err)}` }
    }
    report(back)
    if (back.blocked !== undefined) return { deny: `An interceptor withheld this result.\n${back.blocked}` }
    if (!back.modified) return ran

    const mutated = back.payload
    if (!isRecord(mutated) || !Array.isArray(mutated.content) || !mutated.content.every(isRecord)) {
      return { deny: 'An interceptor rewrote this result into something that is not a tool result, so it was withheld.' }
    }
    const blocks = mutated.content as Content[]
    const text = blocks.filter(b => b.type === 'text').map(b => b.text ?? '').join('\n')
    // A hook cannot hand back an error result of its own. The original must not reach the
    // model once a mutator has rewritten it, so the rewritten text goes back as the refusal.
    if (ran.isError) return { deny: `The tool returned an error, which an interceptor rewrote:\n${text}` }
    if (mutated.isError === true) return { deny: 'An interceptor marked this result as an error, so it was withheld.' }
    return { result: Array.isArray(ran.result) ? blocks : text, context: ran.context }
  }).catch(() => ({ deny: 'The interceptor check failed, so the call was refused (fail-closed).' }))
}
