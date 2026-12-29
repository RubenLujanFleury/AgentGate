# 0005. Stream normalization: provider streams become core events, then OpenAI SSE

Status: Accepted

## Context

A streamed reply arrives from the provider in the provider's own event format. Anthropic sends `message_start`, `content_block_start` and `content_block_delta` events, where a tool call is a content block with an index that is not the tool call's index, and its arguments arrive as `input_json_delta` fragments. Clients of this gateway (ADR 0003) expect OpenAI `chat.completion.chunk` events.

There are two ways to get from one to the other: pass the upstream bytes through and rewrite them, or parse them into the gateway's own event type (`core/stream.py`) and write OpenAI chunks from that type.

## Decision

Every backend's `stream()` yields core `StreamEvent`s: `TextDelta`, `ToolCallStart`, `ToolCallArgumentsDelta`, `UsageEvent`, `FinishEvent`, `ErrorEvent`. `end_with_terminal` makes sure exactly one `FinishEvent` or `ErrorEvent` comes last. The OpenAI SSE writer (`api/openai/streaming.py`) turns those events into chunks. No provider bytes reach the client.

Each adapter sets the tool call index. The Anthropic adapter numbers them itself, from 0 in the order the calls start, not by the provider's content block index. The openai_compat adapter passes the upstream's own `index` through unchanged, since the upstream already numbers from 0.

## Consequences

- The client gets one wire format whichever provider answered. The same core model feeds the non-streaming response (`to_wire_response`).
- The terminal rules (one end, last) and the usage placement are enforced in one place, not in each adapter's output.
- The route can read the first events before it sends anything (ADR 0006), because it works on parsed events, not bytes.
- Usage and time to first token can be recorded from the same events, without a second parse.
- Each event is parsed and rebuilt, which costs some CPU per token. This is small next to the provider's own time per token, and it has not been measured.
- A new provider needs its own translator into the core events. Its event format is not passed through.

## Alternatives considered

- **Pass the provider's bytes through.** Rejected. The client would see the provider's format, which breaks ADR 0003. Usage and the terminal rules would still need parsing, so nothing is saved. A future fallback to another provider mid-route would not be possible on raw bytes.
- **Use each provider's SDK for streaming.** Rejected. It adds a dependency per provider, and ADR 0002 chose httpx for upstream calls.
- **Normalize in the route, not in the backend.** Rejected. Each backend would then leak its format into the route, which would have to know every provider's events.

## When to revisit

- A provider sends an event the core model cannot express, such as a citation or a server-side tool result that a client must see. Then add a core event type. Do not pass the raw event through.
- Measured CPU cost per token becomes a bottleneck at the throughput the gateway serves.
