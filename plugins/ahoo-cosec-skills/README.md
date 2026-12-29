# Ahoo CoSec Skills

CoSec skills for integrating a reactive multi-tenant RBAC and policy-based security framework, connecting a browser or React client to it, authoring authorization policy documents, extending CoSec, and troubleshooting access decisions.

## Skills

- [`cosec-client`](./skills/cosec-client/SKILL.md) — Connect a browser or React application to a CoSec 8.x application with @ahoo-wang/cosec-fetcher and @ahoo-wang/cosec-react - install at the server's version, wire the token pair (storage, Bearer token, refresh under…
- [`cosec-extending`](./skills/cosec-extending/SKILL.md) — Extend CoSec 8.x with Spring beans - AttributeProvider (external ext.* attributes fetched per request), MembershipProvider (roles and attached policies kept outside tokens), DecisionListener (audit, metrics, alerts)…
- [`cosec-integration`](./skills/cosec-integration/SKILL.md) — Integrate CoSec 8.x into a Spring Boot service - choose CoSec modules next to the starter (WebFlux, WebMVC, Gateway, Redis cache, control plane, ...), configure JWT and revocation, Redis with noeviction, route maps, the…
- [`cosec-policy-author`](./skills/cosec-policy-author/SKILL.md) — Write, review, validate, or explain CoSec 8.x policy documents (platform, app and tenant documents) - policies and statements, actions and resources, condition ASTs, bindings, permission catalogs, rate limit rules…
- [`cosec-troubleshoot`](./skills/cosec-troubleshoot/SKILL.md) — Diagnose CoSec 8.x failures - startup failures (unknown cosec.* keys, pipeline mode, Redis eviction check, missing TokenStore or revocation reader, route maps, actuator endpoints on a gateway), instances that stay not…

## Suggested Prompts

- Help me integrate CoSec, connect a web client to it, author authorization policy documents, extend CoSec, and troubleshoot authentication or authorization issues.

## Source

- Source repository: [CoSec](https://github.com/Ahoo-Wang/CoSec)
- Marketplace: [Ahoo-Wang/skills](https://github.com/Ahoo-Wang/skills)
- License: Apache-2.0
