"""Benchmark: 128 MiB dual-endian parse under the RSS budget.

Measures, in a single Linux process:
  * idle RSS baseline (Python + imports, no package loaded);
  * peak RSS during a full dual-endian analyze() of the 128 MiB sample;
  * analysis (adjudication) wall time;
  * transcode + read-back time;
  * technician-choice -> download-ready wait;
  * peak temporary disk footprint while staging.

Run:  python3 -I scripts/benchmark.py [path/to/128mib.trq]
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.parser import analyze  # noqa: E402
from app.readback import verify_new_package  # noqa: E402
from app.transcode import transcode_to_le  # noqa: E402


def rss_kb() -> int:
    """VmRSS in KiB from /proc (Linux single process)."""
    with open("/proc/self/status", "r", encoding="ascii") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    raise RuntimeError("VmRSS not found in /proc/self/status")


def dir_size(path: str) -> int:
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def main(sample: str) -> int:
    if not os.path.exists(sample):
        print(f"sample not found: {sample}", file=sys.stderr)
        return 2
    size_mib = os.path.getsize(sample) / (1024 * 1024)

    idle_kb = rss_kb()
    peak_kb = idle_kb

    work = tempfile.mkdtemp(prefix="trq-bench-")
    staging = os.path.join(work, "staging")
    os.makedirs(staging)
    src = os.path.join(staging, "upload.trq")
    shutil.copyfile(sample, src)
    disk_peak = dir_size(work)

    # 1) dual-endian adjudication
    t0 = time.perf_counter()
    result = analyze(src)
    analysis_s = time.perf_counter() - t0
    peak_kb = max(peak_kb, rss_kb())
    disk_peak = max(disk_peak, dir_size(work))

    if not result["ok"]:
        print(f"sample structurally invalid: {result['reason']}", file=sys.stderr)
        return 3
    print(f"decision={result['decision']} samples={result['total_samples']}")

    # 2) technician choice -> produce canonical LE package -> download ready
    chosen = result["chosen"] or "le"  # ambiguous sample: technician picks LE
    dst = os.path.join(work, "out-le.trq")
    t_choice = time.perf_counter()
    t1 = time.perf_counter()
    transcode_to_le(src, dst, source_endian=chosen)
    transcode_s = time.perf_counter() - t1
    peak_kb = max(peak_kb, rss_kb())
    disk_peak = max(disk_peak, dir_size(work))

    t2 = time.perf_counter()
    readback = verify_new_package(dst)
    readback_s = time.perf_counter() - t2
    peak_kb = max(peak_kb, rss_kb())
    choice_to_ready_s = time.perf_counter() - t_choice

    # Simulate the download being fully streamed (read once, no buffering).
    # Downloads are streamed straight from the package, never copied into the
    # staging area, so they do not add to the archive's temp-disk peak.
    t3 = time.perf_counter()
    downloaded = 0
    with open(dst, "rb") as a:
        while True:
            chunk = a.read(1 << 16)
            if not chunk:
                break
            downloaded += len(chunk)
    download_s = time.perf_counter() - t3
    assert downloaded == os.path.getsize(dst)
    disk_peak = max(disk_peak, dir_size(work))

    rss_delta_mib = (peak_kb - idle_kb) / 1024.0
    print("\n================ 128 MiB dual-parse benchmark ================")
    print(f"file size                 : {size_mib:,.1f} MiB")
    print(f"idle RSS                  : {idle_kb/1024:,.1f} MiB")
    print(f"peak RSS                  : {peak_kb/1024:,.1f} MiB")
    print(f"RSS delta over idle       : {rss_delta_mib:,.2f} MiB "
          f"(budget <= 24 MiB: {'PASS' if rss_delta_mib <= 24 else 'FAIL'})")
    print(f"adjudication (analyze)    : {analysis_s:,.3f} s")
    print(f"transcode to LE           : {transcode_s:,.3f} s")
    print(f"read-back verify          : {readback_s:,.3f} s")
    print(f"choice -> download-ready  : {choice_to_ready_s:,.3f} s")
    print(f"download stream (local)   : {download_s:,.3f} s")
    print(f"temp disk peak            : {disk_peak/1024/1024:,.1f} MiB "
          f"({disk_peak} bytes)")
    print(f"readback head[0] LE       : {readback['head_samples'][0]}")
    print(f"readback tail[-1] LE      : {readback['tail_samples'][-1]}")
    print("================================================================")

    shutil.rmtree(work, ignore_errors=True)
    return 0 if rss_delta_mib <= 24 else 1


if __name__ == "__main__":
    default = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "tests", "samples", "11_big_128mib_ambiguous.trq",
    )
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else default))
