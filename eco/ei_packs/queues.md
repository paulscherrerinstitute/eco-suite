---
title: Task queues (%queue)
words: [queue, queues, queued, queueing, "%queue", "%q", "%%queue", repeat, repeats, repetition, repetitions, "repeat_last", task, tasks, worker, "one after another", later, overnight]
---
- `%queue STATEMENT` appends any statement to the queue "default"; it runs on
  a worker thread when its turn comes, in the session's namespace, evaluated
  then (not when queued). `%q` is the same magic, shorter. `%%queue` makes
  the whole cell one task. `-q NAME` picks another queue, `--no-test` skips
  the test run every append gets (names, attributes, signatures, scan limits).
- Repeating: `%queue -n 4 STATEMENT` appends it 4 times (4 tasks).
  `%queue repeat_last 3` appends the last task 3 more times, `%queue repeat
  12, 2` task #12 twice. These are the ways to queue the same scan several
  times.
- A `for` loop given to `%queue` is ONE task that runs the whole loop; it
  does not add several entries. Use it only when the iterations belong
  together (e.g. move, then scan, per energy); say so if you propose it.
- Every TaskQueue method is a sub-command: `%queue` alone or `%queue status`
  shows it; `pause` / `resume`; `clear` drops what waits; `stop` stops the
  running task and drops the rest; `remove 14`, `move 14, 0`; `wait`;
  `mute` / `unmute`; `show_output`; `release mot`; `%queue help` lists them
  all with one line each. A failing task pauses the queue: `%queue resume`.
- From Python: `queues["default"]` (also `scans.queues`) is the TaskQueue,
  e.g. `queues["default"].repeat_last(3)`. A scan can be queued directly with
  `scans.ascan(..., queue=True)` or `queue="align"`.
- Queued tasks move hardware and start acquisitions when they run: say so.

```python
%queue -n 3 scans.ascan(mono.energy, 7000, 7100, 20, 100)
%queue repeat_last 2
%queue
```
