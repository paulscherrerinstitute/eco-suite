---
added: 2026-12-14
tags: [ei, queues]
details: ask_eco
---

# Just type the question

A line that is not Python but reads like a question goes to `%ei` after
one keypress, instead of ending in a SyntaxError. The answer appears as it
is written, and `%ei` now knows the session's magics by their own help,
so it no longer misses `%queue repeat_last`.

```text
In [1]: how do I queue the same scan three times?
eco: that is not Python -- ask %ei? [Y/n]

In [2]: %q -n 3 scans.ascan(mono.energy, 7000, 7100, 20, 100)
queued as #4 to #6 (3 tasks) in 'default'
```

Missing a feature? `%ei --wish ...` records it for the maintainers.

More: {doc}`../ask_eco` (Typed without `%ei`), {doc}`../queues`
