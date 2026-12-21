"""Diccionario de identidad `face_enc_v2` — persistencia segura y concurrente.

Formato (pickle):
    {"version": 4, "schema": "face_enc_v2",
     "persons": {
        <cod_interno>: {
            "encodings": [ndarray(512,) ...],
            "quality":   [float ...],       # sharpness en el momento de enrolar
            "poses":     [str ...],         # etiqueta de pose
            "added_at":  [float ...],       # timestamp
            "sources":   [str|None ...],    # proveniencia: foto_id (identificador_unico)
                                            # o "enroll:<cod>" que originó cada encoding
                                            # (None = legado/backfill sin traza)
            "sil":       [ndarray|None ...],# descriptor de silueta de la MISMA cara que
                                            # generó el encoding (alineado por índice).
                                            # C3: la capa de silueta compara contra la
                                            # geometría real del encoding, nunca contra
                                            # una foto de archivo del panel.
            "appearance": {                 # opcional (capa L1b, F1+)
                "desc": [ [float...] ],     # descriptores de torso (144-d)
                "ts":   [float ...],        # epoch de captura
                "src":  [str ...],          # path del crop (traza)
            },
        }
     }}

PROVENIENCIA (P1): cada encoding recuerda de qué foto salió. Eso permite a
"mover foto"/"separar" quitar EXACTAMENTE lo que aportó esa foto de la persona
equivocada (move_by_source) y llevarlo a la correcta, sin residuos ni guess por
coseno. El `foto_id` es el mismo que el clasificador escribe en el nombre de la
foto (`{nombre}_{foto_id}.jpg`) y que clasificadorV2.php guarda en
`fotos.identificador_unico`.

Reglas:
- Lectura atómica vía os.replace (write-temp-then-rename) bajo FileLock.
- Mutaciones con bloqueo de TODO el read-modify-write (evita pérdidas entre procesos).
- Formato legado/desconocido NO se migra (re-enrolado desde cero, decisión de Fase 0).
- V4 añade `sources` con relleno retrocompatible: personas antiguas sin `sources`
  se leen con [None]*len(encodings) (se irán etiquetando con data nueva).
- F6: snapshot()/merge_undoable()/restore_person() habilitan la reversibilidad
  (snapshot + journal + rollback) de fusiones y backfills.
"""
from __future__ import annotations

import os
import pickle
import threading
import time
from typing import Callable, Iterable

import numpy as np
from filelock import FileLock

VERSION = 4
SCHEMA = "face_enc_v2"

# F1.4: umbral de similitud media para considerar un encoding "outlier" dentro
# de una persona (los genuinos de videovigilancia promedian >= 0.32).
OUTLIER_COSINE = 0.25


def _empty() -> dict:
    return {"version": VERSION, "schema": SCHEMA, "persons": {}}


def _new_person() -> dict:
    return {"encodings": [], "quality": [], "poses": [], "added_at": [],
            "sources": [], "sil": [], "appearance": None, "attributes": None}


def _aligned_lists(p: dict, n: int) -> None:
    """Rellena listas paralelas ausentes/shorts (retrocompat V3->V4 y defensa)."""
    for k, filler in (("quality", 0.0), ("poses", ""), ("added_at", 0.0),
                      ("sources", None), ("sil", None)):
        cur = p.get(k)
        if not isinstance(cur, list) or len(cur) < n:
            cur = (cur or []) + [filler] * (n - len(cur) if isinstance(cur, list) else n)
            p[k] = cur[:n]


# Listas paralelas por encoding que se mantienen alineadas en TODA mutación
# (prune/merge/move/reembed). `sil` puede contener None (sin descriptor).
_FACE_KEYS = ("encodings", "quality", "poses", "added_at", "sources", "sil")


class FaceStore:
    def __init__(self, path: str, max_per_person: int = 500):
        self.path = path
        self.max_per_person = max_per_person
        # Caché en RAM del diccionario (F4, docs/specs/16): antes CADA acceso
        # (persons/person/person_encodings) hacía un `pickle.load` COMPLETO del
        # fichero; el matching recorre todas las personas y provocaba P lecturas
        # completas por cada embedding query. La caché se invalida por
        # (mtime_ns, tamaño): si otro proceso escribe, se recarga. No cambia el
        # resultado, solo evita releer/deserializar la galería desde disco.
        self._cache: dict | None = None
        self._cache_key: tuple | None = None
        self._cache_lock = threading.Lock()
        # F17b: si no es None, lista de mutaciones diferidas (una transacción).
        self._defer: list | None = None

    # --- I/O de bajo nivel ---

    def _stat_key(self) -> tuple | None:
        """(mtime_ns, tamaño) del fichero, o None si no existe."""
        try:
            st = os.stat(self.path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _read_raw(self) -> dict:
        key = self._stat_key()
        with self._cache_lock:
            if self._cache is not None and self._cache_key == key:
                return self._cache
        data = _empty()
        if os.path.exists(self.path):
            try:
                with open(self.path, "rb") as fh:
                    data = pickle.load(fh)
            except Exception:
                data = _empty()
            if not isinstance(data, dict) or data.get("schema") != SCHEMA:
                data = _empty()
            else:
                # retrocompat V3->V4: rellenar `sources` (y listas paralelas) si faltan
                for p in data.get("persons", {}).values():
                    if isinstance(p, dict) and isinstance(p.get("encodings"), list):
                        _aligned_lists(p, len(p["encodings"]))
        with self._cache_lock:
            self._cache = data
            self._cache_key = self._stat_key()
        return data

    def _write(self, data: dict) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "wb") as fh:
            pickle.dump(data, fh)
        os.replace(tmp, self.path)
        with self._cache_lock:
            self._cache = data
            self._cache_key = self._stat_key()

    def _transaction(self, fn: Callable[[dict], None]) -> None:
        with FileLock(self.path + ".lock"):
            # F17b: NO se limpia la caché a ciegas. `_read_raw` valida por
            # (mtime_ns, tamaño): si este proceso es el último escritor, reutiliza
            # el diccionario en RAM (sin `pickle.load` de ~53 MB por operación);
            # si otro proceso escribió, la clave cambia y recarga. Bajo FileLock
            # nadie más muta durante la transacción, así que arrancar de la caché
            # válida es equivalente y mucho más barato.
            data = self._read_raw()
            fn(data)
            self._write(data)

    # --- consultas (solo lectura) ---

    def version(self) -> tuple:
        """Versión barata de la instantánea en RAM (clave disco + identidad).

        Dos llamadas devuelven lo mismo mientras la galería no cambie; cambia
        cuando se escribe/recarga el diccionario (mtime/tamaño o nueva copia).
        """
        data = self._read_raw()
        return (self._cache_key, id(data), len(data.get("persons", {})))

    def persons(self) -> list[str]:
        return list(self._read_raw()["persons"].keys())

    def person(self, cod: str) -> dict | None:
        return self._read_raw()["persons"].get(cod)

    def person_encodings(self, cod: str) -> np.ndarray | None:
        p = self.person(cod)
        if not p or not p.get("encodings"):
            return None
        return np.asarray(p["encodings"], dtype=np.float32)

    def person_sils(self, cod: str) -> list | None:
        """Descriptores de silueta por encoding (C3), alineados; None si no hay."""
        p = self.person(cod)
        if not p or not p.get("encodings"):
            return None
        _aligned_lists(p, len(p["encodings"]))
        return list(p["sil"])

    def count(self, cod: str) -> int:
        p = self.person(cod)
        return len(p["encodings"]) if p else 0

    # --- mutaciones ---

    # F17b: mutadores puros sobre el diccionario, reutilizables por la vía
    # directa (una transacción) y por la diferida (una transacción por lote).
    def _mut_add(self, data: dict, cod, encodings, qualities, poses, srcs, sils) -> None:
        p = data["persons"].setdefault(cod, _new_person())
        now = time.time()
        for e, q, po, s, si in zip(encodings, qualities, poses, srcs, sils):
            p["encodings"].append(np.asarray(e, dtype=np.float32))
            p["quality"].append(float(q))
            p["poses"].append(po)
            p["added_at"].append(now)
            p["sources"].append(s)
            p["sil"].append(None if si is None else np.asarray(si, dtype=np.float32))
        self._prune(p, self.max_per_person)

    def _mut_appearance(self, data: dict, cod, desc, ts, src) -> None:
        p = data["persons"].setdefault(cod, _new_person())
        if p.get("appearance") is None:
            p["appearance"] = {"desc": [], "ts": [], "src": []}
        p["appearance"]["desc"].append(np.asarray(desc, dtype=np.float32))
        p["appearance"]["ts"].append(float(ts if ts is not None else time.time()))
        p["appearance"]["src"].append(src)

    def _mut_attributes(self, data: dict, cod, attrs, ts, src) -> None:
        p = data["persons"].setdefault(cod, _new_person())
        if p.get("attributes") is None:
            p["attributes"] = {"values": [], "ts": [], "src": []}
        p["attributes"]["values"].append(dict(attrs))
        p["attributes"]["ts"].append(float(ts if ts is not None else time.time()))
        p["attributes"]["src"].append(src)

    def _schedule(self, fn: Callable[[dict], None]) -> bool:
        """Encola la mutación si hay un lote diferido; True si quedó encolada."""
        if self._defer is not None:
            self._defer.append(fn)
            return True
        return False

    def begin_defer(self) -> None:
        """Abre un lote: las mutaciones se aplican en UNA transacción al cerrar."""
        self._defer = []

    def flush_defer(self) -> int:
        """Aplica todas las mutaciones diferidas en una sola transacción."""
        buf = self._defer or []
        self._defer = None
        if not buf:
            return 0
        def _apply(data: dict) -> None:
            for f in buf:
                f(data)
        self._transaction(_apply)
        return len(buf)

    @staticmethod
    def _prune(p: dict, max_per_person: int) -> None:
        # F1.4 (refinamiento autoaprendizaje): con volumen suficiente, descartar
        # ANTES outliers estructurales — encodings cuya similitud media con el
        # resto es < OUTLIER_COSINE. Son típicamente impostores añadidos por
        # contaminación histórica (perfiles mezclados); los genuinos (coseno
        # interno >= 0.32) no se ven afectados. Nunca se vacía a la persona.
        n = len(p["encodings"])
        if n >= 8:
            encs = np.stack(p["encodings"])
            S = encs @ encs.T
            mean_sim = (S.sum(axis=1) - 1.0) / np.maximum(1, n - 1)
            keep = np.where(mean_sim >= OUTLIER_COSINE)[0]
            if 0 < len(keep) < n:
                for k in _FACE_KEYS:
                    p[k] = [p[k][i] for i in keep]
                if p.get("appearance"):
                    n_app = len(p["appearance"]["desc"])
                    if n_app:
                        keep_app = [i for i in keep if i < n_app]
                        for k in ("desc", "ts", "src"):
                            p["appearance"][k] = [p["appearance"][k][i] for i in keep_app]
                n = len(p["encodings"])

        # si sigue sobrando: conservar los más nítidos (comportamiento previo)
        if n > max_per_person:
            idx = sorted(range(n), key=lambda i: p["quality"][i], reverse=True)[:max_per_person]
            for k in _FACE_KEYS:
                p[k] = [p[k][i] for i in idx]
            if p.get("appearance"):
                # apariencia alineada por índice (mismo crop); puede tener menos filas
                n_app = len(p["appearance"]["desc"])
                if n_app:
                    keep = [i for i in idx if i < n_app]
                    for k in ("desc", "ts", "src"):
                        p["appearance"][k] = [p["appearance"][k][i] for i in keep]

    def add(self, cod: str, encodings: list[np.ndarray],
            qualities: list[float], poses: list[str],
            sources: Iterable[str | None] | None = None,
            sils: Iterable | None = None) -> None:
        """Añade encodings a la galería de `cod`.

        `sources`: proveniencia por encoding (foto_id / "enroll:<cod>" / None).
        `sils`: descriptor de silueta por encoding (C3), alineado por índice;
                None por defecto (los métodos que no aportan silueta no cambian).
        """
        srcs = list(sources) if sources is not None else [None] * len(encodings)
        if len(srcs) != len(encodings):
            srcs = (srcs + [None] * len(encodings))[:len(encodings)]
        if sils is None:
            sils = [None] * len(encodings)
        sils = list(sils)
        if len(sils) != len(encodings):
            sils = (sils + [None] * len(encodings))[:len(encodings)]

        def _fn(data: dict) -> None:
            self._mut_add(data, cod, encodings, qualities, poses, srcs, sils)
        if not self._schedule(_fn):
            self._transaction(_fn)

    def add_appearance(self, cod: str, desc: np.ndarray, ts: float | None = None,
                       src: str = "") -> None:
        """Añade un descriptor de torso/ropa a la persona (capa L1b)."""
        def _fn(data: dict) -> None:
            self._mut_appearance(data, cod, desc, ts, src)
        if not self._schedule(_fn):
            self._transaction(_fn)

    def person_appearance(self, cod: str) -> dict | None:
        """Devuelve la galería de apariencia de la persona ({desc, ts, src}) o None."""
        p = self.person(cod)
        if not p or not p.get("appearance"):
            return None
        return p["appearance"]

    def add_attributes(self, cod: str, attrs: dict, ts: float | None = None,
                       src: str = "") -> None:
        """Store structured visible attributes separately from embeddings."""
        def _fn(data: dict) -> None:
            self._mut_attributes(data, cod, attrs, ts, src)
        if not self._schedule(_fn):
            self._transaction(_fn)

    def person_attributes(self, cod: str) -> dict | None:
        p = self.person(cod)
        if not p or not p.get("attributes"):
            return None
        return p["attributes"]

    def remove(self, cod: str) -> None:
        def _fn(data: dict) -> None:
            data["persons"].pop(cod, None)
        self._transaction(_fn)

    def rename(self, cod: str, new_cod: str) -> None:
        def _fn(data: dict) -> None:
            if cod in data["persons"] and new_cod not in data["persons"]:
                data["persons"][new_cod] = data["persons"].pop(cod)
        self._transaction(_fn)

    def merge(self, a: str, b: str) -> None:
        """Mueve todas las caras de `b` a `a` y elimina `b` (juntar personas).

        P5: conserva la proveniencia (`sources`) de cada encoding al fusionar."""
        def _fn(data: dict) -> None:
            pa = data["persons"].setdefault(a, _new_person())
            pb = data["persons"].pop(b, None)
            if pb is not None:
                for k in _FACE_KEYS:
                    pa[k] = pa.get(k, []) + pb.get(k, [])
                if pb.get("appearance"):
                    if pa.get("appearance") is None:
                        pa["appearance"] = {"desc": [], "ts": [], "src": []}
                    for k in ("desc", "ts", "src"):
                        pa["appearance"][k] = pa["appearance"][k] + pb["appearance"][k]
                if pb.get("attributes"):
                    if pa.get("attributes") is None:
                        pa["attributes"] = {"values": [], "ts": [], "src": []}
                    for k in ("values", "ts", "src"):
                        pa["attributes"][k] = pa["attributes"][k] + pb["attributes"][k]
                self._prune(pa, self.max_per_person)
        self._transaction(_fn)

    # --- F6: reversibilidad (snapshot + journal + rollback) ---

    def snapshot(self) -> dict:
        """Copia profunda de TODO el diccionario (para backups pre-merge)."""
        with FileLock(self.path + ".lock"):
            return pickle.loads(pickle.dumps(self._read_raw()))

    def merge_undoable(self, a: str, b: str) -> dict:
        """Fusiona `b` en `a` (como merge()) y devuelve un journal de la operación.

        El journal contiene lo necesario para el rollback: persona fuente, persona
        destino, nº de encodings movidos y la copia exacta de la persona fuente.
        El llamador debe persistir el snapshot y el journal (F6).
        """
        with FileLock(self.path + ".lock"):
            data = self._read_raw()
            src_person = pickle.loads(pickle.dumps(data["persons"].get(b)))
            pa = data["persons"].setdefault(a, _new_person())
            pb = data["persons"].pop(b, None)
            if pb is not None:
                for k in _FACE_KEYS:
                    pa[k] = pa.get(k, []) + pb.get(k, [])
                if pb.get("appearance"):
                    if pa.get("appearance") is None:
                        pa["appearance"] = {"desc": [], "ts": [], "src": []}
                    for k in ("desc", "ts", "src"):
                        pa["appearance"][k] = pa["appearance"][k] + pb["appearance"][k]
                if pb.get("attributes"):
                    if pa.get("attributes") is None:
                        pa["attributes"] = {"values": [], "ts": [], "src": []}
                    for k in ("values", "ts", "src"):
                        pa["attributes"][k] = pa["attributes"][k] + pb["attributes"][k]
                self._prune(pa, self.max_per_person)
            self._write(data)
        moved = 0
        if src_person:
            moved = len(src_person.get("encodings", []))
        return {
            "op": "merge", "src": b, "dst": a,
            "encodings_moved": moved,
            "src_person": src_person,       # copia exacta de la persona fuente
            "ts": time.time(),
        }

    def restore_person(self, cod: str, person: dict | None) -> None:
        """Re-inyecta una persona completa (rollback de merge/limpiar)."""
        def _fn(data: dict) -> None:
            if person is None:
                data["persons"].pop(cod, None)
            else:
                data["persons"][cod] = pickle.loads(pickle.dumps(person))
        self._transaction(_fn)

    def save_snapshot_bytes(self, out_path: str) -> None:
        """Persiste el snapshot del diccionario a un fichero pickle (backup)."""
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "wb") as fh:
            pickle.dump(self.snapshot(), fh)

    def load_snapshot_bytes(self, path: str) -> dict:
        with open(path, "rb") as fh:
            return pickle.load(fh)

    def reembed_person(self, cod: str, encodings: list[np.ndarray],
                       qualities: list[float], poses: list[str],
                       sources: Iterable[str | None] | None = None,
                       sils: Iterable | None = None) -> None:
        """Sustituye los encodings de `cod` por los recalculados (backfill SR-before-embedding).

        Conserva `appearance` (capa L1b) tal cual; solo se reemplazan las listas
        de cara (encodings/quality/poses/added_at/sources) para que query y
        galería queden en el mismo dominio (embeddings SR para caras pequeñas).
        `sils`: descriptores de silueta por encoding (opcional; None = sin señal).
        """
        srcs = list(sources) if sources is not None else [None] * len(encodings)
        if len(srcs) != len(encodings):
            srcs = (srcs + [None] * len(encodings))[:len(encodings)]
        if sils is None:
            sils = [None] * len(encodings)
        sils = list(sils)
        if len(sils) != len(encodings):
            sils = (sils + [None] * len(encodings))[:len(encodings)]

        def _fn(data: dict) -> None:
            p = data["persons"].get(cod)
            if not p:
                return
            if not encodings:
                return
            now = time.time()
            p["encodings"] = [np.asarray(e, dtype=np.float32) for e in encodings]
            p["quality"] = [float(q) for q in qualities]
            p["poses"] = list(poses)
            p["added_at"] = [now] * len(encodings)
            p["sources"] = srcs
            p["sil"] = [None if s is None else np.asarray(s, dtype=np.float32) for s in sils]
            self._prune(p, self.max_per_person)
        self._transaction(_fn)

    def remove_closest(self, cod: str, embedding: np.ndarray, min_cosine: float = 0.5) -> int:
        """Elimina de `cod` el encoding más parecido a `embedding` (si supera min_cosine).
        Devuelve 1 si eliminó algo (legacy; los flujos nuevos usan move_by_source)."""
        removed = [0]

        def _fn(data: dict) -> None:
            p = data["persons"].get(cod)
            if not p or not p["encodings"]:
                return
            encs = np.asarray(p["encodings"], dtype=np.float32)
            sims = encs @ np.asarray(embedding, dtype=np.float32)
            idx = int(np.argmax(sims))
            if float(sims[idx]) >= min_cosine:
                for k in _FACE_KEYS:
                    p[k].pop(idx)
                removed[0] = 1

        self._transaction(_fn)
        return removed[0]

    # --- P3: separar por proveniencia (exacto) y por coseno (fallback legacy) ---

    def person_sources(self, cod: str) -> list[str | None] | None:
        """Lista de proveniencias de los encodings de `cod` (None si no existe)."""
        p = self.person(cod)
        if not p or not p.get("encodings"):
            return None
        _aligned_lists(p, len(p["encodings"]))
        return list(p["sources"])

    def move_by_source(self, src: str, dst: str, source_id: str) -> int:
        """Mueve de `src` a `dst` TODOS los encodings con proveniencia == source_id.

        P4: el corazón del "separar exacto": quita de la persona equivocada
        exactamente lo que aportó una foto concreta (identificador_unico) y lo
        lleva a la correcta, sin adivinar por coseno. Devuelve nº de encodings
        movidos (0 si la fuente no tiene esa proveniencia).
        """
        moved = [0]

        def _fn(data: dict) -> None:
            ps = data["persons"].get(src)
            if not ps or not ps.get("encodings"):
                return
            _aligned_lists(ps, len(ps["encodings"]))
            idx = [i for i, s in enumerate(ps["sources"]) if s == source_id]
            if not idx:
                return
            pd = data["persons"].setdefault(dst, _new_person())
            for k in _FACE_KEYS:
                pd[k].extend([ps[k][i] for i in idx])
            keep = sorted(set(range(len(ps["encodings"]))) - set(idx))
            for k in _FACE_KEYS:
                ps[k] = [ps[k][i] for i in keep]
            if ps.get("appearance"):
                # apariencia alineada por índice (mismo crop); solo si sobra índice
                n_app = len(ps["appearance"]["desc"])
                if n_app:
                    keep_app = [i for i in keep if i < n_app]
                    for k in ("desc", "ts", "src"):
                        ps["appearance"][k] = [ps["appearance"][k][i] for i in keep_app]
            self._prune(pd, self.max_per_person)
            moved[0] = len(idx)

        self._transaction(_fn)
        return moved[0]

    def move_matching(self, src: str, dst: str, query_embs: list[np.ndarray],
                      min_cosine: float = 0.45) -> int:
        """Mueve de `src` a `dst` los encodings con mejor coseno >= min_cosine a
        algún query. FALLBACK para encodings legacy (sources None) y para
        re-embebidos nuevos. Devuelve nº movidos.
        """
        moved = [0]

        def _fn(data: dict) -> None:
            ps = data["persons"].get(src)
            if not ps or not ps.get("encodings"):
                return
            encs = np.asarray(ps["encodings"], dtype=np.float32)
            Q = np.asarray(query_embs, dtype=np.float32)
            if Q.ndim == 1:
                Q = Q[None, :]
            sims = encs @ Q.T          # (n_enc, n_query)
            idx = [int(i) for i in np.where(sims.max(axis=1) >= min_cosine)[0]]
            if not idx:
                return
            pd = data["persons"].setdefault(dst, _new_person())
            for k in _FACE_KEYS:
                pd[k].extend([ps[k][i] for i in idx])
            keep = sorted(set(range(len(ps["encodings"]))) - set(idx))
            for k in _FACE_KEYS:
                ps[k] = [ps[k][i] for i in keep]
            if ps.get("appearance"):
                n_app = len(ps["appearance"]["desc"])
                if n_app:
                    keep_app = [i for i in keep if i < n_app]
                    for k in ("desc", "ts", "src"):
                        ps["appearance"][k] = [ps["appearance"][k][i] for i in keep_app]
            self._prune(pd, self.max_per_person)
            moved[0] = len(idx)

        self._transaction(_fn)
        return moved[0]
