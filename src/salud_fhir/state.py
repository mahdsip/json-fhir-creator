"""Run state kept OUTSIDE the synced folder: it holds paths and hashes."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path


class AlreadyRunning(RuntimeError):
    pass


class State:
    def __init__(self, state_dir: Path):
        self.dir = state_dir
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.dir / "manifest.json"
        self.files: dict[str, dict] = {}
        self._lock = None

    def __enter__(self) -> "State":
        self._lock = open(self.dir / "lock", "w")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise AlreadyRunning("ya hay otra ejecución en marcha") from exc
        if self.path.exists():
            self.files = json.loads(self.path.read_text(encoding="utf-8")).get("files", {})
        return self

    def __exit__(self, *exc) -> None:
        self.save()
        if self._lock:
            fcntl.flock(self._lock, fcntl.LOCK_UN)
            self._lock.close()

    def save(self) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "files": self.files}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def by_hash(self, sha: str) -> tuple[str, dict] | None:
        for rel, e in self.files.items():
            if e.get("sha256") == sha and e.get("estado") == "ok" and e.get("salida"):
                return rel, e
        return None
