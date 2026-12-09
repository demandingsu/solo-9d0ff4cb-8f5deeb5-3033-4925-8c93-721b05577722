"""Streaming transcode of an accepted upload into the canonical LE package."""

from __future__ import annotations

import os
import zlib

from .format import (
    BLOCK_HEAD_SIZE,
    ENDIAN_LE,
    HEADER_SIZE,
    READ_CHUNK,
    SAMPLE_SIZE,
    build_header,
    parse_header,
)
from .parser import _ascii_field  # reuse framing validator


def transcode_to_le(src_path: str, dst_path: str, source_endian: str = "le") -> dict:
    """Rewrite ``src_path`` to a little-endian package at ``dst_path``.

    ``source_endian`` is the interpretation chosen by analysis/technician
    ("le" or "be"); when "be", each 16-byte payload sample is byte-swapped in
    64 KiB work buffers so full payloads are never held in memory.  Block
    framing (lengths/counts) is unchanged; the CRC field is patched in place
    after each block's payload is streamed.

    Returns header metadata plus total sample count.
    """
    if source_endian not in ("le", "be"):
        raise ValueError(f"source_endian must be le/be, got {source_endian!r}")
    tmp_path = dst_path + ".part"
    total_samples = 0

    with open(src_path, "rb") as src, open(tmp_path, "w+b") as dst:
        header = parse_header(src.read(HEADER_SIZE))
        nblocks = header["nblocks"]
        dst.write(
            build_header(
                nblocks, header["torque_min"], header["torque_max"], ENDIAN_LE
            )
        )
        needs_swap = source_endian == "be"
        # One block-scoped staging file, reused (overwritten) for every block.
        # Its size never exceeds one payload (<= ~1 MiB with the sample block
        # size used here), so it adds a bounded amount to the temp footprint.
        staging = os.path.join(
            os.path.dirname(dst.name), f".block-{os.getpid()}.part"
        )

        for block_index in range(nblocks):
            head = src.read(BLOCK_HEAD_SIZE)
            if len(head) < BLOCK_HEAD_SIZE:
                raise EOFError(f"truncated block {block_index} header")
            block_len = _ascii_field(head[0:8], "block_len")
            sample_count = _ascii_field(head[8:16], "sample_count")
            payload_len = block_len - BLOCK_HEAD_SIZE
            if payload_len != sample_count * SAMPLE_SIZE:
                raise ValueError(
                    f"block {block_index}: length/count inconsistency"
                )

            # Stream the payload once into the staging file while summing its
            # CRC (and optionally swapping), so the destination block is emitted
            # strictly head-first with no backward seeks.  Only 64 KiB is held
            # in memory at a time.
            crc = 0
            remaining = payload_len
            with open(staging, "w+b") as sf:
                while remaining:
                    take = min(
                        remaining, (READ_CHUNK // SAMPLE_SIZE) * SAMPLE_SIZE
                    )
                    body = bytearray(src.read(take))
                    if len(body) < take:
                        raise EOFError(
                            f"truncated block {block_index} payload"
                        )
                    if needs_swap:
                        _byteswap_samples(body)
                    crc = zlib.crc32(body, crc)
                    sf.write(body)
                    remaining -= take
                sf.seek(0)
                dst.write(head[0:16])
                dst.write(f"{crc & 0xFFFFFFFF:08X}".encode("ascii"))
                while True:
                    chunk = sf.read(READ_CHUNK)
                    if not chunk:
                        break
                    dst.write(chunk)
            total_samples += sample_count

        if os.path.exists(staging):
            os.remove(staging)

    os.replace(tmp_path, dst_path)
    header["total_samples"] = total_samples
    return header


def _byteswap_samples(buf: bytearray) -> None:
    """Reinterpret on-disk LE sample bytes as BE and re-encode them as LE.

    The legacy bytes on disk are little-endian encoded.  When the technician
    chooses the big-endian reading, the numeric values are what a BE unpack
    yields; the canonical package stores those same values in LE.  Per field
    that is a byte reversal of each of the three fields independently
    (u64 ts, i32 torque, i32 reserved) -- a full 16-byte mirror would
    scramble the two i32 fields.

    The reversal is vectorized with stride slice assignment so an 8-million
    sample payload does not pay a per-sample Python loop.
    """
    n = len(buf) // SAMPLE_SIZE
    if n == 0:
        return
    flat = bytes(buf)
    out = bytearray(len(buf))
    # u64 timestamp: reverse its 8 bytes within every sample.
    for k in range(8):
        out[k::SAMPLE_SIZE] = flat[7 - k::SAMPLE_SIZE]
    # i32 torque (offset 8..11) and reserved (offset 12..15).
    for k in range(4):
        out[8 + k::SAMPLE_SIZE] = flat[8 + (3 - k)::SAMPLE_SIZE]
        out[12 + k::SAMPLE_SIZE] = flat[12 + (3 - k)::SAMPLE_SIZE]
    buf[:] = out
