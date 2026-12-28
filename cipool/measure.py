"""The usage line a runner prints when its job ends (runner/cipool-runner, docs/DOCKER.md#measured-use).

A job can write to the same stream, so a line may be forged or missing. Use the figures as advice for sizing, never as
a security input or a reason to admit a job.
"""
import re

FIELDS = ("memory_limit", "memory_peak", "memory_shmem", "oom_kills", "cpu_limit_milli", "cpu_usec", "throttled_usec",
          "memory_stall_usec", "memory_limit_hits", "swap_peak")
# At most 15 digits: far above any real reading, and always a valid SQLite integer.
LINE = re.compile(rb"cipool-usage v=1((?: [a-z_]{1,32}=[0-9]{1,15}){1,16})")


def parse(output):
    """The figures in the last usage line of `output` (bytes) as {field: int}, or {} when there is none.

    Fields the runner could not read are absent. Fields this version does not know are ignored. A line that names a
    field twice is refused."""
    for line in reversed(output.split(b"\n")):
        match = LINE.fullmatch(line.rstrip(b"\r"))
        if match:
            pairs = [item.decode("ascii").split("=") for item in match[1].split()]
            values = dict(pairs)
            return {f: int(values[f]) for f in FIELDS if f in values} if len(values) == len(pairs) else {}
    return {}
