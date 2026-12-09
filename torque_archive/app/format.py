"""Torque recorder archive format (self-defined, see README.md).

On-disk layout
==============
File header (64 bytes, all fields ASCII so framing is endian-neutral):

  offset  size  field
  0       4     magic        b'TRQ1'  (shared by both legacy instruments)
  4       4     endian mark  b'    ' legacy (unspecified), b'LE  ' new package
  8       8     nblocks      8 ASCII decimal digits
  16      12    torque_min   12 ASCII decimal digits, signed, milli-N*m
  28      12    torque_max   12 ASCII decimal digits, signed, milli-N*m
  40      12    reserved     blanks
  52      8     header CRC   8 uppercase ASCII hex digits, CRC32 of bytes 0..51
  60      4     reserved     blanks

Block (repeated nblocks times):
  0       8     block_len    8 ASCII decimal digits; total block size in bytes
  8       8     sample_count 8 ASCII decimal digits; samples in this block
  16      8     block CRC    8 uppercase ASCII hex digits;
                              CRC32 of the payload bytes only (offset 24..end)
  24      16*n  payload      n samples, each
                             u64 timestamp (ns since instrument epoch)
                             i32 torque   (milli-N*m)
                             i32 reserved (0)

Only the 16-byte payload samples are endian-sensitive.  Every upload is
interpreted both little- and big-endian regardless of its endian mark.
The mark only records the declared order on newly written packages.
"""

from __future__ import annotations

import zlib

MAGIC = b"TRQ1"
ENDIAN_LE = b"LE  "
ENDIAN_UNKNOWN = b"    "

HEADER_SIZE = 64
BLOCK_HEAD_SIZE = 24
SAMPLE_SIZE = 16

# Default instrument torque range, milli-newton-metres (i.e. +/- 500 N*m).
DEFAULT_TMIN = -500_000
DEFAULT_TMAX = 500_000

READ_CHUNK = 1 << 16  # 64 KiB streaming reads


class FormatError(ValueError):
    """Structural failure: framing, truncation or CRC check failed."""


def _ascii_uint(field: bytes, name: str) -> int:
    if not field.strip() or any(c not in b"0123456789" for c in field):
        raise FormatError(f"{name}: expected ASCII decimal digits, got {field!r}")
    return int(field)


def _ascii_int(field: bytes, name: str) -> int:
    s = field.strip()
    if not s or any(c not in b"0123456789-" for c in s) or s == b"-":
        raise FormatError(f"{name}: expected signed ASCII decimal, got {field!r}")
    try:
        return int(s)
    except ValueError as exc:  # pragma: no cover - guarded above
        raise FormatError(f"{name}: {exc}") from exc


def parse_header(buf: bytes) -> dict:
    """Parse and CRC-check the 64-byte file header (endian independent)."""
    if len(buf) < HEADER_SIZE:
        raise FormatError("truncated header")
    if buf[0:4] != MAGIC:
        raise FormatError(f"bad magic {buf[0:4]!r}, expected {MAGIC!r}")
    mark = bytes(buf[4:8])
    if mark not in (ENDIAN_LE, ENDIAN_UNKNOWN):
        raise FormatError(f"unknown endian mark {mark!r}")
    nblocks = _ascii_uint(buf[8:16], "nblocks")
    tmin = _ascii_int(buf[16:28], "torque_min")
    tmax = _ascii_int(buf[28:40], "torque_max")
    if tmin >= tmax:
        raise FormatError(f"invalid torque range [{tmin}, {tmax}]")
    try:
        want = int(bytes(buf[52:60]), 16)
    except ValueError as exc:
        raise FormatError(f"header CRC not ASCII hex: {bytes(buf[52:60])!r}") from exc
    got = zlib.crc32(buf[0:52]) & 0xFFFFFFFF
    if want != got:
        raise FormatError(
            f"header CRC mismatch: stored {want:08X}, computed {got:08X}"
        )
    return {
        "endian_mark": mark.decode("ascii").strip() or "unknown",
        "nblocks": nblocks,
        "torque_min": tmin,
        "torque_max": tmax,
    }


def build_header(nblocks: int, tmin: int, tmax: int, mark: bytes = ENDIAN_LE) -> bytes:
    body = (
        MAGIC
        + mark
        + f"{nblocks:08d}".encode("ascii")
        + f"{tmin:012d}".encode("ascii")
        + f"{tmax:012d}".encode("ascii")
        + b" " * 12
    )
    assert len(body) == 52
    crc = f"{zlib.crc32(body) & 0xFFFFFFFF:08X}".encode("ascii")
    header = body + crc + b" " * 4
    assert len(header) == HEADER_SIZE
    return header


def build_block_header(block_len: int, sample_count: int, payload_crc: int) -> bytes:
    head = (
        f"{block_len:08d}".encode("ascii")
        + f"{sample_count:08d}".encode("ascii")
        + f"{payload_crc:08X}".encode("ascii")
    )
    assert len(head) == BLOCK_HEAD_SIZE
    return head
