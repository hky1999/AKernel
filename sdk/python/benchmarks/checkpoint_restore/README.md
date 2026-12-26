# Online checkpoint, restore and fork

Run this source-only driver from the AKernel root against a dedicated deployment.
Set the usual SDK connection and TLS environment in the driver and select worker
IDs from its inventory. Use the same ID twice for node-local snapshots. The two
workers need the same checkpoint store and compatible release binaries for a
cross-node run. The driver creates real sandboxes and snapshots and bills their
resources. It never changes a mount or deploys a service.

Build the probe on a Linux builder matching the sandbox architecture. Use a
toolchain with static OpenSSL development libraries. Keep the executable and
results outside version control.

```bash
mkdir -p .local/workspaces/cr-bench
cc -O2 -static sdk/python/benchmarks/checkpoint_restore/probe.c \
  -lcrypto -ldl -pthread -o .local/workspaces/cr-bench/probe
PYTHONPATH=sdk/python python3 -m benchmarks.checkpoint_restore.run \
  --probe .local/workspaces/cr-bench/probe \
  --shape fork_one --concurrency 4 --source "$SRC" --target "$DST" \
  --output .local/workspaces/cr-bench/fork01.jsonl
```

The probe keeps 256 MiB in memory and a 32 MiB fsynced file. It checks a random
per-process marker and page 48923 before reading both full digests. The marker
must survive restart. The hashes in [probe5.sha256](probe5.sha256) cover G0, G1,
G2, the single page and 100 different G3 patches in that order. Each small edit
changes a different 4 KiB region of both media. The private patch XORs 32 MiB of
RAM and replaces 1 MiB of the file. In a second fork the expected RAM digest
comes from the combined XOR and the file digest from the latest replacement.

| Shape | Timed operations |
| --- | --- |
| `checkpoint` | Separate G0, G1, G2 and G3 barriers with N independent sources. Delete older generations and restore each G3. |
| `restore --generation 2` | Save through G2, restore each G2 on the target, write private data and save G3. |
| `restore --generation 3` | Restore N distinct G3 images, verify, write and resave G4. |
| `fork_one` | Create one G0, exit the source, fork N children, then save G1 through G3 in all children. |
| `fork_many` | Create ten different G3 parents and fork N children with equal fanout. N must be a multiple of ten. |

Use 1–100 children. For fanout the driver checks the parents again after child
writes. It deletes all older public snapshots before verifying each last
generation. Physical reclamation needs a separate storage observer. Stopping
and cleanup only address IDs acquired in this run. If a create or save times
out, reconcile the operation by its run tag before continuing. The driver
records exception classes and never repeats an uncertain mutation. A failed
capture leaves its operation name in `pending` and keeps the known sources
and snapshots for reconciliation. Check both
the cleanup record and the final complete event. The output file is exclusive.

## Reading a result

Each JSON line is a start, cohort, cleanup or completion record. Timed cohorts
record planned, sent and correct request counts, per-request start/end monotonic
seconds, batch release, UTC bounds, goodput, and a summary of successful count,
nearest-rank P50/P95/P99 in milliseconds and wall time in seconds. Restore
rows include API return time, parent index and snapshot ID. Full reads and
private writes have independent barriers. Setup and cleanup use smaller worker
pools. Keep results private because they contain resource identifiers.

This SDK path measures the first correct command over exec. Label direct HTTP
measurements separately. Use the same interface, source generation, resource
limits, release build, durability, cache placement, retention and instrumentation
within a pair. The driver cannot attest to disk, process or client counters.
Collect them externally over the same UTC windows, including both storage views,
and exclude incomplete profiles from release comparisons.

[The matrix](matrix.v1.json) defines the profiles and comparison keys. The
[design](DESIGN.zh-CN.md) covers storage calibration and other platform adapters.
`gates.compare` takes one baseline and candidate **cost per independent batch**
for a single metric. A small or noisy sample remains inconclusive. Apply it
only after matching conditions and verifying all requests. `gates.zero_writes`
takes paired RO/RW counter deltas per protected window. Missing counters cannot
qualify as zero. Neither check compensates a slower stage with a faster one.
