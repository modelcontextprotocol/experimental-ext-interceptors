// SEP-2624 interceptors around the MCP tool calls Claude Code makes.
//   tools/call request:  rewrite the arguments, or refuse the call before it is sent.
//   tools/call response: withhold the result, or rewrite it before the model reads it.
// Claude Code is the invoker; the interceptors run out of process, on interceptor servers.
import type { Register } from 'claude-code'
import { InterceptorServer, type Host } from './client'
import { parseConfig, type Config } from './config'
import { runPhase, type Outcome } from './engine'

type Content = { type: string; text?: string; [field: string]: unknown }
type CallToolResult = { content: Content[]; isError: boolean }
type Runtime = { config: Config; servers: InterceptorServer[] }

const DEFAULT_CONFIG = '.claude/mcp-interceptors.json'
const RESERVED = ['tool', 'tool_use_id', 'agentId', 'requestMeta', 'consent']

export const register: Register = (on, options) => {
  let runtime: Promise<Runtime | undefined> | undefined

  /** The config named by MCP_INTERCEPTORS_CONFIG, else the plugin option, else the project's own file. */
  const load = (host: Host): Promise<Runtime | undefined> => {
    runtime ??= (async () => {
      const path = (await host.env()) || String(options.config ?? '') || ((await host.exists(DEFAULT_CONFIG)) ? DEFAULT_CONFIG : '')
      if (path === '') return undefined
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
      after: (ms, fn) => $.clock.after(ms, fn),
      sessionId: () => $.session.id(),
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
      after: (ms, fn) => $.clock.after(ms, fn),
      sessionId: () => $.session.id(),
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

    // Claude Code names an MCP tool mcp__<server>__<tool>.
    const split = e.tool.indexOf('__', 5)
    if (config.events !== undefined && !config.events.includes('tools/call')) return next(e)
    if (config.onlyServers !== undefined && !config.onlyServers.includes(e.tool.slice(5, split))) return next(e)

    const reserved: Record<string, unknown> = {}
    const args: Record<string, unknown> = {}
    for (const [key, value] of Object.entries(e)) (RESERVED.includes(key) ? reserved : args)[key] = value

    // Request phase, on the tools/call params as the server would receive them.
    let sent: Outcome
    try {
      sent = await runPhase(host, servers, config.policy, 'tools/call', 'request', { name: e.tool.slice(split + 2), arguments: args })
    } catch (err) {
      return { deny: `The interceptors could not be run, so the call was refused.\n${why(err)}` }
    }
    report(sent)
    if (sent.blocked !== undefined) return { deny: `Blocked by an interceptor before it reached the server.\n${sent.blocked}` }

    const rewritten = (sent.payload as { arguments?: Record<string, unknown> }).arguments ?? args
    const ran = await next(sent.modified ? ({ ...reserved, ...rewritten } as typeof e) : e)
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
    // A tool's own error is passed on as it came: a hook cannot hand back a rewritten error.
    if (!back.modified || ran.isError) return ran

    const mutated = (back.payload as CallToolResult).content
    return {
      result: Array.isArray(ran.result) ? mutated : mutated.filter(b => b.type === 'text').map(b => b.text ?? '').join('\n'),
      context: ran.context,
    }
  }).catch(() => ({ deny: 'The interceptor check failed, so the call was refused (fail-closed).' }))
}
