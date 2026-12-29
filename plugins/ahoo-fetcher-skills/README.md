# Ahoo Fetcher Skills

Skills for the Fetcher v8 TypeScript ecosystem: the core HTTP client, decorator services, typed event buses, persisted storage, SSE/LLM streaming, OpenAI chat completions, OpenAPI types and React hooks, plus upgrading from Fetcher 5.x to 6.x. Wow CQRS clients, OpenAPI client generation, and CoSec authentication live in the Wow and CoSec repositories.

## Skills

- [`fetcher-decorator-service`](./skills/fetcher-decorator-service/SKILL.md) — Declare HTTP endpoints as a typed class with `@ahoo-wang/fetcher-decorator`: `@api`, `@get`/`@post`/`@put`/`@patch`/`@del`, `@path`/`@query`/`@header`/`@body`, return types, result extractors…
- [`fetcher-eventbus`](./skills/fetcher-eventbus/SKILL.md) — Publish and subscribe typed events with `@ahoo-wang/fetcher-eventbus`: `SerialTypedEventBus` (ordered), `ParallelTypedEventBus`, `BroadcastTypedEventBus` across browser tabs, the multi-type `EventBus`, `once` handlers…
- [`fetcher-integration`](./skills/fetcher-integration/SKILL.md) — Call HTTP APIs with the core `@ahoo-wang/fetcher` client: `Fetcher`/`NamedFetcher`, baseURL, timeouts, `{id}` path and query params, request/response/error interceptors, status validation and error classes, result…
- [`fetcher-llm-streaming`](./skills/fetcher-llm-streaming/SKILL.md) — Consume Server-Sent Events and LLM token streams with `@ahoo-wang/fetcher-eventstream`: the `Response.prototype` helpers (`requiredJsonEventStream`), standalone converters, `TerminateDetector` for `[DONE]`-style…
- [`fetcher-openai-client`](./skills/fetcher-openai-client/SKILL.md) — Call OpenAI-compatible chat completions with `@ahoo-wang/fetcher-openai`: `OpenAI`, `ChatClient`, `chat.completions` streaming and non-streaming, `DoneDetector`, gateway base URLs, headers and interceptors, HTTP and…
- [`fetcher-openapi-types`](./skills/fetcher-openapi-types/SKILL.md) — Type OpenAPI 3.0/3.1 documents in TypeScript with the type-only `@ahoo-wang/fetcher-openapi`: `OpenAPI`, `PathItem`, `Operation`, `Schema` (incl. JSON Schema 2020-12 keywords), `Parameter`, `Components`, `X | Reference`…
- [`fetcher-react-hooks`](./skills/fetcher-react-hooks/SKILL.md) — Drive React component state from requests with `@ahoo-wang/fetcher-react` 8: `useFetcher`, `useFetcherQuery`, `useQuery`, `useExecutePromise`, debounced variants, `useKeyStorage`, `useEventSubscription`, and hooks…
- [`fetcher-storage`](./skills/fetcher-storage/SKILL.md) — Persist one typed value per key with `@ahoo-wang/fetcher-storage`: `KeyStorage` (defaults, serializers, change listeners, caching), `InMemoryStorage` for tests and SSR, and cross-tab sync through a broadcast bus.
- [`fetcher-v6-migration`](./skills/fetcher-v6-migration/SKILL.md) — Upgrade a project from Fetcher 5.x to 6.0.

## Suggested Prompts

- Help me use Fetcher skills for TypeScript HTTP clients, decorator services, streaming, React hooks, storage, OpenAPI types, or upgrading from Fetcher 5.x to 6.x.

## Source

- Source repository: [fetcher](https://github.com/Ahoo-Wang/fetcher)
- Marketplace: [Ahoo-Wang/skills](https://github.com/Ahoo-Wang/skills)
- License: Apache-2.0
