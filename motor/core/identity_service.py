"""Servicio de identidad autónoma (2026-12-02).

El pipeline de stream debe **clasificar solo**: ninguna cara debe terminar en
una bandeja manual. Este módulo decide, para cada cara detectada, entre cinco
acciones:

- `match`       : se asigna a una identidad existente (evidencia suficiente).
- `provisional` : se crea una identidad NUEVA con código propio y se publica.
- `reinforce`   : observación compatible con la provisional abierta en la
                  misma sesión; refuerza esa identidad (mismo código).
- `defer`       : aún no hay evidencia suficiente; se acumula en la sesión.
- `discard`     : cara no utilizable (pequeña, borrosa o con baja confianza).

Principios de diseño:

1. **Preferir duplicado a mezcla.** Ante duda entre asignar a una identidad
   existente o crear una nueva, se devuelve `provisional`/`defer`. Equivocarse
   creando una identidad de más se corrige con la consolidación automática;
   mezclar dos personas distintas es mucho más caro de deshacer.
2. **Una decisión por observación, determinista.** Sin E/S de disco ni modelos:
   recibe embeddings ya calculados y un `store` de galería inyectable.
3. **Sesiones explícitas.** Las observaciones se agrupan por (local, cámara,
   pista) y solo se acumulan si son coherentes entre sí (coseno >= umbral). Dos
   personas distintas en la misma cámara abren sesiones separadas.
4. **Nada se queda colgando.** Una sesión sin evidencia suficiente se descarta
   al cerrarse (o al expirar), salvo que su mejor observación sea excelente.

El módulo no publica ni escribe galería: el llamador (worker de inferencia)
aplica la decisión con `PublicationSink` y `FaceStore`.
"""
from __future__ import annotations

import collections
import dataclasses
import os
import threading
import time
from typing import Callable

import numpy as np

from motor.core.classification_engine import ClassificationEngine, DecisionInput
from motor.core.camara_calib import ContextoCamara
from motor.core import matching
from motor.core import combined_evidence as ce
from motor.core import birth_gate as bg
from motor.core import quality_gate as qg

MATCH = "match"
PROVISIONAL = "provisional"
REINFORCE = "reinforce"
DEFER = "defer"
DISCARD = "discard"

ACTIONS = (MATCH, PROVISIONAL, REINFORCE, DEFER, DISCARD)

# Razones de descarte (se exponen en métricas; nunca en una bandeja de fotos).
R_LOW_SHARPNESS = "low_sharpness"
R_SMALL_FACE = "small_face"
R_LOW_DET_SCORE = "low_det_score"
# Embedding "vacío": nuca, coronilla, oclusión u OSD (docs/specs/33).
R_LOW_FACENESS = "low_faceness"
R_NO_EVIDENCE = "no_evidence"
R_EXPIRED = "expired"
# Cara demasiado pequeña para hacer match, pero ya existe un match seguro:
# publicarla como identidad nueva es exactamente el duplicado que se corrige.
R_SMALL_FACE_EXISTS = "small_face_existing"
# Pose de perfil: la cara NO decide por sí sola y el pase se resuelve por la
# escalera (torso/atributos/VLM/OpenAI) en el worker. Nunca se descarta.
R_PROFILE_CASCADE = "profile_cascade"

# Clases de pose para la escalera de decisión (2026-12-04).
POSE_FRONTAL = "frontal"
POSE_OBLIQUE = "oblique"
POSE_PROFILE = "profile"


def _as_vector(embedding) -> np.ndarray:
    v = np.asarray(embedding, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    if n > 0:
        v = v / n
    return v


def _as_list(value) -> list | None:
    """Lista de floats o None (para bbox persistido)."""
    if value is None:
        return None
    try:
        return [float(v) for v in value]
    except (TypeError, ValueError):
        return None


def _as_array(value):
    """ndarray float32 o None (torso/silueta persistidos)."""
    if value is None:
        return None
    try:
        arr = np.asarray(value, dtype=np.float32).ravel()
    except (TypeError, ValueError):
        return None
    return arr if arr.size else None


def _normalize_frames(observations: list) -> None:
    """Deja como máximo UN frame en la lista, en la mejor observación.

    Regla de memoria: un frame completo pesa cientos de KB y una sesión puede
    acumular decenas de observaciones. Si por cualquier vía (fusión de pool,
    carga, adjuntos) llega más de uno, se conserva el de la observación con
    mayor `quality_rank`.
    """
    holders = [i for i, o in enumerate(observations)
               if getattr(o, "frame", None)]
    if len(holders) <= 1:
        return
    keep = max(holders, key=lambda i: observations[i].quality_rank())
    for i in holders:
        if i != keep:
            observations[i] = dataclasses.replace(observations[i], frame=None)


def _best_frame(observations: list):
    """Frame de la observación con frame de mayor calidad, o None."""
    holders = [o for o in observations if getattr(o, "frame", None)]
    if not holders:
        return None
    return max(holders, key=lambda o: o.quality_rank()).frame


def _attach_observation_media(observations: list, obs_key: str,
                              crop, frame) -> bool:
    """Adjunta crop/frame a la observación `obs_key`; True si la encontró.

    El frame solo se instala si no hay otro mejor en la misma lista (se
    conserva UN frame por sesión/candidato y sigue a la mejor observación).
    """
    idx = None
    for i, o in enumerate(observations):
        if o.key == obs_key:
            idx = i
            break
    if idx is None:
        return False
    current = observations[idx]
    if crop:
        current = dataclasses.replace(current, crop=crop)
        observations[idx] = current
    if frame:
        others = [i for i in range(len(observations))
                  if i != idx and getattr(observations[i], "frame", None)]
        if others:
            best_other = max(observations[i].quality_rank() for i in others)
            if best_other >= current.quality_rank():
                # Ya hay un frame de una observación igual o mejor: este se
                # descarta (no se acumulan frames).
                observations[idx] = dataclasses.replace(current, frame=None)
                return True
            for i in others:
                observations[i] = dataclasses.replace(
                    observations[i], frame=None)
        observations[idx] = dataclasses.replace(current, frame=frame)
    return True


def _second_person_of(scores: dict | None, person: str | None) -> str | None:
    """Argmax de `scores` excluyendo `person` (spec 36).

    Único helper para que `second_person` y `second` hablen SIEMPRE del mismo
    candidato: el 2º mejor de la misma escala de puntuación que produjo la
    decisión. Sin él se publicaba un número huérfano y no se podía medir a quién
    apuntaba el "parecido persistente" (ficha 4 -> 0,17-0,28 con la 2; ficha 3
    -> 0,26-0,41 con la 5).
    """
    if not scores:
        return None
    best_cod = None
    best_score = -float("inf")
    for cod, score in scores.items():
        if cod == person:
            continue
        try:
            value = float(score)
        except (TypeError, ValueError):
            continue
        if value > best_score:
            best_cod, best_score = cod, value
    return best_cod


def pose_class(obs: "Observation", cfg) -> str:
    """Clase de pose de una observación: frontal / oblicua / perfil.

    Gobierna la escalera de decisión (nunca el descarte):
      - frontal: |yaw| <= identity_birth_max_yaw and |pitch| <= identity_max_pitch.
      - oblicua: por encima del frontal pero dentro de identity_match_max_yaw (o
        pitch grande, que también resta fiabilidad al embedding).
      - perfil : |yaw| > identity_match_max_yaw (o etiqueta pi/pd).

    Con `identity_pose_gate=0` todo se trata como frontal (comportamiento
    histórico, para medir el delta).
    """
    if not bool(getattr(cfg, "identity_pose_gate", True)):
        return POSE_FRONTAL
    yaw = float(getattr(obs, "yaw", 0.0) or 0.0)
    pitch = float(getattr(obs, "pitch", 0.0) or 0.0)
    if yaw != yaw or pitch != pitch:      # NaN -> no fiable
        return POSE_PROFILE
    birth = float(getattr(cfg, "identity_birth_max_yaw", 35.0))
    match = float(getattr(cfg, "identity_match_max_yaw", 60.0))
    max_pitch = float(getattr(cfg, "identity_max_pitch", 30.0))
    label = getattr(obs, "pose", None)
    if label in ("pi", "pd"):
        return POSE_PROFILE
    if abs(yaw) > match:
        return POSE_PROFILE
    if abs(yaw) <= birth and abs(pitch) <= max_pitch:
        return POSE_FRONTAL
    return POSE_OBLIQUE


def cosine(a, b) -> float:
    """Coseno entre dos embeddings ya normalizados (defensivo ante ceros)."""
    va = _as_vector(a)
    vb = _as_vector(b)
    if va.size == 0 or vb.size == 0 or va.size != vb.size:
        return 0.0
    return float(np.clip(np.dot(va, vb), -1.0, 1.0))


@dataclasses.dataclass(frozen=True, slots=True)
class Observation:
    """Una cara ya procesada (embedding + calidad) lista para decidir."""

    embedding: object
    sharpness: float = 0.0
    det_score: float = 1.0
    # Lado de la cara en píxeles del stream PRINCIPAL (los umbrales de identidad
    # se calibraron ahí). Si no se conoce la escala, coincide con el de stream.
    face_side: float = 0.0
    pose: str | None = None
    ts: float = 0.0
    key: str = ""
    camera_id: str = ""
    # Identidad estable del ORIGINAL (hash/secuencia del paquete). Es la que
    # deduplica la recuperación: `key` incluye índices de transporte del
    # proceso y cambia entre reentregas/reinicios.
    original_id: str = ""
    # Nitidez normalizada a un tamaño de referencia (`quality.face_sharpness_norm`).
    # None en los llamadores antiguos: se cae a `sharpness`.
    sharpness_norm: float | None = None
    # Energía de gradiente normalizada (`quality.face_gradient_energy`, 2026-12-11).
    # Mide detalle real y NO se infla con los bloques de compresión del vídeo;
    # la puerta de nacimiento la usa para no crear identidad con una única
    # observación de mala calidad. None = no medida (no se aplica).
    gradient: float | None = None
    # Pose (2026-12-04): el stream no la propagaba. `pose` es la etiqueta de
    # quality.pose_label (f/m45i/pi/…); yaw/pitch en grados para la escalera.
    # Valores por defecto = cara frontal (compatibilidad con llamadores viejos).
    yaw: float = 0.0
    pitch: float = 0.0
    # JPEG del recorte de display (2026-12-04). Solo se guarda en la sesión
    # para poder PUBLICAR al resolver una sesión tardía: ninguna cara
    # utilizable se pierde por caducar la pista.
    crop: object = None
    # JPEG del FRAME COMPLETO (evidencia "Foto completa", ADR-0003, 2026-12-14).
    # Igual que `crop`, vive solo en memoria para que la publicación TARDÍA
    # escriba `photo_evidence/<local>/<cam>/<foto_id>.jpg`. Se conserva como
    # máximo UN frame por sesión, asociado a la mejor observación según
    # `quality_rank`; nunca se persiste en candidatos (pesa demasiado).
    frame: object = None
    # Norma del embedding sin normalizar (docs/specs/33). None = desconocida
    # (llamadores antiguos): la puerta de faceness no se aplica.
    emb_norm: float | None = None
    # Caja de la cara en coordenadas del frame (bbox 2026-12-09). Antes las
    # observaciones no la llevaban y la publicación TARDÍA la perdía: la
    # continuidad espaciotemporal no podía comprobar que dos pases eran el
    # mismo cuerpo en el mismo sitio (p. ej. dos nacimientos a 5 s). Se conserva
    # para la sesión, la evidencia y la escalera previa al nacimiento.
    bbox: object = None
    # Tamaño del fotograma del que salió la caja (spec 41). Sin él, una
    # publicación TARDÍA no puede normalizar el bbox y el filtro de objetos
    # confirmados no puede evaluarse (la foto enmarcada se publicaba por esa vía).
    frame_w: float = 0.0
    frame_h: float = 0.0
    # Apariencia de ESTA observación (pool de pendientes cross-cámara,
    # 2026-12-10). El worker los adjunta solo cuando hay pendientes en el pool;
    # None en el camino histórico. Se persisten con el candidato para que la
    # evidencia combinada sobreviva a un reinicio.
    torso: object = None
    sil: object = None
    # V4.5 F04/D03: procedencia del pase (para validar operaciones HQ).
    event_id: str = ""
    generation: str = ""
    # Lado de la cara en píxeles reales del recorte analizado (substream): el
    # faceness (norma ArcFace) depende de esta resolución, no de la escalada a
    # px del principal. Al final para no alterar el orden posicional histórico.
    face_side_stream: float = 0.0
    # V4.12: observación extraída del stream PRINCIPAL (HQ). Puede cerrar un
    # alta que una cara pequeña del substream no puede crear.
    from_hq: bool = False

    def quality_rank(self) -> tuple[float, float]:
        return (float(self.sharpness), float(self.det_score))


@dataclasses.dataclass(frozen=True, slots=True)
class AdmissionCandidate:
    """Embedding con SUS metadatos, listo para la admisión a galería.

    Antes se transportaba una lista de vectores sueltos y todos heredaban el
    tamaño/pose/calidad de la observación representante: un perfil podía entrar
    como frontal o una cara de 30 px como si midiera 120.
    """

    embedding: object
    sharpness: float = 0.0
    face_side: float = 0.0
    pose: str | None = None
    yaw: float = 0.0
    pitch: float = 0.0
    key: str = ""


@dataclasses.dataclass(frozen=True, slots=True)
class IdentityDecision:
    """Resultado de evaluar una observación."""

    action: str
    reason: str = ""
    person: str | None = None
    session_key: str = ""
    observations: int = 0
    score: float = 0.0
    second: float = 0.0
    # Persona del 2º mejor candidato (spec 36). Antes se publicaba el número
    # `second` sin decir A QUIÉN apuntaba, así que no se podía medir un
    # "parecido persistente" ni fusionarlo. Se rellena con el argmax de
    # `result.scores` excluyendo la persona asignada.
    second_person: str | None = None
    representative: Observation | None = None
    # Perfil sin cara fiable: la identidad nace/refuerza por torso/apariencia y
    # NO debe admitir el embedding de perfil en la galería de cara.
    profile_only: bool = False
    # Encodings a admitir (con sus metadatos individuales).
    candidates: list = dataclasses.field(default_factory=list)
    # Evidencia de la ADMISIÓN (independiente de si hubo match contra galería):
    # un match por memoria de cámara o un refuerzo de sesión traen su propia
    # coherencia. `score=0` ya no significa "sin evidencia" para la admisión.
    admission_score: float = 0.0
    admission_source: str = ""
    admission_verified: bool = False
    # Ficha a la que se PARECE una tentativa (UI/auditoría). NUNCA influye en
    # `decide`, `birth_check` ni fusiones: solo sirve para que el panel muestre
    # "posible duplicado de X".
    posible_duplicado_de: str | None = None
    # V3/F8: estado de EVIDENCIA independiente de la acción de identificación
    # (DETECTED, CAPTURED_LOW_QUALITY, PENDING_IMPROVEMENT, ...).
    evidence_state: str = ""
    evidence_reason: str = ""

    @property
    def embeddings(self) -> list:
        """Compatibilidad: solo los vectores de los candidatos."""
        return [c.embedding for c in self.candidates]

    @property
    def should_publish(self) -> bool:
        return self.action in (MATCH, PROVISIONAL, REINFORCE)

    @property
    def creates_identity(self) -> bool:
        return self.action == PROVISIONAL


def _diverse_candidates(observations, n: int = 3) -> list:
    """Selección GREEDY de plantillas para nacer: calidad + diversidad de pose.

    Antes se ordenaba solo por nitidez y una ficha nacía con 3 fotogramas casi
    idénticos (p50=1 encoding efectivo). Ahora:
      1. entra primero la mejor observación FRONTAL (si existe);
      2. después, calidad, pero solo si aporta pose distinta o embedding no
         redundante (coseno < 0.97 con las ya elegidas);
      3. si no hay frontal, se fuerza al menos una segunda pose.
    """
    obs = sorted(observations, key=lambda o: o.quality_rank(), reverse=True)
    if not obs:
        return []
    n = max(1, int(n))
    chosen = []
    used_labels = set()

    def _label(o):
        return str(getattr(o, "pose", None) or "")

    frontals = [o for o in obs if _label(o) in ("f", "frontal")]
    if frontals:
        chosen.append(frontals[0])
        used_labels.add(_label(frontals[0]))
    for o in obs:
        if len(chosen) >= n:
            break
        if any(o is c for c in chosen):
            continue
        label = _label(o)
        diverse = label not in used_labels
        if not diverse and chosen:
            emb = _as_vector(o.embedding)
            redundant = False
            for c in chosen:
                cemb = _as_vector(c.embedding)
                if emb.size and cemb.size and cosine(cemb, emb) >= 0.97:
                    redundant = True
                    break
            diverse = not redundant
        if diverse or len(chosen) < 2:
            chosen.append(o)
            used_labels.add(label)
    for o in obs:
        if len(chosen) >= n:
            break
        if not any(o is c for c in chosen):
            chosen.append(o)
    return [AdmissionCandidate(
        embedding=o.embedding, sharpness=float(o.sharpness),
        face_side=float(o.face_side), pose=o.pose, yaw=float(o.yaw),
        pitch=float(o.pitch), key=o.key) for o in chosen[:n]]


@dataclasses.dataclass
class _Session:
    """Grupo de observaciones compatibles de una misma pista/cámara."""

    key: str
    local_id: int
    camera_id: str
    created: float
    last: float
    observations: list[Observation] = dataclasses.field(default_factory=list)
    person: str | None = None
    published_rank: tuple[float, float] = (-1.0, -1.0)
    # Confirmación de matches en banda gris (2026-12-04): candidato pendiente y
    # nº de observaciones de ESTA pista que lo han propuesto.
    gray_person: str | None = None
    gray_hits: int = 0
    # Recortes JPEG de las mejores observaciones (para publicar en la resolución
    # tardía). Se ordenan por quality_rank y se recortan a N.
    crops: list = dataclasses.field(default_factory=list)
    # La pista mostró una cara pequeña que ya tenía un match SEGURO contra una
    # identidad existente: esta sesión NUNCA debe crear una identidad nueva.
    blocked: bool = False
    # Coherencia de la última observación añadida contra el centroide previo.
    # Es la evidencia que se transporta a la admisión de un REINFORCE.
    last_add_cos: float = 0.0
    # V4.5 F04/D03: procedencia de la sesión (evento/generación de origen).
    event_id: str = ""
    generation: str = ""
    closed: bool = False

    # -- utilidades ----------------------------------------------------

    @property
    def size(self) -> int:
        return len(self.observations)

    def representative(self) -> Observation | None:
        if not self.observations:
            return None
        return max(self.observations, key=lambda o: o.quality_rank())

    def centroid(self) -> np.ndarray | None:
        """Centroide L2-normalizado de las observaciones (None si no hay).

        La coherencia de una observación nueva se mide contra el centroide, no
        contra una representante que cambia: así ninguna observación aislada
        (ni siquiera la "mejor") arrastra la sesión hacia otra persona.
        """
        if not self.observations:
            return None
        mat = np.stack([_as_vector(o.embedding) for o in self.observations])
        c = mat.mean(axis=0)
        n = float(np.linalg.norm(c))
        if n <= 1e-12:
            return None
        return c / n

    def add(self, obs: Observation, cos_threshold: float) -> bool:
        """Añade si es coherente con el centroide actual. False si no."""
        cent = self.centroid()
        cos = 1.0 if cent is None else cosine(cent, obs.embedding)
        if cent is not None and cos < cos_threshold:
            return False
        self.last_add_cos = float(cos)
        self.observations.append(obs)
        self.last = max(self.last, float(obs.ts or self.last))
        if obs.crop:
            self.crops.append(obs.crop)
            self.crops = self.crops[-8:]
        _normalize_frames(self.observations)
        return True

    def add_evidence(self, obs: Observation, *, cos: float = 0.0) -> None:
        """Absorbe una observación de OTRA cámara con evidencia combinada.

        No exige coherencia facial con el centroide: es el caso en que la cara
        en banda débil + torso/silueta demuestran que es la misma persona. El
        llamador ya validó la evidencia y la guarda de coocurrencia.
        """
        self.last_add_cos = float(cos)
        self.observations.append(obs)
        self.last = max(self.last, float(obs.ts or self.last))
        if obs.crop:
            self.crops.append(obs.crop)
            self.crops = self.crops[-8:]
        _normalize_frames(self.observations)

    def best_crops(self, n: int = 3) -> list:
        """Recortes de las n mejores observaciones (por calidad)."""
        obs = sorted(self.observations, key=lambda o: o.quality_rank(), reverse=True)
        out = [o.crop for o in obs if o.crop][:max(1, int(n))]
        return out

    def best_frame(self):
        """Único frame completo conservado por la sesión, o None."""
        return _best_frame(self.observations)

    def best_embeddings(self, n: int = 3) -> list:
        obs = sorted(self.observations, key=lambda o: o.quality_rank(), reverse=True)
        return [o.embedding for o in obs][:max(1, int(n))]

    def best_candidates(self, n: int = 3) -> list:
        """AdmissionCandidate de las n mejores observaciones (con metadatos)."""
        return _diverse_candidates(self.observations, n)

    def frontal_observations(self, cfg) -> int:
        """Nº de observaciones con pose frontal (las que pueden generar cara)."""
        return sum(1 for o in self.observations
                   if pose_class(o, cfg) == POSE_FRONTAL)

    def ready(self, cfg) -> bool:
        if self.blocked:
            # La pista ya apuntó a una identidad existente con evidencia segura:
            # crear otra identidad aquí sería un duplicado garantizado.
            return False
        if self.size >= max(1, int(cfg.identity_session_min_obs)):
            # Con pose gate, una identidad de CARA necesita al menos una
            # observación frontal: un grupo de perfiles coherentes no puede
            # crear una galería de cara contaminada. El perfil tiene su propio
            # camino (`ready_profile`).
            if (bool(getattr(cfg, "identity_pose_gate", True))
                    and self.frontal_observations(cfg) == 0):
                return False
            # Caras pequeñas (2026-12-04): no crean identidad con la evidencia
            # mínima. Con 30-40 px el embedding no discrimina y era el origen
            # del 42 % de las personas duplicadas; se exige evidencia
            # SOSTENIDA (más observaciones y más segundos de pista).
            rep0 = self.representative()
            if rep0 is not None:
                if (bool(getattr(cfg, "evidence_states_v3", False))
                        and float(rep0.face_side) < 24.0):
                    # F8: 16-23 px es recuperación de mejor fotograma, no
                    # nacimiento de identidad con evidencia débil.
                    return False
                min_side = float(getattr(cfg, "identity_birth_min_side", 40.0))
                if float(rep0.face_side) < min_side:
                    need = max(2, int(getattr(cfg, "identity_birth_min_obs_small", 4)))
                    span = self.last - self.created
                    keep = float(getattr(cfg, "identity_birth_min_track_s", 3.0))
                    if self.size < need or span < keep:
                        return False
            return True
        rep = self.representative()
        if rep is None:
            return False
        # Una única observación excepcional basta para no perder a quien pasa,
        # pero SOLO si la cara es lo bastante grande para que su embedding
        # discrimine (la misma guarda que permite el match). Con una cara de
        # 30 px el "excelente" no significa nada: la varianza del Laplaciano
        # depende del tamaño y siempre daba por encima del umbral.
        if float(rep.face_side) < float(cfg.identity_match_min_side):
            return False
        if (bool(getattr(cfg, "identity_pose_gate", True))
                and pose_class(rep, cfg) != POSE_FRONTAL):
            return False
        norm = rep.sharpness_norm if rep.sharpness_norm is not None else rep.sharpness
        return float(norm) >= float(cfg.identity_excellent_sharpness)

    def ready_profile(self, cfg) -> bool:
        """¿Puede nacer una identidad `perfil_only` desde esta sesión?

        Solo con observaciones NO frontales coherentes (la coherencia ya la
        garantiza `add`) y suficiente evidencia para no crear un fantasma:
        `identity_profile_min_obs` observaciones y la mejor lo bastante grande
        para que su descriptor de torso sea útil.
        """
        if self.blocked or self.person is not None:
            return False
        need = max(2, int(getattr(cfg, "identity_profile_min_obs", 3)))
        if self.size < need:
            return False
        span = self.last - self.created
        if span < float(getattr(cfg, "identity_profile_min_track_s", 2.0)):
            return False
        return self.frontal_observations(cfg) == 0


class _Candidate:
    """Cara vista pero aún sin evidencia para nacer como persona.

    Vive en memoria (TTL acotado) y conserva sus mejores recortes para que, si
    la persona reaparece, el pase se publique en su identidad definitiva. Nunca
    escribe en `face_enc_v2` ni en BD: es justo lo que evita que una observación
    aislada cree un visitante nuevo.
    """

    __slots__ = ("key", "local_id", "camera_id", "created", "last",
                 "observations", "crops")

    def __init__(self, *, key: str, local_id: int, camera_id: str, created: float):
        self.key = key
        self.local_id = int(local_id)
        self.camera_id = str(camera_id)
        self.created = float(created)
        self.last = float(created)
        self.observations: list[Observation] = []
        self.crops: list = []

    @property
    def size(self) -> int:
        return len(self.observations)

    def add(self, obs: Observation, cos_threshold: float) -> bool:
        cent = self.centroid()
        if cent is not None and cosine(cent, obs.embedding) < cos_threshold:
            return False
        self.observations.append(obs)
        self.last = max(self.last, float(obs.ts or self.last))
        if obs.crop:
            self.crops.append(obs.crop)
            self.crops = self.crops[-8:]
        _normalize_frames(self.observations)
        return True

    def add_evidence(self, obs: Observation) -> None:
        """Absorbe una observación equivalente por evidencia combinada."""
        self.observations.append(obs)
        self.last = max(self.last, float(obs.ts or self.last))
        if obs.crop:
            self.crops.append(obs.crop)
            self.crops = self.crops[-8:]
        _normalize_frames(self.observations)

    def centroid(self) -> np.ndarray | None:
        if not self.observations:
            return None
        mat = np.stack([_as_vector(o.embedding) for o in self.observations])
        c = mat.mean(axis=0)
        n = float(np.linalg.norm(c))
        return c / n if n > 1e-12 else None

    def representative(self) -> Observation | None:
        if not self.observations:
            return None
        return max(self.observations, key=lambda o: o.quality_rank())

    def frontal(self, cfg) -> int:
        return sum(1 for o in self.observations
                   if pose_class(o, cfg) == POSE_FRONTAL)

    def best_candidates(self, n: int = 3) -> list:
        return _diverse_candidates(self.observations, n)


class _CamaraCfg(ContextoCamara):
    """Compat: fija la config por cámara en el hilo actual durante el bloque."""

    __slots__ = ()

    def __init__(self, svc: "AutonomousIdentityService", camera_id):
        super().__init__(svc, camera_id)


class AutonomousIdentityService:
    """Decide identidad sin intervención humana y sin bandeja de revisión."""

    def __init__(
        self,
        store,
        cfg,
        *,
        engine: ClassificationEngine | None = None,
        clock: Callable[[], float] = time.time,
        code_factory: Callable[[], str] | None = None,
        cfg_for: Callable[[str], object] | None = None,
        hq_ledger_path: str | None = None,
    ):
        self.store = store
        # Config GLOBAL + resolver por cámara (docs/specs/31). El cfg efectivo
        # se expone con la property `cfg`, que lee un thread-local: este
        # servicio lo comparte el pool de inferencia (varios hilos) y cada
        # fotograma puede venir de una cámara con su propia instalación.
        self._base_cfg = cfg
        self._cfg_for = cfg_for or (lambda _cam: self._base_cfg)
        self._tls = threading.local()
        self.engine = engine or ClassificationEngine(store, cfg)
        self.clock = clock
        self.code_factory = code_factory or _default_code
        # Sesiones activas indexadas por clave de pista ("local:cam:track").
        self._sessions: dict[str, list[_Session]] = {}
        self.matched = 0
        self.provisional_created = 0
        self.reinforced = 0
        self.reinforce_skipped = 0
        self.deferred = 0
        self.defer_reasons: dict[str, int] = {}
        self.discarded = 0
        self.small_face_blocked = 0
        self.small_face_kept = 0
        self.dup_group_matches = 0
        self.small_face_matched = 0
        self.profile_created = 0
        self.profile_confirmed = 0
        self.reverted = 0
        self.discard_reasons: dict[str, int] = {}
        # V3/F8: contador de estados de evidencia observados.
        self.evidence_states: dict[str, int] = {}
        # Decisiones tardías a publicar (sesión caducada/cerrada). El worker
        # las drena con `take_pending()`: ninguna cara utilizable se pierde.
        self.pending: list[IdentityDecision] = []
        self.late_resolved = 0
        # Memoria corta por cámara: (ts, person, embedding, score). El score es
        # la evidencia con la que se sembró (match contra galería) y es lo que
        # se transporta a la ADMISIÓN cuando una cara se resuelve por memoria.
        self._cam_memory: dict[tuple[int, str], tuple[float, str, object, float]] = {}
        # Candidatos sin identidad confirmada (nunca escriben galería/BD).
        # POOL GLOBAL POR LOCAL (2026-12-10): una lista plana por `local_id`,
        # sin indexar por cámara. Un pendiente de la cámara 14 se compara con
        # una observación de la 17; antes la clave `(local, camera)` lo hacía
        # estructuralmente imposible y la misma persona creaba dos fichas.
        self._candidates: dict[int, list[_Candidate]] = {}
        self.pool_unified = 0
        self.late_birth_suppressed = 0
        self.provisional_tentative = 0
        self.candidate_confirmed = 0
        self.candidate_expired = 0
        self.gallery_quarantine_errors = 0
        # Medición de la admisión a galería (la decide el worker, pero el
        # servicio centraliza los contadores para exponerlos en stats()).
        self.admitted = 0
        self.admission_rejected = 0
        self.admission_reasons: dict[str, int] = {}
        # Puerta de nacimiento (2026-12-10): contadores por vía.
        self.birth_checked = 0
        self.birth_allowed = 0
        self.birth_pending = 0
        self.birth_tentative = 0
        self.birth_denied = 0
        self.birth_by_path: dict[str, int] = {}
        self._purity_cache: tuple[float, set] = (0.0, set())
        try:
            sp = os.path.abspath(getattr(store, "path", "") or "")
            self.ruta = os.path.abspath(os.path.join(
                os.path.dirname(sp), "..", "..", "..")) if sp else ""
            self.local_id = int(os.path.basename(os.path.dirname(sp)) or 1)
        except (TypeError, ValueError):
            self.ruta = ""
            self.local_id = 1
        self._template_bank = None
        self._projection = None
        self._projection_loaded = False
        # V4.6 F03/A09: idempotencia DURABLE de la confirmacion HQ integrada
        # con el escritor. `_hq_confirm_seen` (clave -> "applied") y
        # `_hq_confirm_pending` se persisten en un ledger acotado en disco si
        # se da `hq_ledger_path` (el worker lo deriva de review_root). Un
        # reinicio conserva las claves aplicadas; las pendientes (caida antes
        # del ACK) se consideran recuperables y las protege el ledger durable
        # del sink frente a duplicados.
        self._hq_ledger_path = str(hq_ledger_path) if hq_ledger_path else ""
        self._hq_confirm_seen: collections.OrderedDict = (
            collections.OrderedDict())
        self._hq_confirm_pending: dict = {}
        self._hq_confirm_attempts: dict = {}
        # V4.7 B05: tombstone durable de claves terminales (no pueden volver a
        # confirmarse ni publicarse tras reinicio/reintento).
        self._hq_confirm_terminal: collections.OrderedDict = (
            collections.OrderedDict())
        self.hq_confirm_no_change = 0
        self.hq_confirm_confirmed = 0
        self.hq_confirm_rejected = 0
        self.hq_confirm_failed = 0
        self.hq_confirm_duplicates = 0
        self.hq_confirm_no_session = 0
        self.hq_confirm_provenance_rejected = 0
        self.hq_confirm_ambiguous = 0
        self.hq_confirm_temporal_rejected = 0
        self.hq_confirm_terminal_error = 0
        self._hq_ledger_load()

    # -- ledger durable de confirmaciones HQ ------------------------------

    def _hq_ledger_load(self) -> None:
        path = getattr(self, "_hq_ledger_path", "")
        if not path:
            return
        try:
            import json
            if not os.path.isfile(path):
                return
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            applied = data.get("applied") if isinstance(data, dict) else None
            if isinstance(applied, dict):
                for k in list(applied)[-4096:]:
                    self._hq_confirm_seen[str(k)] = "applied"
            pending = data.get("pending") if isinstance(data, dict) else None
            # Una entrada pendiente de un proceso anterior (caida antes del
            # ACK) NO se da por aplicada: queda recuperable para que el sink
            # (ledger durable) impida cualquier duplicado real.
            if isinstance(pending, dict):
                for k, info in list(pending.items())[-4096:]:
                    self._hq_confirm_attempts[str(k)] = dict(info or {})
            # V4.7 B05: tombstones terminales durables.
            terminal = data.get("terminal") if isinstance(data, dict) else None
            if isinstance(terminal, dict):
                for k, why in list(terminal.items())[-4096:]:
                    self._hq_confirm_terminal[str(k)] = str(why or "terminal")
            # Originales ya consumidos por una recuperación. Se cargan con el
            # prefijo "persisted:" para permitir una reevaluación única de la
            # MISMA propuesta tras reinicio (las sesiones en memoria se
            # perdieron) sin recontar en otros lotes.
            rec_orig = (data.get("recovery_originals")
                        if isinstance(data, dict) else None)
            if isinstance(rec_orig, dict):
                originals = getattr(self, "_recovery_originals", None)
                if originals is None:
                    originals = self._recovery_originals = \
                        collections.OrderedDict()
                for k, scope in list(rec_orig.items())[-4096:]:
                    originals[str(k)] = "persisted:" + str(scope or "")
        except Exception:  # noqa: BLE001 — ledger corrupto no rompe el servicio
            return

    def _hq_ledger_save(self) -> None:
        path = getattr(self, "_hq_ledger_path", "")
        if not path:
            return
        try:
            import json
            import tempfile
            data = {
                # Solo las claves realmente APLICADAS son durables; una
                # entrada "pending" (caida antes del ACK) queda recuperable.
                "applied": {str(k): 1 for k, v in list(
                    (getattr(self, "_hq_confirm_seen", {}) or {}).items()
                )[-4096:] if str(v) == "applied"},
                "pending": {str(k): v for k, v in list(
                    (getattr(self, "_hq_confirm_pending", {}) or {}).items()
                )[-4096:]},
                "terminal": {str(k): v for k, v in list(
                    (getattr(self, "_hq_confirm_terminal", {}) or {}).items()
                )[-4096:]},
                # Originales ya consumidos (dedupe entre lotes y reinicios).
                "recovery_originals": {
                    str(k): str(v).replace("persisted:", "", 1)
                    for k, v in list(
                        (getattr(self, "_recovery_originals", {}) or {}).items()
                    )[-4096:]
                },
            }
            d = os.path.dirname(os.path.abspath(path))
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
            finally:
                try:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
                except OSError:
                    pass
        except Exception:  # noqa: BLE001 — el ledger nunca rompe la decision
            return

    def _good_face_contradiction(self, scores: dict | None) -> bool:
        """¿El mejor candidato tiene cara buena y aun así no cuadra?

        Solo veta fusiones/nacimientos cuando la evidencia facial es FUERTE:
        al menos 2 plantillas frontales con calidad de la ficha candidata y un
        coseno por debajo de `RF_COMBINED_FACE_MIN`. Una cara débil (perfil o
        pocas plantillas) no puede declarar contradicción.
        """
        if not scores:
            return False
        try:
            top = max(scores.items(), key=lambda kv: float(kv[1]))
            cod, score = top[0], float(top[1])
        except (TypeError, ValueError):
            return False
        floor = float(getattr(self.cfg, "combined_face_min", 0.30))
        if score >= floor:
            return False
        try:
            p = self.store.person(cod) or {}
            encs = p.get("encodings") or []
            poses = p.get("poses") or []
            quals = p.get("quality") or []
            good = sum(1 for i in range(len(encs))
                       if (poses[i] if i < len(poses) else None) in
                       (None, "f", "frontal")
                       and (float(quals[i]) if i < len(quals) else 0.0) > 0.0)
            return good >= 2
        except Exception:  # noqa: BLE001 — la guarda nunca rompe la decisión
            return False

    def _gate_birth(self, observations, rep, *, path: str,
                    profile_only: bool = False, age_s: float = 0.0,
                    camera_id: str = "", torso_fresh: bool = False,
                    sil_score: float | None = None,
                    candidate_scores: dict | None = None) -> bg.BirthGateResult:
        """Pasa un nacimiento por la puerta única y lo audita."""
        res = bg.birth_gate(
            observations=observations, rep=rep, cfg=self.cfg, age_s=age_s,
            path=path, profile_only=profile_only, torso_fresh=torso_fresh,
            sil_score=sil_score, candidate_scores=candidate_scores,
            candidate_good_face_incompatible=self._good_face_contradiction(
                candidate_scores))
        self.birth_checked += 1
        self.birth_by_path[path] = self.birth_by_path.get(path, 0) + 1
        if res.decision == bg.PENDING:
            self.birth_pending += 1
        elif res.decision == bg.TENTATIVE:
            self.birth_tentative += 1
            self.birth_allowed += 1
        elif res.decision == bg.ALLOW:
            self.birth_allowed += 1
        else:
            self.birth_denied += 1
        if bool(getattr(self.cfg, "birth_audit", True)):
            bg.audit_birth(
                self.ruta, getattr(self, "local_id", 1),
                camera_id=camera_id, path=path, decision=res.decision,
                reason=res.reason, checks=res.checks, person=None,
                flags=bg.current_flags(self.cfg))
        return res

    def _defer(self, reason: str) -> None:
        self.deferred += 1
        self.defer_reasons[reason] = self.defer_reasons.get(reason, 0) + 1

    # -- configuración efectiva -----------------------------------------

    @property
    def cfg(self):
        """Config efectiva del hilo actual (global o de la cámara en curso)."""
        return getattr(getattr(self, "_tls", None), "cfg",
                       getattr(self, "_base_cfg", None))

    @cfg.setter
    def cfg(self, value) -> None:
        # Compatibilidad: asignar `service.cfg` cambia la base global.
        self._base_cfg = value

    def usar_camara(self, camera_id: str | int | None):
        """Context manager: fija la config de `camera_id` solo en este hilo."""
        return _CamaraCfg(self, camera_id)

    # -- calidad --------------------------------------------------------

    def min_emb_norm_for(self, obs: Observation) -> float:
        """Umbral de faceness por banda de tamaño real del recorte.

        La norma de ArcFace baja con la resolución del recorte: un umbral fijo
        (18,5, calibrado con caras grandes) descarta caras pequeñas genuinas.
        `identity_min_emb_norm_bands` = "lado_max:umbral,..." por lado en
        píxeles del STREAM; el último tramo usa `identity_min_emb_norm`.
        """
        cfg = self.cfg
        base = float(getattr(cfg, "identity_min_emb_norm", 0.0) or 0.0)
        if base <= 0.0:
            return 0.0
        bands = str(getattr(cfg, "identity_min_emb_norm_bands", "") or "").strip()
        if not bands:
            return base
        side = float(getattr(obs, "face_side_stream", 0.0) or 0.0)
        if side <= 0.0:
            side = float(getattr(obs, "face_side", 0.0) or 0.0)
        for item in bands.split(","):
            try:
                lim, val = item.split(":", 1)
                if side < float(lim):
                    return float(val)
            except (TypeError, ValueError):
                continue
        return base

    def quality_reject(self, obs: Observation) -> str | None:
        """Motivo de descarte por calidad, o None si la cara es utilizable."""
        cfg = self.cfg
        if float(obs.sharpness) < float(cfg.identity_min_sharpness):
            return R_LOW_SHARPNESS
        if float(obs.face_side) < float(cfg.identity_min_face_side):
            return R_SMALL_FACE
        if float(obs.det_score) < float(cfg.identity_min_det_score):
            return R_LOW_DET_SCORE
        # Faceness: una nuca/coronilla/cara tapada pasa det_score pero produce
        # un embedding sin identidad que agrupa a personas distintas entre sí.
        min_norm = self.min_emb_norm_for(obs)
        norm = getattr(obs, "emb_norm", None)
        if min_norm > 0 and norm is not None:
            try:
                norm_f = float(norm)
            except (TypeError, ValueError):
                norm_f = None
            if norm_f is not None and norm_f == norm_f and norm_f < min_norm:
                return R_LOW_FACENESS
        return None

    # -- decisión -------------------------------------------------------

    def decide(
        self,
        obs: Observation,
        *,
        local_id: int,
        camera_id: str,
        session_key: str | None = None,
        defer_birth: bool = False,
    ) -> IdentityDecision:
        """Evalúa una observación con la config de SU cámara (docs/specs/31).

        ``defer_birth`` (V4.4): si el pase iba a crear una persona, se
        devuelve DEFER ``hq_birth_wait`` SIN asignar código ni mutar la sesión
        (corrección U03.03/U03.04: antes se creaba el código y luego se
        reemplazaba la decisión por DEFER, dejando personas huérfanas).
        """
        try:
            with self.usar_camara(camera_id):
                return self._decide(
                    obs, local_id=local_id, camera_id=camera_id,
                    session_key=session_key, defer_birth=defer_birth)
        finally:
            try:
                tls = getattr(self, "_tls_scores", None)
                if tls is not None:
                    tls.cache = None
            except Exception:  # noqa: BLE001
                pass

    def _decide(
        self,
        obs: Observation,
        *,
        local_id: int,
        camera_id: str,
        session_key: str | None = None,
        defer_birth: bool = False,
    ) -> IdentityDecision:
        """Envuelve `_decide_impl` y adjunta el estado de EVIDENCIA F8."""
        d = self._decide_impl(
            obs, local_id=local_id, camera_id=camera_id,
            session_key=session_key, defer_birth=defer_birth)
        if d is not None and not getattr(d, "evidence_state", ""):
            try:
                cls = qg.classify_evidence_state(
                    action=d.action, reason=d.reason, person=d.person,
                    face_side_px=float(getattr(obs, "face_side", 0.0) or 0.0),
                    sharpness=float(getattr(obs, "sharpness", 0.0) or 0.0),
                    det_score=float(getattr(obs, "det_score", 1.0) or 0.0),
                    is_face=True, cfg=self.cfg)
                d = dataclasses.replace(
                    d, evidence_state=cls.state.value,
                    evidence_reason=cls.reason or str(d.reason or ""))
                st = d.evidence_state
                self.evidence_states[st] = self.evidence_states.get(st, 0) + 1
            except Exception:  # noqa: BLE001 — la evidencia nunca rompe la decisión
                pass
        return d

    def _decide_impl(
        self,
        obs: Observation,
        *,
        local_id: int,
        camera_id: str,
        session_key: str | None = None,
        defer_birth: bool = False,
    ) -> IdentityDecision:
        """Evalúa una observación y devuelve la acción a aplicar."""
        now = self.clock()
        self._expire(now, local_id=local_id)
        key = session_key or f"{int(local_id)}:{camera_id}"

        reason = self.quality_reject(obs)
        if reason is not None:
            # Las caras pequeñas NO se tiran: se conservan como evidencia de
            # baja calidad para acumular consenso/pase. Solo el piso absoluto
            # de resolubilidad (`identity_min_face_side`) sigue descartando.
            cfg = self.cfg
            states_v3 = bool(getattr(cfg, "evidence_states_v3", False))
            keep_low = bool(getattr(cfg, "keep_low_quality", False)) or states_v3
            min_det = float(getattr(cfg, "identity_min_det_score", 0.55))
            min_norm = self.min_emb_norm_for(obs)
            norm = getattr(obs, "emb_norm", None)
            faceness_ok = True
            if min_norm > 0 and norm is not None:
                try:
                    faceness_ok = float(norm) >= min_norm
                except (TypeError, ValueError):
                    faceness_ok = True

            # F8.3: < 16 px -> evidencia contextual temporal sin identificación
            # automática (cuando la detección es coherente, no un FP).
            keep_context = (
                states_v3 and reason == R_SMALL_FACE
                and float(obs.det_score) >= min_det and faceness_ok
                and 0.0 < float(obs.face_side) < float(getattr(
                    cfg, "identity_hard_floor_side", 16.0) or 16.0))
            if keep_context:
                self._defer("contextual_low_side")
                return IdentityDecision(
                    DEFER, "contextual_low_side", session_key=key,
                    observations=1, representative=obs)

            # F8.4: baja nitidez con detección coherente NO se descarta de
            # forma definitiva: queda pendiente de mejora (mejor fotograma,
            # original retrospectivo, recuperación diferida) sin usar su
            # embedding para match ni para crear identidad.
            keep_blur = (
                keep_low and reason == R_LOW_SHARPNESS
                and float(obs.det_score) >= min_det and faceness_ok
                and float(obs.face_side) > 0.0)
            if keep_blur:
                self._defer("blurred_pending_improvement")
                return IdentityDecision(
                    DEFER, "blurred_pending_improvement", session_key=key,
                    observations=0, representative=obs)

            # Faceness bajo con una cara GRANDE y detección fiable: es una cara
            # real (perfil, mirada baja, borrosa) que no debe perderse como
            # "no cara". Se conserva como evidencia pendiente de mejora: no usa
            # su embedding para match ni crea identidad (spec 34/50).
            keep_faceness = (
                keep_low and reason == R_LOW_FACENESS
                and float(obs.det_score) >= min_det
                and float(obs.face_side) >= float(getattr(
                    self.cfg, "identity_faceness_keep_min_side", 24.0)
                    or 24.0)
                and float(obs.face_side) > 0.0)
            if keep_faceness:
                self._defer("low_faceness_pending_improvement")
                return IdentityDecision(
                    DEFER, "low_faceness_pending_improvement", session_key=key,
                    observations=0, representative=obs)

            keep_small = (reason == R_SMALL_FACE
                          and bool(getattr(self.cfg, "identity_keep_small_faces",
                                           True))
                          and float(obs.face_side) >= float(getattr(
                              self.cfg, "identity_hard_floor_side", 16.0)))
            # Spec 50, Fase 3: calidad combinada aprendida. Una cara que cae por
            # UNA puerta pero tiene evidencia global buena (p. ej. pequeña
            # pero nítida y frontal) no se descarta.
            fiable = False
            if not keep_small:
                try:
                    from motor.core.calidad_fiable import (
                        debe_aceptar, ruta_modelo, cargar_modelo)
                    modelo = None
                    ruta = ruta_modelo(self.cfg)
                    if ruta:
                        modelo = getattr(self, "_calidad_modelo", None)
                        if modelo is None or getattr(
                                self, "_calidad_modelo_ruta", "") != ruta:
                            modelo = cargar_modelo(ruta)
                            self._calidad_modelo = modelo
                            self._calidad_modelo_ruta = ruta
                    fiable = bool(debe_aceptar(obs, reason, self.cfg, modelo))
                    # Guarda automática (spec 50, Fase 3): si en la ventana
                    # reciente se acepta una proporción anómala (umbral laxo o
                    # galería incompatible), la vía se pausa.
                    try:
                        win = max(1, int(getattr(
                            self.cfg, "calidad_fiable_window", 200) or 200))
                        deq = getattr(self, "_calidad_window", None)
                        if deq is None:
                            deq = collections.deque(maxlen=win)
                            self._calidad_window = deq
                        if fiable and len(deq) >= win:
                            ratio = sum(deq) / float(len(deq))
                            maxr = float(getattr(
                                self.cfg, "calidad_fiable_max_ratio", 0.25) or 0.25)
                            if ratio > maxr:
                                fiable = False
                                self.calidad_fiable_guard = int(
                                    getattr(self, "calidad_fiable_guard", 0)) + 1
                        deq.append(1 if fiable else 0)
                    except Exception:  # noqa: BLE001
                        pass
                    if fiable:
                        self.calidad_fiable_accepts = int(
                            getattr(self, "calidad_fiable_accepts", 0)) + 1
                except Exception:  # noqa: BLE001 — la puerta nueva nunca rompe
                    fiable = False
            if not keep_small and not fiable:
                self.discarded += 1
                self.discard_reasons[reason] = self.discard_reasons.get(
                    reason, 0) + 1
                return IdentityDecision(DISCARD, reason, session_key=key)

        # 1) ¿Existe ya una identidad con evidencia suficiente?
        #    Una cara demasiado pequeña (< identity_match_min_side) NUNCA hace
        #    match: su embedding no discrimina (cos 0.83-0.85 entre personas
        #    distintas a 52-85 px). Sí puede acumularse en sesión.
        low_quality = float(obs.face_side) < float(self.cfg.identity_match_min_side)
        # Métrica real de caras conservadas como evidencia de baja calidad:
        # incluye las que pasan del piso absoluto aunque no disparen la rama
        # `R_SMALL_FACE` (p. ej. 16-39 px con min_face_side=16).
        if (low_quality
                and float(obs.face_side) >= float(getattr(
                    self.cfg, "identity_hard_floor_side", 16.0))):
            self.small_face_kept += 1
        klass = pose_class(obs, self.cfg)

        # 1a) PERFIL: la cara de perfil no decide por sí sola (su embedding no
        #     discrimina y contaminaba la galería). El pase NO se descarta: el
        #     worker intenta la escalera (torso/atributos/VLM/OpenAI) con
        #     `R_PROFILE_CASCADE` y, si no confirma, la sesión puede nacer como
        #     `perfil_only` al reunir evidencia coherente.
        if klass == POSE_PROFILE and not low_quality:
            session = self._route(key, int(local_id), camera_id, obs, now)
            if session.person is not None:
                return self._reinforce(session, obs)
            # No crear un fantasma `perfil_only` si la cara, aun de perfil,
            # tiene ya un candidato plausible: personas 2 y 6 de la captura
            # del 2026-12-04 eran fantasmas de perfil de alguien ya existente.
            r = self._score(obs)
            plausible = bool(r.person) and float(r.best_score) >= self._new_low_floor()
            if session.ready_profile(self.cfg) and not plausible:
                return self._create_provisional(
                    session, obs, profile_only=True, candidate_scores=r.scores,
                    defer_birth=defer_birth)
            self._defer("profile_known" if plausible else R_PROFILE_CASCADE)
            return IdentityDecision(
                DEFER, R_PROFILE_CASCADE if not plausible else "profile_known",
                session_key=key, observations=session.size,
                representative=session.representative(),
            )

        # Memoria corta por cámara: sobrevive a la caducidad de la pista. Solo
        # con coherencia alta y sin ambigüedad (una sola persona reciente).
        # La decisión transporta su coseno como evidencia de admisión: antes
        # llegaba con score=0 y el worker rechazaba el embedding por
        # `gray_score`, dejando la galería congelada aunque la persona se
        # reconociera una y otra vez.
        mem = self._cam_match(obs, camera_id, int(local_id), now)
        if mem is not None:
            mem_person, mem_cos = mem
            self.matched += 1
            return IdentityDecision(
                MATCH, "camera_memory", person=mem_person, session_key=key,
                score=float(mem_cos), admission_score=float(mem_cos),
                admission_source="camera_memory", admission_verified=True,
                representative=obs)

        result = self._score(obs)
        if (bool(getattr(self.cfg, "purity_quarantine_veto", False))
                and self._purity_top_vetoed()):
            self._defer("purity_quarantine_veto")
            return IdentityDecision(
                DEFER, "purity_quarantine_veto", session_key=key,
                person=None, score=float(result.best_score),
                second=float(result.second_score), representative=obs)
        proba_calib = self._shadow_pose_calib(obs, result, camera_id)
        if (str(getattr(self.cfg, "pose_calib", "off")).lower() == "active"
                and proba_calib is not None
                and result.verdict == MATCH and result.person
                and float(result.best_score) < self.secure_threshold()
                and proba_calib < float(getattr(self.cfg, "pose_calib_min", 0.5))):
            # Calibración ACTIVA: un match de banda gris que el modelo (pose,
            # tamaño, nitidez) considera poco fiable NO se publica; queda
            # pendiente de confirmación. Nunca crea ni asigna por sí sola.
            self._defer("pose_calib_low")
            return IdentityDecision(
                DEFER, "pose_calib_low", person=result.person, session_key=key,
                score=float(result.best_score),
                second=float(result.second_score), representative=obs,
                second_person=_second_person_of(result.scores, result.person))
        if result.verdict == MATCH and result.person and not low_quality:
            secure = float(result.best_score) >= self.secure_threshold()
            if secure or not bool(getattr(self.cfg, "identity_gray_confirm", True)):
                self.matched += 1
                self._remember_cam(int(local_id), camera_id, obs, result.person,
                                   float(result.best_score))
                return IdentityDecision(
                    MATCH, "match", person=result.person, session_key=key,
                    score=float(result.best_score),
                    second=float(result.second_score), representative=obs,
                    second_person=_second_person_of(result.scores, result.person),
                )
            # Banda gris: exigir confirmación de la MISMA pista antes de publicar
            # (un único fotograma a 0.45-0.55 produjo infiltraciones reales).
            session = self._route(key, int(local_id), camera_id, obs, now)
            if session.person is not None:
                return self._reinforce(session, obs)
            if session.gray_person == result.person:
                session.gray_hits += 1
            else:
                session.gray_person = result.person
                session.gray_hits = 1
            # 2026-12-04: la confirmación por nº de observaciones de la MISMA
            # pista perdía el 42% de los pases (la pista vive 3 s). Se publica
            # si el margen es claro; si no, la sesión se resolverá al caducar.
            # Anti-infiltración: en banda gris el margen amplio frente al 2º
            # NO basta si solo hay un fotograma (era el camino de las caras
            # de «mar» 3035/3040/3047 y de «paco de espaldas» 2906). Por
            # defecto se exige confirmación de la MISMA pista en >=2 obs.
            margin_ok = ((float(result.best_score) - float(result.second_score)
                          >= float(getattr(self.cfg, "identity_publish_margin", 0.10)))
                         and bool(getattr(self.cfg,
                                          "identity_gray_margin_publish", False)))
            need = max(2, int(getattr(self.cfg, "identity_gray_min_obs", 2)))
            if margin_ok or session.gray_hits >= need:
                self.matched += 1
                self._remember_cam(int(local_id), camera_id, obs, result.person,
                                   float(result.best_score))
                return IdentityDecision(
                    MATCH, "match_gray_confirmed", person=result.person,
                    session_key=key, score=float(result.best_score),
                    second=float(result.second_score), representative=obs,
                    second_person=_second_person_of(result.scores, result.person),
                    observations=session.size,
                )
            self._defer("gray_pending")
            return IdentityDecision(
                DEFER, f"gray_pending:{session.gray_hits}", person=result.person,
                session_key=key, score=float(result.best_score),
                second=float(result.second_score), observations=session.size,
                second_person=_second_person_of(result.scores, result.person),
                representative=obs,
            )

        # 1c) GRUPO DE DUPLICADOS (2026-12-04): si el mejor candidato NO gana
        #     por margen porque el 2º es OTRA COPIA del mismo individuo, no se
        #     crea una copia más: se asigna al canónico y se encola la fusión.
        #     Medido: 115 de 202 nacimientos tenían candidato >= match y casi
        #     todos fallaban por esto (58: 0.46 vs 0.46; 187: 0.49 vs 0.49).
        dup = self._dup_group_match(result, low_quality)
        if dup is not None:
            person, score = dup
            self.matched += 1
            self.dup_group_matches += 1
            self._remember_cam(int(local_id), camera_id, obs, person, float(score))
            return IdentityDecision(
                MATCH, "dup_group", person=person, session_key=key,
                score=float(score), second=float(result.second_score),
                second_person=_second_person_of(result.scores, person),
                representative=obs,
            )

        # 1b-bis) Cara pequeña con match CONTUNDENTE contra una identidad
        #     existente: se ASIGNA a esa persona (decisión de producto
        #     2026-12-04). Antes se difería y el pase no se publicaba nunca.
        #     El embedding no entra en la galería (su tamaño lo impide en
        #     `should_admit`), pero la foto sí va al álbum correcto.
        if (low_quality and result.person
                and bool(getattr(self.cfg, "identity_small_face_match", True))
                and float(result.best_score) >= float(getattr(
                    self.cfg, "identity_small_face_secure", 0.65))
                and (float(result.best_score) - float(result.second_score))
                >= float(getattr(self.cfg, "identity_small_face_margin", 0.10))):
            self.matched += 1
            self.small_face_matched += 1
            self._remember_cam(int(local_id), camera_id, obs, result.person,
                               float(result.best_score))
            return IdentityDecision(
                MATCH, "match_small_secure", person=result.person, session_key=key,
                score=float(result.best_score), second=float(result.second_score),
                second_person=_second_person_of(result.scores, result.person),
                representative=obs,
            )

        # 1b) Cara pequeña con match SEGURO contra una identidad existente:
        #     no se crea identidad nueva (era la causa del 93 % de los
        #     duplicados medidos en producción) y la sesión de la pista queda
        #     bloqueada para que no pueda promover un provisional al cerrarse.
        if (low_quality and result.person
                and bool(getattr(self.cfg, "identity_small_face_block", True))
                and not self._has_person_session(key)
                and float(result.best_score) >= self.secure_threshold()):
            self._block_sessions(key)
            self.small_face_blocked += 1
            self._defer(R_SMALL_FACE_EXISTS)
            return IdentityDecision(
                DEFER, R_SMALL_FACE_EXISTS, person=result.person, session_key=key,
                score=float(result.best_score), second=float(result.second_score),
                second_person=_second_person_of(result.scores, result.person),
                representative=obs,
            )

        # 1d) CANDIDATO (2026-12-07): una cara que no es match NO crea persona.
        #     Se prueba primero a acumular en una sesión ABIERTA compatible. Si
        #     no encaja (otra pista/evento), se prueba el POOL GLOBAL DEL LOCAL
        #     (2026-12-10): una captura de OTRA cámara aún pendiente puede ser
        #     la misma persona (caso Josue 33↔34: 27 s entre cámaras). Con
        #     evidencia combinada se funden en UNA sola sesión/identidad; sin
        #     ella, ambos siguen pendientes y se reevalúa al siguiente ingreso.
        #     Antes, al caducar la sesión, cualquier cara aislada se publicaba
        #     como `late_new`: 239 de 277 altas de producción.
        session = self._compatible_session(key, obs)
        if session is None:
            cand = self._candidate_match(obs, int(local_id), camera_id, now)
            if cand is not None:
                if self._candidate_ready(cand):
                    return self._candidate_birth(cand)
                self._defer("candidate_pending")
                return IdentityDecision(
                    DEFER, "candidate_pending", session_key=key,
                    observations=cand.size, representative=cand.representative())
        if session is None:
            session = self._pool_fold_session(
                key, obs, int(local_id), camera_id, now)

        # 2) Acumular en la sesión compatible (o abrir una nueva).
        if session is None:
            session = self._new_session(key, int(local_id), camera_id, obs, now)
        if session.person is not None:
            return self._reinforce(session, obs)

        if session.ready(self.cfg):
            return self._create_provisional(
                session, obs, candidate_scores=result.scores,
                defer_birth=defer_birth)

        self._defer("accumulating")
        return IdentityDecision(
            DEFER, f"accumulating:{session.size}", session_key=key,
            observations=session.size, representative=session.representative(),
        )

    def _log_projection_shadow(self, proj: dict, raw: dict) -> None:
        """Registra en sombra el top crudo vs proyectado (best-effort)."""
        try:
            if not self.ruta:
                return
            import json as _json
            top_raw = max(raw.items(), key=lambda kv: kv[1]) if raw else None
            top_proj = max(proj.items(), key=lambda kv: kv[1]) if proj else None
            if top_raw is None or top_proj is None:
                return
            p = os.path.join(self.ruta, "motor", "stream_published",
                             f"projection_shadow_{self.local_id}.jsonl")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            entry = {"ts": time.time(),
                     "raw_person": top_raw[0], "raw": round(float(top_raw[1]), 4),
                     "proj_person": top_proj[0], "proj": round(float(top_proj[1]), 4)}
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(_json.dumps(entry) + "\n")
        except Exception:  # noqa: BLE001
            return

    def _shadow_pose_calib(self, obs: Observation, result, camera_id: str) -> float | None:
        """Calcula la probabilidad calibrada y la registra.

        `shadow`: solo registra. `active`: además devuelve la probabilidad para
        que el llamador pueda degradar un match gris poco fiable (nunca crea ni
        asigna identidad por sí sola).
        """
        cfg = self.cfg
        mode = str(getattr(cfg, "pose_calib", "shadow") or "shadow").lower()
        if mode == "off":
            return None
        try:
            if not getattr(self, "_pose_calib_loaded", False):
                self._pose_calib_loaded = True
                path = str(getattr(cfg, "pose_calib_model", "") or "")
                if not path and self.ruta:
                    cand = os.path.join(self.ruta, "deploy", "models",
                                        "pose_calib.json")
                    path = cand if os.path.isfile(cand) else ""
                from motor.core.calibration_pose import PoseCalibrator
                self._pose_calib = PoseCalibrator.load(path) if path else None
            model = getattr(self, "_pose_calib", None)
            if model is None:
                return None
            from motor.core import calibration_pose as cp
            x = cp.feature_vector(
                float(result.best_score),
                yaw=float(getattr(obs, "yaw", 0.0) or 0.0),
                pitch=float(getattr(obs, "pitch", 0.0) or 0.0),
                side=float(obs.face_side or 0.0),
                sharpness=float(obs.sharpness or 0.0),
                n_templates=1, camera=camera_id)
            proba = model.predict_proba(x)
            cp.log_shadow(self.ruta, self.local_id, camera_id=camera_id,
                          score=float(result.best_score), proba=proba,
                          decision=str(result.verdict),
                          gate=float(getattr(cfg, "pose_calib_min", 0.5)))
            return float(proba)
        except Exception:  # noqa: BLE001 — la sombra nunca rompe la decisión
            return None

    def secure_threshold(self) -> float:
        """Umbral de match SEGURO en la escala que se está usando para puntuar.

        En modo `centroid`/`blend` los scores viven en la escala `centroid_*`;
        compararlos con `cfg.secure_threshold` (escala `max`) sobreestimaría la
        confianza. Se replica el mismo invariante G2 de `_score`.
        """
        cfg = self.cfg
        mode = str(getattr(cfg, "identity_score_mode", "centroid")
                   or "centroid").strip().lower()
        if mode == "max":
            return float(cfg.secure_threshold)
        return max(float(cfg.centroid_secure_threshold),
                   float(cfg.centroid_match_threshold) + 0.03)

    def _dup_group_match(self, result, low_quality: bool):
        """¿El `uncertain` es en realidad el mismo individuo dos veces?

        Devuelve (persona_canónica, score) si el top1 y el top2 están ambos por
        encima del umbral de match, sin margen entre ellos, y sus galerías se
        parecen >= `identity_dup_group_cos` (mismo individuo). None en caso
        contrario. Nunca se aplica a caras de baja calidad (no discriminan).
        """
        cfg = self.cfg
        if low_quality or not result.person:
            return None
        if not bool(getattr(cfg, "identity_dup_group", True)):
            return None
        if result.verdict == MATCH:
            return None
        th, margin = self._thresholds()
        s1 = float(result.best_score)
        if s1 < th:
            return None
        ranked = sorted(result.scores.items(), key=lambda kv: kv[1], reverse=True)
        if len(ranked) < 2:
            return None
        second = ranked[1][0]
        if second == result.person or ranked[1][1] < th:
            return None
        if float(result.second_score) < s1 - margin:
            return None
        cos = float(getattr(cfg, "identity_dup_group_cos", 0.50))
        try:
            if not matching.same_individual(self.store, result.person, second, cos=cos):
                return None
        except Exception:  # noqa: BLE001 — nunca romper la decisión por la galería
            return None
        canon = matching.canonical_member(self.store, [result.person, second])
        return (canon or result.person), s1

    # -- memoria de cámara ----------------------------------------------

    def _remember_cam(self, local_id: int, camera_id: str, obs: Observation,
                      person: str, score: float = 0.0) -> None:
        if not bool(getattr(self.cfg, "identity_cam_memory", True)) or not person:
            return
        key = (int(local_id), str(camera_id))
        new_ts = float(obs.ts or self.clock())
        prev = self._cam_memory.get(key)
        # V4.4 U05.02: una operacion historica (retro/diferida, con ts anterior)
        # NO debe modificar el orden ni el estado temporal de la operacion en
        # directo. Solo se actualiza si la observacion es igual o mas reciente.
        if prev is not None and new_ts < float(prev[0]):
            return
        self._cam_memory[key] = (new_ts, person, obs.embedding, float(score))

    def _cam_match(self, obs: Observation, camera_id: str, local_id: int,
                   now: float) -> tuple[str, float] | None:
        """(persona, coseno) recordada en esta cámara si la cara es coherente."""
        cfg = self.cfg
        if not bool(getattr(cfg, "identity_cam_memory", True)):
            return None
        item = self._cam_memory.get((int(local_id), str(camera_id)))
        if not item:
            return None
        ts, person, emb, _seed = item
        if (now - ts) > float(getattr(cfg, "identity_cam_memory_ttl_s", 90.0)):
            return None
        if float(obs.face_side) < float(cfg.identity_match_min_side):
            return None
        cos = cosine(emb, obs.embedding)
        if cos < float(getattr(cfg, "identity_cam_memory_cos", 0.58)):
            return None
        return person, float(cos)

    # -- candidatos sin identidad: POOL GLOBAL POR LOCAL (2026-12-10) ---

    def _pool_cross_camera(self) -> bool:
        # El pool cross-cámara reutiliza la evidencia combinada: si el operador
        # apaga `combined_evidence`, tampoco se unifica en caliente. NOTA: unir
        # pendientes NO es fusionar fichas; evita crear dos identidades por la
        # misma persona y sigue permitido en `deferred` (la fusión de fichas ya
        # creadas es lo que se difiere al barrido).
        return bool(getattr(self.cfg, "pending_pool_cross_camera", True)
                    and getattr(self.cfg, "combined_evidence", True))

    def _candidate_match(self, obs: Observation, local_id: int,
                         camera_id: str, now: float) -> _Candidate | None:
        """Candidato compatible del POOL del local (no crea candidatos).

        Los candidatos se siembran al caducar una sesión sin match
        (`_remember_candidate`): así una pista normal sigue agregando en su
        sesión y solo lo que no pudo resolver queda a la espera de reaparecer.

        Misma cámara: basta el coseno del centroide (`identity_candidate_cos`),
        igual que antes. Otra cámara (`pending_pool_cross_camera`): NO se exige
        parecido facial de match; se exige EVIDENCIA COMBINADA (cara en banda
        débil + torso/silueta) y que no sean dos cuerpos a la vez en la misma
        cámara (guarda no topológica).
        """
        self._prune_candidates(now, local_id=local_id)
        cfg = self.cfg
        cross = self._pool_cross_camera()
        th = float(getattr(cfg, "identity_candidate_cos", 0.45))
        min_signals = int(getattr(cfg, "pending_pool_min_signals", 2))
        bucket = self._candidates.get(int(local_id), [])
        best, best_score = None, -1.0
        best_cross = False
        for c in bucket:
            cent = c.centroid()
            if cent is None:
                continue
            same_cam = str(c.camera_id) == str(camera_id)
            if not same_cam and not cross:
                continue
            if ce.any_same_frame_conflict(obs, c.observations, cfg):
                # Dos cuerpos a la vez en ESTA cámara: jamás el mismo.
                continue
            if same_cam:
                cos = cosine(cent, obs.embedding)
                # Prioridad a la coincidencia por cámara (comportamiento
                # histórico): el camino cross-cámara solo decide cuando no hay
                # candidato compatible en la propia cámara.
                score = 100.0 + float(cos)
                if cos < th:
                    continue
            else:
                evidence = ce.pair_evidence(
                    obs, c.observations, cfg, min_signals=min_signals)
                if not evidence:
                    continue
                # Prioriza más señales y mejor cara; desempata el coseno.
                score = float(len(evidence)) * 10.0 + float(
                    evidence.get(ce.FACE, 0.0))
            if score > best_score:
                best, best_score, best_cross = c, score, not same_cam
        if best is None:
            return None
        if best_cross:
            best.add_evidence(obs)
            self.pool_unified += 1
        else:
            best.add(obs, th)
        return best

    def _pool_fold_session(self, key: str, obs: Observation, local_id: int,
                           camera_id: str, now: float) -> _Session | None:
        """Absorbe una sesión abierta de OTRA cámara en una sesión de la actual.

        Es el caso real (2026-12-10): captura en la cámara A aún sin clasificar
        (sesión abierta) cuando llega la captura de la cámara B. Si el par
        supera evidencia combinada y no coexisten en el mismo fotograma de la
        misma cámara, las dos evidencias se funden en UNA sola sesión; al nacer
        lo hacen como una única identidad, sin segunda alta.

        Devuelve la sesión nueva (ya con las observaciones de ambas cámaras) o
        None. Si no hay evidencia, las sesiones siguen vivas y se reevalúa en
        la siguiente observación.
        """
        if not self._pool_cross_camera():
            return None
        cfg = self.cfg
        min_signals = int(getattr(cfg, "pending_pool_min_signals", 2))
        best, best_score = None, -1.0
        for skey in list(self._sessions.keys()):
            for s in self._sessions.get(skey, []):
                if s.local_id != int(local_id):
                    continue
                if str(s.camera_id) == str(camera_id):
                    continue
                if s.person is not None or s.blocked or not s.observations:
                    continue
                if ce.any_same_frame_conflict(obs, s.observations, cfg):
                    continue
                evidence = ce.pair_evidence(
                    obs, s.observations, cfg, min_signals=min_signals)
                if not evidence:
                    continue
                score = float(len(evidence)) * 10.0 + float(
                    evidence.get(ce.FACE, 0.0))
                if score > best_score:
                    best, best_score = (skey, s), score
        if best is None:
            return None
        foreign_key, foreign = best
        # Sesión nueva para la pista ACTUAL con la evidencia de ambas cámaras.
        current = self._new_session(key, int(local_id), camera_id, obs, now)
        for o in foreign.observations:
            current.add_evidence(o)
        _normalize_frames(current.observations)
        current.created = min(float(foreign.created), float(current.created))
        current.last = max(float(foreign.last), float(current.last))
        self._remove_session(foreign_key, foreign)
        self.pool_unified += 1
        return current

    def _remove_session(self, key: str, session: _Session) -> None:
        remaining = [s for s in self._sessions.get(key, []) if s is not session]
        if remaining:
            self._sessions[key] = remaining
        else:
            self._sessions.pop(key, None)

    def _candidate_ready(self, cand: _Candidate) -> bool:
        cfg = self.cfg
        if cand.size < max(2, int(getattr(cfg, "identity_candidate_min_obs", 2))):
            return False
        if (cand.last - cand.created) < float(getattr(
                cfg, "identity_candidate_min_span_s", 1.0)):
            return False
        if (bool(getattr(cfg, "identity_pose_gate", True))
                and cand.frontal(cfg) == 0):
            return False
        rep = cand.representative()
        return bool(rep is not None
                    and float(rep.face_side) >= float(
                        getattr(cfg, "identity_birth_min_side", 40.0)))

    def _candidate_birth(self, cand: _Candidate) -> IdentityDecision:
        rep = cand.representative()
        scores = None
        try:
            if rep is not None:
                scores = dict(self._score(rep).scores or {})
        except Exception:  # noqa: BLE001
            scores = None
        gate = self._gate_birth(
            cand.observations, rep, path="candidate",
            age_s=max(0.0, float(cand.last) - float(cand.created)),
            camera_id=str(cand.camera_id or ""),
            torso_fresh=any(o.torso is not None for o in cand.observations),
            candidate_scores=scores)
        if gate.decision == bg.PENDING:
            self._defer("candidate_pending")
            return IdentityDecision(
                DEFER, "candidate_pending", session_key=cand.key,
                observations=cand.size, representative=rep)
        if gate.decision == bg.DENY:
            self._drop_candidate(cand)
            self._defer(f"birth_{gate.reason}")
            return IdentityDecision(
                DISCARD, f"birth_{gate.reason}", session_key=cand.key,
                observations=cand.size, representative=rep)
        cod = str(self.code_factory())
        rep = dataclasses.replace(rep) if rep is not None else None
        self.provisional_created += 1
        self.candidate_confirmed += 1
        if gate.tentative:
            self.provisional_tentative += 1
        self._drop_candidate(cand)
        # El mejor candidato de la galería se anota SIEMPRE (aunque el alta sea
        # "allow", no solo en tentativa): es el aviso de posible duplicado que
        # ve el panel y la prioridad de la consolidación. Antes quedaba NULL y
        # un alta con mejor_candidato 0.21-0.31 no mostraba a quién se parecía.
        dup_of = _second_person_of(scores, None) if scores else None
        bg.audit_birth(
            self.ruta, self.local_id, camera_id=str(cand.camera_id or ""),
            path="candidate", decision=gate.decision, reason=gate.reason,
            checks=gate.checks, person=cod,
            flags=bg.current_flags(self.cfg),
            extra={"posible_duplicado_de": dup_of})
        best = cand.best_candidates(int(getattr(self.cfg,
                                                "identity_session_crops", 3)))
        if rep is not None:
            ordered = sorted(
                cand.observations, key=lambda o: o.quality_rank(), reverse=True)
            crops = [o.crop for o in ordered if o.crop]
            rep = dataclasses.replace(
                rep, crop=crops[0] if crops else rep.crop,
                frame=rep.frame or _best_frame(cand.observations))
        return IdentityDecision(
            PROVISIONAL,
            "candidate_confirmed_tentative" if gate.tentative else "candidate_confirmed",
            person=cod, session_key=cand.key,
            observations=cand.size, representative=rep, candidates=best,
            posible_duplicado_de=dup_of)

    def _drop_candidate(self, cand: _Candidate) -> None:
        bucket = self._candidates.get(int(cand.local_id), [])
        keep = [c for c in bucket if c is not cand]
        if keep:
            self._candidates[int(cand.local_id)] = keep
        else:
            self._candidates.pop(int(cand.local_id), None)

    def _enforce_candidate_cap(self, local_id: int) -> None:
        cap = max(1, int(getattr(self.cfg, "identity_candidate_max", 256)))
        bucket = self._candidates.get(int(local_id), [])
        if len(bucket) <= cap:
            return
        for cand in sorted(bucket, key=lambda c: c.last)[:len(bucket) - cap]:
            self._drop_candidate(cand)

    def _prune_candidates(self, now: float, *, local_id: int | None = None) -> None:
        ttl = float(getattr(self.cfg, "identity_candidate_ttl_s", 900.0))
        if ttl <= 0:
            self._candidates.clear()
            return
        for key in list(self._candidates.keys()):
            if local_id is not None and int(key) != int(local_id):
                continue
            keep = []
            for cand in self._candidates[key]:
                if (now - cand.last) > ttl:
                    self.candidate_expired += 1
                    continue
                keep.append(cand)
            if keep:
                self._candidates[key] = keep
            else:
                self._candidates.pop(key, None)

    def _remember_candidate(self, session: _Session) -> None:
        """Convierte una sesión caducada sin match en candidato (no en persona)."""
        rep = session.representative()
        if rep is None:
            return
        if float(rep.face_side) < float(getattr(
                self.cfg, "identity_session_resolve_min_side", 24.0)):
            return
        cand = _Candidate(key=session.key, local_id=session.local_id,
                          camera_id=session.camera_id, created=session.created)
        cand.observations = list(session.observations)
        cand.crops = list(session.crops)
        cand.last = session.last
        bucket = self._candidates.setdefault(int(session.local_id), [])
        bucket.append(cand)
        self._enforce_candidate_cap(session.local_id)

    # -- resolución tardía ----------------------------------------------

    def attach_media(self, session_key: str, obs_key: str,
                     crop=None, frame=None) -> None:
        """Guarda crop y/o frame completo en la observación de la sesión.

        El frame completo se conserva como máximo uno por sesión (ver
        `_attach_observation_media`): si ya hay uno de una observación mejor,
        el nuevo se descarta. También busca en candidatos pendientes para no
        perder la evidencia cuando la observación ya salió de la sesión.
        """
        if not crop and not frame:
            return
        for s in self._sessions.get(session_key, []):
            if _attach_observation_media(s.observations, obs_key, crop, frame):
                if crop and crop not in s.crops:
                    s.crops.append(crop)
                    s.crops = s.crops[-8:]
                return
        for bucket in self._candidates.values():
            for cand in bucket:
                if _attach_observation_media(
                        cand.observations, obs_key, crop, frame):
                    if crop and crop not in cand.crops:
                        cand.crops.append(crop)
                        cand.crops = cand.crops[-8:]
                    return

    def attach_crop(self, session_key: str, obs_key: str, crop) -> None:
        """Compatibilidad: adjunta solo el recorte a la observación."""
        if not crop:
            return
        self.attach_media(session_key, obs_key, crop=crop, frame=None)

    def take_pending(self) -> list[IdentityDecision]:
        out = self.pending
        self.pending = []
        return out

    def _drop_magnet(self, scores: dict[str, float]) -> dict[str, float]:
        """Quita del ranking las galerías incoherentes (imán).

        Solo se mide la coherencia de los candidatos que están en la banda del
        top-1 (coste acotado): una galería contaminada atrae a cualquier cara
        y debe dejar de ser objetivo hasta limpiarse.
        """
        min_coh = float(getattr(self.cfg, "identity_gallery_min_coherence", 0.0))
        purity_on = (bool(getattr(self.cfg, "purity_audit", True))
                     and bool(getattr(self.cfg, "purity_quarantine", True)))
        # V4.4 corrección U04.02: el estado de veto por hilo se reinicia
        # SIEMPRE al entrar, antes de cualquier retorno anticipado. Antes se
        # reiniciaba dentro del try, después del early-return por len<2, de
        # modo que un `top_vetoed=True` de una evaluación anterior contaminaba
        # la siguiente (una única candidata válida quedaba vetada por residuo).
        tls_p = getattr(self, "_tls_purity", None)
        if tls_p is None:
            tls_p = threading.local()
            self._tls_purity = tls_p
        tls_p.top_vetoed = False
        if (min_coh <= 0.0 and not purity_on) or len(scores) < 2:
            return scores
        top = max(scores.values())
        band = [c for c, s in scores.items() if s >= top - 0.20]
        out = dict(scores)
        veto_flag = bool(getattr(self.cfg, "purity_quarantine_veto", False))
        try:
            from motor.core.gallery_health import coherence, purity_suspect
            for c in band:
                encs = self.store.person_encodings(c)
                # `person_encodings` devuelve un ndarray: `encs or []` lanzaba
                # "truth value of an array is ambiguous" y la excepción se
                # absorbía, por lo que la cuarentena NUNCA se aplicaba.
                n_enc = 0 if encs is None else len(encs)
                if min_coh > 0.0 and n_enc >= 4:
                    if coherence(self.store, c) < min_coh:
                        # V4.4 corrección U04.01: con el veto activo una ficha
                        # del top-1 con coherencia baja NO puede desaparecer en
                        # silencio y ceder el match al 2º. Se mantiene en el
                        # ranking y se marca como vetada (decisión DEFER). Antes
                        # este `pop` ocurría ANTES del chequeo de pureza y
                        # anulaba la política de cuarentena.
                        if veto_flag and scores.get(c, 0.0) >= top:
                            tls_p.top_vetoed = True
                        else:
                            out.pop(c, None)
                        continue
                if purity_on and n_enc >= 2:
                    if purity_suspect(self.store, c, float(getattr(
                            self.cfg, "purity_p5", 0.20))):
                        if veto_flag:
                            # V4.3 corrección (1): la ficha en cuarentena NO
                            # desaparece del ranking ni cede el match al 2º;
                            # se marca como vetada para que la decisión se
                            # detenga (DEFER) sin asignar a otra persona.
                            if scores.get(c, 0.0) >= top:
                                tls_p.top_vetoed = True
                        else:
                            out.pop(c, None)
        except Exception:  # noqa: BLE001 — la salud nunca rompe la decisión
            self.gallery_quarantine_errors += 1
            return scores
        return out

    def _late_decision(self, session: _Session
                       ) -> tuple[IdentityDecision | None, bool]:
        """Resuelve una sesión que caduca/cierra.

        Devuelve `(decisión, guardada_como_candidato)`. Si no hay match y la
        política es "confirmed", la evidencia queda como candidato (segundo
        elemento True) y NO se descarta: nada utilizable se pierde.
        """
        cfg = self.cfg
        if not bool(getattr(cfg, "identity_session_resolve", True)):
            return None, False
        rep = session.representative()
        cent = session.centroid()
        if rep is None or cent is None:
            return None, False
        if float(rep.face_side) < float(getattr(
                cfg, "identity_session_resolve_min_side", 24.0)):
            return None, False
        rep = dataclasses.replace(
            rep,
            crop=session.best_crops(1)[0] if session.best_crops(1) else rep.crop,
            frame=rep.frame or session.best_frame())
        session.person = None if session.person is None else session.person
        res = self._score_centroid(cent)
        th, margin = self._thresholds()
        lowq = float(rep.face_side) < float(getattr(
            cfg, "identity_match_min_side", 40.0))
        consensus_ok = True
        if lowq:
            # Cara pequeña: un único pase (o pocas observaciones) no basta
            # para asignar a una identidad. Se exige consenso de la pista y
            # un score de consenso claro; si no, sigue como tentativa/candidato.
            min_obs = max(2, int(getattr(
                cfg, "identity_small_face_consensus_obs", 3)))
            min_score = max(th, float(getattr(
                cfg, "identity_small_face_consensus_threshold", 0.42)))
            consensus_ok = (session.size >= min_obs
                            and float(res.best_score) >= min_score)
        elif float(res.best_score) < float(self.secure_threshold()):
            # Cara grande pero match NO seguro: tampoco un único fotograma
            # puede resolver como late_match (riesgo residual de infiltración).
            min_obs = max(2, int(getattr(cfg, "identity_late_min_obs", 2)))
            consensus_ok = session.size >= min_obs
        if (res.person and float(res.best_score) >= th
                and float(res.best_score) - float(res.second_score) >= margin
                and consensus_ok):
            self.matched += 1
            self.late_resolved += 1
            return IdentityDecision(
                MATCH, "late_match", person=res.person, session_key=session.key,
                score=float(res.best_score), second=float(res.second_score),
                second_person=_second_person_of(res.scores, res.person),
                admission_score=float(res.best_score),
                admission_source="late_match", admission_verified=True,
                observations=session.size, representative=rep), False
        # Sin match: NO se crea persona por una observación aislada (2026-12-07).
        # La evidencia queda como candidato; si la persona reaparece, nace una
        # única vez. `identity_late_birth_policy=always` recupera el alta.
        policy = str(getattr(self.cfg, "identity_late_birth_policy",
                            "confirmed")).strip().lower()
        gate = None
        if policy in ("tentative", "always"):
            gate = self._gate_birth(
                session.observations, rep, path="late",
                age_s=max(0.0, float(session.last) - float(session.created)),
                camera_id=str(session.camera_id or ""),
                torso_fresh=any(o.torso is not None for o in session.observations),
                candidate_scores=res.scores)
            if gate.decision == bg.PENDING or gate.decision == bg.DENY:
                self._remember_candidate(session)
                self.late_birth_suppressed += 1
                return None, True
        if policy == "tentative":
            # Pase sin match claro: NO se pierde. Nace una persona TENTATIVA y
            # se anota a quién se parece (posible duplicado) para que la
            # consolidación automática la fusione cuando haya evidencia. Es el
            # camino que cumple "no perder pasadas" sin asignar a ciegas.
            cod = str(self.code_factory())
            session.person = cod
            self.provisional_created += 1
            self.provisional_tentative += 1
            self.late_resolved += 1
            return IdentityDecision(
                PROVISIONAL, "late_new_tentative", person=cod,
                session_key=session.key, observations=session.size,
                score=float(res.best_score), second=float(res.second_score),
                second_person=_second_person_of(res.scores, cod),
                posible_duplicado_de=_second_person_of(res.scores, cod),
                representative=rep, profile_only=bool(session.frontal_observations(self.cfg) == 0),
                candidates=session.best_candidates(
                    int(getattr(cfg, "identity_session_crops", 3)))), False
        if policy != "always":
            self._remember_candidate(session)
            self.late_birth_suppressed += 1
            return None, True
        cod = str(self.code_factory())
        session.person = cod
        self.provisional_created += 1
        if gate is not None and gate.tentative:
            self.provisional_tentative += 1
        self.late_resolved += 1
        return IdentityDecision(
            PROVISIONAL,
            "late_new_tentative" if (gate is not None and gate.tentative) else "late_new",
            person=cod, session_key=session.key,
            observations=session.size, representative=rep,
            posible_duplicado_de=_second_person_of(res.scores, cod),
            candidates=session.best_candidates(
                int(getattr(cfg, "identity_session_crops", 3)))), False

    def _score_centroid(self, centroid):
        """Puntúa un embedding (centroide de sesión) como una observación."""
        fake = Observation(embedding=centroid, sharpness=999.0, det_score=1.0,
                           face_side=999.0)
        return self._score(fake)

    def _new_low_floor(self) -> float:
        cfg = self.cfg
        mode = str(getattr(cfg, "identity_score_mode", "centroid")
                   or "centroid").strip().lower()
        if mode == "max":
            return float(cfg.new_low_floor)
        return float(cfg.centroid_new_low_floor)

    def _thresholds(self) -> tuple[float, float]:
        """(match_threshold, margin) de la ESCALA en la que se puntúa."""
        cfg = self.cfg
        mode = str(getattr(cfg, "identity_score_mode", "centroid")
                   or "centroid").strip().lower()
        if mode == "max":
            return float(cfg.match_threshold), float(cfg.margin)
        return float(cfg.centroid_match_threshold), float(cfg.centroid_margin)

    def _has_person_session(self, key: str) -> bool:
        """¿La pista ya tiene una provisional abierta (a la que reforzar)?"""
        return any(s.person is not None for s in self._sessions.get(key, []))

    def _block_sessions(self, key: str) -> None:
        """Marca como bloqueadas las sesiones sin identidad de una pista."""
        for s in self._sessions.get(key, []):
            if s.person is None:
                s.blocked = True

    def prescore(self, obs: Observation, camera_id: str):
        """Precálculo puro del coseno contra la galería (fuera del lock).

        V4.3/T03.5: la similitud no muta estado. Se calcula aquí, con la
        instantánea inmutable de FaceStore, y `_score` la reutiliza dentro del
        candado solo si la versión de la galería no ha cambiado; si cambió,
        recalcula exactamente como antes. Mismas entradas ⇒ mismas decisiones.
        """
        try:
            with self.usar_camara(camera_id):
                # Las caras que la puerta de calidad descarta sin más no
                # puntúan contra la galería: no se precálculo nada por ellas.
                if self.quality_reject(obs) is not None:
                    return None
                version = self.store.version()
                result = self._score(obs)
                tls = getattr(self, "_tls_scores", None)
                if tls is None:
                    tls = threading.local()
                    self._tls_scores = tls
                tls.cache = (obs, version, result)
                return result
        except Exception:  # noqa: BLE001 — el precálculo nunca rompe el flujo
            return None

    def _purity_top_vetoed(self) -> bool:
        tls = getattr(self, "_tls_purity", None)
        return bool(getattr(tls, "top_vetoed", False)) if tls is not None else False

    def _score(self, obs: Observation):
        """Puntúa la observación contra la galería según `identity_score_mode`.

        - "max": camino histórico (ClassificationEngine / mejor coseno).
        - "centroid"/"blend": puntúa contra el centroide de cada persona. La
          escala centroid_* se aplica con umbrales EFECTIVOS propios, porque
          sus valores (0.40/0.50/0.05) no son comparables con los de max.
        """
        cfg = self.cfg
        mode = str(getattr(cfg, "identity_score_mode", "centroid")
                   or "centroid").strip().lower()
        pose = obs.pose if bool(getattr(cfg, "identity_pose_aware", True)) else None
        # V4.3/T03.5: reutilizar el precálculo hecho fuera del lock si la
        # instantánea de galería no cambió desde entonces.
        try:
            tls = getattr(self, "_tls_scores", None)
            cache = getattr(tls, "cache", None) if tls is not None else None
            if cache is not None and cache[0] is obs:
                tls.cache = None
                if cache[1] == self.store.version():
                    return cache[2]
        except Exception:  # noqa: BLE001
            pass
        if mode == "max":
            decision = self.engine.decide(DecisionInput(
                embeddings=[obs.embedding],
                pose=pose,
                sharpness=float(obs.sharpness),
                low_quality=(float(obs.face_side) < float(cfg.identity_match_min_side)),
            ))
            return decision.result

        eff = dataclasses.replace(
            cfg,
            match_threshold=cfg.centroid_match_threshold,
            secure_threshold=cfg.centroid_secure_threshold,
            margin=cfg.centroid_margin,
            gray_low=cfg.centroid_gray_low,
            gray_high=cfg.centroid_gray_high,
            new_low_floor=cfg.centroid_new_low_floor,
            admission_cosine=cfg.centroid_admission_cosine,
        )
        # Invariante G2: el suelo seguro SIEMPRE por encima del match.
        eff.secure_threshold = max(eff.secure_threshold, eff.match_threshold + 0.03)

        # B3: con la pose conocida, el ranking es pose-consciente (siempre con
        # fallback global a la galería completa, ver matching.py).
        cent = matching.scores_per_person_centroid(
            obs.embedding, self.store, cfg, pose if cfg.zones_enabled else None)
        if mode == "blend":
            # Anti-imán: media top-k en vez de máximo. Una galería con una cara
            # de cada persona ya no hace match con todas (2026-12-04).
            mx = matching.scores_per_person_topk(
                obs.embedding, self.store,
                k=int(getattr(cfg, "identity_score_topk", 3)))
            w = min(max(float(getattr(cfg, "identity_centroid_w", 0.5)), 0.0), 1.0)
            scores = {cod: float(w * cent.get(cod, 0.0) + (1.0 - w) * mx.get(cod, 0.0))
                      for cod in set(cent) | set(mx)}
        else:
            scores = cent
        # Proyección métrica (F4.2.1): solo si está activa y hay modelo.
        try:
            mode_pj = str(getattr(cfg, "projection", "off") or "off").lower()
            if mode_pj in ("shadow", "active"):
                if not self._projection_loaded:
                    self._projection_loaded = True
                    from motor.core import metric_projection as mp
                    if not str(getattr(cfg, "projection_model", "") or "") \
                            and self.ruta:
                        cand = os.path.join(self.ruta, "deploy", "models",
                                            "projection.json")
                        if os.path.isfile(cand):
                            cfg = dataclasses.replace(
                                cfg, projection_model=cand)
                    self._projection = mp.load_for_cfg(cfg)
                if self._projection is not None:
                    from motor.core import metric_projection as mp
                    proj = mp.scores_per_person(
                        obs.embedding, self.store, self._projection,
                        alpha=float(getattr(cfg, "projection_alpha", 0.5)))
                    if mode_pj == "active":
                        scores = {c: max(float(scores.get(c, 0.0)),
                                         float(proj.get(c, 0.0)))
                                  for c in set(scores) | set(proj)}
                    else:
                        self._log_projection_shadow(proj, scores)
        except Exception:  # noqa: BLE001 — la proyección nunca rompe la decisión
            pass
        # Banco de plantillas galería ∪ evidencia (read-only). Solo cuando el
        # flag está activo; si la evidencia no aporta, el ranking no cambia.
        try:
            from motor.core import template_bank as tb
            if tb.enabled(cfg) and self.ruta and scores:
                if self._template_bank is None:
                    self._template_bank = tb.TemplateBank(
                        self.ruta, self.local_id, self.store, cfg)
                scores = self._template_bank.scores(
                    obs.embedding, self.store.persons(), pose, base=scores)
        except Exception:  # noqa: BLE001 — el banco nunca rompe la decisión
            pass
        scores = self._drop_magnet(scores)
        return matching.decide(scores, eff, sharpness=float(obs.sharpness),
                               pose=None, store=self.store)

    def _compatible_session(self, key: str, obs: Observation) -> _Session | None:
        """Sesión ya abierta que acepta esta observación (no crea ninguna).

        Invariante F2.2.4: una clave de pista (local:cámara:track) apunta como
        máximo a una identidad. Si dos CUERPOS coexisten en el mismo fotograma,
        no se unen aunque el track ID se repita (cruce/ID reciclado): la guarda
        de misma frame manda sobre el ID.
        """
        cos_th = float(self.cfg.identity_session_cos)
        for s in self._sessions.get(key, []):
            if ce.any_same_frame_conflict(obs, s.observations, self.cfg):
                continue
            if s.person is not None and s.add(obs, cos_th):
                return s
        for s in self._sessions.get(key, []):
            if ce.any_same_frame_conflict(obs, s.observations, self.cfg):
                continue
            if s.person is None and not s.blocked and s.add(obs, cos_th):
                return s
        return None

    def _new_session(self, key: str, local_id: int, camera_id: str,
                     obs: Observation, now: float) -> _Session:
        s = _Session(key=key, local_id=local_id, camera_id=camera_id,
                     created=now, last=now,
                     event_id=str(getattr(obs, "event_id", "") or ""),
                     generation=str(getattr(obs, "generation", "") or ""))
        s.add(obs, float(self.cfg.identity_session_cos))
        self._sessions.setdefault(key, []).append(s)
        return s

    def _route(self, key: str, local_id: int, camera_id: str,
               obs: Observation, now: float) -> _Session:
        """Sesión compatible para la observación, creándola si no existe."""
        s = self._compatible_session(key, obs)
        if s is not None:
            return s
        return self._new_session(key, local_id, camera_id, obs, now)

    def _create_provisional(self, session: _Session, obs: Observation,
                            profile_only: bool = False,
                            candidate_scores: dict | None = None,
                            defer_birth: bool = False
                            ) -> IdentityDecision:
        rep = session.representative() or obs
        # V4.4 corrección U03.03/U03.04: diferir el NACIMIENTO hasta que llegue
        # el material HQ (o venza su plazo) ANTES de asignar código, marcar la
        # sesión, incrementar contadores o auditar. Así una decisión pospuesta
        # no deja personas huérfanas, códigos sin publicar ni auditorías
        # incompatibles con el resultado definitivo. No se difiere un perfil.
        if defer_birth and not profile_only:
            self._defer("hq_birth_wait")
            return IdentityDecision(
                DEFER, "hq_birth_wait", session_key=session.key,
                observations=session.size, representative=rep)
        gate = self._gate_birth(
            session.observations, rep,
            path="profile_only" if profile_only else "normal",
            profile_only=profile_only,
            age_s=max(0.0, float(session.last) - float(session.created)),
            camera_id=str(session.camera_id or ""),
            torso_fresh=any(o.torso is not None for o in session.observations),
            candidate_scores=candidate_scores)
        if gate.decision == bg.PENDING:
            self._defer("birth_pending")
            return IdentityDecision(
                DEFER, "birth_pending", session_key=session.key,
                observations=session.size, representative=rep)
        if gate.decision == bg.DENY:
            self._defer(f"birth_{gate.reason}")
            return IdentityDecision(
                DEFER, f"birth_{gate.reason}", session_key=session.key,
                observations=session.size, representative=rep)
        cod = str(self.code_factory())
        session.person = cod
        session.published_rank = rep.quality_rank()
        self.provisional_created += 1
        if profile_only:
            self.profile_created += 1
        if gate.tentative:
            self.provisional_tentative += 1
        reason = "profile_only" if profile_only else (
            "bootstrap" if not self.store.persons() else "new")
        if gate.tentative and not profile_only:
            reason = "new_tentative"
        # Siempre que haya un candidato en el ranking se anota como posible
        # duplicado (aviso + prioridad de consolidación), no solo en tentativa.
        dup_of = None
        if candidate_scores:
            dup_of = _second_person_of(candidate_scores, None)
        bg.audit_birth(
            self.ruta, self.local_id, camera_id=str(session.camera_id or ""),
            path="profile_only" if profile_only else "normal",
            decision=gate.decision, reason=gate.reason, checks=gate.checks,
            person=cod, flags=bg.current_flags(self.cfg),
            extra={"posible_duplicado_de": dup_of})
        # Alta con los 3 mejores embeddings de la sesión, no solo 1: nacer con
        # una sola plantilla congelaba las galerías (p50=1 encoding) y cada
        # pose nueva creaba otra persona. Cada candidato conserva SUS metadatos.
        return IdentityDecision(
            PROVISIONAL, reason,
            person=cod, session_key=session.key, observations=session.size,
            representative=rep, profile_only=profile_only,
            posible_duplicado_de=dup_of,
            candidates=[] if profile_only else session.best_candidates(
                int(getattr(self.cfg, "identity_session_crops", 3))),
        )

    def confirm_profile_session(self, session_key: str, person: str) -> None:
        """La escalera confirmó una persona para una pista de perfil.

        Fija `person` en las sesiones sin identidad de esa pista para que las
        siguientes observaciones se REFUERCEN (no repitan la escalera) y no
        puedan promover una identidad nueva al cerrarse.
        """
        hit = False
        for s in self._sessions.get(session_key, []):
            if s.person is None:
                hit = True
                s.person = person
                rep = s.representative()
                if rep is not None:
                    s.published_rank = rep.quality_rank()
        if hit:
            self.profile_confirmed += 1

    def recover_with_originals(self, observations, *, session_key: str,
                               local_id: int, camera_id: str,
                               idempotency_key: str | None = None,
                               meta: dict | None = None) -> dict:
        """Recupera una pista pendiente con originales de la MISMA pista.

        Es una ruta distinta de ``confirm_with_hq``: esta última solo refuerza
        una sesión que YA tiene persona. Aquí se alimenta la decisión normal
        (con sus puertas de calidad, match, margen y nacimiento vigentes) con
        observaciones diversas; nunca se baja un umbral ni se admite un
        embedding débil. Si no hay consenso suficiente, devuelve ``pending``.
        """
        out: dict = {"status": "rejected", "person": None, "decision": None,
                     "session_key": session_key, "event_id": "",
                     "observations": 0, "reason": ""}
        try:
            meta_d = meta if isinstance(meta, dict) else {}
            if "temporal" in meta_d and str(
                    meta_d.get("temporal") or "") != "demonstrated":
                out["status"] = "provenance_mismatch"
                out["reason"] = ("temporal_"
                                 + str(meta_d.get("temporal") or "unknown"))
                return out
            _results = getattr(self, "_recovery_results", None)
            if _results is None:
                _results = self._recovery_results = collections.OrderedDict()
            terminal = getattr(self, "_hq_confirm_terminal", None)
            if (idempotency_key and isinstance(terminal, dict)
                    and idempotency_key in terminal):
                out["status"] = "terminal_error"
                out["reason"] = str(terminal.get(idempotency_key) or "terminal")
                return out
            if idempotency_key:
                idem = getattr(self, "_hq_confirm_seen", None)
                if idem is None:
                    idem = self._hq_confirm_seen = collections.OrderedDict()
                if idem.get(idempotency_key) == "applied":
                    out["status"] = "duplicate"
                    return out
                pending_idem = idem.get(idempotency_key) == "pending"
                prev = _results.get(idempotency_key)
                if prev is not None:
                    if pending_idem:
                        # Confirmación aún no cerrada por el escritor: una
                        # reentrega simultánea es duplicado, no otro intento.
                        out["status"] = "duplicate"
                        out["reason"] = "pendiente_en_curso"
                        return out
                    if prev.get("status") == "confirmed":
                        # El escritor liberó la clave tras un fallo: se puede
                        # reaplicar la MISMA propuesta (idempotente).
                        return dict(prev)
                    out["status"] = "duplicate"
                    out["reason"] = "pendiente_ya_procesado"
                    return out
                # Un "pending" colgado sin resultado previo no bloquea.
                if pending_idem:
                    idem.pop(idempotency_key, None)
            obs_list = [o for o in (observations or [])
                        if getattr(o, "embedding", None) is not None]
            if not obs_list:
                out["reason"] = "no_embedding"
                return out
            originals = getattr(self, "_recovery_originals", None)
            if originals is None:
                originals = self._recovery_originals = collections.OrderedDict()
            scope = str(idempotency_key or session_key or "")
            seen_here: set[str] = set()
            fed = 0
            last = None
            for idx_o, obs in enumerate(obs_list):
                oid = (getattr(obs, "original_id", None)
                       or getattr(obs, "key", None)
                       or meta_d.get("recovery_original")
                       or f"{session_key}:{idx_o}")
                oid = str(oid)
                if oid in seen_here:
                    # El mismo original dos veces en la misma lista no es un
                    # segundo voto.
                    continue
                seen_here.add(oid)
                prev_scope = originals.get(oid)
                if prev_scope is not None:
                    ps = str(prev_scope)
                    if not ps.startswith("persisted:"):
                        # Consumido en este proceso por esta o por otra
                        # entrega: no se vuelve a alimentar la decisión.
                        continue
                    if ps[len("persisted:"):] != scope:
                        # Persistido por OTRO lote/revisión: sigue siendo
                        # duplicado y no suma consenso.
                        continue
                    # Mismo lote tras reinicio (sesiones en memoria perdidas):
                    # se permite reevaluar una vez la misma propuesta.
                d = self.decide(obs, local_id=int(local_id),
                                camera_id=str(camera_id),
                                session_key=session_key)
                last = d
                fed += 1
                out["observations"] += 1
                originals[oid] = scope
                while len(originals) > 4096:
                    originals.popitem(last=False)
                if d.action in (MATCH, PROVISIONAL, REINFORCE):
                    out.update({"status": "confirmed", "person": d.person,
                                "decision": d, "reason": str(d.reason or "")})
                    if idempotency_key:
                        # Se marca PENDING hasta que el escritor confirme la
                        # aplicación (mismo contrato que confirm_with_hq).
                        idem[idempotency_key] = "pending"
                        pend = getattr(self, "_hq_confirm_pending", None)
                        if pend is None:
                            pend = self._hq_confirm_pending = {}
                        pend[idempotency_key] = {
                            "session_key": session_key,
                            "person": d.person,
                            "source": "recovery",
                        }
                        while len(idem) > 4096:
                            idem.popitem(last=False)
                        _results[idempotency_key] = dict(out)
                        while len(_results) > 4096:
                            _results.popitem(last=False)
                        try:
                            self._hq_ledger_save()
                        except Exception:  # noqa: BLE001
                            pass
                    return out
                if d.action == DISCARD:
                    out["reason"] = str(d.reason or "discard")
            if fed == 0:
                # Todos los originales ya se habían consumido: un duplicado no
                # es consenso nuevo.
                out["status"] = "duplicate_original"
                out["reason"] = "original_ya_consumido"
                return out
            out["status"] = "pending"
            out["decision"] = last
            out["reason"] = str(getattr(last, "reason", "") or "pending")
            if idempotency_key:
                _results[idempotency_key] = dict(out)
                while len(_results) > 4096:
                    _results.popitem(last=False)
            try:
                self._hq_ledger_save()
            except Exception:  # noqa: BLE001
                pass
            return out
        except Exception as exc:  # noqa: BLE001 — nunca romper el worker
            out["reason"] = f"error:{type(exc).__name__}"
            return out

    def confirm_with_hq(self, obs: Observation, *, session_key: str,
                        event_id: str = "", local_id: int | None = None,
                        camera_id: str = "", meta: dict | None = None,
                        idempotency_key: str | None = None) -> dict:
        """V4.4 (U03.01/U03.05): confirma identidad con embedding HQ.

        Contrato:
        - SOLO confirma/refuerza una sesión existente que YA tiene persona.
        - NUNCA crea una persona ni un nacimiento desde HQ.
        - Idempotente por ``idempotency_key``; un duplicado no aplica nada.
        - Respeta la misma compuerta de calidad y umbrales de identidad.
        - Devuelve un dict con ``status`` (``confirmed``/``rejected``/
          ``no_session``/``duplicate``/``stale``), ``person`` y, si procede,
          ``decision`` durable a aplicar (REINFORCE) en el escritor único.

        No muta la sesión hasta validar la coincidencia con la persona de la
        sesión de origen; toda correspondencia ambigua queda sin confirmación.
        """
        out: dict = {"status": "rejected", "person": None, "decision": None,
                     "session_key": session_key, "score": 0.0,
                     "event_id": event_id}
        try:
            idem = getattr(self, "_hq_confirm_seen", None)
            if idem is None:
                idem = collections.OrderedDict()
                self._hq_confirm_seen = idem
            # V4.7 B05: una clave en estado terminal (tombstone durable) no
            # puede volver a confirmarse ni publicarse.
            terminal = getattr(self, "_hq_confirm_terminal", None)
            if idempotency_key and isinstance(terminal, dict) \
                    and idempotency_key in terminal:
                out["status"] = "terminal_error"
                out["reason"] = str(terminal.get(idempotency_key) or "terminal")
                return out
            if idempotency_key and idempotency_key in idem:
                self.hq_confirm_duplicates = int(
                    getattr(self, "hq_confirm_duplicates", 0)) + 1
                out["status"] = "duplicate"
                return out
            # V4.6 F03/F05: la correspondencia temporal debe ser DEMOSTRADA.
            # `unknown` no puede convertirse en valido en ningun consumidor.
            meta_d = meta if isinstance(meta, dict) else {}
            if "temporal" in meta_d:
                if str(meta_d.get("temporal") or "") != "demonstrated":
                    self.hq_confirm_rejected = int(
                        getattr(self, "hq_confirm_rejected", 0)) + 1
                    self.hq_confirm_temporal_rejected = int(
                        getattr(self, "hq_confirm_temporal_rejected", 0)) + 1
                    out["status"] = "provenance_mismatch"
                    out["reason"] = ("temporal_" + str(
                        meta_d.get("temporal") or "unknown"))
                    return out
            # Solo sesiones ya abiertas con persona; nunca nacimiento por HQ.
            sessions = self._sessions.get(session_key, [])
            persons = {s.person for s in sessions if s.person is not None}
            if not persons:
                self.hq_confirm_no_session = int(
                    getattr(self, "hq_confirm_no_session", 0)) + 1
                out["status"] = "no_session"
                return out
            if len(persons) > 1:
                # Ambigüedad: dos sujetos distintos en la misma pista → sin
                # confirmación (corrección U03.01).
                self.hq_confirm_rejected = int(
                    getattr(self, "hq_confirm_rejected", 0)) + 1
                self.hq_confirm_ambiguous = int(
                    getattr(self, "hq_confirm_ambiguous", 0)) + 1
                out["status"] = "rejected"
                return out
            # V4.5 F04/D03: validación de PROCEDENCIA antes de cualquier
            # mutación. Una clave de sesión no basta: local/cámara/evento/
            # generación/pista/sesión cerrada/fecha deben ser coherentes.
            prov_err = self._hq_provenance_error(
                obs, sessions, session_key=session_key,
                local_id=local_id, camera_id=camera_id,
                event_id=event_id, meta=meta)
            if prov_err:
                self.hq_confirm_rejected = int(
                    getattr(self, "hq_confirm_rejected", 0)) + 1
                self.hq_confirm_provenance_rejected = int(
                    getattr(self, "hq_confirm_provenance_rejected", 0)) + 1
                out["status"] = "provenance_mismatch"
                out["reason"] = prov_err
                out["decision"] = None
                return out
            person = next(iter(persons))
            # Compuerta de calidad (misma política que el pase normal).
            if self.quality_reject(obs) is not None:
                self.hq_confirm_rejected = int(
                    getattr(self, "hq_confirm_rejected", 0)) + 1
                out["status"] = "rejected"
                return out
            # Coincidencia del embedding HQ con la persona de la sesión.
            score = self._score_person(obs, person)
            out["score"] = float(score)
            if float(score) < float(self.secure_threshold()):
                self.hq_confirm_rejected = int(
                    getattr(self, "hq_confirm_rejected", 0)) + 1
                out["status"] = "rejected"
                return out
            # V4.6 F06/A07: AMBIGÜEDAD DE RANKING ALTERNATIVO. La persona de
            # la sesión debe ser inequívocamente la mejor coincidencia: si
            # otra identidad empata, casi empata (margen) o supera el umbral
            # de forma plausible, no se confirma.
            alt_err = self._hq_alt_ambiguity(obs, person, float(score))
            if alt_err:
                self.hq_confirm_rejected = int(
                    getattr(self, "hq_confirm_rejected", 0)) + 1
                self.hq_confirm_ambiguous = int(
                    getattr(self, "hq_confirm_ambiguous", 0)) + 1
                out["status"] = "ambiguous"
                out["reason"] = alt_err
                return out
            # V4.5 F03/D02 (actualizado V4.6): la evaluación NO confirma ni
            # aplica nada todavía. Se registra como PROPUESTA PENDIENTE
            # (estado "pending", persistida en el ledger durable): un reintento
            # antes de la confirmación durable sigue siendo "duplicate", pero
            # un fallo real del escritor la libera para reintento.
            if idempotency_key:
                idem[idempotency_key] = "pending"
                while len(idem) > 4096:
                    idem.popitem(last=False)
                self._hq_ledger_save()
            out["status"] = "confirmed"
            out["person"] = person
            # Propuesta de refuerzo (decisión durable) si el HQ mejora el
            # representante. NO se muta la sesión hasta que el escritor
            # confirme la aplicación.
            ses = [s for s in sessions if s.person == person]
            if ses and obs.quality_rank() > ses[0].published_rank:
                out["decision"] = IdentityDecision(
                    REINFORCE, "hq_confirm", person=person,
                    session_key=session_key, score=float(score),
                    representative=obs, admission_score=float(score),
                    admission_source="hq_confirm", admission_verified=True)
            if idempotency_key:
                pend = getattr(self, "_hq_confirm_pending", None)
                if pend is None:
                    pend = {}
                    self._hq_confirm_pending = pend
                pend[idempotency_key] = {
                    "session_key": session_key,
                    "person": person,
                    "score": float(score),
                }
                if len(pend) > 4096:
                    for _k in list(pend)[:-4096]:
                        pend.pop(_k, None)
                self._hq_ledger_save()
            return out
        except Exception:  # noqa: BLE001 — nunca rompe la decisión normal
            out["status"] = "rejected"
            return out

    def _hq_alt_ambiguity(self, obs: Observation, person: str,
                          score: float) -> str:
        """V4.6 F06/A07: motivo si otra identidad compite con `person`.

        Conservador: exige que la persona de la sesion sea inequivocamente la
        mejor coincidencia. Devuelve '' si no hay alternativa plausible.
        """
        try:
            persons = []
            try:
                persons = [str(p) for p in (self.store.persons() or [])]
            except Exception:  # noqa: BLE001
                persons = []
            others = [p for p in persons if p != str(person)]
            if not others:
                return ""
            thr = float(self.secure_threshold())
            margin = float(getattr(self.cfg, "hq_assist_alt_margin", 0.05)
                           or 0.05)
            best_other = -1.0
            best_other_p = ""
            for cod in others:
                sc = float(self._score_person(obs, cod))
                if sc > best_other:
                    best_other, best_other_p = sc, cod
            if best_other < 0.0:
                return ""
            # Plantillas identicas / empate practicamente exacto.
            if abs(best_other - score) <= 1e-6 and score >= thr:
                return f"empate_con_{best_other_p}"
            # Segunda identidad plausible por encima del umbral.
            if best_other >= thr:
                return f"alternativa_sobre_umbral_{best_other_p}"
            # Margen insuficiente frente al segundo candidato.
            if (score - best_other) < margin:
                return f"margen_insuficiente_{best_other_p}"
            return ""
        except Exception:  # noqa: BLE001 — no verificable -> ambiguo
            return "ranking_no_verificable"

    def _hq_mark_terminal(self, idempotency_key: str, reason: str = "") -> None:
        """V4.7 B05: persiste tombstone terminal durable y acotado."""
        try:
            if not idempotency_key:
                return
            term = getattr(self, "_hq_confirm_terminal", None)
            if term is None:
                term = collections.OrderedDict()
                self._hq_confirm_terminal = term
            term[str(idempotency_key)] = str(reason or "terminal")
            while len(term) > 4096:
                term.popitem(last=False)
            idem = getattr(self, "_hq_confirm_seen", None)
            if isinstance(idem, dict):
                idem.pop(idempotency_key, None)
            pend = getattr(self, "_hq_confirm_pending", None)
            if isinstance(pend, dict):
                pend.pop(idempotency_key, None)
            attempts = getattr(self, "_hq_confirm_attempts", None)
            if isinstance(attempts, dict):
                attempts.pop(idempotency_key, None)
        except Exception:  # noqa: BLE001
            return

    def release_hq_confirmation(self, idempotency_key: str | None, *,
                                applied: bool, reason: str = "") -> dict:
        """V4.5 F03/D02: cierra una confirmación HQ tras el escritor.

        - ``applied=True``: el escritor persistió el resultado -> la operación
          pasa a CONFIRMADA (se cuenta y se actualiza la sesión).
        - ``applied=False``: fallo real del escritor -> se RETIRA la clave de
          idempotencia para que la misma operación pueda reintentarse; nunca
          se cuenta como confirmada.
        """
        out = {"ok": False, "state": "unknown"}
        try:
            if not idempotency_key:
                return out
            idem = getattr(self, "_hq_confirm_seen", None)
            if idem is None:
                idem = collections.OrderedDict()
                self._hq_confirm_seen = idem
            pend = getattr(self, "_hq_confirm_pending", None)
            if pend is None:
                pend = {}
                self._hq_confirm_pending = pend
            attempts = getattr(self, "_hq_confirm_attempts", None)
            if attempts is None:
                attempts = self._hq_confirm_attempts = {}
            info = pend.get(idempotency_key)
            if not applied:
                # Liberar: reintento permitido, sin cuenta de exito.
                pend.pop(idempotency_key, None)
                if idem.get(idempotency_key) == "pending":
                    idem.pop(idempotency_key, None)
                # V4.6 F03/A09: un fallo PERMANENTE debe terminar en estado
                # terminal explicito, sin publicacion ficticia y sin memoria
                # creciente (la clave deja de acumularse).
                if str(reason or "") in ("permanent_error", "permanente",
                                         "terminal_error"):
                    attempts.pop(idempotency_key, None)
                    self._hq_mark_terminal(idempotency_key, reason)
                    self.hq_confirm_terminal_error = int(
                        getattr(self, "hq_confirm_terminal_error", 0)) + 1
                    self._hq_ledger_save()
                    out.update({"ok": True, "state": "terminal_error",
                                "reason": reason})
                    return out
                tries = int((attempts.get(idempotency_key) or {}).get(
                    "n", 0)) + 1
                max_tries = int(getattr(
                    self.cfg, "hq_confirm_max_retries", 5) or 5)
                if tries >= max_tries:
                    attempts.pop(idempotency_key, None)
                    self._hq_mark_terminal(idempotency_key, reason)
                    self.hq_confirm_terminal_error = int(
                        getattr(self, "hq_confirm_terminal_error", 0)) + 1
                    self._hq_ledger_save()
                    out.update({"ok": True, "state": "terminal_error",
                                "reason": reason, "tries": tries})
                    return out
                attempts[idempotency_key] = {"n": tries}
                if len(attempts) > 4096:
                    for _k in list(attempts)[:-4096]:
                        attempts.pop(_k, None)
                self.hq_confirm_failed = int(
                    getattr(self, "hq_confirm_failed", 0)) + 1
                self._hq_ledger_save()
                out.update({"ok": True, "state": "released",
                            "reason": reason, "tries": tries})
                return out
            # V4.7 B05: status=confirmed pero decision=None (no mejora de
            # representante) -> resuelto durable sin publicar foto nueva, sin
            # dejar la clave pending para siempre.
            if str(reason or "") == "no_change":
                idem[idempotency_key] = "applied"
                while len(idem) > 4096:
                    idem.popitem(last=False)
                pend.pop(idempotency_key, None)
                attempts.pop(idempotency_key, None)
                self.hq_confirm_no_change = int(
                    getattr(self, "hq_confirm_no_change", 0)) + 1
                self._hq_ledger_save()
                out.update({"ok": True, "state": "resolved_no_change"})
                return out
            # Aplicado: confirmación durable.
            if idem.get(idempotency_key) == "applied":
                # Un duplicado durable NO es un fallo: se informa como tal.
                attempts.pop(idempotency_key, None)
                self._hq_ledger_save()
                out.update({"ok": True, "state": "duplicate"})
                return out
            idem[idempotency_key] = "applied"
            while len(idem) > 4096:
                idem.popitem(last=False)
            pend.pop(idempotency_key, None)
            attempts.pop(idempotency_key, None)
            if info is not None:
                sk = info.get("session_key")
                person = info.get("person")
                obs = info.get("obs")
                for s in self._sessions.get(sk, []):
                    if (s.person == person and obs is not None
                            and obs.quality_rank() > s.published_rank):
                        s.published_rank = obs.quality_rank()
                        self.reinforced = int(
                            getattr(self, "reinforced", 0)) + 1
                        break
            self.hq_confirm_confirmed = int(
                getattr(self, "hq_confirm_confirmed", 0)) + 1
            self._hq_ledger_save()
            out.update({"ok": True, "state": "applied"})
            return out
        except Exception:  # noqa: BLE001
            return out

    def _hq_provenance_error(self, obs: Observation, sessions,
                             *, session_key: str, local_id: int | None,
                             camera_id: str, event_id: str,
                             meta: dict | None) -> str:
        """Devuelve el motivo de contradicción de procedencia, o '' si OK.

        Conservador: solo rechaza ante una contradicción DEMOSTRABLE. Un campo
        ausente no se interpreta como contradicción (compatibilidad).
        """
        try:
            meta = meta if isinstance(meta, dict) else {}
            if not session_key or not str(session_key).strip():
                return "contexto_incompleto"
            parts = str(session_key).split(":")
            if len(parts) < 2 or any(p == "" for p in parts):
                return "contexto_incompleto"
            # Coherencia interna de la clave (local:camara:track) con la sesión.
            key_local = None
            try:
                key_local = int(parts[0])
            except (TypeError, ValueError):
                key_local = None
            key_cam = str(parts[1])
            first = sessions[0] if sessions else None
            for s in sessions:
                if key_local is not None and int(s.local_id) != key_local:
                    return "session_key_incoherente"
                if str(s.camera_id) != key_cam:
                    return "session_key_incoherente"
            if first is None:
                return "contexto_incompleto"
            # Local.
            if local_id is not None:
                try:
                    if int(local_id) != int(first.local_id):
                        return "local_distinto"
                except (TypeError, ValueError):
                    return "contexto_incompleto"
            # Cámara (parámetro y de la observación).
            if camera_id and str(camera_id) != str(first.camera_id):
                return "camara_distinta"
            obs_cam = getattr(obs, "camera_id", "")
            if obs_cam and str(obs_cam) != str(first.camera_id):
                return "camara_distinta"
            # Evento.
            want_ev = str(event_id or meta.get("event_id") or "")
            obs_ev = str(getattr(obs, "event_id", "") or "")
            ev_session = str(getattr(first, "event_id", "") or "")
            if ev_session:
                for cand_ev in (want_ev, obs_ev):
                    if cand_ev and cand_ev != ev_session:
                        return "evento_distinto"
            # Generación.
            want_gen = str(meta.get("generation") or "")
            obs_gen = str(getattr(obs, "generation", "") or "")
            gen_session = str(getattr(first, "generation", "") or "")
            if gen_session:
                for cand_gen in (want_gen, obs_gen):
                    if cand_gen and cand_gen != gen_session:
                        return "generacion_distinta"
            # Pista.
            track = str(meta.get("track_key") or "")
            if track and track != str(first.key):
                return "pista_distinta"
            # Sesión cerrada.
            if bool(meta.get("session_closed")) or getattr(
                    first, "closed", False):
                return "sesion_cerrada"
            # Fecha incompatible (solo si el llamador aporta la fecha esperada).
            ev_ts = meta.get("event_ts")
            if ev_ts is not None:
                try:
                    tol = float(getattr(self.cfg, "hq_assist_max_age_s",
                                        10.0) or 10.0)
                    if abs(float(obs.ts) - float(ev_ts)) > tol:
                        return "fecha_incompatible"
                except (TypeError, ValueError):
                    return "contexto_incompleto"
            # Contexto incompleto declarado explícitamente (ruta productiva:
            # el worker aporta SIEMPRE estos metadatos; un tests que no los
            # pase no los exige). V4.6 F05.
            if bool(meta.get("require_complete")):
                if local_id is None or not camera_id:
                    return "contexto_incompleto"
                if not want_ev and not obs_ev:
                    return "contexto_incompleto"
                if not track:
                    return "contexto_incompleto"
                if ev_ts is None:
                    return "contexto_incompleto"
                if not obs_gen:
                    return "contexto_incompleto"
                if "session_closed" not in meta:
                    return "contexto_incompleto"
            return ""
        except Exception:  # noqa: BLE001 — no verificable -> rechazar
            return "procedencia_no_verificable"

    def _score_person(self, obs: Observation, person: str) -> float:
        """Coseno máximo del embedding de `obs` contra las plantillas de
        `person` en la galería. 0.0 si no hay plantillas."""
        try:
            encs = self.store.person_encodings(person)
            if encs is None or len(encs) == 0:
                return 0.0
            emb = np.asarray(obs.embedding, dtype=np.float32)
            ne = float(np.linalg.norm(emb))
            if ne <= 1e-9:
                return 0.0
            emb = emb / ne
            best = 0.0
            for v in np.asarray(encs, dtype=np.float32):
                nv = float(np.linalg.norm(v))
                if nv <= 1e-9:
                    continue
                best = max(best, float(np.dot(emb, v / nv)))
            return best
        except Exception:  # noqa: BLE001
            return 0.0

    def revert_provisional(self, session_key: str, person: str) -> None:
        """Deshace una provisional cuya publicación FALLÓ.

        `_create_provisional` fija `session.person` antes de publicar. Si el
        sink no aplica la foto, la sesión quedaría apuntando a un código que no
        existe en la galería ni en la BD y arrastraría esas observaciones. Se
        revierte para que la pista pueda volver a decidir limpiamente.
        """
        for s in self._sessions.get(session_key, []):
            if s.person == person:
                s.person = None
                s.published_rank = (-1.0, -1.0)
                self.provisional_created = max(0, self.provisional_created - 1)
                self.reverted += 1
                return

    def _reinforce(self, session: _Session,
                   obs: Observation) -> IdentityDecision:
        # Se publica solo cuando la nueva observación mejora la representante:
        # refuerza sin inflar el álbum con fotos redundantes.
        publish = obs.quality_rank() > session.published_rank
        if publish:
            session.published_rank = obs.quality_rank()
            self.reinforced += 1
        else:
            self.reinforce_skipped += 1
        return IdentityDecision(
            REINFORCE if publish else DEFER,
            "reinforce" if publish else "reinforce_skipped",
            person=session.person, session_key=session.key,
            observations=session.size,
            representative=obs if publish else session.representative(),
            admission_score=float(getattr(session, "last_add_cos", 0.0) or 0.0),
            admission_source="session_reinforce",
            admission_verified=(
                float(getattr(session, "last_add_cos", 0.0) or 0.0)
                >= float(self.cfg.identity_session_cos)),
        )

    # -- cierre y expiración --------------------------------------------

    def close(self, session_key: str) -> list[IdentityDecision]:
        """Cierra las sesiones de una pista: promueve o descarta lo acumulado."""
        out: list[IdentityDecision] = []
        sessions = self._sessions.pop(session_key, [])
        # V4.6 F05: marcar la sesion como cerrada antes de cualquier promocion
        # (procedencia: una sesion cerrada no puede confirmarse por HQ).
        for _s in sessions:
            try:
                _s.closed = True
            except Exception:  # noqa: BLE001
                pass
        # V4.6 F05/F08: cancelar esperas HQ pendientes de esta pista al cerrar
        # la sesion (resultado terminal explicito).
        try:
            cb = getattr(self, "on_session_closed", None)
            if callable(cb):
                cb(str(session_key))
        except Exception:  # noqa: BLE001
            pass
        for s in sessions:
            if s.person is not None:
                continue
            rep = s.representative()
            if rep is None:
                continue
            if s.ready(self.cfg):
                out.append(self._create_provisional(s, rep))
                continue
            late, stored = self._late_decision(s)
            if late is not None:
                out.append(late)
                continue
            if stored:
                # Quedó como candidato: no es un descarte.
                continue
            self.discarded += 1
            reason = R_SMALL_FACE_EXISTS if s.blocked else R_NO_EVIDENCE
            self.discard_reasons[reason] = (
                self.discard_reasons.get(reason, 0) + 1)
            out.append(IdentityDecision(
                DISCARD, reason, session_key=session_key,
                observations=s.size, representative=rep,
            ))
        return out

    def _expire(self, now: float, *, local_id: int | None = None) -> None:
        """Caduca sesiones sin actividad: se descartan (nunca quedan colgando).

        Nota: una sesión "lista" ya se promovió en `decide()`, así que aquí solo
        quedan sesiones sin evidencia suficiente.
        """
        ttl = float(self.cfg.identity_session_ttl_s)
        if ttl <= 0:
            return
        self._prune_candidates(now, local_id=local_id)
        for key in list(self._sessions.keys()):
            keep: list[_Session] = []
            for s in self._sessions[key]:
                if local_id is not None and s.local_id != int(local_id):
                    keep.append(s)
                    continue
                if (now - s.last) <= ttl:
                    keep.append(s)
                    continue
                if s.person is None:
                    # 2026-12-04: una sesión que caduca NO se tira. Se resuelve
                    # (match por centroide / provisional de la pista) y se
                    # publica desde el worker con el mejor recorte guardado.
                    late, stored = self._late_decision(s)
                    if late is not None:
                        self.pending.append(late)
                        continue
                    if stored:
                        # Evidencia conservada como candidato (no se descarta).
                        continue
                    self.discarded += 1
                    self.discard_reasons[R_EXPIRED] = (
                        self.discard_reasons.get(R_EXPIRED, 0) + 1)
            if keep:
                self._sessions[key] = keep
            else:
                self._sessions.pop(key, None)

    # -- estado ---------------------------------------------------------

    def tick(self, now: float | None = None, *, local_id: int | None = None) -> int:
        """Caduca sesiones/candidatos SIN depender de que llegue otra cara.

        `_expire` solo se ejecutaba dentro de `decide()`: en una cámara o franja
        tranquila, una sesión abierta podía quedarse sin publicar indefinidamente
        (y con ella el pase). El worker llama a este método periódicamente y
        publica lo que devuelva `take_pending()`.

        Devuelve el nº de sesiones resueltas que quedaron en `pending`.
        """
        before = len(self.pending)
        self._expire(self.clock() if now is None else float(now), local_id=local_id)
        return len(self.pending) - before

    def flush(self) -> int:
        """Cierra TODAS las sesiones abiertas (parada del servicio / despliegue).

        Sin esto, un reinicio de `rf-stream` tiraba las sesiones y candidatos en
        memoria: pases ya vistos que nunca llegaban a publicarse.
        """
        resueltas = 0
        for key in list(self._sessions.keys()):
            for d in self.close(key) or []:
                if d is not None:
                    self.pending.append(d)
                    resueltas += 1
        return resueltas

    # -- persistencia de candidatos -------------------------------------

    def candidates_to_dict(self) -> dict:
        """Serializa el pool de candidatos (sin recortes ni frames: pesan).

        Los campos se enumeran explícitamente: `crop` y `frame` de las
        observaciones son bytes JPEG en memoria y NUNCA se persisten.

        Formato v2: lista plana con `local_id`/`camera_id` en cada entrada (el
        pool en memoria está indexado por local). El v1 tenía exactamente la
        misma forma, así que un estado v1 se carga sin pérdida: la migración a
        la estructura por local ocurre en memoria al cargar.
        """
        out = []
        for _local, bucket in self._candidates.items():
            for c in bucket:
                obs = []
                for o in c.observations:
                    try:
                        emb = [float(v) for v in _as_vector(o.embedding)]
                    except Exception:  # noqa: BLE001
                        continue
                    entry = {
                        "embedding": emb, "sharpness": float(o.sharpness),
                        "det_score": float(o.det_score), "face_side": float(o.face_side),
                        "pose": o.pose, "ts": float(o.ts), "key": o.key,
                        "camera_id": o.camera_id, "yaw": float(o.yaw),
                        "pitch": float(o.pitch),
                    }
                    bbox = getattr(o, "bbox", None)
                    if bbox:
                        entry["bbox"] = [float(v) for v in bbox]
                    for name in ("frame_w", "frame_h"):
                        val = float(getattr(o, name, 0.0) or 0.0)
                        if val:
                            entry[name] = val
                    torso = getattr(o, "torso", None)
                    if torso is not None:
                        try:
                            entry["torso"] = [float(v) for v in np.asarray(
                                torso, dtype=np.float32).ravel()]
                        except (TypeError, ValueError):
                            pass
                    sil = getattr(o, "sil", None)
                    if sil is not None:
                        try:
                            entry["sil"] = [float(v) for v in np.asarray(
                                sil, dtype=np.float32).ravel()]
                        except (TypeError, ValueError):
                            pass
                    obs.append(entry)
                if not obs:
                    continue
                out.append({
                    "key": c.key, "local_id": int(c.local_id),
                    "camera_id": str(c.camera_id), "created": float(c.created),
                    "last": float(c.last), "observations": obs,
                })
        return {"version": 2, "candidates": out}

    def load_candidates(self, data: dict | None) -> int:
        """Restaura candidatos persistidos (tolerante a datos corruptos).

        Acepta el formato v1 (claves por cámara en el estado viejo, la lista
        serializada ya era plana) y el v2: en ambos casos se reconstruye el
        pool POR LOCAL en memoria sin perder candidatos.
        """
        if not isinstance(data, dict):
            return 0
        n = 0
        last_local = None
        for d in data.get("candidates") or []:
            try:
                cand = _Candidate(key=str(d["key"]), local_id=int(d["local_id"]),
                                  camera_id=str(d["camera_id"]),
                                  created=float(d["created"]))
                cand.last = float(d.get("last") or cand.created)
                for o in d.get("observations") or []:
                    emb = np.asarray(o["embedding"], dtype=np.float32)
                    if emb.size == 0:
                        continue
                    cand.observations.append(Observation(
                        embedding=emb, sharpness=float(o.get("sharpness") or 0.0),
                        det_score=float(o.get("det_score") or 0.0),
                        face_side=float(o.get("face_side") or 0.0),
                        pose=o.get("pose"), ts=float(o.get("ts") or 0.0),
                        key=str(o.get("key") or ""),
                        camera_id=str(o.get("camera_id") or ""),
                        yaw=float(o.get("yaw") or 0.0),
                        pitch=float(o.get("pitch") or 0.0),
                        bbox=_as_list(o.get("bbox")),
                        frame_w=float(o.get("frame_w") or 0.0),
                        frame_h=float(o.get("frame_h") or 0.0),
                        torso=_as_array(o.get("torso")),
                        sil=_as_array(o.get("sil"))))
            except (KeyError, TypeError, ValueError):
                continue
            if not cand.observations:
                continue
            self._candidates.setdefault(int(cand.local_id), []).append(cand)
            last_local = int(cand.local_id)
            n += 1
        if last_local is not None:
            self._enforce_candidate_cap(last_local)
        return n

    def record_admission(self, accepted: bool, reason: str) -> None:
        """Registra el resultado de una admisión a galería (la aplica el worker)."""
        self.admission_reasons[reason] = self.admission_reasons.get(reason, 0) + 1
        if accepted:
            self.admitted += 1
        else:
            self.admission_rejected += 1

    def stats(self) -> dict:
        activas = sum(len(v) for v in self._sessions.values())
        return {
            "matched": self.matched,
            "provisional_created": self.provisional_created,
            "provisional_reinforced": self.reinforced,
            "reinforce_skipped": self.reinforce_skipped,
            "deferred": self.deferred,
            "discarded": self.discarded,
            "small_face_blocked": self.small_face_blocked,
            "small_face_kept": self.small_face_kept,
            "dup_group_matches": self.dup_group_matches,
            "small_face_matched": self.small_face_matched,
            "profile_created": self.profile_created,
            "provisional_reverted": self.reverted,
            "profile_confirmed": self.profile_confirmed,
            "late_resolved": self.late_resolved,
            "late_birth_suppressed": self.late_birth_suppressed,
            "provisional_tentative": self.provisional_tentative,
            "candidate_confirmed": self.candidate_confirmed,
            "candidate_expired": self.candidate_expired,
            "candidates_active": sum(len(v) for v in self._candidates.values()),
            "pool_unified": self.pool_unified,
            "gallery_quarantine_errors": self.gallery_quarantine_errors,
            "defer_reasons": dict(self.defer_reasons),
            "pending_publications": len(self.pending),
            "discard_reasons": dict(self.discard_reasons),
            "encodings_admitted": self.admitted,
            "encodings_rejected": self.admission_rejected,
            "admission_reasons": dict(self.admission_reasons),
            "sessions_active": activas,
            "birth_checked": self.birth_checked,
            "birth_allowed": self.birth_allowed,
            "birth_pending": self.birth_pending,
            "birth_tentative": self.birth_tentative,
            "birth_denied": self.birth_denied,
            "birth_by_path": dict(self.birth_by_path),
            "evidence_states": dict(self.evidence_states),
            # V4.6 F03/F05/F06/F08: contadores de la confirmacion HQ directa y
            # estado del ledger durable.
            "hq_confirm_confirmed": int(getattr(
                self, "hq_confirm_confirmed", 0)),
            "hq_confirm_rejected": int(getattr(self, "hq_confirm_rejected", 0)),
            "hq_confirm_failed": int(getattr(self, "hq_confirm_failed", 0)),
            "hq_confirm_duplicates": int(getattr(
                self, "hq_confirm_duplicates", 0)),
            "hq_confirm_no_session": int(getattr(
                self, "hq_confirm_no_session", 0)),
            "hq_confirm_provenance_rejected": int(getattr(
                self, "hq_confirm_provenance_rejected", 0)),
            "hq_confirm_ambiguous": int(getattr(
                self, "hq_confirm_ambiguous", 0)),
            "hq_confirm_temporal_rejected": int(getattr(
                self, "hq_confirm_temporal_rejected", 0)),
            "hq_confirm_terminal_error": int(getattr(
                self, "hq_confirm_terminal_error", 0)),
            "hq_confirm_ledger_keys": len(getattr(
                self, "_hq_confirm_seen", {}) or {}),
            "hq_confirm_pending_keys": len(getattr(
                self, "_hq_confirm_pending", {}) or {}),
        }


def _default_code(n: int = 25) -> str:
    """Código de identidad con el mismo alfabeto/formato que el clasificador."""
    import secrets
    import string

    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))
