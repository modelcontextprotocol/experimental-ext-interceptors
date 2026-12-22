# Decision Log

This document records significant decisions made by the Interceptors Working Group, using an ADR-lite (Architecture Decision Record) format. Each entry links the meeting notes, pull requests or issues it rests on. New entries are added by pull request, newest at the bottom.

For background on the ADR format, see [adr.github.io](https://adr.github.io/). For how working groups make and record decisions, see [Making decisions](https://modelcontextprotocol.io/community/working-interest-groups#making-decisions) and [Decision records](https://modelcontextprotocol.io/community/communication#decision-records).

---

### 2026-12-18: Add `sink` as a third interceptor type

**Status:** Accepted by the WG. Adding it to SEP-2624 still needs Core Maintainer approval.

**Decided by:** The Interceptors WG, by lazy consensus. The question was opened at the [Dec 8 meeting](https://github.com/modelcontextprotocol/modelcontextprotocol/discussions/3637) and [on Discord](https://discord.com/channels/1358869848138059966/1474446054291279933/1579911329568002099), and no WG member blocked it in the 10 days that followed.

**Context:** SEP-2624 had an `observability` type until April 2026. It was removed to simplify the SEP, avoid overlap with telemetry and avoid confusion about the role of interceptors ([Apr 23 notes](https://github.com/modelcontextprotocol/modelcontextprotocol/discussions/2625)). Peder gave use cases that telemetry does not cover, such as avatar visualization and context-based triggers, and the group asked for concrete examples. Peder proposed a `sink` type in [#28](https://github.com/modelcontextprotocol/experimental-ext-interceptors/pull/28). The [Nov 10 meeting](https://github.com/modelcontextprotocol/modelcontextprotocol/discussions/3536) recorded no decision on sinks, audit mode or custom events.

**Decision:** Add `sink` to the working copy of the SEP (`docs/sep.md`) as a third interceptor type, alongside validators and mutators. A sink reacts to an operation and cannot block it or change the payload. Sinks run after validators and mutators in both directions, so on the receiving path they get the mutated payload. Implementations reject sinks declared with `mode: "audit"`.

**Rationale:** A validator in audit mode keeps an enforcement interface that is switched off. A sink has none, so it cannot be promoted to affect the interaction. The name `sink` avoids suggesting overlap with OpenTelemetry. Compliance logging that must also capture rejected operations stays an audit-mode validator. Sinks run after mutators on the receiving path so that they cannot keep content a mutator redacts.

**Next steps:**
- Merge #28 into the working copy.
- Bring the C# SDK and the Claude Code mod in #54 in line with the receiving order. Both currently run sinks before mutators.
- Update the [WG charter](https://modelcontextprotocol.io/community/working-groups/interceptors), which describes only validators and mutators.
- Raise sinks with the Core Maintainer joining on Jan 5, and link this entry from [SEP-2624](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2624).

**References:**
- [#28](https://github.com/modelcontextprotocol/experimental-ext-interceptors/pull/28) and its rationale section in `docs/sep.md`
- [Issue #16](https://github.com/modelcontextprotocol/experimental-ext-interceptors/issues/16)
- Meeting notes: [Apr 23](https://github.com/modelcontextprotocol/modelcontextprotocol/discussions/2625), [Nov 10](https://github.com/modelcontextprotocol/modelcontextprotocol/discussions/3536), [Dec 8](https://github.com/modelcontextprotocol/modelcontextprotocol/discussions/3637)
