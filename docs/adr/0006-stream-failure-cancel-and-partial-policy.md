# 0006. Stream failure, cancel, and partial-usage policy

Status: Accepted

## Context

A streamed request can end in five ways after the gateway has said yes: the upstream finishes, the upstream fails mid-stream, the upstream stops early without a terminal event, the client disconnects, or the client reads too slowly to keep up. Each one needs a defined status for the client, a defined cleanup for the upstream call, and a defined ledger row. A request that fails before the first event is a different case, because the gateway can still answer with a normal JSON error.

The decisions below were fixed before the code (issue #18). Each one states its reason.

## Decision

**Before the first content event.** The route reads events until the first content event (text or a tool call) and sends nothing before then. If the backend fails first, the response is a JSON error with its own status: an upstream 4xx/5xx passes through, anything else is 502. The ledger row records that status, no tokens unless the upstream reported some, and no first-token time.
- Reason: a client that has not yet seen a byte can still be given a clean error, so it should be.
- Not built yet: retry or fallback for this case. The resilience layer is a later change, and no retry code exists yet. When it lands, retries apply only in this window. Once a content event has been sent, no retry happens.

**Mid-stream failure.** The writer sends the chunks already sent, then one error object (`{"error": {"message", "type": "api_error", "code": null}}`), and no `data: [DONE]`. The ledger row has status 502 and `partial` set.
- Reason: `[DONE]` means the answer is complete. Sending it after a failure would make a cut answer look finished. The error object uses the same envelope as the other OpenAI errors, so an SDK parses it the same way. Its `type` names the source.
- No retry after the first content event: a retry would send a second answer after text the client already has. The fake backend test checks that the second scripted stream is never opened.

**Stream that ends without a terminal event.** Treated as a mid-stream failure (the core `end_with_terminal` turns it into an `ErrorEvent`), so 502 and `partial`.

**Client disconnect.** The writer checks `request.is_disconnected()` before each chunk. A disconnect that Starlette sees first (its body task is cancelled) takes the same path. Either way the backend stream is closed, which closes the upstream HTTP call, and the ledger row gets status 499 and `partial` set. The upstream call is closed on every exit, not only through garbage collection: the response wrapper closes the body when sending stops.
- Reason: a client that has gone should not keep upstream spend running. 499 is the common code for "client closed request", so the ledger can tell it apart from an upstream failure.

**Slow client.** The writer has a bounded send buffer of 256 events. A pump task moves upstream events into it. When the buffer is full, the pump waits for the writer to take an event. If no slot frees for 10 seconds, the pump closes the upstream call and logs a warning naming the request. The row gets status 499 and `partial` set.
- Reason for a buffer, not an immediate cut: one upstream read can carry hundreds of small events. A healthy client would otherwise be cut by a burst. The test that found this was an existing 1000-chunk stream.
- Reason for 10 seconds: a stalled client holds an upstream connection and memory. Ten seconds is a stall, not a slow rate. A client that keeps reading, however slowly, frees a slot each time and is never cut.
- The 256 and 10 seconds are constants in `api/openai/streaming.py`. They are not configurable yet.

**Tokens of a cut stream.** When a stream is cut, the row records the token counts the upstream had reported so far. Anthropic reports counts in `message_start` and cumulatively in `message_delta`, so the latest values are recorded. A cut before `message_start` records no tokens.
- Reason: the upstream bills the tokens it generated. Recording only the tokens of finished streams would undercount spend. Only figures the upstream reported are recorded. Nothing is estimated.

**Time to first token.** Measured in the route, from request start until the first text or tool-call event arrives from the backend, before the response starts. Null for a JSON error and for a stream with no content.
- Reason: this is the wait the caller felt before anything appeared. The route already holds that event before it responds, so no extra plumbing is needed.

**One terminal state per request.** Each stream writes exactly one ledger row, from one cleanup block in the writer. Whichever end is reached first sets the status, and the cleanup runs once. A disconnect racing an upstream error therefore leaves one row.

**Ledger write fails during a stream.** The error is logged with its traceback, and the stream continues as if the write had succeeded: the client still gets its closing events, including `[DONE]`.
- Reason: the client already has its answer. Cutting the response would penalize the caller for a storage outage, and the missing row is visible in the logs. Non-streamed requests are unchanged in this PR: a failed ledger write still fails that request. Revisit both together when the ledger gets retries.

**Ledger row cleanup on disconnect.** The row write runs in a shielded scope, so a disconnect cannot cancel it. A row is still written when the client leaves at the first chunk.

**Schema.** No migration. `partial` and `time_to_first_token_ms` already exist in `0001_ledger.sql` and in `LedgerRow`. This PR only fills them in.

## Consequences

- Clients see the same closing behavior as OpenAI for a clean stream, and a distinct error object for a failure.
- The ledger distinguishes four end states by status: 200 clean, 499 the client ended it, 502 the upstream failed or cut the stream, 500 a bug in the gateway.
- The row is written when the stream ends or is cut, before the closing lines are sent. A request that streams for a minute gets its row at the end, not at the first chunk.
- A disconnect racing an upstream error can record 499 or 502 depending on which the writer saw first. The stored status is correct for the event that actually ended the stream.

## Known limits

- A client that leaves after the route has returned the response, but before the server begins sending the body, is not handled. The upstream call stays open until garbage collection, and no ledger row is written. No test covers this window. Closing it needs a change to how the response is constructed.
- Anthropic reports output tokens only in `message_delta`. A stream cut before that has the input count from `message_start` and the output count from `message_start`, which is usually 1. That output count is a lower bound, not the final count.
- The slow-client thresholds were not tuned against real clients. They are set from the reasons above.

## Alternatives considered

- **Send `[DONE]` after an error, so every stream ends the same way.** Rejected: a cut answer would look complete to the client.
- **Retry a stream after its first chunk.** Rejected: the client has already received text, and a second answer would not continue it.
- **Cut a slow client at the first full buffer.** Rejected: one upstream read can fill any small buffer, so a healthy client would be cut by a burst.
- **Record cut streams with zero tokens.** Rejected: that undercounts spend, and a zero would look like a real count.
- **Estimate the tokens of a cut stream from its text.** Rejected: estimates are not what the upstream billed, and they would look like measured counts.
- **Fail the whole request when the ledger write fails during a stream.** Rejected for the reason above: the client's answer would depend on storage.

## When to revisit

- Retries and fallbacks arrive with the resilience layer. Decide then whether a failure before the first event should retry on the same backend, on a fallback, or both.
- The ledger gets retries (see the note in `storage/postgres.py`). Then the policy for a failed write, streamed or not, can be one rule.
- Real clients show the 10-second stall or the 256-event buffer is wrong. Make both settings and measure.
