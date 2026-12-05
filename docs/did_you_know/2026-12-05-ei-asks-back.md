---
added: 2026-12-05
tags: [ei]
details: ask_eco
---

# `%ei` asks back before it answers a many-part question

"Scan the I0-normalized ROI against the angle and bin it by xpos" can be
read several ways. `%ei` reads such a question first, asks what only you
can say (which angle? which ROI?) with a default you take with Enter,
states what it assumes, and gives the scan and the analysis as separate
code blocks.

```python
%ei how do I scan the I0 normalized roi of det_diff against the angle and bin it to mon_opt's xpos?
%ei -d ...            # answer directly, no questions
%ei --guidelines      # what the guides should settle
```

More: {doc}`../ask_eco`
