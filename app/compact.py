"""Compact retention store for drills whose sample body must not hit disk.

A compact drill keeps only a small JSON *record* in the data volume — the
drill id, the seed, the size and the verified SHA-256 digest.  The body is
re-generated on demand from the seed (see :mod:`app.sample`), so the record is
the only file a compact drill ever adds to the volume.

Hard limits enforced here:

* :data:`PER_DRILL_BUDGET` — at most 256 KiB of new files per compact drill.
  A record is measured *before* it is written; an oversized record aborts the
  registration and nothing is persisted.
* records are written atomically (tmp file + rename) so a crash can never
  leave a half-written, falsely "registered" drill behind.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile

logger = logging.getLogger("drill.compact")

#: maximum total bytes a single compact drill may add to the data volume
PER_DRILL_BUDGET = 256 * 1024  # 256 KiB

#: schema marker for the on-disk record format
RECORD_FORMAT = "compact-drill-record-v1"


class CompactRecordTooLarge(Exception):
    """The metadata record itself would exceed the per-drill volume budget."""


class CompactStore:
    """File-backed directory of compact drill records under ``data_dir``."""

    def __init__(self, data_dir: str) -> None:
        self._dir = os.path.join(data_dir, "compact")

    @property
    def directory(self) -> str:
        return self._dir

    def _path_for(self, drill_id: str) -> str:
        # drill ids are server-generated 12-char hex; keep the boundary strict
        if not drill_id or not all(c in "0123456789abcdef" for c in drill_id):
            raise KeyError(drill_id)
        return os.path.join(self._dir, f"{drill_id}.json")

    def register(
        self,
        *,
        drill_id: str,
        seed: int,
        size: int,
        sha256: str,
        name: str,
        chunk_size: int,
        backup_cut: str,
        generator_scheme: str,
        created_at: str,
        extra: dict | None = None,
    ) -> int:
        """Persist a compact drill record.

        Only called once the full body has been received and its SHA-256 has
        been verified by the caller.  Returns the record size in bytes and
        raises :class:`CompactRecordTooLarge` past the 256 KiB budget.
        """
        os.makedirs(self._dir, exist_ok=True)
        record = {
            "format": RECORD_FORMAT,
            "drill_id": drill_id,
            "name": name,
            "seed": seed,
            "size": size,
            "sha256": sha256,
            "chunk_size": chunk_size,
            "backup_cut": backup_cut,
            "generator_scheme": generator_scheme,
            "created_at": created_at,
            "registered": True,
        }
        if extra:
            record.update(extra)
        payload = json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
        if len(payload) > PER_DRILL_BUDGET:
            raise CompactRecordTooLarge(
                f"compact record is {len(payload)} bytes, budget is {PER_DRILL_BUDGET}"
            )
        final_path = self._path_for(drill_id)
        # atomic publish: a reader never sees a truncated record
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{drill_id}.", suffix=".tmp", dir=self._dir
        )
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, final_path)
        except BaseException:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
        logger.info(
            "compact drill %s registered: %d-byte record, body never stored "
            "(seed=%s size=%d)",
            drill_id, len(payload), seed, size,
        )
        return len(payload)

    def get(self, drill_id: str) -> dict:
        """Return the record for a compact drill (KeyError if unknown)."""
        path = self._path_for(drill_id)
        try:
            with open(path, "rb") as f:
                return json.loads(f.read().decode("utf-8"))
        except FileNotFoundError:
            raise KeyError(drill_id) from None

    def list_records(self) -> list[dict]:
        """All compact drill records (newest first by drill id)."""
        if not os.path.isdir(self._dir):
            return []
        out: list[dict] = []
        for fname in os.listdir(self._dir):
            if not fname.endswith(".json"):
                continue
            try:
                with open(os.path.join(self._dir, fname), "rb") as f:
                    out.append(json.loads(f.read().decode("utf-8")))
            except (OSError, ValueError) as exc:  # pragma: no cover - defensive
                logger.warning("skipping unreadable compact record %s: %s", fname, exc)
        out.sort(key=lambda r: r.get("drill_id", ""), reverse=True)
        return out
