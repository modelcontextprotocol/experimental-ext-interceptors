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
  /** The events to intercept; absent or empty, every event the mod covers (as the proxy reads it). */
  events?: string[]
  policy: Policy
  /** The Claude Code MCP servers whose calls are intercepted; absent, all of them. */
  onlyServers?: string[]
}

const OVERRIDE_KEYS = ['mode', 'failOpen', 'timeoutMs', 'priorityHint', 'config']
/** What the proxy expands from the environment in any string value. */
const ENVIRONMENT_REFERENCE = /\$\{[A-Za-z_][A-Za-z0-9_]*\}/

/**
 * Parses and checks the config. `path` is the file's absolute path. A value of the wrong type
 * is refused rather than read loosely: `"failOpen": "false"` must not run as fail-open.
 */
export function parseConfig(text: string, path: string): Config {
  const raw: unknown = JSON.parse(withoutComments(text))
  if (!isRecord(raw)) throw new Error('the config must be a JSON object')
  if (!isRecord(raw.interceptorServers) || Object.keys(raw.interceptorServers).length === 0) {
    throw new Error('"interceptorServers" must name at least one interceptor server')
  }
  // The proxy expands ${VAR} in every string value and the mod cannot. Refuse a reference in
  // any section the mod reads, so that no value is used, or sent to an interceptor, unexpanded.
  for (const section of ['interceptorServers', 'events', 'policy', 'claudeCode']) {
    if (raw[section] !== undefined && ENVIRONMENT_REFERENCE.test(JSON.stringify(raw[section]))) {
      throw new Error(`"${section}" uses \${VAR} expansion, which the mod does not support`)
    }
  }

  // As the proxy does: a command that names a directory, and cwd, resolve against the config
  // file's folder; a bare command is looked up on PATH; each server starts in that folder
  // unless it names a cwd.
  const folder = resolvePath(path, '..')

  const servers: Record<string, ServerSpec> = Object.create(null)
  for (const [name, spec] of Object.entries(raw.interceptorServers)) {
    const at = `interceptorServers.${name}`
    if (!isRecord(spec)) throw new Error(`${at} must be an object`)
    if (spec.url !== undefined) {
      servers[name] = { url: string(spec.url, `${at}.url`), headers: optional(spec.headers, `${at}.headers`, stringMap) }
    } else if (spec.command !== undefined) {
      const command = string(spec.command, `${at}.command`)
      servers[name] = {
        command: /[/\\]/.test(command) ? resolvePath(folder, command) : command,
        args: optional(spec.args, `${at}.args`, strings),
        env: optional(spec.env, `${at}.env`, stringMap),
        cwd: resolvePath(folder, optional(spec.cwd, `${at}.cwd`, string) ?? '.'),
      }
    } else {
      throw new Error(`${at} needs a "command" or a "url"`)
    }
  }

  const claudeCode = optional(raw.claudeCode, 'claudeCode', record) ?? {}
  return {
    servers,
    events: optional(raw.events, 'events', strings),
    policy: parsePolicy(raw.policy),
    onlyServers: optional(claudeCode.servers, 'claudeCode.servers', strings)?.map(toolNamePart),
  }
}

function parsePolicy(raw: unknown): Policy {
  const policy = optional(raw, 'policy', record) ?? {}
  const interceptors: Record<string, Override> = {}
  for (const [name, value] of Object.entries(optional(policy.interceptors, 'policy.interceptors', record) ?? {})) {
    const at = `policy.interceptors.${name}`
    const override = record(value, at)
    // Refuse what the mod does not implement rather than run an interceptor differently
    // from what the deployer wrote.
    const unknown = Object.keys(override).filter(key => !OVERRIDE_KEYS.includes(key))
    if (unknown.length > 0) throw new Error(`${at}: ${unknown.join(', ')} is not supported by the mod`)
    if (override.mode !== undefined && override.mode !== 'active' && override.mode !== 'audit') {
      throw new Error(`${at}.mode must be "active" or "audit"`)
    }
    interceptors[name] = {
      mode: override.mode,
      failOpen: optional(override.failOpen, `${at}.failOpen`, boolean),
      timeoutMs: optional(override.timeoutMs, `${at}.timeoutMs`, timeout),
      priorityHint: optional(override.priorityHint, `${at}.priorityHint`, priority),
      config: optional(override.config, `${at}.config`, record),
    }
  }
  return {
    include: optional(policy.include, 'policy.include', strings),
    defaultTimeoutMs: optional(policy.defaultTimeoutMs, 'policy.defaultTimeoutMs', timeout),
    interceptors,
  }
}

/** A server's name as Claude Code spells it inside a tool name (mcp__<server>__<tool>). */
export function toolNamePart(name: string): string {
  return name.replace(/[^a-zA-Z0-9_-]/g, '_')
}

/** `path` against `base`, with `.` and `..` segments folded. An absolute `path` stands alone. */
export function resolvePath(base: string, path: string): string {
  const isAbsolute = (p: string) => /^([/\\]|[A-Za-z]:[/\\])/.test(p)
  const joined = isAbsolute(path) ? path : `${base}/${path}`
  const root = /^[A-Za-z]:[/\\]/.test(joined) ? joined.slice(0, 2) : ''
  const out: string[] = []
  for (const segment of joined.slice(root.length).split(/[/\\]+/)) {
    if (segment === '' || segment === '.') continue
    if (segment === '..') out.pop()
    else out.push(segment)
  }
  return `${root}/${out.join('/')}`
}

// Each check returns the value or throws, naming where in the config it is.

function optional<T>(value: unknown, at: string, check: (value: unknown, at: string) => T): T | undefined {
  return value === undefined ? undefined : check(value, at)
}

function string(value: unknown, at: string): string {
  if (typeof value !== 'string' || value === '') throw new Error(`${at} must be a non-empty string`)
  return value
}

function boolean(value: unknown, at: string): boolean {
  if (typeof value !== 'boolean') throw new Error(`${at} must be true or false`)
  return value
}

function timeout(value: unknown, at: string): number {
  if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) throw new Error(`${at} must be a positive number of milliseconds`)
  return value
}

function priority(value: unknown, at: string): Priority {
  const isNumber = (v: unknown) => typeof v === 'number' && Number.isFinite(v)
  if (isNumber(value)) return value as number
  if (isRecord(value) && Object.entries(value).every(([key, v]) => (key === 'request' || key === 'response') && isNumber(v))) return value as Priority
  throw new Error(`${at} must be a number, or an object with a number for "request" and/or "response"`)
}

function strings(value: unknown, at: string): string[] {
  if (!Array.isArray(value) || value.some(item => typeof item !== 'string')) throw new Error(`${at} must be a list of strings`)
  return value as string[]
}

function stringMap(value: unknown, at: string): Record<string, string> {
  if (!isRecord(value) || Object.values(value).some(item => typeof item !== 'string')) throw new Error(`${at} must be an object of strings`)
  return value as Record<string, string>
}

function record(value: unknown, at: string): Record<string, unknown> {
  if (!isRecord(value)) throw new Error(`${at} must be an object`)
  return value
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

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}
