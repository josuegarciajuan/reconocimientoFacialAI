"""Salud de galerías: coherencia, outliers y división de identidades (2026-12-04).

Medido en producción: una galería contaminada (una cara de cada persona) actúa
como IMÁN. Con el término `max` del scoring, cualquier cara nueva hace match
contra ella y el error se retroalimenta. Personas 7 de la ronda 3: 21 fotos
ajenas con scores 0,52-0,79.

Este módulo mide la coherencia interna de cada galería y detecta:
  - galerías sospechosas (coherencia < umbral) -> cuarentena de scoring;
  - encodings OUTLIER (no se parecen a la mediana de su propia galería);
  - grupos internos separados -> división en dos identidades.

No escribe nada por sí mismo: devuelve planes para que los aplique la
herramienta de auditoría (con snapshot) o la consolidación.
"""
from __future__ import annotations

import threading

import numpy as np

# Caché por almacén y versión: la pureza/coherencia se recalculan solo cuando
# cambia la galería (FaceStore.version()). Evita el O(P²) por cada cara.
_CACHE_LOCK = threading.Lock()
_CACHE: dict = {}


def _ficha_key(store, cod: str) -> tuple | None:
    """Clave de contenido: la ficha Y la versión del almacén.

    La pureza compara esa ficha contra TODAS las demás: si cambia cualquier
    otra, el resultado puede cambiar. Por eso la clave incluye la versión del
    almacén (barata: stat + diccionario en RAM), no solo la ficha.
    """
    try:
        p = store.person(cod) or {}
        enc = p.get("encodings") or []
        ver = store.version() if callable(getattr(store, "version", None)) else None
        return (ver, str(cod), _matriz_key(enc))
    except Exception:  # noqa: BLE001
        return None


def _cache_get(store, key):
    if not callable(getattr(store, "person", None)):
        return None, None
    # V4.12: la salud se cachea por FICHA; antes cualquier escritura en
    # cualquier persona invalidaba todas las purezas (ver `gallery_matrix`).
    cod = key[1] if isinstance(key, tuple) and len(key) > 1 else None
    version = _ficha_key(store, cod) if cod is not None else None
    if version is None:
        return None, None
    sid = id(store)
    full_key = (key, version)
    with _CACHE_LOCK:
        ent = _CACHE.get(sid)
        if ent is None:
            ent = ({}, 0)
            _CACHE[sid] = ent
        cache = ent[0]
        if full_key in cache:
            return True, cache[full_key]
        if len(cache) > 8192:
            cache.clear()
    return False, (sid, full_key)


def _cache_put(holder, key, value) -> None:
    if not holder:
        return
    try:
        sid, full_key = holder
    except (TypeError, ValueError):
        return
    with _CACHE_LOCK:
        ent = _CACHE.get(sid)
        if ent is not None:
            cache = ent[0]
            cache[full_key] = value


def _unit(v) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


# V4.12: matriz normalizada por CONTENIDO de la ficha. Antes `purity()` se
# cacheaba por `store.version()` (mtime del fichero): CUALQUIER escritura de
# cualquier persona invalidaba todas las purezas y cada cara nueva recorría
# P galerías y apilaba P matrices (numpy) en el hilo de decisión. Medido el
# 30-dic: `inference-2` pasaba segundos en `coherence`/`purity` con el hilo de
# captura esperando. Ahora la matriz solo se rehace si ESA galería cambió.
_MATRIZ_LOCK = threading.Lock()
_MATRIZ: dict = {}
_MATRIZ_MAX = 4096


def _matriz_key(enc) -> tuple:
    """Identidad barata de los encodings de UNA ficha (objetos en RAM)."""
    try:
        return (len(enc), tuple(id(e) for e in enc))
    except Exception:  # noqa: BLE001
        return (id(enc),)


def gallery_matrix(store, cod: str) -> np.ndarray | None:
    p = store.person(cod) or {}
    enc = p.get("encodings") or []
    if not enc:
        return None
    key = (id(store), str(cod), _matriz_key(enc))
    with _MATRIZ_LOCK:
        E = _MATRIZ.get(key)
    if E is not None:
        return E
    E = np.stack([_unit(e) for e in enc])
    with _MATRIZ_LOCK:
        if len(_MATRIZ) >= _MATRIZ_MAX:
            # Poda simple: se vacía (bajo mutación masiva no amortiza más).
            _MATRIZ.clear()
        _MATRIZ[key] = E
    return E


def coherence(store, cod: str) -> float:
    """Coherencia interna: mediana de los cosenos entre pares de la galería.

    Una galería limpia de la misma persona en poses distintas ronda 0,40-0,55
    (medido); una contaminada con una cara de cada persona baja de 0,10.
    Devuelve 1.0 para 0/1 encodings (no hay evidencia de incoherencia).
    Cacheado por versión del almacén.
    """
    hit, val = _cache_get(store, ("coh", cod))
    if hit is True:
        return float(val)
    E = gallery_matrix(store, cod)
    if E is None or len(E) < 2:
        res = 1.0
    else:
        S = E @ E.T
        iu = np.triu_indices(len(E), 1)
        res = float(np.median(S[iu]))
    if hit is False:
        _cache_put(val, ("coh", cod), res)
    return res


def outliers(store, cod: str, min_cos: float = 0.15) -> list[int]:
    """Índices de encodings que no se parecen a la mediana del resto.

    Para cada encoding se calcula su coseno con el centroide del resto
    (leave-one-out); si queda por debajo de `min_cos` es un outlier probable.
    """
    E = gallery_matrix(store, cod)
    if E is None or len(E) < 4:
        return []
    out = []
    for i in range(len(E)):
        rest = np.delete(E, i, axis=0)
        c = rest.mean(axis=0)
        n = float(np.linalg.norm(c))
        if n <= 1e-12:
            continue
        if float(E[i] @ (c / n)) < min_cos:
            out.append(i)
    return out


def split_plan(store, cod: str, cos: float = 0.45,
               min_group: int = 3) -> list[list[int]] | None:
    """Divide la galería en 2 grupos si hay dos bloques claramente separados.

    Devuelve [[índices_grupo_A], [índices_grupo_B]] o None. Usa el par de
    encodings más lejanos como semillas y asigna por coseno (enlace al
    centroide). Exige `min_group` en ambos lados para no trocear una persona
    con dos poses legítimamente distintas.
    """
    E = gallery_matrix(store, cod)
    if E is None or len(E) < 2 * min_group:
        return None
    S = E @ E.T
    i, j = np.unravel_index(int(np.argmin(S)), S.shape)
    if i == j:
        return None
    a, b = _unit(E[i]), _unit(E[j])
    ga, gb = [], []
    for k in range(len(E)):
        ca = float(E[k] @ a)
        cb = float(E[k] @ b)
        if ca >= cb:
            ga.append(k)
        else:
            gb.append(k)
    if len(ga) < min_group or len(gb) < min_group:
        return None
    # separación: los dos subgrupos no deben ser compatibles entre sí
    ca = _unit(np.stack([E[k] for k in ga]).mean(axis=0))
    cb = _unit(np.stack([E[k] for k in gb]).mean(axis=0))
    if float(ca @ cb) >= cos:
        return None
    return [ga, gb]


def report(store, cods=None, min_coh: float = 0.30) -> list[dict]:
    """Informe por persona (para auditoría / panel)."""
    out = []
    for cod in (cods if cods is not None else store.persons()):
        E = gallery_matrix(store, cod)
        if E is None:
            continue
        out.append({
            "cod": cod,
            "n": int(len(E)),
            "coherence": round(coherence(store, cod), 3),
            "suspect": coherence(store, cod) < float(min_coh),
            "outliers": outliers(store, cod),
            "split": split_plan(store, cod),
        })
    return out


def _p5_internal(E: np.ndarray) -> float:
    """Percentil 5 de los cosenos internos (pares distintos) de una galería."""
    if E is None or len(E) < 2:
        return 1.0
    S = E @ E.T
    iu = np.triu_indices(len(E), 1)
    return float(np.percentile(S[iu], 5))


def purity(store, cod: str) -> dict:
    """Pureza de una ficha: ¿se parece más a otra ficha que a sí misma?

    Devuelve `{"p5", "nearest", "nearest_cos", "suspect"}`. Una ficha con
    encodings de otra persona baja su p5 interno y su `nearest_cos` (con el
    centroide de otra ficha) puede superarlo: señal de contaminación.
    Cacheado por versión del almacén (el cálculo recorre toda la galería).
    """
    hit, val = _cache_get(store, ("pur", cod))
    if hit is True:
        return dict(val)
    res = _purity_raw(store, cod)
    if hit is False:
        _cache_put(val, ("pur", cod), dict(res))
    return res


# V4.12: centroides de TODAS las fichas cacheados por versión del almacén.
# Antes `_purity_raw` recorría todas las personas y reconstruía la matriz
# normalizada de cada una (con `store.person` -> stat por ficha) en cada
# llamada: coste O(P) stat + O(P·n) numpy dentro del hilo de decisión.
_CENT_LOCK = threading.Lock()
_CENT: dict = {}


def _centroides(store) -> dict:
    """``{cod: centroide unitario}`` de todas las galerías (cacheado)."""
    try:
        ver = store.version() if callable(getattr(store, "version", None)) else None
    except Exception:  # noqa: BLE001
        ver = None
    sid = id(store)
    with _CENT_LOCK:
        ent = _CENT.get(sid)
        if ent is not None and ent[0] == ver:
            return ent[1]
    out: dict = {}
    try:
        persons = list(store.persons())
    except Exception:  # noqa: BLE001
        persons = []
    for other in persons:
        try:
            O = gallery_matrix(store, other)
            if O is None or len(O) == 0:
                continue
            out[str(other)] = _unit(O.mean(axis=0))
        except Exception:  # noqa: BLE001
            continue
    with _CENT_LOCK:
        _CENT[sid] = (ver, out)
    return out


def _purity_raw(store, cod: str) -> dict:
    E = gallery_matrix(store, cod)
    p5 = _p5_internal(E)
    nearest, nearest_cos = None, -1.0
    own = None
    if E is not None and len(E):
        own = _unit(E.mean(axis=0))
    if own is not None:
        for other, c in _centroides(store).items():
            if other == cod:
                continue
            try:
                cos = float(own @ c)
            except Exception:  # noqa: BLE001
                continue
            if cos > nearest_cos:
                nearest, nearest_cos = other, cos
    suspect = bool(E is not None and len(E) >= 2 and nearest is not None
                   and p5 < nearest_cos)
    return {"p5": round(p5, 3), "nearest": nearest,
            "nearest_cos": round(nearest_cos, 3) if nearest else None,
            "suspect": suspect}


def purity_report(store, cfg=None, cods=None) -> list[dict]:
    """Lista de fichas sospechosas (solo lectura)."""
    threshold = float(getattr(cfg, "purity_p5", 0.20)) if cfg is not None else 0.20
    out = []
    for cod in (cods if cods is not None else store.persons()):
        p = purity(store, cod)
        if p["suspect"] and p["p5"] < threshold:
            out.append({"cod": cod, **p})
    return out


def purity_suspect(store, cod: str, threshold: float = 0.20) -> bool:
    """¿La ficha está en cuarentena por pureza? (barato, best-effort)."""
    try:
        p = purity(store, cod)
    except Exception:  # noqa: BLE001 — la salud nunca rompe la decisión
        return False
    return bool(p["suspect"] and p["p5"] < float(threshold))
