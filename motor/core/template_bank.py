"""Banco de plantillas galería ∪ evidencia (2026-12-10).

La galería (`face_enc_v2`) es pequeña (p50 = 1 encoding en producción) y por
eso el matcher fragmenta identidades: una pose nueva no tiene con qué
compararse. El ledger de evidencia (`identity_evidence/<local>.json`) ya guarda
muchos pases con embedding por persona. Este módulo los usa SOLO PARA PUNTUAR
(read-only), nunca escribe en la galería:

  - filtra por calidad/pose (`RF_TEMPLATE_BANK_MIN_SIDE`, `..._MIN_NORM`,
    `..._MIN_SHARPNESS`);
  - agrega de forma robusta (centroide de la galería + centroide de las
    plantillas de evidencia), no un `max` crudo;
  - limita a `RF_TEMPLATE_BANK_MAX` plantillas por persona y consulta;
  - si la evidencia no aporta, cae a la galería sin cambiar nada.

Con `RF_TEMPLATE_BANK=off` el módulo no se usa y el comportamiento es el
histórico.
"""
from __future__ import annotations

import json
import os

import numpy as np

from . import matching
from .identity_evidence import decode_emb
from .zones import pose_compatible


class TemplateBank:
    """Puntuador galería ∪ evidencia con caché por mtime del ledger."""

    def __init__(self, ruta: str, local_id: int | str, store, cfg):
        self.ruta = str(ruta)
        self.local_id = int(local_id)
        self.store = store
        self.cfg = cfg
        self.path = os.path.join(self.ruta, "motor", "identity_evidence",
                                 f"{self.local_id}.json")
        self._cache_key = None
        self._rows: dict[str, list[dict]] = {}
        # Cachés por versión: vectores de evidencia decodificados y vectores
        # de galería ya convertidos (antes se recalculaban por persona y score).
        self._ev_cache_key = None
        self._ev_cache: dict[tuple, list[np.ndarray]] = {}
        self._gal_cache_key = None
        self._gal_cache: dict[tuple, np.ndarray | None] = {}

    # -- carga ----------------------------------------------------------

    def _rows_current(self) -> dict[str, list[dict]]:
        try:
            st = os.stat(self.path)
            key = (round(float(st.st_mtime), 6), int(st.st_size))
        except OSError:
            self._rows, self._cache_key = {}, None
            return {}
        if key == self._cache_key:
            return self._rows
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            persons = data.get("persons") if isinstance(data, dict) else None
            self._rows = persons if isinstance(persons, dict) else {}
        except (OSError, json.JSONDecodeError):
            self._rows = {}
        self._cache_key = key
        return self._rows

    # -- plantillas -----------------------------------------------------

    def _evidence_vectors(self, cod: str) -> list[np.ndarray]:
        rows_all = self._rows_current()
        key = self._cache_key
        if key != self._ev_cache_key:
            self._ev_cache = {}
            self._ev_cache_key = key
        ckey = str(cod)
        params = (
            float(getattr(self.cfg, "template_bank_min_side", 40.0)),
            float(getattr(self.cfg, "template_bank_min_norm", 0.0)),
            float(getattr(self.cfg, "template_bank_min_sharpness", 0.0)),
            float(getattr(self.cfg, "template_bank_max_age_d", 0.0) or 0.0),
            int(getattr(self.cfg, "template_bank_max", 32)),
        )
        cache_cod = (ckey, params)
        if cache_cod in self._ev_cache:
            return self._ev_cache[cache_cod]
        rows = rows_all.get(ckey) or []
        max_n = max(1, int(getattr(self.cfg, "template_bank_max", 32)))
        min_side = float(getattr(self.cfg, "template_bank_min_side", 40.0))
        min_norm = float(getattr(self.cfg, "template_bank_min_norm", 0.0))
        min_sharp = float(getattr(self.cfg, "template_bank_min_sharpness", 0.0))
        max_age_d = float(getattr(self.cfg, "template_bank_max_age_d", 0.0) or 0.0)
        try:
            import time as _time
            now_bank = _time.time()
        except Exception:  # noqa: BLE001
            now_bank = 0.0
        out: list[np.ndarray] = []
        # Recorre de más reciente a más antiguo para que el tope coja lo bueno.
        for r in reversed(rows):
            try:
                if str(r.get("kind") or "") == "object":
                    continue
                if max_age_d > 0 and now_bank > 0:
                    ts_r = float(r.get("ts") or 0.0)
                    if ts_r > 0 and (now_bank - ts_r) > max_age_d * 86400.0:
                        continue
                if min_side > 0 and float(r.get("side") or 0.0) < min_side:
                    continue
                if min_norm > 0 and float(r.get("emb_norm") or 0.0) < min_norm:
                    continue
                if min_sharp > 0 and float(r.get("sharpness") or 0.0) < min_sharp:
                    continue
                v = decode_emb(r.get("emb"))
                if v.size == 0:
                    continue
                out.append(v)
                if len(out) >= max_n:
                    break
            except Exception:  # noqa: BLE001 — una fila rota no rompe el banco
                continue
        self._ev_cache[cache_cod] = out
        return out

    def _gallery_vectors(self, cod: str, pose: str | None) -> np.ndarray | None:
        try:
            gkey = self.store.version()
        except Exception:  # noqa: BLE001
            gkey = None
        if gkey is not None and gkey != self._gal_cache_key:
            self._gal_cache = {}
            self._gal_cache_key = gkey
        k = (str(cod), pose)
        if gkey is not None and k in self._gal_cache:
            return self._gal_cache[k]
        p = self.store.person(cod) or {}
        encs = p.get("encodings") or []
        if not encs:
            if gkey is not None:
                self._gal_cache[k] = None
            return None
        E = np.asarray(encs, dtype=np.float32)
        if pose is not None:
            poses = p.get("poses") or [None] * len(E)
            mask = np.asarray([pose_compatible(pose, po)
                               for po in poses], dtype=bool)
            if mask.any():
                E = E[mask]
        if gkey is not None:
            self._gal_cache[k] = E
        return E

    def templates(self, cod: str, pose: str | None = None) -> np.ndarray | None:
        """Galería + evidencia filtrada (matriz n×d) o None."""
        parts = []
        g = self._gallery_vectors(cod, pose)
        if g is not None and len(g):
            parts.append(g)
        ev = self._evidence_vectors(cod)
        if ev:
            parts.append(np.stack(ev))
        if not parts:
            return None
        return np.concatenate(parts, axis=0)

    def score(self, query: np.ndarray, cod: str,
              pose: str | None = None) -> float | None:
        """Score robusto: centroide(galería) + media top-k(evidencia)."""
        q = np.asarray(query, dtype=np.float32)
        g = self._gallery_vectors(cod, pose)
        ev = self._evidence_vectors(cod)
        vals = []
        w = float(getattr(self.cfg, "template_bank_weight", 0.5))
        w = min(max(w, 0.0), 1.0)
        if g is not None and len(g):
            vals.append((1.0 - w) * matching.centroid_cosine(q, g))
        if ev:
            # Media de los mejores k (no un max crudo): una plantilla de
            # evidencia aislada no puede arrastrar el ranking.
            k = 3
            vals.append(w * matching.best_cosine_topk(
                q, np.stack(ev), k=min(k, len(ev))))
        if not vals:
            return None
        return float(sum(vals))

    def scores(self, query: np.ndarray, persons, pose: str | None = None,
               base: dict | None = None) -> dict[str, float]:
        """Añade a `base` el score del banco (máximo por persona)."""
        out = dict(base or {})
        for cod in persons:
            s = self.score(query, cod, pose)
            if s is None:
                continue
            out[cod] = max(float(out.get(cod, 0.0)), float(s))
        return out


def enabled(cfg) -> bool:
    return str(getattr(cfg, "template_bank", "evidence") or "evidence").lower() != "off"
