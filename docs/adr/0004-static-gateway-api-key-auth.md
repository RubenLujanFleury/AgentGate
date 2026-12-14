# 0004. A static gateway API key, sent as a bearer token

Status: Accepted (Week 2). Replaced by per-key hashed keys in Week 7 (see Consequences).

## Context

The gateway is a public HTTPS endpoint in front of a paid model provider. Until something
checks who is calling, anyone who finds the URL can spend the provider budget. The first real
model call is in Week 2, so an access check is needed before that call goes out.

The gateway has one operator (the project owner) and no users yet. There is no identity
provider, no user accounts, and no database table for keys. Real per-key keys, hashed and
revocable, are planned for Week 7 (`requirements.md` FR-31).

The clients are SDKs that the project wants to support unchanged (ADR 0003). The OpenAI SDK
takes an `api_key` and sends it as `Authorization: Bearer <key>`. The Anthropic SDK sends
`x-api-key` (Week 4). The client side of the choice is fixed by the SDKs: the gateway must
accept the header they send.

## Decision

Accept one shared secret, `GATEWAY_API_KEY`, sent as `Authorization: Bearer <key>` on every
chat and models request.

- The key is read from the environment and required at startup. The app will not start without it.
- It is compared with `hmac.compare_digest`, so the comparison time does not reveal a partial match.
- It is hidden from `repr` and from logs.
- A missing key, a wrong key, or a different scheme all return 401 in the OpenAI error envelope, with the same message.
- `/health` and `/version` stay open so the uptime check works.

## Consequences

- Rotating the key means changing the environment variable and restarting the process.
- There is no per-client identity. A key compromise affects every client, and the request ledger cannot say which client made a call. The key ID column is meaningless until Week 7.
- There is no protection against guessing the key. Per-key rate limits in Week 7 are the first real defense.
- The key sits in `.env` on the VM. `.env` is gitignored, and only variable names are committed (`.env.example`).
- The plan's Week 7 change keeps the same header. Clients do not change, and this ADR is superseded by the per-key decision then.

## Alternatives considered

- **JWT bearer tokens.** A JWT still travels as a bearer token, so the OpenAI SDK would accept one unchanged. A JWT needs a signing key, an issuer, expiry, and a rotation process, and the gateway would need to verify signatures on every request. Its main benefit is carrying claims and identity across several services. The gateway has one service and one operator, so there are no claims to carry. Revisit if several services or users need verified identity without a shared lookup.
- **OAuth 2.0 or OIDC.** Built for people logging in through a browser and for delegated access. The clients here are programs with a single credential. The login and token-exchange flows add complexity without a user to log in.
- **Mutual TLS (client certificates).** Strong, but every agent would need a certificate issued and installed. The OpenAI and Anthropic SDKs do not take client certificates through the `api_key` setting, so this would break the one-line client change the plan requires.
- **HTTP Basic auth, including Caddy's `basic_auth` at the proxy.** The OpenAI SDK sends `Bearer`, not `Basic`, so the proxy would reject every SDK call. Moving the check to Caddy would also leave the gateway itself unable to attribute a call to a client later.
- **Per-key hashed keys in Postgres, now.** This is the right end state and it is planned for Week 7. It needs the ledger and a key-management path, which are in Week 2's later branches. Building it now would make Week 2 the largest branch in the project, and the plan puts the vertical slice first.
- **Source-IP allowlist.** Agent clients run on different machines and networks, so the list would change often, and an IP address is not a credential.

## When to revisit

- Several people or services need separate budgets or revocation: build the Week 7 per-key design.
- Several services need to check identity without a shared database: reconsider signed tokens (JWT or similar).
- The gateway is opened to people who are not the operator: add OIDC or a sign-up flow.
