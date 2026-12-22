# System and inference telemetry

Spans tell you how long each step took. Sometimes you also need to know why:
- Was the step busy on the CPU, waiting on the network, or growing memory?
- Did a subprocess fail?
- Was the model slow to start answering, or slow to finish?

`agentloop.system_telemetry` adds those measurements where you ask for them,
using only the standard library. Nothing changes for spans you don't wrap.

```python
from agentloop.system_telemetry import (
    StreamTimer, cached_input_tokens, resource_span, run_subprocess,
)

with resource_span("build_index"):
    build_index()

run_subprocess(["git", "status"], timeout=30)

timer = StreamTimer()
for chunk in client.stream(...):
    if chunk.text:
        timer.token()
timer.finish()
metadata = {**timer.metadata(), "cached_input_tokens": cached_input_tokens(response.usage)}
```

## Process resources: `resource_span`

A tool span that records this process's resource use while it ran, under
`agentloop.system`:

| Field | Meaning |
| --- | --- |
| `wall_ms` | Elapsed time on the monotonic clock |
| `process_cpu_ms` | User plus system CPU time used by the whole process |
| `children_cpu_ms` | CPU used by finished child processes. Not reported on Windows. |
| `rss_start_bytes`, `rss_end_bytes` | Resident memory at the start and end. Linux and Windows. |
| `peak_rss_bytes` | The process's peak resident memory so far |
| `io_bytes` | Bytes read and written. Linux only, from `/proc/self/io`. |
| `unavailable` | Why a value is missing: `platform`, `permission_denied`, `proc_unreadable`, `api_failed` |
| `pid`, `thread` | Which process and thread recorded it |

The counters cover the whole process, so work in other threads during the span
is included. Use these numbers to see what a step was doing, not as exact
per-step accounting in a busy multithreaded process.

`sample_every=N` measures the first of every N spans with the same name. The
rest are recorded with `sampled: false`.

## Subprocesses: `run_subprocess`

Runs a command without a shell, inside a span. The span records:
- the executable's base name and the number of arguments;
- the exit code, or whether it timed out or failed to start;
- elapsed time and, where the platform reports it, child CPU time.

It doesn't record the arguments, environment or output, because they often
contain secrets. It returns the usual `CompletedProcess` and raises the usual
exceptions.

## Model calls

`StreamTimer` measures a streamed call on the monotonic clock:
- time to first token, how many chunks arrived, and the total time;
- whether the stream finished. A stream that never produced a token reports
  `time_to_first_token_ms: null` with a reason, not zero.

`cached_input_tokens(usage)` reads cached prompt tokens where the provider
reports them: OpenAI-style `prompt_tokens_details.cached_tokens` and
`input_tokens_details.cached_tokens`, or Anthropic-style
`cache_read_input_tokens`. It returns `None` when the provider didn't say,
which is different from zero. Store the result as `cached_input_tokens` in the
model span's metadata. That key is the one AgentLoop's OpenTelemetry import
already uses.

## Distributed resource profiles

Use `agentloop.resource_profile` when an application can supply bounded
worker samples and span windows. Give each worker a project, tenant, host,
process instance, and monotonic clock identity. Assign a new instance when
the process restarts. `ProcessSampler` reads the existing local CPU, RSS, and
I/O counters. For transport, use `ResourceSample.to_dict()` and
`ResourceSample.from_dict()`.

`build_resource_profile` correlates the samples, span windows, and optional
clock anchors supplied by the host. It retains missing links, uncertain
clock ordering, delivery gaps and conflicts, and unavailable values. An
explicit enqueue/dequeue link can produce a queue wait interval.
`otlp_resource_links` reuses imported OTLP references as correlation hints.
The linked critical path covers the supplied windows and handoffs. Use
`attach_profile_summary` for the native trace report and keep the full
timeline as a separate JSON artifact.

Process CPU and I/O are cumulative, RSS is an instantaneous snapshot, and
peak RSS describes the process lifetime. Queue wait, request latency, time
to first token, and pool concurrency have independent units and scopes.
Only a direct span observation can carry a span attribution. The host
provides cross-worker clock error bounds and must authorize the scope of
every input before collection. Set sample interval, retention, worker and
record counts, and payload limits with `ProfileLimits`.

For local NVIDIA devices, `sample_nvidia_device` can query the installed
driver utility for device memory and utilization. Driver failures stay
unknown. These readings describe the device as a whole. Provider-host GPU,
per-call GPU use, energy, and network time remain unmeasured.
[NVIDIA's device query reference](https://docs.nvidia.com/deploy/nvidia-smi/)
describes the utilization sampling window.

### Controlled overhead measurement

```bash
python -m scripts.benchmark_resource_profile --pairs 24 --out resource-overhead.json
```

Add `--nvidia-device 0` to capture one local device snapshot after the CPU
benchmark. The script counterbalances traced and untraced runs and checks
the same output digest in each pair. It times the recording delta, a local
process pipe round trip including serialization, and offline correlation
separately, and retains every trial. The pipe measures local transport.

On Windows 11 with Python 3.13.12, all 24 paired trials produced the same
output digest. The untraced workload had a median of 136.63 ms. The paired
recording increase had a median of 0.80 ms and a 95th percentile of 24.97 ms.
The transport round trip was 1.81 ms median and 4.39 ms at the 95th percentile.
Offline correlation was 4.53 ms median and 10.59 ms at the 95th percentile.
A GeForce GTX 1650 using driver 566.36 reported 2,075 MiB and 99% utilization
in one device-wide sample. Workload processes shared the host, and the GPU
sample was taken independently of the CPU workload.
[Raw paired observations](evidence/resource-overhead-windows-2026-12-15.json)

## Provider coverage

Provider queue time and device utilization require observations from the
provider or inference server. Request latency and time to first token are
client-side measurements.

## Overhead

On a Windows laptop with Python 3.13, one process sample took about 30 µs, and
a measured span takes two. `tests/test_system_telemetry.py` checks the added
cost on short (empty) and longer (20 ms) tasks, and keeps it far below 5 ms per
span. For very hot loops, use `sample_every`.

## Privacy

Measurements contain process IDs, thread IDs, byte counts and timings. They
contain no file names, command arguments or environment variables.
