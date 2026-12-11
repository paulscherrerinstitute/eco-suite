---
added: 2026-12-11
tags: [ei, docs]
details: ei_hosts
---

# One line in a docstring stops %ei suggesting the old way

Mark a function or doc section `ei: legacy -- use X` and `%ei` ranks it
last, does not propose it, and offers X instead; `ei: preferred` makes a
section the one the model follows. For maintainers of eco, escape and
anything else `%ei` reads.

```python
"""Two-axis mesh scan.

ei: legacy -- use scans.scan((adj1, s1, e1, n1), (adj2, s2, e2, n2))
"""
```

More: {doc}`../ei_hosts`
