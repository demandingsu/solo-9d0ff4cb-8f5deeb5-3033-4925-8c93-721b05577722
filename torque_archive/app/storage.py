"""On-disk state: uploads, ambiguous pending items and the current good package."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid


class Storage:
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self.uploads_dir = os.path.join(self.root, "uploads")
        self.tmp_dir = os.path.join(self.root, "tmp")
        self.pkg_dir = os.path.join(self.root, "packages")
        self.current_dir = os.path.join(self.pkg_dir, "current")
        self.pending_path = os.path.join(self.pkg_dir, "pending.json")
        self.current_meta_path = os.path.join(self.current_dir, "meta.json")
        for d in (self.uploads_dir, self.tmp_dir, self.pkg_dir, self.current_dir):
            os.makedirs(d, exist_ok=True)
        self._lock = threading.Lock()
        self._pending = self._load_pending()

    # ---------- helpers ----------
    def new_upload_id(self) -> str:
        return time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:12]

    def upload_workdir(self, upload_id: str) -> str:
        d = os.path.join(self.uploads_dir, upload_id)
        os.makedirs(d, exist_ok=True)
        return d

    def dir_bytes(self, *dirs: str) -> int:
        total = 0
        for d in dirs:
            for base, _names, files in os.walk(d):
                for name in files:
                    try:
                        total += os.path.getsize(os.path.join(base, name))
                    except OSError:
                        pass
        return total

    def temp_peak_bytes(self) -> int:
        """Current footprint of staging areas (uploads + tmp + packages)."""
        return self.dir_bytes(self.uploads_dir, self.tmp_dir, self.pkg_dir)

    # ---------- pending ambiguous uploads ----------
    def _load_pending(self) -> dict:
        if os.path.exists(self.pending_path):
            try:
                with open(self.pending_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError):
                pass
        return {}

    def _save_pending(self) -> None:
        tmp = self.pending_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._pending, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.pending_path)

    def add_pending(self, token: str, record: dict) -> None:
        with self._lock:
            self._pending[token] = record
            self._save_pending()

    def get_pending(self, token: str) -> dict | None:
        with self._lock:
            rec = self._pending.get(token)
            return dict(rec) if rec else None

    def list_pending(self) -> list[dict]:
        with self._lock:
            return [
                dict(rec, token=token)
                for token, rec in sorted(
                    self._pending.items(), key=lambda kv: kv[1]["received_at"]
                )
            ]

    def remove_pending(self, token: str) -> None:
        with self._lock:
            self._pending.pop(token, None)
            self._save_pending()

    # ---------- current good package ----------
    def current_package_path(self) -> str | None:
        p = os.path.join(self.current_dir, "package.trq")
        return p if os.path.exists(p) else None

    def current_meta(self) -> dict | None:
        if not os.path.exists(self.current_meta_path):
            return None
        try:
            with open(self.current_meta_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return None

    def promote(self, src_path: str, meta: dict) -> str:
        """Atomically replace the current good package."""
        with self._lock:
            dst = os.path.join(self.current_dir, "package.trq")
            tmp = dst + ".part"
            with open(src_path, "rb") as a, open(tmp, "wb") as b:
                while True:
                    chunk = a.read(1 << 16)
                    if not chunk:
                        break
                    b.write(chunk)
                b.flush()
                os.fsync(b.fileno())
            os.replace(tmp, dst)
            meta_tmp = self.current_meta_path + ".tmp"
            with open(meta_tmp, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
            os.replace(meta_tmp, self.current_meta_path)
            return dst
