# 0012. Conversation fingerprint: canonical form, lookup, and single claim

Status: Accepted

## Context

The gateway groups requests into conversations without any change to the client (ADR 0010). Each reply is fingerprinted, and the next request from the same conversation finds that fingerprint and reuses the conversation ID. For this to work, the same conversation has to produce the same bytes on each turn, even when the client re-serializes the messages.

Clients vary in ways that do not change meaning: message content as a plain string or as a list of parts, empty optional fields, JSON key order and whitespace in tool-call arguments, and trailing whitespace the client trims before it echoes a reply back.

Separately, two agent runs must never end up in one conversation. A reply's fingerprint could be found by two requests, for example a client retry or two parallel branches of one run. If both claim the same ID, their traces merge.

## Decision

**Canonical form.** A message list is converted to a canonical list before hashing. Each message becomes an object with these keys, in this order, and optional keys are omitted when empty:

- `role`: the role as sent.
- `content`: a single text string. A plain string is used as is. A list of parts becomes the text of its `text` parts, joined in order with no separator. Other part types are replaced by `[<type>:<sha256 of the part's JSON>]`. A null content becomes an empty string.
- `tool_calls`: for an assistant message, a list of `{id, name, arguments}` in the order sent. `arguments` is parsed as JSON and re-serialized with sorted keys and no extra whitespace. If it does not parse, the raw string is used.
- `tool_call_id`: for a tool message, as sent.
- `name`: when present and non-empty, for any role. A named assistant message keeps its name in the canonical form, so a client that echoes the name matches the stored fingerprint.

Text is normalized before use: Unicode NFC, and leading and trailing whitespace removed from `content`.

**Hashing.** The canonical list is serialized as JSON with sorted keys, separators `,` and `:`, and UTF-8 (no ASCII escaping). It is hashed with HMAC-SHA256 using the key `TRACE_HASH_KEY`, and the hex digest is the fingerprint. Only the digest is stored.

**Storing a reply.** After a reply, the gateway builds the canonical form of the request's messages followed by the reply as an assistant message, using the same rules. The reply takes the `name` of the most recent named assistant message in the request, because the same assistant continues the conversation. A first reply has no such message, so it has no name, and a client that names its assistant only from its first reply does not match on the next turn. It stores that fingerprint with the conversation ID.

**Lookup.** The lookup key is the fingerprint of the request's messages up to and including its last assistant message. A request with no assistant message does no lookup and always starts a new conversation. So two fresh runs never share an ID.

**Single claim.** Each stored reply is one entry under its fingerprint, claimable until its own expiry (`CONVERSATION_IDLE_TTL`). A claim takes one live entry and removes it, in one atomic operation (`ZPOPMIN` on a per-fingerprint sorted set scored by expiry in Redis, after expired entries are removed; a pop in the memory store). Two requests never get the same entry. Two runs that produce the same fingerprint each keep their own entry and their own conversation ID. A claim never merges runs. The continuing reply stores a new entry, so the next turn of the run that claimed still matches.

**Implementation.** Python first. A Rust port is possible later if profiling shows the hashing costs too much. The canonical rules and the test fixtures are the contract, so a port must pass the same fixtures.

## Consequences

- A client's harmless re-serialization does not split a conversation, because the canonical form ignores it.
- A client retry of the same request starts a new conversation, because the first claim already consumed the fingerprint. That is intended: the retry is a different claim, and it stays separate.
- Two conversations with identical histories each keep their own ID, and each entry is claimed once, so they are never merged. Their histories cannot be told apart, though. After they fork, the next turns may take each other's ID, so a trace can group turns from both runs. This is the accepted limit of identity by content.
- Tests use recorded multi-turn requests from the OpenAI SDK and LangGraph as fixtures. Every later turn must match its earlier reply, and a parallel repeat must not.
- The rules are part of the contract. A change to them starts new conversation IDs for existing conversations, so it needs an ADR and a note in the release.

## Alternatives considered

- **Hash the raw JSON of the messages.** Rejected: key order, whitespace, and the content-shape difference change the hash without any change in meaning.
- **Hash only the last message.** Rejected: it does not identify the conversation, so two different runs could match.
- **Keep the fingerprint after a match (no single claim).** Rejected: two branches that share a history would merge into one conversation.
- **Merge colliding runs under one ID.** Rejected: it merges the traces of separate runs.
- **Port the canonical form to Rust now.** Deferred until profiling shows it is needed.

## When to revisit

- Profiling shows the canonical form or the hash is a measurable cost per request.
- A client sends a message shape the rules do not cover (add the rule and a fixture; this changes IDs, see Consequences).
