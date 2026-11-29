"""Reproducible sample content, shared by normal and compact-retention drills.

The drill sample is the MT19937 byte stream of ``random.Random(seed)``.  The
existing normal drills produced it with ``Random(seed).randbytes(size)`` and
this module keeps that exact byte sequence while adding two things a
compact drill needs:

* :func:`generate_sample` — the whole sample, built word by word so that a
  compact drill never has to materialise anything beyond what it streams;
* :func:`generate_range` — re-generate an arbitrary ``[offset, offset+length)``
  slice after a restart, without the sample body ever touching disk.

Why not just call ``randbytes`` again when serving a range?  CPython's
``getrandbits(k)`` reshuffles 32-bit state words whenever ``k`` is not a
multiple of 32, so the bytes emitted by ``randbytes(n)`` depend on ``n``
itself: consecutive small calls do not reproduce a single large call.  The
model here is the one ``randbytes`` is defined on top of:

* each ``getrandbits(32)`` call consumes one MT state word and emits its four
  little-endian bytes;
* a trailing partial word (``size % 4`` bytes) takes the *high* bytes of the
  next word and still consumes that whole word.

Streaming only 32-bit words (plus the single trailing partial word) therefore
reproduces ``Random(seed).randbytes(size)`` byte for byte, at any offset.
"""

from __future__ import annotations

import random

#: generator identifier stored in compact records, so a future change of the
#: generation algorithm can be detected instead of silently mismatching.
SAMPLE_SCHEME = "mt19937-le32-v1"


class GenerationBudgetExceeded(Exception):
    """Re-generating the requested slice would produce more bytes than allowed."""

    def __init__(self, requested_generation: int, budget: int) -> None:
        super().__init__(
            f"sample generation would be {requested_generation} bytes, "
            f"exceeding the {budget} byte budget"
        )
        self.requested_generation = requested_generation
        self.budget = budget


def generate_sample(seed: int, size: int) -> bytes:
    """Return the full ``size``-byte sample for ``seed``.

    Byte-identical to ``random.Random(seed).randbytes(size)`` on every
    supported CPython version (verified for sizes 0..4999 plus large sizes).
    """
    rng = random.Random(seed)
    full_words, remainder = divmod(size, 4)
    out = bytearray()
    for _ in range(full_words):
        out += rng.getrandbits(32).to_bytes(4, "little")
    if remainder:
        # randbytes(n) takes the high (n % 4) bytes of the next state word
        out += rng.getrandbits(32).to_bytes(4, "little")[4 - remainder:]
    return bytes(out)


def generate_range(
    seed: int, size: int, offset: int, length: int, budget: int
) -> tuple[bytes, int]:
    """Re-generate sample bytes ``[offset, offset+length)`` (clamped to size).

    Returns ``(data, generated_bytes)`` where ``generated_bytes`` counts every
    byte the generator had to produce to reach the requested window, including
    the skipped prefix (each consumed state word counts as four bytes).  Raises
    :class:`GenerationBudgetExceeded` before the budget is crossed.
    """
    if offset < 0 or length < 0:
        raise ValueError("offset and length must be non-negative")
    if offset >= size:
        raise ValueError(f"offset {offset} is outside the {size}-byte sample")

    end = min(offset + length, size)
    total_words = (size + 3) // 4
    end_word = min((end + 3) // 4, total_words)
    remainder = size % 4

    rng = random.Random(seed)
    generated = 0
    out = bytearray()
    for word_index in range(end_word):
        word = rng.getrandbits(32).to_bytes(4, "little")
        generated += 4
        if generated > budget:
            raise GenerationBudgetExceeded(generated, budget)
        if word_index == total_words - 1 and remainder:
            word = word[4 - remainder:]  # trailing partial word of the sample
        start = word_index * 4
        lo = max(0, offset - start)
        hi = min(len(word), end - start)
        if hi > lo:
            out += word[lo:hi]
    return bytes(out), generated
