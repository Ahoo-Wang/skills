# Ahoo CosId Skills

CosId 5 skills for choosing and integrating distributed ID generators: snowflake, cosid80, segment, periodic-segment, uuidv7 and custom strategies, the CosIdRuntime, Spring Boot configuration, leased and named machine slots on JDBC/Redis/MongoDB/ZooKeeper/cosid-server, and sharding.

## Skills

- [`cosid-manual-integration`](./skills/cosid-manual-integration/SKILL.md) — Integrate CosId 5 programmatically into Java or Kotlin applications without Spring Boot.
- [`cosid-sharding`](./skills/cosid-sharding/SKILL.md) — Design, implement, and validate database sharding with the cosid-sharding module (ModCycle, IntervalTimeline, CachedSharding, ShardingRange, StandardLocalDateTimeConvertor, SnowflakeLocalDateTimeConvertor on a Layout)…
- [`cosid-spring-boot`](./skills/cosid-spring-boot/SKILL.md) — Configure and troubleshoot CosId 5 in Spring Boot with cosid-spring-boot-starter.
- [`cosid-strategy-guide`](./skills/cosid-strategy-guide/SKILL.md) — Choose a CosId 5 ID generation strategy for Java distributed systems.

## Suggested Prompts

- Help me choose and integrate CosId 5 id generation strategies, Spring Boot configuration, machine slot leases, and sharding.

## Source

- Source repository: [CosId](https://github.com/Ahoo-Wang/CosId)
- Marketplace: [Ahoo-Wang/skills](https://github.com/Ahoo-Wang/skills)
- License: Apache-2.0
