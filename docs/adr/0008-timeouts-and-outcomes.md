# 0008. Timeouts and ledger outcomes

Status: Accepted

## Context

ADR 0006 says an upstream failure before the first event is a 502, and that a stream cut mid-way ends with an error object and no `[DONE]`. It does not say what happens when the cause is a timeout, and it does not say how an agent that stops reading is recorded.

Two problems follow. A timeout is not a failure of the upstream's answer. It is the gateway giving up on a call that may still be running upstream and billing. Retrying it adds up to more billed calls. Second, the ledger's `status` is an integer. It cannot record an outcome such as "the gateway cut a stalled client", which is not the same as a 499 from a client that left on its own.

## Decision

**Upstream timeouts are never retried and never fail over.** Connect, pool, read and write timeouts all count as an upstream timeout. They are not retried on a plain call or a streamed call, and the fallback backend is not tried.
- Reason: a timed-out call may still complete upstream and be billed. A retry or a fallback can bill the same request again.
- Consequence: an unreachable upstream does not fail over. Nothing is billed in that case, but the client waits for the fallback's chance and never gets it. Revisit this if a real outage shows it matters.

**Before the first content event, a timeout is 504 `backend_timeout`.** The response is the OpenAI error envelope with code `backend_timeout` and the message "The backend timed out." The ledger row records status 504.
- Reason: 504 says the gateway waited on something upstream. Keeping it apart from 502 lets a client and a dashboard tell a slow upstream from a broken one.

**After the first content event, a timeout is a stream error with code `backend_timeout`.** The response has already started with status 200, so the status cannot change. The error object keeps `type` `api_error` and sets `code` to `backend_timeout`. The ledger row records status 502 and `partial`, as ADR 0006 already requires for any mid-stream failure.
- Reason: the code tells the client the cause even when the status cannot say it.

**Ledger `outcome` column.** Migration `0002_outcome.sql` adds a nullable `outcome` text column. It is null for every row except the cases below. The integer `status` column is unchanged.
- Reason: `status` is an HTTP-style integer and cannot hold "error". A separate column records what the gateway did without changing the codes existing rows use. The migration is additive, so rows written before it remain valid.

**Agent timeouts.** When the gateway cuts a stream because the client stopped reading for 10 seconds (ADR 0006, slow client), the row records status 499 and outcome `error`. The log line at WARNING reads "agent timed out: slow client, a send stayed blocked for ...", and it names the request id.
- Reason: the status stays 499 because the client's read stopped. The outcome says the gateway, not the client, ended the request, and the log line gives the operator the reason.
- A plain client disconnect is unchanged: status 499 and outcome null. It is not an error, so it gets no outcome and no warning.

## Consequences

- Clients can tell a timeout from a broken upstream by status and by the `backend_timeout` code, both before and after the first content event.
- Spend is not multiplied by retries on a timeout.
- The ledger can answer "how many requests did the gateway itself cut" with `outcome = 'error'`. Other outcome values can be added later without changing the status column.
- ADR 0006's sentence "anything else is 502" no longer covers timeouts before the first event. This ADR overrides it for timeouts. ADR 0006 is not edited, since it is accepted.

## Known limits

- Only the agent-timeout case sets `outcome` today. Upstream timeouts record status 504 or 502 and leave `outcome` null.
- A stall during the closing lines (after the upstream has finished) logs "agent timed out" but records no outcome. The row is written before those lines are sent, so its status is 200.
- Unreachable upstreams never fail over (see the consequence above).

## Alternatives considered

- **Store 500 for an agent timeout.** Rejected: 500 means a gateway bug, which would send an operator to the wrong place.
- **Change the existing `status` column to text.** Rejected: it would break every existing row and every reader of the integer.
- **Retry a timed-out call once.** Rejected: the first call may still complete and be billed, so a retry bills the request twice.
- **Fail over a timeout to the fallback backend.** Rejected for the same reason: the fallback bills a second call for one request.

## When to revisit

- A real outage shows an unreachable upstream should fail over. Then separate connect timeouts from read timeouts.
- The ledger gets an outcome for upstream timeouts too, so every end state of a request has one place to look.
