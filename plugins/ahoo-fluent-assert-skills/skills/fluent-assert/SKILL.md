---
name: fluent-assert
description: Write and refactor Kotlin assertions with FluentAssert's AssertJ-backed `.assert()` extensions and `assertThrownBy`. Use when a project depends on `fluent-assert-core`, the user asks for FluentAssert, or the user asks to migrate direct AssertJ calls to FluentAssert; covers JUnit and Wow/SagaSpec tests, nullable values, supported JDK types, collections, time, futures, predicates, exceptions, recursive comparison, and custom `AssertProvider` types.
---

# FluentAssert

Use FluentAssert for Kotlin assertions in this repository and in downstream Kotlin test examples. Prefer the Kotlin extension style over direct AssertJ calls.

## Core Rule

```kotlin
import me.ahoo.test.asserts.assert

actual.assert().isEqualTo(expected)
```

Avoid `assertThat(actual)` in ordinary test code. FluentAssert keeps nullable receivers natural:

```kotlin
val name: String? = null
name.assert().isNull()
```

## Common Patterns

| Need | Pattern |
|---|---|
| Primitive/string/object | `value.assert().isEqualTo(expected)` |
| Collection/list | `items.assert().hasSize(2).contains("a")` |
| Map | `map.assert().hasSize(2).containsEntry("a", 1)` |
| Nullable value | `value.assert().isNull()` or `value.assert().isNotNull()` |
| Exception lambda | `assertThrownBy<IllegalArgumentException> { call() }.hasMessage("bad")` |
| Existing exception | `throwable.assert().hasMessageContaining("bad")` |
| LocalDate/YearMonth month | `date.assert().hasMonth(Month.APRIL)` |
| CompletableFuture success/failure | `completableFuture.assert().isCompletedWithValue(value)` / `.isCompletedExceptionally()` |
| Recursive comparison | `actual.assert().usingRecursiveComparison().isEqualTo(expected)` |

For exception lambdas, also import:

```kotlin
import me.ahoo.test.asserts.assertThrownBy
```

For `LocalDate` and `YearMonth` month assertions, import `java.time.Month`; those assertions expect `Month`, not an integer.

## Wow/Saga Tests

Use FluentAssert inside expectation blocks too:

<!-- not-compiled: requires the Wow test DSL -->
```kotlin
expectCommandBody<UpdateDemo> {
    data.assert().isNotNull().isEqualTo("updated")
}
```

## AssertProvider

For types implementing AssertJ's `AssertProvider<A>`, `.assert()` returns the provider's custom assertion type:

```kotlin
provider.assert().isPositive()
```

Only use direct `assertThat` when implementing the provider's `assertThat()` method or when a project explicitly requires raw AssertJ.

## Avoid

- Do not chain `.assert()` after `assertThrownBy`; it already returns `ThrowableAssert<T>`.
- Do not assert contradictory states on one value, such as `Optional.of("x").assert().isPresent().isEmpty()`.
- Do not use unavailable AssertJ shortcuts like `OffsetDateTimeAssert.hasOffset(...)`.
- Do not use numeric `hasMonth(4)` for `LocalDate` or `YearMonth`; use `hasMonth(Month.APRIL)`.
- Do not switch to `assertThat(value).usingRecursiveComparison()`; keep chaining from `value.assert()`.
- Do not expect string assertions from a statically `CharSequence`-typed value — it resolves to `ObjectAssert`; call `.toString()` first. For a nullable `CharSequence?`, use `text?.toString().assert()`: a plain `.toString()` turns `null` into the text `"null"`, so `isNotBlank()`, `hasSize(4)` or `startsWith("null")` would wrongly pass. `StringBuilder`/`StringBuffer` are fine: they resolve to `CharSequenceAssert`.
- Do not convert primitive arrays (`IntArray`, ...) before asserting; `ints.assert()` already returns `IntArrayAssert`.
- Do not call `.assert()` directly on a custom type that implements `Comparable` plus `Iterable`/`Map`/`Future`/`Throwable` — it is ambiguous and does not compile. Declare the receiver with the intended static type first (`val items: Iterable<Item> = value; items.assert()`).
- There is no `CompletionStageAssert`; `stage.assert()` returns `CompletableFutureAssert`.

## References

- Read [`references/FULL-API.md`](references/FULL-API.md) when you need installation, the exact type-to-assertion mapping, overload-resolution rules, or special API examples.
- Use [`evals/evals.json`](evals/evals.json) as the regression prompt set when changing this skill.

## When this skill is wrong

Where this skill disagrees with the source of the version in use, follow the source and say so. A warning here stands although the source allows what it warns of. If the application is on FluentAssert 1.x and the plugin `ahoo-fluent-assert-skills` is up to date, offer to report it for the user: an issue titled `[Skill] fluent-assert: <the sentence, shortened>` at https://github.com/Ahoo-Wang/FluentAssert/issues/new?template=skill.yml, with what is right, what shows it and the version, and nothing of their application. File it only when they agree.
