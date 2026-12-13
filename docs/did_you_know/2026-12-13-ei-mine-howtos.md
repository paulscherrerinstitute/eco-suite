---
added: 2026-12-13
tags: [ei]
details: ask_eco
---

# The logbooks hold howtos nobody wrote down

`%ei --mine-howtos` looks through the elog, SciLog and your notes for
entries that describe a procedure, lets the model draft a howto from each,
and shows them with checkboxes. What you tick becomes a howto `%ei` uses
in its answers, dated and citing the entry, and Markdown for the howto
documents.

```python
%ei --mine-howtos elog --since 2020 --limit 50
%ei --mine-review      # the undecided ones again
%ei --mine-export      # accepted ones -> howto index + Markdown
```

More: {doc}`../ask_eco` (Finding howtos in the logbooks)
