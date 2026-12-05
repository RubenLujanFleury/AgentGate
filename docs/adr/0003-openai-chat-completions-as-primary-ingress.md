# 0003. OpenAI chat completions as the primary ingress

Status: Accepted (Week 2)

## Context

The gateway accepts client requests in two wire formats: OpenAI chat completions (`POST /v1/chat/completions`) and Anthropic messages (`POST /v1/messages`). Both must work, per `requirements.md` FR-1 and FR-2.

The two formats do not have the same reach. The OpenAI format is spoken by the OpenAI SDK, LangGraph through `langchain-openai`, and most other agent frameworks and tools. The Anthropic format is spoken by the Anthropic SDK, LangGraph through `langchain-anthropic`, and the Claude Agent SDK.

One format has to be the default: the one the quick start, the first compatibility tests, and the design order follow. The choice is about which format gets built first and documented first. It does not change what the gateway can do, since both formats translate through the same internal `core/` model.

## Decision

`POST /v1/chat/completions` and `GET /v1/models` are the primary ingress. They are built first (Week 2), documented first, and listed first in the README and the compatibility matrix. Their error envelope is the default for requests that fail before the route is known.

`POST /v1/messages` is the secondary ingress. It is built in Week 4 and serves the Anthropic SDK and the Claude-facing clients. Both ingresses translate to and from `core/`, and neither one calls the other.

The plan keeps both formats. The gateway does not drop the Anthropic ingress.

## Consequences

- Week 2's "done when" is tested with the OpenAI SDK, and the first compatibility tests are OpenAI-only.
- The README quick start shows `base_url` pointing at `/v1` with the OpenAI SDK.
- The compatibility matrix in the README lists the OpenAI rows first. The Anthropic rows are added in Week 4.
- Clients that only speak the Anthropic format are supported from Week 4, not Week 2. Until then, Claude is reached through the OpenAI format.
- Error handling in the route checks the ingress path first, so the OpenAI envelope is the default for any request the gateway rejects before it knows which format the client sent.

## Alternatives considered

- **Anthropic messages as primary.** Rejected. Fewer agent frameworks speak it, and the OpenAI format covers more of the clients this project is aimed at.
- **Both formats built in parallel in Week 2.** Rejected. It doubles the wire work before the vertical slice works end to end, and the plan puts streaming and tool calls on the OpenAI format first.
- **Drop the Anthropic ingress.** Rejected. The Anthropic SDK and the Claude Agent SDK are part of the "works with several client frameworks" goal.

## When to revisit

If most of the clients you care about switch to the Anthropic format, swap the order: build `/v1/messages` first and make it the default in the docs. The translation layer means the swap doesn't change the core model.
