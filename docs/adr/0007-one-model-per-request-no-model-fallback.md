# 0007. One model per request, no model fallback

Status: Accepted

## Context

A request names one model. The gateway serves it only when the name is in `SERVED_MODELS`. A fallback backend (`FALLBACK_BACKEND`, issue #27) can answer when the primary keeps failing before its first chunk. The question is which model name the fallback uses. The fallback is a backend switch, so it receives the same name the client sent.

Trying a different model name on the fallback was considered. It needs a second list of served models, or a mapping from one name to another. It also means the client's answer can come from a model it did not ask for.

## Decision

A request names one model, and that name is never changed. The gateway checks the name against `SERVED_MODELS` before any upstream call. A name outside that list fails at once with HTTP 404 and the code `model_not_found`, and no backend is called. The fallback receives the same name, unchanged. No other model name is tried on any backend.

If the fallback cannot take the request (for example, it does not support tools), the client gets the primary's error.

- Reason: a model the client did not ask for should never answer, and an unavailable model should be reported, not worked around. One model per request is also easier to debug: the request, the log line and the ledger row all name the same model.

## Consequences

- A model the gateway does not serve is reported by name, with the code `model_not_found`, and costs nothing upstream.
- A fallback answers only for names in `SERVED_MODELS`, and only when its backend serves the same name. There is one list, not one per backend. A listed name that the fallback does not serve fails there, and the client gets the primary's error.
- There is one model list. No setting exists for a fallback's models.

## Alternatives considered

- **A second served-model list for the fallback, and a fallback model name.** Rejected for now: no current need, it adds configuration, and it lets a different model answer a request.
- **Trying several models in order until one answers.** Rejected: it is harder to debug, and each model has its own price and behaviour, so the client could not tell which one answered.

## When to revisit

- A real need appears for a fallback that serves a different name, such as a local Ollama model standing in for a Claude name. Then a new ADR decides how the mapping is configured.
