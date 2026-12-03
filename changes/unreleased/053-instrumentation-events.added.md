A product build records what the workflow audit could not measure (issue #191). Each cost-ledger line carries `started_at`, its end minus its latency. A new append-only events file, `.scio/events.jsonl` beside the checkpoint DB (`scio/product/events.py`), gets one line per event, each with its UTC time and thread:
- `verify`, from each feature run's verify node: its features, ok, failure kind, seconds, suite runs and iteration;
- `stop` and `resume`, from `scio build` and `scio new` at the command line, never in a node: the stop's kind, node, feature and reason, and the resume's decision;
- `batch_merge`, from each merge of a batched feature: ok and the conflicting files.

`scripts/metrics.py --product-root` reports from them the verify failure rate, the median and p90 handoff latency within a thread, the stopped hours per stop kind, and the batch conflict rate. A workspace with no events file reads "not recorded", and a ledger line written before `started_at` still loads (`docs/OBSERVABILITY.md`, section 5).
