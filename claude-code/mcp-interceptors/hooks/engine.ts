// The SEP-2624 execution model for a client-side invoker: discover across the interceptor
// servers, resolve the invoker policy, and run one (event, phase).
import type { Descriptor, Host, InterceptorServer } from './client'
import { isRecord, type Policy } from './config'

export type Phase = 'request' | 'response'

export type Outcome = {
  /** Why the operation is refused; absent when it may go on. */
  blocked?: string
  modified: boolean
  payload: unknown
  /** One line for the log: the event, the phase and what each interceptor did. */
  line: string
}

type Bound = {
  name: string
  type: Descriptor['type']
  server: InterceptorServer
  mode: 'active' | 'audit'
  failOpen: boolean
  timeoutMs: number
  priority: number
  config?: Record<string, unknown>
}

/** Override, then the interceptor's declared value, then the SEP default. */
function bind(descriptor: Descriptor, server: InterceptorServer, policy: Policy, phase: Phase): Bound {
  const override = policy.interceptors?.[descriptor.name] ?? {}
  const hint = override.priorityHint ?? descriptor.priorityHint
  const priority = typeof hint === 'number' ? hint : isRecord(hint) ? hint[phase] : undefined
  return {
    name: descriptor.name,
    type: descriptor.type,
    server,
    // A declared value comes from the server: only the exact value counts, so that a stray
    // string cannot turn a guard to audit mode or fail-open.
    mode: override.mode ?? (descriptor.mode === 'audit' ? 'audit' : 'active'),
    failOpen: override.failOpen ?? descriptor.failOpen === true,
    timeoutMs: override.timeoutMs ?? policy.defaultTimeoutMs ?? 5_000,
    priority: typeof priority === 'number' ? priority : 0,
    config: override.config,
  }
}

/**
 * Reads a validation result. A reply that is not one (empty, another result type, a `valid`
 * that is not a boolean) throws: it is a failed interceptor, not a pass.
 * Returns why the operation is blocked, or undefined when it may go on.
 */
function verdict(result: unknown): string | undefined {
  if (!isRecord(result) || result.type !== 'validation') throw new Error(`answered ${kindOf(result)} instead of a validation result`)
  if (typeof result.valid !== 'boolean') throw new Error('answered a validation result without a boolean "valid"')
  if (result.valid) return undefined
  const messages = Array.isArray(result.messages) ? result.messages.filter(isRecord) : []
  // Fail-secure, as the C# SDK's ValidationVerdict: the top-level severity decides, else the
  // worst message, else block. Only "info" and "warn" are known not to block.
  const lenient = (severity: unknown) => severity === 'info' || severity === 'warn'
  const blocks = result.severity !== undefined ? !lenient(result.severity) : messages.length === 0 || messages.some(m => !lenient(m.severity))
  if (!blocks) return undefined
  return messages.map(m => m.message).filter(m => typeof m === 'string').join('; ') || 'rejected'
}

/** Reads a mutation result; throws on a reply that cannot be used as one. */
function mutation(result: unknown): { modified: boolean; payload: unknown } {
  if (!isRecord(result) || result.type !== 'mutation') throw new Error(`answered ${kindOf(result)} instead of a mutation result`)
  if (typeof result.modified !== 'boolean') throw new Error('answered a mutation result without a boolean "modified"')
  if (result.modified && (result.payload === undefined || result.payload === null)) throw new Error('reported modified: true without a payload')
  return { modified: result.modified, payload: result.payload }
}

const kindOf = (result: unknown) => (isRecord(result) && typeof result.type === 'string' ? `a ${result.type} result` : 'no usable result')
const reason = (err: unknown) => (err instanceof Error ? err.message : String(err))
const byPriority = (a: Bound, b: Bound) => a.priority - b.priority || (a.name < b.name ? -1 : a.name > b.name ? 1 : 0)

/**
 * Runs every interceptor hooked on (event, phase).
 * Request (sending): mutations, sequential by priority, then validations in parallel, then sinks.
 * Response (receiving): validations, then sinks, then mutations.
 * A discovery failure rejects, which the caller treats as a refusal.
 */
export async function runPhase(
  host: Host,
  servers: InterceptorServer[],
  policy: Policy,
  event: string,
  phase: Phase,
  payload: unknown,
): Promise<Outcome> {
  const started = Date.now()
  const notes: string[] = []
  const done = (rest: Omit<Outcome, 'line'>): Outcome => ({
    ...rest,
    line: `${event} ${phase} ${rest.blocked === undefined ? 'passed' : 'blocked'} ${notes.join(' ')} (${Date.now() - started} ms)`,
  })

  const discovered = (await Promise.all(servers.map(async server => (await server.list(host)).map(descriptor => ({ descriptor, server }))))).flat()
  const missing = (policy.include ?? []).filter(name => !discovered.some(d => d.descriptor.name === name))
  if (missing.length > 0) return done({ blocked: `required interceptor(s) not found: ${missing.join(', ')}`, modified: false, payload })

  const chosen = discovered
    .filter(d => policy.include === undefined || policy.include.includes(d.descriptor.name))
    .filter(d => d.descriptor.hooks.some(h => h.phase === phase && (h.events.includes(event) || h.events.includes('*'))))
    .map(d => bind(d.descriptor, d.server, policy, phase))

  const context = { timestamp: new Date().toISOString(), sessionId: await host.sessionId() }
  const call = (b: Bound, current: unknown) =>
    b.server.invoke(host, { name: b.name, event, phase, payload: current, config: b.config, timeoutMs: b.timeoutMs, context }, b.timeoutMs)

  let current = payload
  let modified = false

  const mutate = async (): Promise<string | undefined> => {
    for (const m of chosen.filter(b => b.type === 'mutation').sort(byPriority)) {
      try {
        const result = mutation(await call(m, current))
        if (!result.modified) {
          notes.push(`${m.name}=ok`)
        } else if (m.mode === 'audit') {
          notes.push(`${m.name}=would-modify`)
        } else {
          current = result.payload
          modified = true
          notes.push(`${m.name}=modified`)
        }
      } catch (err) {
        if (m.mode !== 'audit' && !m.failOpen) {
          notes.push(`${m.name}=FAILED`)
          return `${m.name} failed: ${reason(err)}`
        }
        notes.push(`${m.name}=failed-open`)
      }
    }
    return undefined
  }

  const validate = async (): Promise<string | undefined> => {
    const verdicts = await Promise.all(chosen.filter(b => b.type === 'validation').map(async v => {
      try {
        const why = verdict(await call(v, current))
        if (why === undefined) {
          notes.push(`${v.name}=ok`)
        } else if (v.mode === 'audit') {
          notes.push(`${v.name}=would-block`)
        } else {
          notes.push(`${v.name}=BLOCKED`)
          return `${v.name}: ${why}`
        }
      } catch (err) {
        if (v.mode !== 'audit' && !v.failOpen) {
          notes.push(`${v.name}=FAILED`)
          return `${v.name} failed: ${reason(err)}`
        }
        notes.push(`${v.name}=failed-open`)
      }
      return undefined
    }))
    const reasons = verdicts.filter(r => r !== undefined)
    return reasons.length > 0 ? reasons.join('\n') : undefined
  }

  const sinks = () => {
    for (const s of chosen.filter(b => b.type === 'sink')) {
      notes.push(`${s.name}=sent`)
      call(s, structuredClone(current)).catch(() => {})
    }
  }

  if (phase === 'request') {
    const blocked = (await mutate()) ?? (await validate())
    if (blocked !== undefined) return done({ blocked, modified: false, payload })
    sinks()
  } else {
    const blocked = await validate()
    if (blocked !== undefined) return done({ blocked, modified: false, payload })
    sinks()
    const failed = await mutate()
    if (failed !== undefined) return done({ blocked: failed, modified: false, payload })
  }
  return done({ modified, payload: current })
}
