"""Cola de fusión DIFERIDA (2026-12-10).

Política: la evidencia combinada (cara en banda débil + una señal independiente)
ya no fusiona en el acto. Se crea un CANDIDATO DE FUSIÓN con TTL; cada pase o
evidencia nueva lo reevalúa y solo se fusiona si se mantienen TODAS las guardas:

  - cara >= `RF_COMBINED_FACE_MIN` (ancla obligatoria);
  - al menos una señal independiente (torso fresco o continuidad física);
  - los dos cuerpos NO coexisten en el mismo fotograma/cámara;
  - no hay contradicción fuerte entre caras buenas (frontal >= 56 px, >= 2
    plantillas y coseno por debajo del suelo seguro);
  - la silueta no confirma nunca; en `veto_merge` solo puede IMPEDIR la fusión;
  - `RF_COMBINED_USE_SIL=0` (default): la silueta no suma señales.

`RF_COMBINED_MODE`:
  - `deferred` (default): encola y espera reevaluación;
  - `auto`: comportamiento histórico (fusiona en el acto si las guardas pasan);
  - `off`: no se fusiona automáticamente nada.

El módulo no escribe galería ni evidencia: devuelve la decisión para que el
llamador use la vía oficial y reversible (`consolidar_nacidos._merge_pair`).
"""
from __future__ import annotations

import dataclasses
import time
from typing import Any

from . import combined_evidence as ce


@dataclasses.dataclass
class MergeCandidate:
    """Par (src, dst) pendiente de fusión, con su historial de reevaluación."""

    src: str
    dst: str
    created: float
    last: float
    reeval: int = 0
    signals: dict = dataclasses.field(default_factory=dict)
    face: float = 0.0
    reason: str = ""


def _pair_key(a: str, b: str) -> tuple[str, str]:
    """Clave canónica del par (ordenada) para no duplicar candidatos."""
    return (a, b) if str(a) <= str(b) else (b, a)


def incompatibility(store, a: str, b: str, cfg: Any) -> str | None:
    """Motivo si dos fichas NO pueden fusionarse por contradicción de caras.

    Solo se aplica cuando AMBAS tienen caras buenas (frontales, grandes y con
    al menos 2 plantillas): entonces un coseno de centroide por debajo del
    suelo seguro es evidencia FUERTE de personas distintas. Si falta esa
    evidencia, no veta (la cara débil no puede separar).
    """
    if store is None:
        return None
    try:
        from . import matching
        min_side = float(getattr(cfg, "identity_gallery_min_side", 56.0))
        import numpy as np
        vecs = {}
        for cod in (a, b):
            p = store.person(cod) or {}
            encs = p.get("encodings") or []
            sides = p.get("sides") or p.get("face_sides") or []
            poses = p.get("poses") or []
            qualities = p.get("quality") or []
            sel = []
            for i, e in enumerate(encs):
                side = float(sides[i]) if i < len(sides) else None
                pose = poses[i] if i < len(poses) else None
                qual = float(qualities[i]) if i < len(qualities) else 0.0
                # Cara "buena": frontal (o sin pose conocida) y, si el store
                # guarda el lado, >= identity_gallery_min_side. La calidad
                # (>0) descarta encodings degenerados.
                if pose not in (None, "f", "frontal"):
                    continue
                if side is not None and side < min_side:
                    continue
                if qual <= 0.0:
                    continue
                sel.append(np.asarray(e, dtype=np.float32))
            if len(sel) < 2:
                return None
            c = np.stack(sel).mean(axis=0)
            n = float(np.linalg.norm(c))
            if n <= 1e-12:
                return None
            vecs[cod] = c / n
        if len(vecs) < 2:
            return None
        cos = float(np.dot(vecs[a], vecs[b]))
        floor = float(getattr(cfg, "combined_face_min", 0.30))
        if cos < floor:
            return f"caras_buenas_incompatibles:{cos:.3f}"
        _ = matching
    except Exception:  # noqa: BLE001 — la guarda nunca rompe la decisión
        return None
    return None


def evaluate(cfg: Any, signals: dict | None, *, face: float,
             same_frame: bool = False, incompatible: bool = False,
             sil_score: float | None = None,
             use_sil: bool | None = None) -> tuple[bool, str]:
    """Decide si un par puede fusionarse. Devuelve (ok, motivo)."""
    mode = str(getattr(cfg, "combined_mode", "deferred") or "deferred").lower()
    if mode == "off":
        return False, "combined_off"
    if bool(incompatible):
        return False, "caras_buenas_incompatibles"
    if same_frame:
        return False, "misma_frame"
    face_min = float(getattr(cfg, "combined_face_min", 0.30))
    if float(face) < face_min:
        return False, "cara_bajo_ancla"
    use_sil = bool(getattr(cfg, "combined_use_sil", False)) if use_sil is None else bool(use_sil)
    sig = dict(signals or {})
    # La silueta NUNCA suma como señal positiva.
    sig.pop(ce.SIL, None)
    independent = {k: v for k, v in sig.items() if k in (ce.TORSO, "continuity")}
    if not independent:
        return False, "sin_senal_independiente"
    if str(getattr(cfg, "silueta_mode", "log")) == "veto_merge" and sil_score is not None:
        if float(sil_score) < float(getattr(cfg, "silueta_veto", 0.70)):
            return False, "silueta_veto"
    if use_sil and sil_score is None:
        # Pedir explícitamente la silueta y no tenerla no puede habilitar nada.
        return False, "sin_silueta"
    return True, "ok"


class MergeQueue:
    """Cola de candidatos de fusión con TTL, reevaluación y persistencia.

    Con `path` la cola sobrevive entre pasadas del barrido de consolidación:
    un par debe confirmarse en DOS pasadas (o expirar el TTL) antes de fusionar.
    """

    def __init__(self, cfg: Any, *, clock=time.time, path: str | None = None):
        self.cfg = cfg
        self.clock = clock
        self.path = path
        self._items: dict[tuple[str, str], MergeCandidate] = {}
        self._load()

    def _ttl(self) -> float:
        return float(getattr(self.cfg, "combined_defer_s", 900.0))

    # -- persistencia --------------------------------------------------

    def _load(self) -> None:
        if not self.path:
            return
        try:
            import json
            import os
            if not os.path.isfile(self.path):
                return
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            for row in data.get("candidates") or []:
                try:
                    c = MergeCandidate(**row)
                    self._items[_pair_key(c.src, c.dst)] = c
                except (TypeError, ValueError):
                    continue
        except Exception:  # noqa: BLE001 — cola corrupta => vacía
            self._items = {}

    def _save(self) -> None:
        if not self.path:
            return
        try:
            import json
            import os
            os.makedirs(os.path.dirname(os.path.abspath(self.path)) or ".",
                        exist_ok=True)
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"candidates": self.pending()}, fh)
            os.replace(tmp, self.path)
        except Exception:  # noqa: BLE001 — no persistir no rompe el barrido
            return

    def see(self, a: str, b: str, *, signals: dict | None, face: float,
            same_frame: bool = False, sil_score: float | None = None,
            incompatible: bool = False) -> bool:
        """Registra/reevalúa un par. True si debe fusionarse AHORA."""
        if not a or not b or str(a) == str(b):
            return False
        now = self.clock()
        mode = str(getattr(self.cfg, "combined_mode", "deferred") or "deferred").lower()
        ok, reason = evaluate(self.cfg, signals, face=face,
                              same_frame=same_frame, incompatible=incompatible,
                              sil_score=sil_score)
        key = _pair_key(str(a), str(b))
        if not ok:
            if reason not in ("combined_off", "caras_buenas_incompatibles",
                              "misma_frame", "cara_bajo_ancla"):
                # Un par inseguro no debe quedar eternamente en cola.
                self._items.pop(key, None)
                self._save()
            return False
        if mode == "auto":
            self._items.pop(key, None)
            self._save()
            return True
        item = self._items.get(key)
        if item is None:
            item = MergeCandidate(src=key[0], dst=key[1], created=now, last=now)
            self._items[key] = item
        item.last = now
        item.reeval += 1
        item.signals = dict(signals or {})
        item.face = float(face)
        item.reason = reason
        max_reeval = max(1, int(getattr(
            self.cfg, "combined_defer_max_reeval", 64)))
        # Con TODAS las guardas presentes, la fusión diferida se ejecuta cuando
        # el par ha sido confirmado al menos dos veces (o al agotar el TTL).
        confirmed_twice = item.reeval >= 2
        expired = (now - item.created) >= self._ttl()
        if item.reeval > max_reeval:
            self._items.pop(key, None)
            self._save()
            return False
        if confirmed_twice or expired:
            self._items.pop(key, None)
            self._save()
            return True
        self._save()
        return False

    def prune(self, now: float | None = None) -> int:
        now = self.clock() if now is None else float(now)
        ttl = self._ttl()
        drop = [k for k, v in self._items.items() if (now - v.last) > ttl]
        for k in drop:
            self._items.pop(k, None)
        if drop:
            self._save()
        return len(drop)

    def pending(self) -> list[dict]:
        return [dataclasses.asdict(v) for v in self._items.values()]

    def stats(self) -> dict:
        return {"pending_merges": len(self._items)}
