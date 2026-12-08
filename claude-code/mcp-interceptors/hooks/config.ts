// The mod's configuration file: the `interceptorServers`, `events` and `policy` sections of an
// InterceptorProxy config (csharp/sdk/samples/InterceptorProxy), plus an optional `claudeCode`
// section. Other keys, such as the proxy's `backend`, are ignored, so a proxy config loads as is.
import type { ServerSpec } from './client'

type Priority = number | { request?: number; response?: number }

/** SEP-2624 invoker overrides for one interceptor, plus the config sent on every invoke. */
export type Override = {
  mode?: 'active' | 'audit'
  failOpen?: boolean
  timeoutMs?: number
  priorityHint?: Priority
  config?: Record<string, unknown>
}

export type Policy = {
  /** Only these interceptors run; a listed one that is not discovered blocks every call. */
  include?: string[]
  defaultTimeoutMs?: number
  interceptors?: Record<string, Override>
}

export type Config = {
  servers: Record<string, ServerSpec>
  /** The events to intercept; absent, every event the mod covers. */
  events?: string[]
  policy: Policy
  /** The Claude Code MCP servers whose calls are intercepted; absent, all of them. */
  onlyServers?: string[]
}

const OVERRIDE_KEYS = ['mode', 'failOpen', 'timeoutMs', 'priorityHint', 'config']

export function parseConfig(text: string, path: string): Config {
  const raw = JSON.parse(withoutComments(text)) as Record<string, unknown>
  if (!isRecord(raw)) throw new Error('the config must be a JSON object')
  if (!isRecord(raw.interceptorServers) || Object.keys(raw.interceptorServers).length === 0) {
    throw new Error('"interceptorServers" must name at least one interceptor server')
  }

  // As the proxy does: a relative command path and cwd resolve against the config file's
  // folder, and each server starts there unless it names a cwd.
  const cut = Math.max(path.lastIndexOf('/'), path.lastIndexOf('\\'))
  const folder = cut < 0 ? '.' : cut === 0 ? '/' : path.slice(0, cut)
  const resolve = (p: string) => (/^([/\\]|[A-Za-z]:)/.test(p) ? p : `${folder}/${p}`)

  const servers: Record<string, ServerSpec> = {}
  for (const [name, spec] of Object.entries(raw.interceptorServers)) {
    if (!isRecord(spec)) throw new Error(`interceptorServers.${name} must be an object`)
    if (JSON.stringify(spec).includes('${')) throw new Error(`interceptorServers.${name}: \${VAR} expansion is not supported by the mod`)
    if (typeof spec.url === 'string') {
      servers[name] = { url: spec.url, headers: spec.headers as Record<string, string> | undefined }
    } else if (typeof spec.command === 'string') {
      servers[name] = {
        command: /^\.\.?[/\\]/.test(spec.command) ? resolve(spec.command) : spec.command,
        args: spec.args as string[] | undefined,
        env: spec.env as Record<string, string> | undefined,
        cwd: typeof spec.cwd === 'string' ? resolve(spec.cwd) : folder,
      }
    } else {
      throw new Error(`interceptorServers.${name} needs a "command" or a "url"`)
    }
  }

  const policy = (raw.policy ?? {}) as Policy
  if (!isRecord(policy)) throw new Error('"policy" must be an object')
  for (const [name, override] of Object.entries(policy.interceptors ?? {})) {
    // Refuse what the mod does not implement rather than run an interceptor differently
    // from what the deployer wrote.
    const unknown = Object.keys(override).filter(key => !OVERRIDE_KEYS.includes(key))
    if (unknown.length > 0) throw new Error(`policy.interceptors.${name}: ${unknown.join(', ')} is not supported by the mod`)
  }

  const claudeCode = isRecord(raw.claudeCode) ? raw.claudeCode : {}
  return {
    servers,
    events: raw.events as string[] | undefined,
    policy,
    onlyServers: (claudeCode.servers as string[] | undefined)?.map(toolNamePart),
  }
}

/** A server's name as Claude Code spells it inside a tool name (mcp__<server>__<tool>). */
export function toolNamePart(name: string): string {
  return name.replace(/[^a-zA-Z0-9_-]/g, '_')
}

/** Removes // and block comments outside strings, so a JSON-with-comments file parses. */
function withoutComments(text: string): string {
  let out = ''
  for (let i = 0; i < text.length; i++) {
    const c = text[i]!
    if (c === '"') {
      const start = i
      for (i++; i < text.length && text[i] !== '"'; i++) if (text[i] === '\\') i++
      out += text.slice(start, i + 1)
    } else if (c === '/' && text[i + 1] === '/') {
      while (i < text.length && text[i] !== '\n') i++
      out += '\n'
    } else if (c === '/' && text[i + 1] === '*') {
      const end = text.indexOf('*/', i + 2)
      i = end < 0 ? text.length : end + 1
    } else {
      out += c
    }
  }
  return out
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}
