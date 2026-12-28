"""Matching por mejor coincidencia coseno (multi-plantilla) + capa L1a.

F2+: expone (score, confidence) por capa, matching pose-consciente (comparar
solo contra encodings de clase de pose comparable) y candidatos top-1/top-2
más la banda "podría-ser-la-misma" para la cascada de fusión (F3).
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

import numpy as np

# Índice de galería cacheado por versión del almacén: evita un os.stat + un
# np.asarray(lista) por persona y por consulta (coste dominante en _score).
_GAL_LOCK = threading.Lock()
_GAL_CACHE: dict = {}


def _gallery_build(store):
    out = []
    for cod in store.persons():
        p = store.person(cod)
        if not p or not p.get("encodings"):
            continue
        encs = np.asarray(p["encodings"], dtype=np.float32)
        quals = np.asarray(p.get("quality") or [0.0] * len(encs),
                           dtype=np.float32)
        poses = p.get("poses") or [None] * len(encs)
        out.append((cod, encs, quals, poses))
    return out


def gallery_entries(store):
    fn = getattr(store, "version", None)
    try:
        ver = fn() if callable(fn) else None
    except Exception:  # noqa: BLE001
        ver = None
    if ver is None:
        return _gallery_build(store)
    key = (id(store), ver)
    with _GAL_LOCK:
        ent = _GAL_CACHE.get(key)
        if ent is not None:
            return ent
    ent = _gallery_build(store)
    with _GAL_LOCK:
        if len(_GAL_CACHE) > 16:
            _GAL_CACHE.clear()
        _GAL_CACHE[key] = ent
    return ent

from .config import Config
from .store import FaceStore
from .zones import pose_compatible, pose_confidence


@dataclass
class LayerScore:
    """Puntuación de una capa de la cascada: (score, confidence, available)."""
    score: float = 0.0
    confidence: float = 0.0
    available: bool = True
    reason: str = ""


@dataclass
class MatchResult:
    verdict: str                        # "match" | "uncertain" | "review" | "new"
    person: str | None = None
    best_score: float = 0.0
    second_score: float = 0.0
    scores: dict = field(default_factory=dict)
    confidence: float = 0.0             # confianza agregada de la capa cara (L1a)
    layer_scores: dict = field(default_factory=dict)   # nombre capa -> LayerScore
    candidates: list = field(default_factory=list)     # top-1, top-2 + banda


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    """Similitud coseno entre embeddings ya L2-normalizados (producto escalar)."""
    return float(np.dot(a, b))


def best_cosine(query: np.ndarray, gallery: np.ndarray) -> float:
    """Mejor similitud del query contra toda la galería (matriz NxD)."""
    if gallery is None or len(gallery) == 0:
        return 0.0
    return float(np.max(gallery @ query))


def scores_per_person(query: np.ndarray, store: FaceStore) -> dict[str, float]:
    return {cod: best_cosine(query, store.person_encodings(cod)) for cod in store.persons()}


def scores_per_person_pose_aware(query: np.ndarray, store: FaceStore,
                                 cfg: Config, pose: str | None) -> dict[str, float]:
    """Similitudes por persona con matching pose-consciente y FALLBACK global.

    Con pose conocida, se compara SOLO contra encodings de pose comparable
    (discriminación perfil/frontal). Si una persona NO tiene NI UN encoding
    comparable, se cae al coseno GLOBAL (`best_cosine`): la galería nunca
    queda invisible en el ranking. Antes devolvía 0.0 y ocultaba a la persona
    correcta cuando la pose del query era nueva para ella (fragmentación de
    identidades, fix 2026-08-21).
    """
    out: dict[str, float] = {}
    for cod in store.persons():
        p = store.person(cod)
        if not p or not p.get("encodings"):
            continue
        encs = np.asarray(p["encodings"], dtype=np.float32)
        poses = p.get("poses") or [None] * len(encs)
        mask = np.asarray([pose_compatible(pose, po) for po in poses], dtype=bool)
        if mask.any():
            out[cod] = float(np.max(encs[mask] @ query))
        else:
            out[cod] = best_cosine(query, encs)   # fallback: no ocultar la galería
    return out


def centroid_cosine(query: np.ndarray, gallery: np.ndarray,
                    qualities: np.ndarray | None = None) -> float:
    """Similitud coseno del query contra el CENTROIDE L2-normalizado de la galería.

    El centroide es la media de las filas (embeddings ya L2-normalizados),
    ponderada por `qualities` cuando se da y su suma es > 0; después se
    L2-normaliza. Puntuar contra el centroide reduce la varianza frente al
    `max` (una plantilla atípica aislada no arrastra el score) y, medido sobre
    datos reales de videovigilancia, separa mejor genuino/impostor.

    Args:
        query: embedding del query, ya L2-normalizado.
        gallery: matriz (n, d) de embeddings L2-normalizados; un único
            embedding (d,) se trata como n=1.
        qualities: pesos opcionales (n,) alineados por fila con `gallery`.
            Si es None, su suma no es > 0 o su longitud no coincide con el
            número de filas, se usa la media uniforme (degradación segura:
            nunca lanza excepción por pesos malformados).

    Returns:
        `dot(query, centroide)`; 0.0 si la galería está vacía o el centroide
        es degenerado (norma ~0, p. ej. vectores opuestos).
    """
    if gallery is None:
        return 0.0
    g = np.asarray(gallery, dtype=np.float32)
    if g.ndim == 1:
        g = g[None, :]
    n = int(g.shape[0])
    if n == 0:
        return 0.0

    weights = None
    if qualities is not None:
        q = np.asarray(qualities, dtype=np.float32).reshape(-1)
        q = np.clip(q, 0.0, None)                    # calidades negativas -> 0
        if q.shape[0] == n and float(q.sum()) > 0.0:
            weights = q / float(q.sum())
    if weights is None:
        centroid = g.mean(axis=0)
    else:
        centroid = (g * weights[:, None]).sum(axis=0)

    norm = float(np.linalg.norm(centroid))
    if norm <= 1e-12:
        return 0.0
    centroid = centroid / norm
    return float(np.dot(np.asarray(query, dtype=np.float32), centroid))


def scores_per_person_centroid(query: np.ndarray, store: FaceStore,
                               cfg: Config, pose: str | None = None) -> dict[str, float]:
    """Similitudes por persona contra el CENTROIDE de cada galería.

    Igual que `scores_per_person_pose_aware` pero agregando las plantillas en
    un centroide (media ponderada por calidad, `centroid_cosine`) en vez de
    tomar el máximo. Con `pose` y `zones_enabled` se filtra a poses
    compatibles; si la persona NO tiene ninguna pose comparable se cae al
    centroide GLOBAL (mismo fallback anti-fragmentación: la galería nunca
    queda invisible en el ranking).
    """
    out: dict[str, float] = {}
    for cod, encs, quals, poses in gallery_entries(store):
        if cfg.zones_enabled and pose is not None:
            mask = np.asarray([pose_compatible(pose, po) for po in poses],
                              dtype=bool)
            if mask.any():
                out[cod] = centroid_cosine(query, encs[mask], quals[mask])
            else:
                out[cod] = centroid_cosine(query, encs, quals)  # fallback global
        else:
            out[cod] = centroid_cosine(query, encs, quals)
    return out


def face_scores_per_person(query: np.ndarray, store: FaceStore, cfg: Config,
                           pose: str | None = None) -> dict[str, float]:
    """Dispatcher del scoring por persona según `cfg.face_score_mode`.

    - "max" (default, retrocompatible): mejor coseno de la galería, pose
      consciente si `zones_enabled` y hay pose; si no, coseno global. Es
      exactamente el comportamiento histórico.
    - "centroid": coseno contra el centroide de la galería
      (`scores_per_person_centroid`).
    - "blend": `w*centroid + (1-w)*max`, con `w = cfg.face_centroid_w`.

    Cualquier valor de modo no reconocido degrada a "max" (nunca rompe). Es la
    función que deben usar el clasificador y la admisión para respetar el modo.
    """
    mode = str(getattr(cfg, "face_score_mode", "max") or "max").strip().lower()
    pose_aware = bool(getattr(cfg, "zones_enabled", False)) and pose is not None
    if mode == "centroid":
        return scores_per_person_centroid(query, store, cfg, pose)
    if mode == "blend":
        w = float(getattr(cfg, "face_centroid_w", 0.7))
        w = min(max(w, 0.0), 1.0)
        cent = scores_per_person_centroid(query, store, cfg, pose)
        maxs = (scores_per_person_pose_aware(query, store, cfg, pose)
                if pose_aware else scores_per_person(query, store))
        keys = set(cent) | set(maxs)
        return {cod: float(w * cent.get(cod, 0.0) + (1.0 - w) * maxs.get(cod, 0.0))
                for cod in keys}
    # "max" (default) o modo desconocido: comportamiento histórico
    if pose_aware:
        return scores_per_person_pose_aware(query, store, cfg, pose)
    return scores_per_person(query, store)


def face_confidence(s1: float, s2: float, sharpness: float, cfg: Config) -> float:
    """Confianza de instancia de la capa cara (F2+).

    Combina nitidez normalizada + margen top1-top2 + nivel absoluto del coseno.
    Sub-pesos configurables (c_w_sharp / c_w_margin / c_w_level).
    """
    sharp_n = float(np.clip(sharpness / 100.0, 0.0, 1.0)) if sharpness > 0 else 0.0
    margin_n = float(np.clip((s1 - s2) / 0.10, 0.0, 1.0))
    level_n = float(np.clip((s1 - 0.20) / 0.30, 0.0, 1.0))
    c = cfg.c_w_sharp * sharp_n + cfg.c_w_margin * margin_n + cfg.c_w_level * level_n
    return float(np.clip(c, 0.0, 1.0))


def decide(scores: dict[str, float], cfg: Config, sharpness: float = 0.0,
           pose: str | None = None, store: FaceStore | None = None) -> MatchResult:
    """Decisión ganador/segundo de la capa L1a (cara) con (score, confidence).

    Si `pose` y `store` se dan, usa el ranking pose-consciente.
    """
    if not scores:
        return MatchResult(verdict="new", scores={}, confidence=0.0)
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    (p1, s1) = ranked[0]
    (p2, s2) = ranked[1] if len(ranked) > 1 else (None, 0.0)
    conf = face_confidence(s1, s2, sharpness, cfg)
    if s1 >= cfg.secure_threshold:
        return MatchResult("match", p1, s1, s2, dict(scores), confidence=conf)
    if s1 >= cfg.match_threshold and (s1 - s2) >= cfg.margin:
        return MatchResult("match", p1, s1, s2, dict(scores), confidence=conf)
    if s1 >= cfg.match_threshold:
        return MatchResult("uncertain", p1, s1, s2, dict(scores), confidence=conf)
    return MatchResult("new", None, s1, s2, dict(scores), confidence=conf)


def match_group(query_embeddings: list[np.ndarray], store: FaceStore, cfg: Config,
                sharpness: float = 0.0, pose: str | None = None) -> MatchResult:
    """Agrega un grupo de caras (misma persona en la escena): la similitud por persona
    es el MAXIMO de la mejor coincidencia de cada cara del grupo.

    Se usa max (no media) para que una sola cara frontal y nítida del grupo no quede
    diluida por caras en pose/perfil de la misma batería; alineado con la decisión
    multi-plantilla que ya usa `best_cosine` (max)."""
    if not query_embeddings:
        return MatchResult(verdict="new", scores={}, confidence=0.0)
    agg: dict[str, list[float]] = {}
    for q in query_embeddings:
        if pose is not None and store is not None:
            sp = scores_per_person_pose_aware(q, store, cfg, pose)
        else:
            sp = scores_per_person(q, store)
        for cod, s in sp.items():
            agg.setdefault(cod, []).append(s)
    scores = {cod: float(np.max(v)) for cod, v in agg.items()}
    return decide(scores, cfg, sharpness=sharpness, pose=pose, store=store)


def select_candidates(scores: dict[str, float], cfg: Config) -> list[str]:
    """Candidatos de la cascada: top-1 y top-2 SIEMPRE + cualquiera dentro de
    la banda "podría-ser-la-misma" (score >= top1 - escalate_band)."""
    if not scores:
        return []
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    top1 = ranked[0][1]
    cands = [c for c, s in ranked if s >= top1 - cfg.escalate_band]
    if len(ranked) >= 2 and ranked[1][0] not in cands:
        cands.append(ranked[1][0])
    return cands


def top_scores(scores: dict[str, float], n: int = 5) -> list[dict]:
    """Top-N (persona, score) ordenado para auditoría (A1): nunca scores crudos."""
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    return [{"person": cod, "score": round(float(s), 4)} for cod, s in ranked[:n]]


def best_cosine_topk(query: np.ndarray, gallery: np.ndarray,
                     qualities: np.ndarray | None = None, k: int = 3,
                     min_quality: float = 0.0) -> float:
    """Media de los k mejores cosenos (anti-imán).

    El `max` deja que UN encoding ajeno contamine la decisión: una galería que
    contiene una cara de cada persona hace match con todas. La media top-k
    exige que varias plantillas coincidan (2026-12-04).
    """
    if gallery is None or len(gallery) == 0:
        return 0.0
    sims = np.asarray(gallery @ np.asarray(query, dtype=np.float32))
    if qualities is not None and min_quality > 0:
        sims = sims[np.asarray(qualities) >= min_quality]
    if sims.size == 0:
        return 0.0
    sims = np.sort(sims)[::-1][:max(1, int(k))]
    return float(np.mean(sims))


def scores_per_person_topk(query: np.ndarray, store: FaceStore,
                           k: int = 3) -> dict[str, float]:
    """Similitud por persona con la media top-k (en vez del máximo)."""
    out: dict[str, float] = {}
    for cod, g, _quals, _poses in gallery_entries(store):
        out[cod] = best_cosine_topk(query, g, k=k)
    return out


def person_centroid(store: FaceStore, cod: str,
                    pose: str | None = None) -> np.ndarray | None:
    """Centroide L2-normalizado de la galería de `cod` (None si no hay encodings).

    Con `pose`, se restringe a poses comparables; si la persona no tiene NINGUNA
    comparable se usa el centroide global (mismo fallback anti-fragmentación que
    el matcher pose-consciente).
    """
    p = store.person(cod)
    if not p or not p.get("encodings"):
        return None
    encs = np.asarray(p["encodings"], dtype=np.float32)
    if pose is not None:
        poses = p.get("poses") or [None] * len(encs)
        mask = np.asarray([pose_compatible(pose, po) for po in poses], dtype=bool)
        if mask.any():
            encs = encs[mask]
    c = encs.mean(axis=0)
    n = float(np.linalg.norm(c))
    if n <= 1e-12:
        return None
    return c / n


def same_individual(store: FaceStore, cod_a: str, cod_b: str,
                    cos: float = 0.50) -> bool:
    """¿Dos identidades de la galería son el mismo individuo (duplicado)?

    Se compara el CENTROIDE de sus galerías (media L2-normalizada), no el mejor
    par: el `max` se deja engañar por un único encoding contaminado. Medido en
    producción, el coseno de centroide entre personas DISTINTAS es máx ~0.33 y
    entre copias del mismo individuo mediana ~0.35-0.74.
    """
    ca = person_centroid(store, cod_a)
    cb = person_centroid(store, cod_b)
    if ca is None or cb is None:
        return False
    return float(np.dot(ca, cb)) >= float(cos)


def dup_groups(store: FaceStore, cos: float = 0.50,
               max_persons: int | None = None) -> list[list[str]]:
    """Grupos de identidades que son el mismo individuo (complete-linkage).

    Enlace COMPLETO (todos los pares del grupo cumplen >= `cos`) para no
    arrastrar personas distintas por transitividad: con enlace simple un par
    puente funde dos individuos (el cruce real medido fue 0.43). Devuelve solo
    grupos de tamaño >= 2, ordenados por tamaño descendente.
    """
    cods = list(store.persons())
    if max_persons is not None:
        cods = cods[:int(max_persons)]
    cents = {}
    for c in cods:
        v = person_centroid(store, c)
        if v is not None:
            cents[c] = v
    keys = list(cents)
    n = len(keys)
    if n < 2:
        return []
    mat = np.stack([cents[k] for k in keys]) @ np.stack([cents[k] for k in keys]).T
    seen: set[int] = set()
    groups: list[list[str]] = []
    for i in range(n):
        if i in seen:
            continue
        # candidatos compatibles con i (>= cos)
        cand = [j for j in range(n) if j != i and mat[i, j] >= cos and j not in seen]
        if not cand:
            seen.add(i)
            continue
        g = [i]
        for j in cand:
            if all(mat[j, k] >= cos for k in g):   # enlace completo
                g.append(j)
        if len(g) >= 2:
            for j in g:
                seen.add(j)
            groups.append([keys[j] for j in g])
        else:
            seen.add(i)
    groups.sort(key=len, reverse=True)
    return groups


def canonical_member(store: FaceStore, group: list[str]) -> str | None:
    """Miembro canónico de un grupo de duplicados: más encodings; luego el más
    antiguo (menor `added_at`); luego orden estable por código."""
    def key(cod: str):
        p = store.person(cod) or {}
        encs = p.get("encodings") or []
        added = p.get("added_at") or []
        first = min((float(t) for t in added), default=0.0)
        return (-len(encs), first, cod)
    return min(group, key=key) if group else None


def exact_band_persons(embs: list[np.ndarray], store: FaceStore,
                       cos: float = 0.999) -> tuple[list[str], float]:
    """Personas con un encoding idéntico/casi idéntico a ALGÚN embedding del query.

    C5: un rostro exactamente igual al ya enrolado NO puede crear una identidad
    nueva. Devuelve (personas_en_banda_exacta, mejor_coseno). Si hay UN solo
    candidato -> match directo autónomo; si hay varios (contaminación cruzada)
    -> conflicto: el llamador crea perfil nuevo + revisión (nunca auto-fusión).
    """
    hits: dict[str, float] = {}
    for q in embs:
        qq = np.asarray(q, dtype=np.float32)
        for cod in store.persons():
            g = store.person_encodings(cod)
            if g is None or len(g) == 0:
                continue
            s = float(np.max(g @ qq))
            if s >= cos:
                hits[cod] = max(hits.get(cod, 0.0), s)
    ranked = sorted(hits.items(), key=lambda kv: kv[1], reverse=True)
    return [c for c, _ in ranked], (ranked[0][1] if ranked else 0.0)


# ---------------------------------------------------------------------------
# Fase 4 (M2/M4/M8): score ROBUSTO top-k por persona (media de los k mejores
# cosenos con la galería) y puntuaciones por persona para la fusión.
# El `max` (usado para el suelo seguro) se deja engañar por un solo encoding
# contaminado o por una pose aislada; la media top-k es más estable.
# ---------------------------------------------------------------------------

def best_cosine_robust(query: np.ndarray, gallery: np.ndarray,
                       qualities: np.ndarray | None = None,
                       k: int = 5, min_quality: float = 0.0) -> float:
    """Media de los top-k mejores cosenos query↔galería.

    M8: si `qualities` se da, se descartan previamente los encodings por debajo
    de `min_quality` (peso por calidad: solo caras nítidas comparan).
    Devuelve 0.0 si no quedan encodings válidos.
    """
    if gallery is None or len(gallery) == 0:
        return 0.0
    sims = np.asarray(gallery @ np.asarray(query, dtype=np.float32))
    if qualities is not None and min_quality > 0:
        sims = sims[np.asarray(qualities) >= min_quality]
    if sims.size == 0:
        return 0.0
    sims = np.sort(sims)[::-1][:max(1, int(k))]
    return float(np.mean(sims))


def robust_scores_per_person(embs: list[np.ndarray], store: FaceStore,
                             k: int = 5, min_quality: float = 0.0,
                             pose: str | None = None) -> dict[str, float]:
    """Score robusto top-k por persona, agregado sobre las caras del query.

    Fase 4: score(persona) = media sobre los queries del mejor robust top-k.
    Si `pose` se da y la persona NO tiene ningún encoding de pose comparable,
    se usa el top-k global (fallback, igual que el matcher pose-aware).
    """
    from .zones import pose_compatible
    out: dict[str, float] = {}
    for cod in store.persons():
        p = store.person(cod)
        if not p or not p.get("encodings"):
            continue
        encs = np.asarray(p["encodings"], dtype=np.float32)
        quals = np.asarray(p.get("quality") or [0.0] * len(encs))
        poses = p.get("poses") or [None] * len(encs)
        if pose is not None:
            mask = np.asarray([pose_compatible(pose, po) for po in poses], dtype=bool)
            if mask.any():
                encs, quals = encs[mask], quals[mask]
        vals = []
        for q in embs:
            vals.append(best_cosine_robust(q, encs, quals, k=k, min_quality=min_quality))
        out[cod] = float(np.mean(vals)) if vals else 0.0
    return out
