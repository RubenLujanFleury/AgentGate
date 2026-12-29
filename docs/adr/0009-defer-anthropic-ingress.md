# 0009. Defer the Anthropic-format ingress

Status: Accepted

## Context

The project plans a second ingress: `POST /v1/messages`, in Anthropic's format, alongside the OpenAI-compatible route. ADR 0003 names it as the secondary ingress. Building it means non-streaming and streamed messages, tool use, the Anthropic error envelope, `x-api-key` auth, cross-format tests, SDK compatibility tests, and `langchain-anthropic` support.

Most of the agents we plan to run use the OpenAI chat completions format, and the OpenAI-compatible route already serves them. The Anthropic route is needed only for clients that send `/v1/messages`: the Anthropic SDK, `langchain-anthropic`, and Claude Code. None of those are in use yet.

Building the second ingress now would take most of the next stretch of work. Routing, fallback, and cost controls would wait behind it, and those features apply to every client, not only Claude ones.

## Decision

**The Anthropic-format ingress is deferred.** The OpenAI-compatible route is the only ingress until this ADR is superseded.

- The Anthropic backend adapter (`src/agentgate/backends/anthropic.py`) is unchanged. It is an outbound adapter and is not affected by this decision.

**Work order from here:** get every OpenAI-format client working first (the OpenAI SDK and LangGraph through `langchain-openai`), then routing, fallback, and cost controls. The Anthropic ingress comes after that.

## Consequences

- **Claude clients cannot use the gateway** until the ingress exists. The Anthropic SDK, `langchain-anthropic`, and Claude Code send to `/v1/messages`, and the gateway returns 404 for that path.
- **The README must not claim Claude support.** It may say that an Anthropic-format client needs the ingress first.
- **Nothing in the code changes.** The Anthropic backend, the core model, and the routes stay as they are. This decision removes work from the plan; it does not undo any.
- **The internal model stays neutral by convention.** Core types should not gain OpenAI-only fields without a reason. This is a check to keep in review, not a test. It keeps the later ingress cheap to add.

## Known limits

- The core model has not been tested against an Anthropic-shaped request. Until it has, a design flaw that only shows up in Anthropic's format could be found late. That risk is accepted for now.

## Alternatives considered

- **Build the ingress now.** Rejected for now: it delays routing, fallback, and cost controls, and no client needs it yet.
- **Build only non-streaming `/v1/messages`.** Kept as a fallback option. It is the smallest version that works with the Anthropic SDK, and it can be picked up when the ingress returns.
- **Drop the Anthropic ingress for good.** Rejected: Claude clients are part of the project's stated goal, so dropping them would be a separate decision about that goal.

## When to revisit

- The OpenAI-format clients work, and routing and fallback are built.
- A Claude client is needed in real use: Claude Code, or an Anthropic SDK script that must go through the gateway.

When revisited, this ADR should be superseded by a new ADR that sets the scope of the ingress. It should not be edited in place.
