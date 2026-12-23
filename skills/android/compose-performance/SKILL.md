---
name: compose-performance
description: "Universal Jetpack Compose performance: deferred reads, skipping, Lazy keys, no allocations in draw. Use when the change touches Compose lists or animation, or the ticket mentions jank, scroll or recomposition."
---

# Compose performance — universal

Compose-specific jank and wasted recomposition. App-wide rules (main thread, images, startup, R8) stay in `android-performance`.

Load when the diff touches `@Composable`, lists, animation, or a jank/scroll ticket.

Sources: [Compose performance](https://developer.android.com/develop/ui/compose/performance), [Follow best practices](https://developer.android.com/develop/ui/compose/performance/bestpractices), [Strong Skipping](https://developer.android.com/develop/ui/compose/performance/stability/strongskipping), and Google's `jetpack-compose-performance` skill ([android/skills](https://github.com/android/skills), Apache-2.0), whose rules agents miss most are pinned here. Do not install that skill into the repo.

---

## Phases

Defer reads of rapidly changing state to **layout or draw**, not composition:

- `Modifier.offset { IntOffset(...) }` / `graphicsLayer { }` / `drawBehind { }` reading `animatable.value` or a scroll offset — not `Modifier.offset(x.dp)` that reads state in composition.
- Pass lambdas (`() -> T`) or `State<T>` into children that should not recompose when `T` changes.

Do not allocate in `draw*` / `onDraw` every frame (new `Brush`, `Path`, `Paint`, string concat): `Modifier.drawWithCache` keeps them.

No backwards write: never write a state after it was read in the same pass (composition read, then a write in composition, layout or draw). It pops on the first frame and can loop. A write at the top of a composable before any read is not one.

## Skipping

- Parameters should be stable (immutable data, `ImmutableList`, primitives). Do not wrap unstable types in a new lambda/`List` at the call site every composition if a sibling already hoists a remembered value.
- With strong skipping (the default on recent Compose compilers) an unstable parameter alone no longer stops a skip: it is compared by identity (`===`). It matters when a new instance reaches it on each composition or each state emission (a list or lambda built in the caller, a `copy()` of the state); name that mechanism.
- A plain Kotlin `List` is unstable to the compiler, and under strong skipping that is fine: `===` decides. Fix the source of the new instance (`remember` it, hoist it, stop copying the state). Do not add `@Immutable`/`@Stable` or `ImmutableList` to a model that holds a collection, nor put `ImmutableList` in the stability config: they switch to `.equals()`, O(N) on every recomposition. Annotate only a small flat class the compiler cannot infer (another module, an interface) when its source re-emits equal instances.
- Skipping is not free (every parameter is stored and compared). Make the composable cheaper or defer its reads before chasing skips.
- `key(...)` in Lazy items that move or update. `items(list, key = { it.id })`, and `contentType` when rows of different kinds mix.
- Do not read a high-frequency state (scroll, pointer, animation) in a parent that also composes a large child tree — read it in the leaf or in a layout/draw modifier.

## Lists

- Item content cheap: no `ViewModel` lookup per row if the parent can pass a row model.
- Do not nest Lazy in unbounded scroll. A small bounded list (about 10 items) is a `Column`/`Row` with a loop, not a Lazy layout.
- Resolve `CompositionLocal`s (`LocalContext.current`, `LocalDensity.current`) and collect shared flows once in the parent, not per item.
- No `LaunchedEffect` for impressions or analytics inside a Lazy item: items are pre-composed off screen. Use `Modifier.onVisibilityChanged`.
- `itemsIndexed` instead of `list.indexOf(item)` inside items.
- `derivedStateOf` for values derived from frequently changing state when the **derived** value changes much less often (e.g. "scrolled past threshold"); on Compose 1.13+ `computedStateOf` for such simple checks. Not for a plain `.size` or a trivial getter.

## Layout

- Avoid `onGloballyPositioned` to track position in state (one frame late, a second pass): `Modifier.onPlaced`, `onLayoutRectChanged`, `onVisibilityChanged`, or a custom `Layout` that places both children.
- No `BoxWithConstraints`/`SubcomposeLayout` inside Lazy items or other hot paths.

## Effects

- `remember` and `LaunchedEffect` keys = the values they read. Missing keys = stale captures and extra work.
- Do not `collect` a flow in composition and again in an effect.

## How to prove

- If the ticket names jank: a JVM or Robolectric Compose test that counts recompositions, on the base and on the change (never Layout Inspector), or the profiler the profile names. A green unit suite is not proof.
- Do not add Macrobenchmark or a baseline profile unless the repo already has that pipeline (`android-performance`).

## Do not

- "Optimize" by disabling strong skipping or turning on minify in debug.
- Rewrite working UI to `BoxWithConstraints` / `SubcomposeLayout` for performance without evidence.
- Quote frame-time SLAs that are not in the ticket or profile.
