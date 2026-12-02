"""Índice de revisión deduplicado por identidad.

Agrupa observaciones de caras dudosas en **una tarjeta por identidad** en lugar
de una por crop. Cada tarjeta guarda:

- fingerprint (hash del embedding o de la ruta),
- apariciones y cámaras,
- mejor representante (se reemplaza si llega una foto mejor),
- candidatos y motivo,
- estado, `pinned` y expiración.

Persiste en JSON con escritura atómica y `FileLock` (varios procesos pueden
tocarlo: clasificador/sink y CLI de consolidación).
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import time
import uuid

try:
    from filelock import FileLock
except Exception:  # pragma: no cover - filelock es dependencia del motor
    FileLock = None  # type: ignore[assignment]

STATES = ("pending", "assigned", "approved", "discarded", "expired")


def _cosine(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)


def _fingerprint(embedding, camera_id: str, file: str) -> str:
    if embedding:
        q = ",".join(f"{float(v):.3f}" for v in embedding)
        base = "emb:" + q
    else:
        base = f"file:{camera_id}:{file}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:32]


@dataclasses.dataclass
class ReviewItem:
    review_id: str
    local_id: int
    fingerprint: str
    cameras: list[str]
    first_seen: float
    last_seen: float
    appearances: int
    best_file: str
    best_cam: str
    best_quality: float
    best_ts: float
    candidates: list[dict]
    reasons: list[str]
    state: str = "pending"
    pinned: bool = False
    embedding: list[float] | None = None
    files: list[dict] = dataclasses.field(default_factory=list)
    history: list[dict] = dataclasses.field(default_factory=list)
    person_id: str | None = None

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ReviewItem":
        return cls(
            review_id=str(d["review_id"]),
            local_id=int(d.get("local_id") or 0),
            fingerprint=str(d.get("fingerprint") or ""),
            cameras=list(d.get("cameras") or []),
            first_seen=float(d.get("first_seen") or 0.0),
            last_seen=float(d.get("last_seen") or 0.0),
            appearances=int(d.get("appearances") or 0),
            best_file=str(d.get("best_file") or ""),
            best_cam=str(d.get("best_cam") or ""),
            best_quality=float(d.get("best_quality") or 0.0),
            best_ts=float(d.get("best_ts") or 0.0),
            candidates=list(d.get("candidates") or []),
            reasons=list(d.get("reasons") or []),
            state=str(d.get("state") or "pending"),
            pinned=bool(d.get("pinned")),
            embedding=list(d["embedding"]) if d.get("embedding") else None,
            files=list(d.get("files") or []),
            history=list(d.get("history") or []),
            person_id=d.get("person_id"),
        )


class ReviewStore:
    """Índice persistente de tarjetas de revisión."""

    def __init__(
        self,
        path: str,
        *,
        cosine_threshold: float = 0.50,
        retention_days: float = 7.0,
        max_files: int = 500,
        max_history: int = 20,
    ):
        self.path = str(path)
        self.cosine_threshold = float(cosine_threshold)
        self.retention_s = float(retention_days) * 86400.0
        self.max_files = int(max_files)
        self.max_history = int(max_history)
        self._items: dict[str, ReviewItem] = {}
        self._load()

    # -- persistencia ---------------------------------------------------

    def _lock(self):
        if FileLock is None:
            return _NullLock()
        return FileLock(self.path + ".lock", timeout=10)

    def _load(self) -> None:
        if not os.path.isfile(self.path):
            self._items = {}
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, json.JSONDecodeError):
            self._items = {}
            return
        items = raw.get("items") if isinstance(raw, dict) else None
        self._items = {}
        for d in (items or {}).values():
            try:
                it = ReviewItem.from_dict(d)
            except (KeyError, TypeError, ValueError):
                continue
            self._items[it.review_id] = it

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        payload = {"version": 1, "items": {k: v.to_dict() for k, v in self._items.items()}}
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, self.path)

    # -- operaciones ----------------------------------------------------

    def _best_match(self, local_id: int, embedding, camera_id: str,
                    fingerprint: str) -> ReviewItem | None:
        best, best_s = None, 0.0
        for it in self._items.values():
            if it.local_id != local_id or it.state != "pending":
                continue
            if fingerprint and it.fingerprint == fingerprint:
                return it
            if embedding and it.embedding:
                s = _cosine(embedding, it.embedding)
                if s >= self.cosine_threshold and s > best_s:
                    best, best_s = it, s
        return best

    def upsert(self, obs: dict) -> tuple[ReviewItem, str]:
        """Inserta o actualiza una observación. Devuelve (item, acción)."""
        local_id = int(obs.get("local_id") or 0)
        camera_id = str(obs.get("camera_id") or "")
        file = str(obs.get("file") or "")
        ts = float(obs.get("ts") or obs.get("mtime") or time.time())
        quality = float(obs.get("quality") or 0.0)
        embedding = obs.get("embedding")
        reason = str(obs.get("reason") or "uncertain")
        candidates = list(obs.get("candidates") or [])

        fp = str(obs.get("fingerprint") or _fingerprint(embedding, camera_id, file))
        with self._lock():
            self._load()
            item = self._best_match(local_id, embedding, camera_id, fp)
            action = "updated"
            if item is None:
                item = ReviewItem(
                    review_id=uuid.uuid4().hex[:16],
                    local_id=local_id,
                    fingerprint=fp,
                    cameras=[camera_id] if camera_id else [],
                    first_seen=ts,
                    last_seen=ts,
                    appearances=0,
                    best_file=file,
                    best_cam=camera_id,
                    best_quality=quality,
                    best_ts=ts,
                    candidates=[],
                    reasons=[],
                    embedding=list(embedding) if embedding else None,
                )
                self._items[item.review_id] = item
                action = "created"

            item.appearances += 1
            item.last_seen = max(item.last_seen, ts)
            if camera_id and camera_id not in item.cameras:
                item.cameras.append(camera_id)
            if reason not in item.reasons:
                item.reasons.append(reason)
            self._merge_candidates(item, candidates)
            self._add_file(item, camera_id, file, ts, quality)
            if quality >= item.best_quality and file:
                if item.best_file and item.best_file != file:
                    item.history.append({
                        "file": item.best_file, "cam": item.best_cam,
                        "quality": item.best_quality, "ts": item.best_ts,
                    })
                    item.history = item.history[-self.max_history:]
                    if embedding:
                        item.embedding = list(embedding)
                item.best_file = file
                item.best_cam = camera_id
                item.best_quality = quality
                item.best_ts = ts

            self._save()
            return item, action

    def _merge_candidates(self, item: ReviewItem, candidates: list[dict]) -> None:
        merged: dict[str, float] = {}
        for c in item.candidates:
            merged[str(c.get("person"))] = float(c.get("score") or 0.0)
        for c in candidates:
            cod = str(c.get("person"))
            s = float(c.get("score") or 0.0)
            if s > merged.get(cod, -1.0):
                merged[cod] = s
        ranked = sorted(merged.items(), key=lambda kv: kv[1], reverse=True)[:5]
        item.candidates = [{"person": p, "score": round(s, 4)} for p, s in ranked]

    def _add_file(self, item: ReviewItem, cam: str, file: str, ts: float,
                  quality: float) -> None:
        if not file:
            return
        for f in item.files:
            if f.get("cam") == cam and f.get("file") == file:
                f["quality"] = max(float(f.get("quality") or 0.0), quality)
                return
        item.files.append({"cam": cam, "file": file, "ts": ts, "quality": quality})
        if len(item.files) > self.max_files:
            item.files = item.files[-self.max_files:]

    # -- consultas ------------------------------------------------------

    def get(self, review_id: str) -> ReviewItem | None:
        return self._items.get(review_id)

    def all_items(self) -> list[ReviewItem]:
        return list(self._items.values())

    def list_pending(self, local_id: int | None = None) -> list[ReviewItem]:
        items = [i for i in self._items.values()
                 if i.state == "pending" and (local_id is None or i.local_id == local_id)]
        items.sort(key=lambda i: i.last_seen, reverse=True)
        return items

    def by_file(self, local_id: int, cam: str, file: str) -> ReviewItem | None:
        for it in self._items.values():
            if it.local_id != local_id:
                continue
            if it.best_cam == cam and it.best_file == file:
                return it
            for f in it.files:
                if f.get("cam") == cam and f.get("file") == file:
                    return it
        return None

    # -- transiciones ---------------------------------------------------

    def _transition(self, review_id: str, state: str, person: str | None = None) -> bool:
        with self._lock():
            self._load()
            it = self._items.get(review_id)
            if it is None:
                return False
            it.state = state
            if person is not None:
                it.person_id = person
            self._save()
            return True

    def resolve(self, review_id: str, person: str) -> bool:
        return self._transition(review_id, "assigned", person)

    def approve(self, review_id: str, person: str) -> bool:
        return self._transition(review_id, "approved", person)

    def discard(self, review_id: str) -> bool:
        return self._transition(review_id, "discarded")

    def resolve_by_file(self, local_id: int, cam: str, file: str,
                        state: str = "assigned", person: str | None = None) -> bool:
        it = self.by_file(local_id, cam, file)
        if it is None:
            return False
        return self._transition(it.review_id, state, person)

    def set_pinned(self, review_id: str, pinned: bool) -> bool:
        with self._lock():
            self._load()
            it = self._items.get(review_id)
            if it is None:
                return False
            it.pinned = bool(pinned)
            self._save()
            return True

    def expire(self, now: float | None = None) -> int:
        now = time.time() if now is None else float(now)
        n = 0
        with self._lock():
            self._load()
            for it in self._items.values():
                if it.state == "pending" and not it.pinned:
                    if now - it.last_seen >= self.retention_s:
                        it.state = "expired"
                        n += 1
            if n:
                self._save()
        return n

    # -- métricas -------------------------------------------------------

    def stats(self, local_id: int | None = None) -> dict:
        items = [i for i in self._items.values()
                 if local_id is None or i.local_id == local_id]
        by_state: dict[str, int] = {s: 0 for s in STATES}
        for it in items:
            by_state[it.state] = by_state.get(it.state, 0) + 1
        pending = [i for i in items if i.state == "pending"]
        oldest = max((time.time() - i.last_seen for i in pending), default=0.0)
        return {
            "items": len(items),
            "by_state": by_state,
            "appearances": sum(i.appearances for i in items),
            "oldest_pending_s": round(oldest, 1),
        }


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False
