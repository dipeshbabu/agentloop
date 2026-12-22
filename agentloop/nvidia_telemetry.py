"""Optional local NVIDIA device samples through the installed driver utility."""

from __future__ import annotations

import csv
import shutil
import subprocess  # nosec B404 - fixed read-only driver query
import time
from threading import Event

from agentloop.experiment_types import fingerprint
from agentloop.resource_profile import ResourceProfileError, ResourceSample, Worker


def sample_nvidia_device(
    worker: Worker,
    sequence: int,
    *,
    device_index: int = 0,
    cancel: Event | None = None,
) -> ResourceSample | None:
    """Read device-wide memory and utilization without assigning them to requests."""
    if type(device_index) is not int or not 0 <= device_index < 64:
        raise ResourceProfileError("device index must be an integer from 0 to 63")
    if cancel is not None and cancel.is_set():
        return None
    tool = shutil.which("nvidia-smi")
    reason = "driver_utility_unavailable"
    device = f"nvidia-index-{device_index}"
    values: dict[str, int | None] = {"gpu_memory": None, "gpu_utilization": None}
    if tool is not None:
        try:
            result = subprocess.run(  # nosec B603 - fixed read-only vendor query, no shell
                [tool, f"--id={device_index}", "--query-gpu=uuid,memory.used,utilization.gpu",
                 "--format=csv,noheader,nounits"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2, check=False,
            )  # fmt: skip
            reason = "driver_query_failed"
            if result.returncode == 0 and len(result.stdout) < 1_024:
                lines = list(csv.reader(result.stdout.splitlines(), skipinitialspace=True))
                if len(lines) == 1 and len(lines[0]) == 3:
                    identity, memory_mib, busy = (field.strip() for field in lines[0])
                    if identity.startswith("GPU-"):
                        device = "nvidia-" + fingerprint(identity)[:24]
                    if memory_mib.isascii() and memory_mib.isdecimal() and len(memory_mib) <= 9:
                        values["gpu_memory"] = int(memory_mib) * 1_048_576
                    if busy.isascii() and busy.isdecimal() and len(busy) <= 3 and int(busy) <= 100:
                        values["gpu_utilization"] = int(busy)
                    reason = "driver_metric_unavailable"
        except PermissionError:
            reason = "permission_denied"
        except subprocess.TimeoutExpired:
            reason = "driver_query_timeout"
        except (OSError, UnicodeError, csv.Error):
            reason = "driver_query_failed"
    if cancel is not None and cancel.is_set():
        return None
    return ResourceSample(
        worker, sequence, time.monotonic_ns(), "device", device,
        values, {name: reason for name, value in values.items() if value is None},
    )  # fmt: skip
