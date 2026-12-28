# 0006. Stream failure, cancel, and partial-usage policy

Status: Accepted

## Context

A streamed request can end in five ways after the gateway has said yes: the upstream finishes, the upstream fails mid-stream, the upstream stops early without a terminal event, the client disconnects, or the client stops reading. Each one needs a defined status for the client, a defined cleanup for the upstream call, and a defined ledger row. A request that fails before the first event is a different case, because the gateway can still answer with a normal JSON error.

The decisions below were fixed before the code (issue #18). Each one states its reason.

## Decision

**Before the first content event.** The route reads events until the first content event (text or a tool call) and sends nothing before then. If the backend fails first, the response is a JSON error with its own status: an upstream 4xx/5xx passes through, anything else is 502. The ledger row records that status, the tokens the upstream reported (summed over every try), and no first-token time.
- Reason: a client that has not yet seen a byte can still be given a clean error, so it should be.
- Retry and fallback for this case (issue #27): up to 3 tries per backend, then the `FALLBACK_BACKEND`, in `resilience/retry.py`. A failure with no status, a 429, or a 5xx is retried. A timeout is never retried or failed over. Retries apply only in this window. Once a content event has been sent, no retry happens.

**Mid-stream failure.** The writer sends the chunks already sent, then one error object (`{"error": {"message", "type": "api_error", "code": null}}`), and no `data: [DONE]`. The ledger row has status 502 and `partial` set.
- Reason: `[DONE]` means the answer is complete. Sending it after a failure would make a cut answer look finished. The error object uses the same envelope as the other OpenAI errors, so an SDK parses it the same way. Its `type` names the source.
- No retry after the first content event: a retry would send a second answer after text the client already has. The fake backend test checks that the second scripted stream is never opened.

**Stream that ends without a terminal event.** Treated as a mid-stream failure (the core `end_with_terminal` turns it into an `ErrorEvent`), so 502 and `partial`.

**Client disconnect.** The writer checks `request.is_disconnected()` before each chunk. A disconnect that Starlette sees first (its body task is cancelled) takes the same path. Either way the backend stream is closed, which closes the upstream HTTP call, and the ledger row gets status 499 and `partial` set. The upstream call is closed on every exit, not only through garbage collection: the response wrapper closes the body when sending stops.
- Reason: a client that has gone should not keep upstream spend running. 499 is the common code for "client closed request", so the ledger can tell it apart from an upstream failure.

**Slow client.** A send to the client that stays blocked for 10 seconds ends the response. The writer closes the upstream call, and the row gets status 499 and `partial` set. The warning names the request as `chatcmpl-<request id>`, the same id the other stream log lines use.
- Reason for a limit on one send, not on the whole stream: a healthy client takes each event as it arrives, so a burst of small events from one upstream read is not a stall.
- Reason for 10 seconds: a stalled client holds an upstream connection and memory. Ten seconds is a stall, not a slow rate. A client that is slow but keeps reading is cut only when one send waits this long.
- No application buffer. The gateway does not read ahead of the client. Events wait in the server's transport buffer, and the writer's send blocks on it.
- The 10 seconds is the constant `SEND_STALL_SECONDS` in `api/openai/streaming.py`. It is not configurable yet.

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
- **Cut a slow client at the first send that blocks.** Rejected: a send can wait a moment on a healthy connection, and a cut then would lose a good answer. The limit is 10 seconds for one send instead.
- **Record cut streams with zero tokens.** Rejected: that undercounts spend, and a zero would look like a real count.
- **Estimate the tokens of a cut stream from its text.** Rejected: estimates are not what the upstream billed, and they would look like measured counts.
- **Fail the whole request when the ledger write fails during a stream.** Rejected for the reason above: the client's answer would depend on storage.

## When to revisit

- Decided in issue #27 (`resilience/retry.py`): a failure before the first event retries on the same backend, then tries the fallback. Timeouts are never retried. Revisit if real traffic shows a timeout is worth one more try.
- The ledger gets retries (see the note in `storage/postgres.py`). Then the policy for a failed write, streamed or not, can be one rule.
- Real clients show the 10-second stall is wrong. Make it a setting and measure.
