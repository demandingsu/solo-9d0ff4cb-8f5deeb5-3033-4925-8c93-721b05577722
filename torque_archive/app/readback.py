"""Read-back verification of a freshly produced canonical LE package."""

from __future__ import annotations

import os
import struct

from .format import HEADER_SIZE, BLOCK_HEAD_SIZE, SAMPLE_SIZE
from .parser import _ascii_field, analyze

_LE = struct.Struct("<Qii")


def _read_head_samples(path: str, limit: int) -> list[list[int]]:
    """Read the first ``limit`` LE samples, walking across block boundaries."""
    out: list[list[int]] = []
    file_size = os.path.getsize(path)
    with open(path, "rb") as f:
        f.seek(HEADER_SIZE)
        while len(out) < limit and f.tell() < file_size:
            head = f.read(BLOCK_HEAD_SIZE)
            if len(head) < BLOCK_HEAD_SIZE:
                raise EOFError("truncated block header during head read")
            block_len = _ascii_field(head[0:8], "block_len")
            sample_count = _ascii_field(head[8:16], "sample_count")
            take = min(sample_count, limit - len(out))
            raw = f.read(take * SAMPLE_SIZE)
            if len(raw) < take * SAMPLE_SIZE:
                raise EOFError("truncated payload during head read")
            for i in range(take):
                ts, tq, _ = _LE.unpack_from(raw, i * SAMPLE_SIZE)
                out.append([ts, tq])
            consumed = BLOCK_HEAD_SIZE + take * SAMPLE_SIZE
            if block_len != consumed:
                f.seek(block_len - consumed, 1)
    return out


def _read_tail_samples(path: str, limit: int) -> list[list[int]]:
    """Read the last ``limit`` LE samples.

    Block framing is scanned cheaply (no per-sample work); only the final
    block's payload is decoded, and even that only up to the needed tail
    records.  Memory is O(limit).
    """
    file_size = os.path.getsize(path)
    blocks: list[tuple[int, int, int]] = []  # (payload_offset, count, block_len)
    with open(path, "rb") as f:
        f.seek(HEADER_SIZE)
        while f.tell() < file_size:
            head_pos = f.tell()
            head = f.read(BLOCK_HEAD_SIZE)
            if len(head) < BLOCK_HEAD_SIZE:
                raise EOFError("truncated block header during tail read")
            block_len = _ascii_field(head[0:8], "block_len")
            sample_count = _ascii_field(head[8:16], "sample_count")
            payload_offset = head_pos + BLOCK_HEAD_SIZE
            blocks.append((payload_offset, sample_count, block_len))
            f.seek(head_pos + block_len)

    # Walk blocks backwards until enough samples are collected.
    collected: list[list[int]] = []
    with open(path, "rb") as f:
        for payload_offset, sample_count, _block_len in reversed(blocks):
            need = limit - len(collected)
            if need <= 0:
                break
            take = min(sample_count, need)
            start = payload_offset + (sample_count - take) * SAMPLE_SIZE
            f.seek(start)
            raw = f.read(take * SAMPLE_SIZE)
            if len(raw) < take * SAMPLE_SIZE:
                raise EOFError("truncated payload during tail read")
            chunk = [
                list(_LE.unpack_from(raw, i * SAMPLE_SIZE)[:2])
                for i in range(take)
            ]
            collected = chunk + collected
    return collected[-limit:]


def verify_new_package(path: str, tail_n: int = 5) -> dict:
    """Re-parse a produced package and extract head/tail LE samples."""
    result = analyze(path)
    if not result["ok"]:
        raise ValueError(f"produced package failed verification: {result['reason']}")
    le = result["interpretations"]["le"]
    if not le["valid"]:
        raise ValueError(
            f"produced package LE interpretation invalid: {le['first_error']}"
        )
    head = _read_head_samples(path, tail_n)
    tail = _read_tail_samples(path, tail_n)
    return {
        "file_size": result["file_size"],
        "total_samples": result["total_samples"],
        "header": result["header"],
        "head_samples": head,
        "tail_samples": tail,
        "le_verdict": le,
    }
