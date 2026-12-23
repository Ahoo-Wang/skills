# Ahoo CoCache Skills

Agent Skills for downstream Java/Kotlin applications built on CoCache, the two-level coherent cache (local Caffeine in front of shared Redis): declaring, testing, reviewing and debugging caches, invalidation after commit, Spring Cache, JoinCache, and choosing between Cache, VersionedCache, Store, VersionedStore and SetStore; and implementing CoherenceBackend extensions that pass the cocache-test TCK.

## Skills

- [`cocache-develop`](./skills/cocache-develop/SKILL.md) — Build, test, review or debug CoCache usage in downstream Java/Kotlin applications with me.ahoo.cocache imports or dependencies, or explicit CoCache requests: cache types and declarations, loaders, invalidation after…
- [`cocache-extend`](./skills/cocache-extend/SKILL.md) — Implement or fix a CoCache CoherenceBackend (L1Store or FutureL1Store, plus InvalidationChannel) outside the CoCache repository: a new L1 store, a different invalidation transport, or a decorating backend, verified with…

## Suggested Prompts

- Help me build, test, review or debug this application's CoCache caches, or implement a CoherenceBackend, using verifiable evidence.

## Source

- Source repository: [CoCache](https://github.com/Ahoo-Wang/CoCache)
- Marketplace: [Ahoo-Wang/skills](https://github.com/Ahoo-Wang/skills)
- License: Apache-2.0
