"""Configuración central del motor (sustituye a los ~36 argv mágicos del código legacy).

Los umbrales de matching se calibraron con datos reales de videovigilancia (2026-08-18):
el coseno genuino (misma persona) en recortes de cámara es ~0.32-0.38, por lo que los
valores iniciales (0.45/0.35) fragmentaban identidades. Ver NFR-ACC en docs/specs/01.

La cascada de fusión (F0-F7) añade capas por fases; cada una con su feature-flag para
poder activarla/desactivarla en producción sin tocar código. Los pesos-prior iniciales
son los acordados: cara=0.60, torso=0.15, llm=0.25 (la capa LLM agrupa vlm_local+openai).
"""
from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field

from .env import (
    get, get_bool, get_bool_pref, get_float, get_float_pref, get_int,
    get_int_pref)


def _env_pref_str(ruta, nombre: str, defecto: str = "") -> str:
    raw = os.environ.get(nombre)
    if raw is not None and str(raw).strip() != "":
        return str(raw).strip()
    return str(get(ruta, nombre, defecto) or "").strip()


def _env_pref_bool(ruta, nombre: str, defecto: bool) -> bool:
    """Booleano de config: ``os.environ`` (units) > `.env` > default."""
    raw = os.environ.get(nombre)
    if raw is not None and str(raw).strip() != "":
        return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")
    return get_bool(ruta, nombre, defecto)


def _env_pref_int(ruta, nombre: str, defecto: int) -> int:
    raw = os.environ.get(nombre)
    if raw is not None and str(raw).strip() != "":
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            pass
    return get_int(ruta, nombre, defecto)


def _env_pref_float(ruta, nombre: str, defecto: float) -> float:
    raw = os.environ.get(nombre)
    if raw is not None and str(raw).strip() != "":
        try:
            return float(raw)
        except (TypeError, ValueError):
            pass
    return get_float(ruta, nombre, defecto)

# ---------------------------------------------------------------------------
# Parámetros de reconocimiento AJUSTABLES POR CÁMARA (docs/specs/31)
# ---------------------------------------------------------------------------
# Estos umbrales dependen de la INSTALACIÓN FÍSICA (altura, inclinación/pitch,
# distancia, óptica, fps, iluminación), no del modelo: una cámara en el techo
# ve las caras con pitch alto y una cámara lejana las ve de 30 px. Se guardan
# por cámara en `camaras.calib` (JSON) y `Config.for_camera()` los superpone
# sobre la configuración global (override de cámara > .env > default código).
#
# Los umbrales de COSENO (match/secure/margin/gray/centroid) NO están aquí: se
# calibran sobre el modelo/población con el ritual E y siguen siendo globales.
CALIB_CAMARA_TIPOS: dict[str, type] = {
    # Tamaño de cara (px del bbox en el frame nativo)
    "face_min_side": int,
    "match_min_face_side": int,
    "identity_min_face_side": float,
    "identity_match_min_side": float,
    "identity_gallery_min_side": float,
    "identity_admit_min_side": float,
    "identity_birth_min_side": float,
    "sr_embed_min_face": int,
    "face_restore_min_side": int,
    # Pose (grados). El "frontal" de una cámara alta NO es 0°: depende del montaje.
    "pitch_frontal": float,
    "identity_max_pitch": float,
    "pose_valid_pitch": float,
    "pose_valid_yaw": float,
    "pose_valid_roll": float,
    "yaw_frontal": float,
    "yaw_45": float,
    "yaw_90": float,
    "identity_birth_max_yaw": float,
    "identity_match_max_yaw": float,
    # Nitidez / confianza del detector (óptica, enfoque, luz, compresión)
    "min_sharpness": float,
    "capture_min_sharpness": float,
    "identity_min_sharpness": float,
    "identity_excellent_sharpness": float,
    "identity_min_det_score": float,
    "identity_min_emb_norm": float,
    "identity_admit_min_score": float,
    # Calidad de nacimiento con una sola observación (gradiente normalizado)
    "birth_min_quality_grad": float,
    # Pistas / sesiones (fps y flujo de gente de esa cámara)
    "identity_track_iou": float,
    "identity_track_center_dist": float,
    "identity_track_max_age_s": float,
    "identity_session_ttl_s": float,
}

# Rango admitido de cada override (un valor fuera de rango se descarta, nunca se
# aplica "tal cual": una errata no puede dejar el motor sin identidades).
CALIB_CAMARA_RANGOS: dict[str, tuple[float, float]] = {
    "face_min_side": (16, 400),
    "match_min_face_side": (16, 400),
    "identity_min_face_side": (10, 400),
    "identity_match_min_side": (16, 400),
    "identity_gallery_min_side": (16, 400),
    "identity_admit_min_side": (16, 400),
    "identity_birth_min_side": (16, 400),
    "sr_embed_min_face": (32, 512),
    "face_restore_min_side": (16, 512),
    "pitch_frontal": (0, 60),
    "identity_max_pitch": (5, 80),
    "pose_valid_pitch": (10, 90),
    "pose_valid_yaw": (10, 120),
    "pose_valid_roll": (10, 90),
    "yaw_frontal": (5, 45),
    "yaw_45": (10, 60),
    "yaw_90": (30, 100),
    "identity_birth_max_yaw": (5, 90),
    "identity_match_max_yaw": (10, 120),
    "min_sharpness": (0, 500),
    "capture_min_sharpness": (0, 500),
    "identity_min_sharpness": (0, 500),
    "identity_excellent_sharpness": (0, 500),
    "identity_min_det_score": (0.05, 0.99),
    "identity_min_emb_norm": (0.0, 30.0),
    "identity_admit_min_score": (0.05, 1.0),
    "birth_min_quality_grad": (0.0, 500.0),
    "identity_track_iou": (0.0, 1.0),
    "identity_track_center_dist": (0.0, 3.0),
    "identity_track_max_age_s": (0.0, 60.0),
    "identity_session_ttl_s": (0.0, 3600.0),
}


@dataclass
class Config:
    # --- detección ---
    # det_size 640 -> 1280: la cámara graba 1080p y las caras lejanas miden
    # ~30-90 px; a 640 el detector las pierde. A 1280 se detectan caras mucho
    # más pequeñas (coste ~4x en CPU, amortizado por el muestreo face-every).
    min_det_score: float = 0.4
    det_size: int = 1280
    # P3 (tiempo real): detección en DOS NIVELES. Si activo, antes de la pasada
    # cara (det_size) se hace una pasada BARATA a `two_stage_det_size`; solo si
    # esa pasada encuentra cara se ejecuta la pasada completa. Ahorra el 89 % del
    # coste (RetinaFace) en frames sin cara. OJO: puede bajar recall (la pasada
    # barata ve menos) -> gate `motor/eval`. Default OFF.
    two_stage_det: bool = False
    two_stage_det_size: int = 640
    # det_size para CROPS de cara ya recortados (clasificador + re-embedding):
    # la imagen es pequeña (~85-130 px), subirla a 1280 solo desperdicia CPU.
    crop_det_size: int = 640
    # A2 (spec 34): det_size de la PRIMERA pasada del worker de stream. 640 es
    # el default medido (~460 ms/frame); el `.env` puede bajarlo (448-512) para
    # ganar ritmo sin tocar el resto del motor. Solo lo usa `stream_runner`.
    stream_det_low: int = 640                 # RF_STREAM_DET_LOW
    # V4.12: det_size de la PASADA ALTA del stream (frame completo cada N
    # negativas y respaldo del escalado). 0 = usar `det_size` (1280). Medido
    # en dev: 1280 = 2,39 s de CPU/llamada, 960 = 1,20 s (~mitad) con alcance
    # casi igual; el escalado por recorte sigue a 640 para las caras pequeñas.
    stream_det_high: int = 0                  # RF_STREAM_DET_HIGH

    # --- A1 (spec 34): escalado sobre el RECORTE de la cara ---
    # Una cara que necesita la segunda pasada (lado < escalate_face_side o
    # det_score < escalate_score) ya no re-analiza el frame completo a 1280
    # (~1573 ms): se recorta a su alrededor, se amplía hasta que la cara mida
    # ~`escalate_target_side` px y se analiza a 640 (~460 ms). Ahorro medido:
    # ~1573 - 2*460 ≈ 640 ms por escalado.
    # Margen relativo por lado sobre el bbox: 1.2 => caja de 3.4x el lado.
    escalate_margin: float = 1.2              # RF_ESCALATE_MARGIN
    # Lado objetivo (px) de la cara DENTRO del recorte (ArcFace alinea a 112).
    escalate_target_side: float = 112.0       # RF_ESCALATE_TARGET_SIDE
    # Tope del lado mayor del recorte para no encarecer resize/memoria.
    escalate_max_crop: int = 640              # RF_ESCALATE_MAX_CROP

    # --- A3 (spec 34): perfilado barato por etapa del worker ---
    # Con RF_PROFILE=1 el worker acumula tiempos por etapa (decode, detección,
    # embed, decide, admit, encode, publish) y los expone en
    # `stats()["profile_ms"]`. Desactivado no mide nada (ni perf_counter).
    profile_enabled: bool = False             # RF_PROFILE

    # --- F2: zonas de caras autocalibradas (spec 34) ---
    # Cada cámara aprende DÓNDE aparecen las caras (mapa de calor) y el detector
    # recorta esa zona a resolución NATIVA: una cara de 30 px en 1080p ya no se
    # reduce a ~10 px. Sin modelo `ready` el comportamiento es EXACTAMENTE el
    # actual (frame completo en dos etapas 640/1280).
    facezone_enabled: bool = True             # RF_FACEZONE_ENABLED
    # Evidencia mínima para activar la zona: nº de caras y horas distintas.
    facezone_min_faces: int = 50              # RF_FACEZONE_MIN_FACES
    facezone_min_hours: int = 3               # RF_FACEZONE_MIN_HOURS
    # Exploración: 1 de cada N candidatos se analiza el frame COMPLETO para no
    # quedarse ciego si la escena cambia (0 = nunca explorar).
    facezone_explore_every: int = 10          # RF_FACEZONE_EXPLORE_EVERY
    # Factor de ampliación máximo del recorte (lado objetivo / mediana de lado).
    facezone_upscale_max: float = 2.5         # RF_FACEZONE_UPSCALE_MAX
    facezone_max_zones: int = 3               # RF_FACEZONE_MAX_ZONES
    # Lado objetivo (px) al que se quiere llevar la cara mediana del recorte.
    facezone_target_side_px: float = 64.0     # RF_FACEZONE_TARGET_SIDE

    # --- calidad de imagen ---
    # 80 -> 55: las caras lejanas (pocos px) tienen varianza de Laplaciano baja
    # y con 80 se descartaban antes de poder aplicar SR. 55 sigue filtrando
    # desenfoque real pero admite caras pequeñas aprovechables.
    # 55 -> 70 (2026-08-26): la clasificación fallaba porque se decidía sobre
    # caras borrosas/pequeñas con embeddings ruidosos. 70 filtra el desenfoque
    # real que produce falsos match/new (ver NFR-ACC).
    min_sharpness: float = 70.0      # varianza Laplaciano mínima (vigilancia)
    # Tamaño mínimo (lado mayor, px) de la cara para ser admitida en matching/
    # galería. Por debajo, la cara tiene tan poca información que el embedding
    # ArcFace es poco fiable -> se descarta (nopasafiltros) en vez de decidir.
    face_min_side: int = 52
    # Fase 2 (guardia de información): lado mayor mínimo de la cara para poder
    # MATCH/ADMITIR en una identidad EXISTENTE. Por debajo, el embedding ArcFace
    # es NO discriminativo (medido en prod: caras de 52-85 px daban cos 0.83-0.85
    # entre personas distintas) -> la cara es "baja información" y se trata como
    # low_quality (provisional/revisión), NUNCA como match. Es independiente de
    # `face_min_side` (suelo histórico de captura/admisión).
    match_min_face_side: int = 96
    frontal_yaw_tol: float = 35.0
    frontal_pitch_tol: float = 25.0

    # --- matching (similitud coseno, embeddings L2-normalizados) ---
    # ENDURECIDO 2026-09-01 (anti-mezcla): dos personas "que se parecen" en
    # videovigilancia alcanzan hasta coseno ~0.43 (falso merge real: visitante 75
    # mezcló 2 personas con puente cruzado 0.43). Todos los umbrales se suben por
    # encima de esa banda del impostor: ante la duda se prefiere crear una persona
    # duplicada a mezclar caras (precisión sobre recall).
    secure_threshold: float = 0.55   # >= esto: match seguro (impostor máx observado 0.43)
    match_threshold: float = 0.48    # >= esto: match si la diferencia con el 2º >= margin
    margin: float = 0.07             # separación frente al 2º para evitar confusión
    group_threshold: float = 0.50    # intra-batería: >= esto = misma persona en la escena

    # --- refinamiento autoaprendizaje (F1): galerías limpias ---
    # Sub-clustering coherente: dentro de un clúster de batería, un miembro
    # permanece con el representativo solo si coseno >= cluster_confirm. Evita
    # que dos personas juntas en la escena se mezclen en una galería (union-find
    # transitivo enlazaba caras ajenas: impostor p95 ~0.36, máx real 0.43).
    # ENDURECIDO 2026-09-01: 0.55 separa el par real mezclado (cruzado 0.43).
    cluster_confirm: float = 0.55
    # Admisión individual: un encoding solo entra en la galería de la persona
    # asignada si su mejor similitud contra esa persona >= admission_cosine
    # (y, con zones_enabled, contra una pose comparable). Evita que una cara
    # ajena agrupada por transitividad contamine la galería y provoque falsos
    # match posteriores (agregación max).
    admission_cosine: float = 0.48
    admission_pose_aware: bool = True
    # Fase 2 (guardia de margen): para admitir una cara en la galería de una
    # identidad EXISTENTE no basta con superar admission_cosine contra ESA
    # persona: además, la ventaja sobre la MEJOR persona externa (max de los
    # cosenos excluyendo a la asignada) debe ser >= admission_margin. Evita que
    # una cara ambigua que "se parece a todas" contamine la identidad asignada.
    admission_margin: float = 0.05

    # --- scoring por centroide (configurable, default = comportamiento histórico) ---
    # La calibración sobre datos reales mostró que el `max` (mejor coseno contra
    # cualquier encoding) separa mal: genuino mediana 0.363 vs impostor 0.258.
    # Puntuar contra el CENTROIDE de la galería mejora la separación: genuino
    # 0.402 vs impostor 0.186. Default "max" (retrocompatible); "centroid" o
    # "blend" activan la escala nueva con sus umbrales centroid_*.
    face_score_mode: str = "max"          # RF_FACE_SCORE_MODE: max|centroid|blend
    face_centroid_w: float = 0.7          # RF_FACE_CENTROID_W (solo en blend)

    # --- agrupación temporal ---
    batch_seconds: float = 6.0       # ventana para agrupar fotos de un mismo evento

    # --- procesa_video.py ---
    dedup_cosine: float = 0.97       # salta caras casi idénticas a las ya guardadas
    face_every: int = 2              # muestreo: analiza 1 de cada N frames (más muestras MF-SR/HQ)
    # Filtro previo de caras (gate): antes del bucle principal se miran `face_gate_samples`
    # frames a `face_gate_det_size`. Si no hay ninguna cara, el clip se procesa igual para
    # CRUCES (barato) pero se salta la inferencia de caras (89 % del coste). Medido en banco:
    # 48 % de los clips no tienen cara, con un coste de ~0,8 s por clip.
    face_gate: bool = False
    face_gate_det_size: int = 640
    face_gate_samples: int = 3

    # --- Fase 2 (recall): separar "capturar" de "admitir" ---
    # En la extracción NO se descarta una cara por nitidez/tamaño (eso decidía
    # perder a la persona para siempre): se guarda igualmente y el clasificador
    # decide. `capture_keep_all` mantiene este comportamiento; el suelo
    # `capture_min_sharpness` solo evita guardar puro ruido. La admisión a la
    # galería sigue rigiéndose por min_sharpness/face_min_side/admission_cosine.
    capture_keep_all: bool = True
    capture_min_sharpness: float = 20.0   # suelo de captura (mucho más laxo que min_sharpness=70)
    capture_min_det_score: float = 0.3    # min_score de RetinaFace en extracción (menos estricto que 0.4)

    # --- RAM-gate (clasificador.py) ---
    # Si la memoria disponible (MemAvailable) baja de este umbral, el clasificador
    # duerme y no procesa: evita que 12 instancias de insightface pidan RAM a la vez
    # (p. ej. mientras autotube renderiza en la misma máquina) y dispare el OOM killer.
    ram_min_free_gb: float = 2.0

    # --- store (face_enc_v2) ---
    max_encodings_per_person: int = 500

    # --- super-resolución (nitidez de caras pequeñas, motor/core/superres.py) ---
    sr_enabled: bool = True
    sr_model: str = "compact"      # "compact" (realesr-general-x4v3, ~2-5 s/cara, recomendado prod)
                                   # "x4plus" (RealESRGAN_x4plus, mejor calidad, ~30 s/cara en CPU)
    sr_target_side: int = 512      # lado mayor objetivo de la CARA en la foto final (se
                                   # super-muestrea x4 y se reduce a este objetivo; acotado a 4x)
    sr_min_side: int = 320         # solo SR si el lado mayor del crop es < esto (caras pequeñas)
    min_display_side: int = 512    # DEPRECATED / NO-OP: el antiguo top-up LANCZOS4 de display
                                   # hasta este lado ya no se aplica (`_topup_display` es no-op).
                                   # Se conserva el campo por compatibilidad (tests/overrides);
                                   # la nitidez la aporta `sr_target_side` (SR x4 sobre la cara).
    # SR-before-embedding: caras con lado mayor < esto se super-resuelven ANTES de
    # recalcular el embedding ArcFace (mejora real del matching, no solo visual).
    sr_embed_min_face: int = 96

    # --- super-resolución multi-frame (MF-SR) ---
    # OFF por defecto: se prefiere un ÚNICO frame nítido y cercano (selección por
    # nitidez x área) sobre la fusión de varios, que con alineación imperfecta
    # puede dar ligero desenfoque. Se mantiene como opt-in (RF_SR_MF_ENABLED=1).
    sr_mf_enabled: bool = True
    sr_mf_k: int = 8                # nº de crops a alinear/fusionar por cara
    sr_mf_min_face: int = 128       # solo fusionar si el lado mayor de la cara < esto

    # --- restauración facial GFPGAN (motor/core/gfpgan.py) ---
    sr_face_enabled: bool = True   # prior facial: caras naturales de 512 px sin pixelado
    sr_face_weight: float = 0.30   # mezcla salida GFPGAN / entrada SR (identidad; None no aplica)
                                   # 0.70 -> 0.30 (2026-08-26): 0.70 sobre-restauraba y producía
                                   # el efecto "fantasma"/ceroso en gafas y caras pequeñas.
    # A3 gate: SOLO se restaura la cara con GFPGAN si su lado mayor ORIGINAL (en
    # el crop de entrada, antes del SR) es >= este umbral. Las caras diminutas
    # (< umbral) se dejan con el SR genérico (píxel real) en vez de dejar que
    # GFPGAN alucine rasgos: menos "fantasma", identidad más honesta.
    # Default 96 -> 48 (A, 2026-09-28): la foto del panel (HQ) debe recibir
    # GFPGAN también en caras pequeñas recuperadas por SR; el gate de 96 las
    # dejaba sin restaurar y el panel mostraba caras pixeladas.
    # Stream → foto HQ: el stream encola frames (busto + bbox) al worker único
    # rf-photo; el panel recibe la versión restaurada por el contrato *.hq.
    stream_hq_enabled: bool = True            # RF_STREAM_HQ_ENABLED
    stream_hq_frames: int = 4                 # RF_STREAM_HQ_FRAMES
    # Espera antes de encolar la foto HQ: da tiempo a que la pista sume frames
    # (si hay >=2 se encola antes; si no, al vencer este plazo con 1 frame).
    stream_hq_flush_s: float = 2.0            # RF_STREAM_HQ_FLUSH_S
    # La restauración generativa (GFPGAN) no puede cambiar la identidad: si el
    # embedding de la cara restaurada se aleja del original, se guarda sin
    # restauración (solo SR).
    photo_identity_check: bool = True         # RF_PHOTO_IDENTITY_CHECK
    photo_identity_min_cos: float = 0.35      # RF_PHOTO_IDENTITY_MIN_COS
    face_restore_min_side: int = 48

    # --- spec 50: calidad de captura (sin bajar umbrales) ---
    # Fase 1: se mejora la señal que entra al detector/embedding, no las puertas.
    prefilter_enabled: bool = True            # RF_PREFILTER (denoise+Lanczos)
    prefilter_denoise: bool = True            # RF_PREFILTER_DENOISE
    prefilter_max_side: float = 1280.0        # RF_PREFILTER_MAX_SIDE
    stream_cand_jpeg_q: int = 94              # RF_STREAM_CAND_JPEG_Q (antes 80)
    stream_quality_selector: bool = True      # RF_STREAM_QUALITY_SELECTOR
    body_redetect_enabled: bool = True        # RF_BODY_REDETECT
    body_redetect_upscale: float = 2.5        # RF_BODY_REDETECT_UPSCALE
    body_redetect_max_side: float = 1280.0    # RF_BODY_REDETECT_MAX_SIDE
    # Fase 2: captura RTSP main en sesión caliente (pool).
    hq_capture_enabled: bool = True           # RF_HQ_CAPTURE
    hq_max_concurrent: int = 2                # RF_HQ_MAX_CONCURRENT
    # V4.6 F03: asistencia HQ DIRECTA (sin modo sombra productivo). La
    # confirmación se evalua, valida y APLICA con el escritor unico.
    hq_identity_assist: bool = True            # RF_HQ_IDENTITY_ASSIST
    hq_assist_min_analysis_side: float = 40.0  # RF_HQ_ASSIST_MIN_ANALYSIS_SIDE
    hq_assist_wait_birth_s: float = 4.0        # RF_HQ_ASSIST_WAIT_BIRTH_S
    hq_assist_max_age_s: float = 10.0          # RF_HQ_ASSIST_MAX_AGE_S
    hq_assist_require_same_track: bool = True  # RF_HQ_ASSIST_REQUIRE_SAME_TRACK
    hq_assist_require_hq_offer: bool = True    # RF_HQ_ASSIST_REQUIRE_HQ_OFFER
    # V4.6 F03/A09: la ruta sombra productiva queda RETIRADA. El flag existe
    # solo como override de compatibilidad y su default es OFF; cuando esta
    # OFF (default) la confirmacion se aplica directamente.
    hq_assist_shadow: bool = False             # RF_HQ_ASSIST_SHADOW (off)
    # H2: el HQ (cara del principal, resolución nativa) decide identidad.
    # off: solo confirma; shadow: cuenta cuántas veces habría decidido;
    # active: decide como observación normal (puede hacer match o crear).
    hq_first_mode: str = "off"                 # RF_HQ_FIRST
    # V4.6 F06/A07: margen minimo frente al segundo candidato para confirmar
    # por HQ. Un empate o casi-empate con otra identidad es ambiguo -> rechazo.
    hq_assist_alt_margin: float = 0.05         # RF_HQ_ASSIST_ALT_MARGIN
    # V4.6 F03/A09: tras N fallos reales de escritor, la confirmacion HQ pasa a
    # estado TERMINAL explicito (sin publicacion ficticia ni memoria creciente).
    hq_confirm_max_retries: int = 5            # RF_HQ_CONFIRM_MAX_RETRIES
    hq_window_s: float = 3.0                  # RF_HQ_WINDOW_S
    hq_fps: float = 4.0                       # RF_HQ_FPS
    hq_cooldown_s: float = 2.0                # RF_HQ_COOLDOWN_S
    hq_keepalive_s: float = 20.0              # RF_HQ_KEEPALIVE_S
    hq_open_timeout_ms: int = 8000            # RF_HQ_OPEN_TIMEOUT_MS
    hq_max_crop_side: float = 640.0           # RF_HQ_MAX_CROP_SIDE (coste de inferencia)
    # V4.9: captura HQ HISTÓRICA (búfer comprimido del stream principal).
    hq_history_enabled: bool = False          # RF_HQ_HISTORY
    hq_history_window_s: float = 45.0         # RF_HQ_HISTORY_WINDOW_S (min 30)
    hq_history_max_window_s: float = 60.0     # RF_HQ_HISTORY_MAX_WINDOW_S
    hq_history_post_s: float = 2.5            # RF_HQ_HISTORY_POST_S
    hq_history_clock_tol_s: float = 0.9       # RF_HQ_HISTORY_CLOCK_TOL_S
    hq_history_max_age_s: float = 120.0       # RF_HQ_HISTORY_MAX_AGE_S
    hq_history_require_geometry: bool = True  # RF_HQ_HISTORY_REQUIRE_GEOMETRY
    # Recuperación multifotograma durable (opt-in; vacío = desactivada).
    recovery_spool_root: str = ""             # RF_RECOVERY_SPOOL_ROOT
    recovery_max_members: int = 4             # RF_RECOVERY_MAX_MEMBERS
    recovery_scheduler_max_executions: int = 4  # RF_RECOVERY_MAX_PER_WINDOW
    contextual_corroboration_mode: str = "off"  # RF_CONTEXTUAL_CORROBORATION
    # Umbrales PROPIOS de la métrica de ropa hist_grid_v1 (0..1). No son
    # umbrales faciales ni se trasladan desde la escala coseno.
    contextual_min_similarity: float = 0.80     # RF_CONTEXTUAL_MIN_SIMILARITY
    contextual_min_margin: float = 0.05         # RF_CONTEXTUAL_MIN_MARGIN
    # V4/S09: recuperación retrospectiva HQ (imágenes anteriores al disparo).
    retro_max_age_s: float = 60.0             # RF_F4_RETRO_MAX_AGE_S
    retro_jpeg_q: int = 92                    # RF_F4_RETRO_JPEG_Q
    retro_post_wait_s: float = 0.5            # RF_F4_RETRO_POST_WAIT_S
    retro_post_wait_max_s: float = 1.5        # RF_F4_RETRO_POST_WAIT_MAX_S
    # Fase 4: rescate asíncrono con doble embedding (reglas conservadoras).
    # V4/S01: el rescate es opcional y nace OFF; solo se activa explícitamente
    # (entorno de proceso > `.env` > default) en su sesión de validación.
    rescue_enabled: bool = False              # RF_RESCUE
    rescue_min_frames: int = 1                # RF_RESCUE_MIN_FRAMES
    rescue_min_cos: float = 0.45              # RF_RESCUE_MIN_COS (orig vs SR)
    rescue_min_score: float = 0.60            # RF_RESCUE_MIN_SCORE
    rescue_max_queue: int = 64                # RF_RESCUE_MAX_QUEUE
    rescue_max_age_s: float = 30.0            # RF_RESCUE_MAX_AGE_S (TTL material)
    rescue_max_load: float = 6.0              # RF_RESCUE_MAX_LOAD (loadavg1)
    rescue_breaker_fails: int = 50            # RF_RESCUE_BREAKER_FAILS
    rescue_max_retries: int = 1               # RF_RESCUE_MAX_RETRIES
    rescue_retry_delay_s: float = 0.0          # RF_RESCUE_RETRY_DELAY_S
    rescue_fusion: bool = True                # RF_RESCUE_FUSION
    rescue_fusion_min_frames: int = 3         # RF_RESCUE_FUSION_MIN_FRAMES
    rescue_fusion_max_residual: float = 0.35  # RF_RESCUE_FUSION_MAX_RESIDUAL
    rescue_fusion_min_corr: float = 0.25      # RF_RESCUE_FUSION_MIN_CORR
    # Fase 5: asignación tentativa por apariencia (torso).
    apariencia_enabled: bool = True           # RF_APARIENCIA
    apariencia_min_cos: float = 0.80          # RF_APARIENCIA_MIN_COS
    apariencia_max_age_s: float = 120.0       # RF_APARIENCIA_MAX_AGE_S
    # Fase 3: calidad combinada aprendida (p_fiable). No baja umbrales: exige
    # una probabilidad alta combinando lado/nitidez/confianza/faceness.
    calidad_fiable_enabled: bool = True       # RF_CALIDAD_FIABLE
    calidad_fiable_min: float = 0.85          # RF_CALIDAD_FIABLE_MIN
    calidad_fiable_model: str = ""            # RF_CALIDAD_FIABLE_MODEL
    # Guarda automática: si en la ventana reciente la proporción de decisiones
    # aceptadas por p_fiable supera este tope, la vía se pausa (umbral laxo).
    calidad_fiable_max_ratio: float = 0.25    # RF_CALIDAD_FIABLE_MAX_RATIO
    calidad_fiable_window: int = 200          # RF_CALIDAD_FIABLE_WINDOW

    # --- foto final de busto (display) ---
    # La foto que se muestra en el panel se genera desde un crop de busto (torso
    # real nítido) y solo la región de la cara se restaura con GFPGAN. La cara
    # ocupa ~busto_face_fill del encuadre (vs 0.70 del auto-zoom anterior).
    busto_enabled: bool = True
    busto_face_fill: float = 0.40    # fracción del encuadre que ocupa la cara
    busto_min_pad: int = 16          # pad mínimo (px) alrededor de la cara
    busto_w_face: float = 3.0        # ancho del crop de busto en veces el ancho de la cara
    busto_h_face: float = 4.5        # alto del crop de busto en veces el alto de la cara
    busto_head_pad: float = 0.6      # margen sobre la cabeza (pelo) en veces el alto de la cara
    # B (2 caras en el mismo busto): el crop de busto puede contener a OTRA
    # persona. Para la foto final se elige la cara con mayor coseno contra la
    # persona del sub-clúster (no la de mayor det_score); si ninguna supera este
    # umbral se cae al crop tight (cara correcta garantizada).
    display_face_min_cosine: float = 0.6

    # C (2026-10-01): evidencia "Frame original" real. guardar_cara conserva el
    # frame nativo UNA VEZ POR FOTOGRAMA (no por cara) en <cam>_frame/, que el
    # clasificador publica en photo_evidence/ en lugar del crop mayor (~112 px).
    # El crop nativo no se usa para matching (identidad intacta): solo evidencia.
    # Rediseño 2026-10-02: acotado en tamaño y calidad para no llenar el disco
    # mientras el clasificador va con retraso (antes: 1080p q90 por cara = 17 GB).
    save_original_frame: bool = True   # RF_SAVE_ORIGINAL_FRAME
    evidence_max_side: int = 1280      # RF_EVIDENCE_MAX_SIDE: lado mayor del frame de evidencia
    evidence_jpeg_quality: int = 80    # RF_EVIDENCE_JPEG_QUALITY: calidad JPEG de la evidencia

    # --- foto final HQ (progresiva): fast (compact) -> HQ (sr_model_photo) ---
    # La foto rápida (compact) aparece al instante; si hq_enabled, un hilo de
    # fondo genera la versión HQ (sr_model_photo) y el panel la "autonitida"
    # sin recargar. Los embeddings/matching SIEMPRE usan `sr_model` (compact).
    sr_model_photo: str = "compact"  # modelo SR de la foto final (HQ)
                                   # x4plus -> compact (2026-08-26): con la máquina a
                                   # loadavg ~50, x4plus (~30-45 s/cara) no terminaba y las
                                   # fotos se quedaban en la versión "rápida" pixelada para
                                   # siempre. compact (realesr-general-x4v3, ~2-5 s/cara)
                                   # termina siempre y es el MISMO modelo del embedding.
    hq_enabled: bool = True          # generar la versión HQ progresiva
    hq_max_workers: int = 1          # nº máx de trabajos HQ concurrentes (CPU)

    # --- throttling del worker HQ (motor/photo_worker.py) ---
    # C (2026-09-28): el worker único compite por CPU/disco con autotube. Dos
    # gates de admisión evitan que la cola HQ ahogue la máquina:
    #  - hq_load_max: si la carga media de 1 min (loadavg) lo supera, el worker
    #    duerme en vez de inferir (0.0 = sin gate de carga).
    #  - hq_max_queue: tope de cola en disco; si se supera se descartan los jobs
    #    MÁS ANTIGUOS (fotos que el panel ya mostró en versión rápida).
    hq_load_max: float = 0.0         # RF_HQ_MAX_LOAD (0 = sin gate de loadavg)
    hq_max_queue: int = 300          # RF_HQ_MAX_QUEUE

    # --- SR-before-embedding (superres.enhance_embedding) ---
    # Flag para poder desactivar el re-embedding sobre crop SR (que el propio
    # código documenta como "plastificante"). Default True (comportamiento
    # actual); la validación (motor/eval) decide si conviene dejarlo o no.
    sr_embed_enabled: bool = True

    # --- encuadre de la cara (auto-zoom hacia la cara en la foto guardada) ---
    face_fill: float = 0.70        # fracción del encuadre que debe ocupar la cara
    face_min_pad: int = 8          # pad mínimo (px) para no cortar frente/barbilla

    # --- enrolamiento ---
    # Nitidez mínima de las caras admitidas en el registro. 80 -> 95 (2026-09-01):
    # las caras "algo borrosas" ensuciaban la galería y bajaban la tasa de acierto.
    # Se deja un valor intermedio para probar en producción.
    enrollment_min_sharpness: float = 95.0
    # Poses admitidas en el enrolamiento. Se conservan frontal + giros moderados
    # (45°) + arriba/abajo; se DESCARTAN los perfiles 90° (pi/pd, "casi de espaldas")
    # y `other` (pose degenerada), que producían embeddings ruidosos y baja acierto.
    min_poses: list[str] = field(default_factory=lambda: ["f", "m45i", "m45d", "arr", "aba"])

    # --- pose label (yaw/pitch en grados) ---
    yaw_frontal: float = 15.0
    yaw_45: float = 22.5
    yaw_90: float = 67.5
    pitch_frontal: float = 20.0
    # Validación de pose: por encima de estos valores (o si la pose no es
    # finita) la estimación NO es fiable. Una pose no fiable se trata como
    # "desconocida" (no enruta ni filtra pose-conscientemente).
    pose_valid_yaw: float = 100.0
    pose_valid_pitch: float = 45.0
    pose_valid_roll: float = 60.0

    # ------------------------------------------------------------------
    # MOTOR DE DECISIÓN SITUACIONAL (reenfoque A+B) — fusion.py + router.py
    # La decisión ya NO es una media ponderada: cada situación elige qué
    # capa es AUTORIDAD (cara/perfil), cuáles CONFIRMAN por ACUERDO (silueta
    # en perfil/ángulos) y cuáles corroboran/vetan en la zona gris.
    # ------------------------------------------------------------------

    # --- feature-flags (activación gradual vía .env) ---
    cascade_enabled: bool = False       # motor situacional (reemplaza la decisión binaria)
    torso_enabled: bool = False         # capa L1b torso/ropa (apoyo)
    attributes_enabled: bool = False    # apariencia visible estructurada (solo apoyo)
    attributes_weight: float = 0.02     # deliberadamente bajo; nunca autoridad
    silueta_enabled: bool = True        # capa geométrica L1c (acuerdo en perfil/ángulos)
    # Fase 2 (silueta degradada): si False, la silueta se REGISTRA pero no
    # confirma ni veta (nunca decide). La evidencia medida (0.9+ entre personas
    # distintas) la inhabilita como co-autoridad/veto hasta recalibrarla.
    silueta_confirm_enabled: bool = False
    perfil_layer_enabled: bool = True   # matching pose-consciente (perfil) — ya en L1a
    zones_enabled: bool = True          # matching pose-consciente en L1a (activado por defecto)
    vlm_enabled: bool = False
    openai_enabled: bool = False
    external_provider_allowed: bool = False

    # --- umbrales operativos (ENDURECIDOS 2026-09-01 anti-mezcla; override .env) ---
    secure_threshold: float = 0.55      # s1 >= esto: match seguro (NUNCA new)
    match_threshold: float = 0.48       # s1 >= esto: match si margen/confirmación
    margin: float = 0.07                # separación top1-top2 (decisión binaria L1a)
    gray_low: float = 0.38              # s < esto con confianza alta => evidencia en contra
    gray_high: float = 0.55             # confirmación: capa de apoyo >= esto corrobora
    escalate_band: float = 0.03         # candidatos a >= top1 - banda ("podría-ser-la-misma")

    # --- banda baja (anti-fragmentación de perfiles/espaldas, 2026-08-21) ---
    # ENDURECIDO 2026-09-01: suelo 0.15 -> 0.30 y corroboración solo si las capas
    # coinciden con gray_high (0.55) y confianza mínima alta. La banda [0.30, 0.48)
    # exige un acuerdo MUY fuerte de capas independientes antes de asociar a top1.
    new_low_floor: float = 0.30         # s1 < esto => "new" directo sin corroboración
    low_band_min_agreements: int = 2    # capas independientes que deben coincidir

    # --- umbrales de la escala CENTROIDE (solo si face_score_mode != "max") ---
    # Calibrados sobre datos reales: genuino centroide mediana 0.402 vs impostor
    # 0.186 -> match 0.40 deja fuera el impostor y secure 0.50 exige separación
    # clara. En modo "max" estos valores se LEEN (auditoría) pero NO se aplican:
    # los umbrales efectivos y sus overrides RF_* históricos quedan intactos.
    # 2026-12-07 (spec 34): benchmark sobre 229 fotos etiquetadas: misma persona
    # media 0,38-0,40 (p10 0,25) vs distinta p99 0,15. Con 0,40 el 31 % de las
    # personas ya conocidas (galería de 1 foto) nacían de nuevo. 0,32 + margen
    # 0,08: 81 % reconocidas con 1 foto / 96 % con 3, 0 falsos en simulación.
    centroid_match_threshold: float = 0.32     # RF_CENTROID_MATCH_THRESHOLD
    centroid_secure_threshold: float = 0.45    # RF_CENTROID_SECURE_THRESHOLD
    centroid_margin: float = 0.08              # RF_CENTROID_MARGIN
    centroid_admission_cosine: float = 0.40    # RF_CENTROID_ADMISSION_COSINE
    centroid_gray_low: float = 0.25            # RF_CENTROID_GRAY_LOW
    centroid_gray_high: float = 0.42           # RF_CENTROID_GRAY_HIGH
    centroid_new_low_floor: float = 0.20       # RF_CENTROID_NEW_LOW_FLOOR

    # --- early-exit frontal: margen mínimo top1-top2 ---
    # ENDURECIDO 2026-09-01: 0.06 -> 0.09 (la cara sola solo decide con margen limpio).
    early_exit_min_margin: float = 0.09

    # --- confianza mínima para VOTAR por capa ---
    # Una capa solo aporta evidencia si su confianza de instancia supera su
    # umbral; por debajo se ignora (su señal se considera no fiable, no en contra).
    # ENDURECIDO 2026-09-01: min_layer_conf 0.70 -> 0.75, llm_min_conf 0.85 -> 0.90.
    min_layer_conf: float = 0.75        # apoyo general (silueta/torso)
    llm_min_conf: float = 0.90          # LLM: más estricto (sobreconfianza sin calibrar)
    # ENDURECIDO 2026-09-01: 0.85 -> 0.80 (más fácil que 2 capas independientes
    # vetten un match seguro -> uncertain -> persona duplicada, no mezcla).
    veto_conf: float = 0.80             # contradicción FUERTE (s < gray_low y c >= esto)

    # --- acuerdo por silueta (perfil / ángulos raros) ---
    silueta_min_score: float = 0.60     # silueta >= esto confirma el acuerdo; < bloquea
    # Exact-band identity: coseno >= esto contra UN único candidato con un
    # encoding de la galería se resuelve como match directo ANTES de cascada.
    # Medido en producción: no existe ningún par exacto (>=0.999) entre
    # personas reales distintas en la galería limpia (0 en 3.417 pares).
    exact_match_cos: float = 0.999

    # --- score robusto top-k (Fase 4, M2/M8) ---
    robust_k: int = 5                 # media de los top-k cosenos de la galería

    # --- dedup persistente (P1-P3) ---
    # Registro por local de rostros ya consumidos (hash+stem). A diferencia de
    # `_PROCESSED_FACES` (memoria del proceso), sobrevive a restarts y a varios
    # clasificadores, evitando personas duplicadas por re-procesado del mismo
    # crop tras reinicios (18 uncertain reales = 8 stems repetidos).
    dedup_dir: str = "motor/dedup"
    dedup_window_hours: float = 72.0    # retención de entradas del registro

    # --- retratos por identidad (Fase 2) ---
    # Carpeta runtime inmune a la ingesta/limpieza con la MEJOR cara + busto por
    # pose de cada persona. Las capas VLM/OpenAI/silueta que necesitan la FOTO
    # real del candidato la leen de aquí SIEMPRE disponible en el instante de
    # decidir (antes dependían de motor/caras, que el ingestor vacía, y de
    # admin/caras_procesadas, que no siempre existe).
    portraits_dir: str = "motor/portraits"

    # --- consolidación al nacer (Fase 5, M6) ---
    # Cuando el clasificador crea una persona nueva, la deja "pendiente de
    # consolidación": pasados `pending_min_poses` poses o `pending_max_wait_s`
    # segundos (lo primero), un worker compara la galería ya multi-pose contra
    # personas recientes y, si el parecido es sólido, fusiona; si no, tras
    # `pending_max_attempts` intentos la CONFIRMA como persona nueva definitiva.
    pending_min_poses: int = 3
    pending_max_wait_s: float = 300.0
    pending_max_attempts: int = 3
    # Tope de intentos de fusión RETENIDA por la cola de consolidación antes de
    # sacar la ficha de la cola y dejarla para revisión humana (antes:
    # infinito; 12 fichas llevaban 196-2.918 intentos).
    pending_merge_review_attempts: int = 30
    pending_hard_deadline_s: float = 3600.0
    consolidate_min_cos: float = 0.35   # parecido mutuo mínimo (spec 34; impostor p99 0,15)
    consolidate_min_margin: float = 0.05
    # Una fusión automática no puede sostenerse solo en caras pequeñas: con
    # 30-55 px dos personas distintas superan 0,35 y produjeron las mezclas
    # 30/43/70. Si la mejor evidencia facial del par está por debajo de este
    # lado, la consolidación no fusiona.
    consolidate_min_face_side: float = 40.0  # RF_CONSOLIDATE_MIN_FACE_SIDE
    # Si el parecido de centroides del par >= este coseno, se permite fusionar
    # aunque las caras que motivan el enlace sean pequeñas (< min_face_side).
    # Calibrado 28-dic con grupos etiquetados: misma persona 0,37-0,42;
    # distintas <=0,12. 0 desactiva la excepción.
    consolidate_small_face_cos: float = 0.35  # RF_CONSOLIDATE_SMALL_FACE_COS
    consolidate_interval_s: float = 60.0
    # Spec 41: topes de la vista de comparación (galería + evidencia). Sin tope
    # de evidencia, 80 pases de una toma fija dominan la media; sin tope de
    # galería, una ficha histórica con 500 encodings domina el coseno.
    consolidation_evidence_max: int = 8       # RF_CONSOLIDATION_EVIDENCE_MAX
    consolidation_gallery_max: int = 0        # RF_CONSOLIDATION_GALLERY_MAX (0=todos)

    # --- continuidad espaciotemporal y evidencia de pases (spec 36, 2026-12-07) ---
    # Estudio de producción `mail` (8-9 identidades): el duplicado dominante era
    # un CORTE DE PISTA en la misma cámara (la persona sale, el tracker caduca y
    # al volver nace otra ficha). Medido: el par 3↔5 tiene pases en el MISMO
    # punto (0,02-0,30 lados de distancia, IoU 0,36-0,64) a 26-44 s; las
    # personas distintas, distancia MÍNIMA 2,97-9,62 lados e IoU 0. La guarda
    # vieja (`cooccur_window_s`) bloqueaba por tiempo sin mirar la posición y
    # confundía ambos casos.
    #
    # `identity_evidence`: ledger de pases por identidad (bbox, segundo
    # candidato y embedding) para poder medir/fusionar después. 0 = no escribe
    # nada (reversible y sin coste).
    identity_evidence: bool = True            # RF_IDENTITY_EVIDENCE
    identity_evidence_cap: int = 80           # RF_IDENTITY_EVIDENCE_CAP
    # Ventana física: 60 s cubre el corte medido (26-44 s); con 20 s el caso
    # real no se veía. Distancia máxima entre centros en lados de cara (0,5) o
    # IoU mínima (0,30) como alternativa.
    continuity_window_s: float = 60.0         # RF_CONTINUITY_WINDOW_S
    continuity_max_dist_side: float = 0.5     # RF_CONTINUITY_MAX_DIST_SIDE
    continuity_min_iou: float = 0.30          # RF_CONTINUITY_MIN_IOU
    # Suelo biométrico del enlace, sobre el coseno de CENTROIDES de las
    # galerías: duplicado 3↔5 = 0,33; impostor limpio 1↔6 = 0,16. Con 0,20 el
    # enlace exige evidencia física Y parecido, nunca solo posición.
    continuity_min_cos: float = 0.20          # RF_CONTINUITY_MIN_COS
    # Ventana de "casi simultáneo" para bloquear una fusión. Spec 41: solo se
    # declara que dos pases son dos CUERPOS si están casi a la vez en sitios
    # distintos (o en el mismo fotograma); un desplazamiento de 16 s NO lo es.
    continuity_block_max_dt_s: float = 2.0    # RF_CONTINUITY_BLOCK_MAX_DT_S
    # Fusión automática por corte de pista en el barrido (sombra -> activo).
    consolidate_continuity: bool = True       # RF_CONSOLIDATE_CONTINUITY
    # Fusión por "segundo persistente": apagada hasta medirla en producción.
    consolidate_runnerup: bool = False        # RF_CONSOLIDATE_RUNNERUP
    dup_runnerup_min_obs: int = 3             # RF_DUP_RUNNERUP_MIN_OBS
    dup_runnerup_min_cos: float = 0.17        # RF_DUP_RUNNERUP_MIN_COS
    # Fusión por EVIDENCIA COMBINADA (Tarea 3, 2026-12-10): duplicados que el
    # embedding facial NO separa (pares reales 0,14-0,27) pero que comparten
    # otras señales. Regla conservadora: un par solo se fusiona si NO co-ocurre
    # (`continuity.blocking_pairs`/`hard_blocking_pairs`) y suma >= 2 señales
    # INDEPENDIENTES. Señales (cada una se cuenta como máximo una vez):
    #   - coseno de centroide de cara en banda DÉBIL (no el umbral de match);
    #   - silueta >= `combined_sil_min` (cruda: entre personas distintas llega a
    #     0,97; por eso 0,90 y solo como corroboración, nunca sola);
    #   - histograma de torso >= `combined_torso_min` con confianza fresca;
    #   - "tercero persistente" del ledger, SOLO si `consolidate_runnerup` está
    #     activo (medido: p25↔p45, personas DISTINTAS, es runner-up persistente;
    #     por eso no cuenta por defecto).
    # El torso es una señal DÉBIL (intra mediana 0,728 vs inter 0,566): nunca
    # decide solo; 0,72 sobre el histograma y 2 señales mantienen pureza 0 en el
    # eval offline (tools/eval_merge.py). Además la cara en banda débil es ANCLA
    # obligatoria por defecto (`combined_require_face`): se midió que silueta +
    # torso solos fusionan personas distintas (p4↔p45: sil 0,96, torso 0,78).
    combined_evidence: bool = True            # RF_COMBINED_EVIDENCE
    combined_require_face: bool = True        # RF_COMBINED_REQUIRE_FACE
    # Suelo de cara SUBIDO 0,18 -> 0,20 (2026-12-10): con la silueta degenerada
    # (ver `combined_use_sil`) el par reconocido 43re52↔cD0qtq entró con cara
    # 0,182 (rango de impostor) y se fusionaron dos personas distintas.
    combined_face_band_min: float = 0.20      # RF_COMBINED_FACE_BAND_MIN
    combined_sil_min: float = 0.90            # RF_COMBINED_SIL_MIN
    # Silueta DESACTIVADA por defecto (2026-12-10): medido en producción, TODOS
    # los pares de personas DISTINTAS dan >= 0,975 (mediana 0,997). No discrimina
    # y convertía la regla en "cara >= banda", fusionando personas distintas.
    # Solo activar `RF_COMBINED_USE_SIL=1` si se reemplaza por un descriptor
    # discriminativo y se valida con tools/eval_merge.py (pureza = 0).
    combined_use_sil: bool = False            # RF_COMBINED_USE_SIL
    # Torso 0,72 -> 0,80 (2026-12-10): el torso se solapa (inter máx ~0,90) y
    # 0,72 dejaba pasar pares de personas distintas; 0,80 es más conservador.
    combined_torso_min: float = 0.80          # RF_COMBINED_TORSO_MIN
    combined_min_signals: int = 2             # RF_COMBINED_MIN_SIGNALS
    # Frescura mínima de la observación de torso para contar como señal.
    combined_torso_fresh_min: float = 0.50    # RF_COMBINED_TORSO_FRESH_MIN
    # POOL DE PENDIENTES GLOBAL POR LOCAL (2026-12-10). Una captura de otra
    # cámara aún sin clasificar (candidato o sesión abierta) se compara con la
    # observación nueva; si el par reúne evidencia combinada se funden en UNA
    # sola identidad (sin topología/posiciones fijas de cámaras). La única
    # guarda espacial es "dos cuerpos a la vez en la MISMA cámara".
    # OFF = comportamiento histórico (pendientes por cámara).
    pending_pool_cross_camera: bool = True    # RF_PENDING_POOL_CROSS_CAMERA
    # Señales mínimas (independientes) para unificar cross-cámara en caliente.
    # Reutiliza `combined_face_band_min`, `combined_sil_min` y
    # `combined_torso_min`; la cara sigue siendo ancla si `combined_require_face`.
    pending_pool_min_signals: int = 2         # RF_PENDING_POOL_MIN_SIGNALS
    # Simultaneidad para la guarda "dos cuerpos a la vez" cuando la `key` no
    # trae event_id+frame_idx (capturas a <= este Δt en la misma cámara).
    pending_pool_same_frame_dt_s: float = 0.05  # RF_PENDING_POOL_SAME_FRAME_DT_S
    # Una provisional con < `pending_min_poses` poses no se confirma como nueva
    # hasta este plazo (30 min). Antes, 4 intentos a 60 s la daban por definitiva
    # con poses=1 y el corte de pista ya no se podía fusionar (spec 36).
    pending_tentative_s: float = 1800.0       # RF_PENDING_TENTATIVE_S
    # Evidencia mínima (pases en el ledger de identidad) para confirmar una
    # provisional como persona nueva. Evita que el mero paso del tiempo
    # convierta una ficha de UNA foto en identidad definitiva.
    pending_confirm_min_obs: int = 2          # RF_PENDING_CONFIRM_MIN_OBS
    # Usar el ledger de identidad para consolidar fichas sin galería (o con
    # una sola plantilla). Sin esto, una provisional nacida de un perfil
    # extremo queda invisible para la comparación aunque su score actual sea
    # alto (caso José 7/8: 0,31 al nacer -> 0,52-0,54 después).
    consolidation_use_evidence: bool = True   # RF_CONSOLIDATION_USE_EVIDENCE
    # Fase 3 (recall/reconciliación): dos personas vistas en la MISMA cámara
    # dentro de esta ventana son personas DISTINTAS -> nunca se fusionan (guarda
    # de co-ocurrencia temporal). NOTA spec 36: esta guarda por TIEMPO solo la
    # usa el clasificador legacy (`feedback.cooccurring_pairs`); el stream usa
    # `continuity.blocking_pairs`, que exige además posición distinta para no
    # confundir un corte de pista con dos cuerpos a la vez. Además, F7: permitir
    # crear persona provisional a partir de un crop de cuerpo sin cara (en vez
    # de solo revisión manual).
    cooccur_window_s: float = 6.0
    # F7: crear persona provisional desde un crop de cuerpo sin cara. OFF por
    # defecto: mientras no exista la bandeja de revisión, cada crop de espaldas
    # generaba una identidad vacía (incidente 2026-09-28). Activar con
    # RF_PROVISIONAL_BACKS=1 cuando la revisión esté en marcha.
    provisional_backs: bool = False
    # NOTA calibración: se aplica sobre s*c de la capa de torso; la similitud se
    # corrigió (media L1) y este umbral queda pendiente de revalidar offline
    # (tools/eval_torso.py). No cambiar a ciegas.
    provisional_min_cos: float = 0.55   # parecido de torso para reconciliar un provisional

    # --- anti-fragmentación: freno de creación de identidades ---
    # Si False (DEFAULT), los veredictos que NO son un `match` confirmado
    # (new/uncertain/review, o match sin persona) NO crean identidad persistente:
    # no tocan face_enc_v2 ni BD, solo dejan evidencia + sidecar de auditoría en
    # la cola de revisión. Si True, se recupera el comportamiento anterior (alta
    # de persona nueva). Reversible por `.env` (RF_AUTOENROLL_NEW=1) sin tocar
    # código. Ver motor/clasificador.py::debe_crear_identidad.
    autoenroll_new: bool = False   # RF_AUTOENROLL_NEW

    # --- ocupante habitual de cámara (2026-12-21) ---
    # Una persona sentada en su puesto (perfil, cabeza girada, poca luz) queda
    # en uncertain/review y con RF_AUTOENROLL_NEW=1 creaba una persona nueva
    # cada poco. Si el mejor candidato es una persona asignada en ESA cámara
    # dentro de `habitual_window_s` y el score supera `habitual_min_cos` (sin
    # ir por detrás del mejor candidato global más de `habitual_tolerance`),
    # se asigna a esa persona (rama `habitual`) en vez de crear otra.
    # Ver motor/core/habitual.py y clasificador.py::_habitual_override.
    habitual_enabled: bool = True            # RF_HABITUAL_ENABLED
    habitual_window_s: float = 120.0         # RF_HABITUAL_WINDOW_S
    habitual_min_cos: float = 0.40           # RF_HABITUAL_MIN_COS
    habitual_tolerance: float = 0.02         # RF_HABITUAL_TOLERANCE

    # --- objetos confirmados (spec 41, 2026-12-09) ---
    # Regiones de una cámara donde se sabe que hay un objeto (foto enmarcada,
    # cartel, pantalla). Una detección cuyo centro cae dentro NO crea identidad
    # nueva: se guarda como evidencia `object` para auditar. Sin regiones
    # registradas (`motor/object_registry/<local>.json`) esto no hace nada.
    # NO es una lista negra facial: un match seguro a una identidad existente
    # se publica igual (una persona real delante del marco no se pierde).
    object_registry_suppress: bool = True     # RF_OBJECT_REGISTRY_SUPPRESS
    object_registry_margin: float = 0.02      # RF_OBJECT_REGISTRY_MARGIN

    # --- identidad autónoma (2026-12-02) ---
    # El pipeline de stream clasifica solo: ninguna cara debe acabar en una
    # bandeja manual. Una cara válida se asigna a una identidad existente o
    # crea una identidad PROVISIONAL que se refuerza y consolida después.
    # Estos umbrales deciden qué evidencia basta para existir.
    identity_min_sharpness: float = 25.0      # nitidez mínima (face_sharpness)
    # Piso de resolubilidad: por debajo no hay información facial útil. Antes
    # 30 px descartaba la mayoría de caras del hotel (p10=20, mediana=42). Las
    # caras pequeñas ya NO se tiran: se conservan como evidencia y la decisión
    # se gradua por calidad/consenso (`identity_keep_small_faces`).
    identity_min_face_side: float = 16.0      # lado mínimo del bbox (px originales)
    # Piso absoluto de resolubilidad: por debajo de esto NO hay información
    # facial; con `identity_keep_small_faces` las caras entre ambos pisos se
    # conservan como evidencia de baja calidad en vez de descartarse.
    identity_hard_floor_side: float = 16.0    # RF_IDENTITY_HARD_FLOOR_SIDE
    identity_min_det_score: float = 0.55      # confianza mínima del detector
    # "Faceness" (2026-12-07, docs/specs/33): norma del embedding ArcFace SIN
    # normalizar. Es un indicador de calidad/visibilidad de la cara: con nuca,
    # coronilla, oclusión (poste, OSD de fecha) o cara de espaldas el detector
    # aún dispara con det 0,55-0,60 pero el embedding sale "vacío" (norma baja)
    # y esos vectores basura se parecen ENTRE SÍ (cos 0,40-0,47): formaban una
    # persona-imán que mezclaba a varias. Medido en producción (mail, 179
    # fotos): caras válidas 19,1-28; nucas/oclusiones/OSD 9,5-18,4. 0 = off.
    identity_min_emb_norm: float = 18.5       # RF_IDENTITY_MIN_EMB_NORM
    # Umbral de faceness por banda de tamaño REAL del recorte (px del stream):
    # "lado_max:umbral,..." en orden creciente; fuera de bandas, el base.
    # VACÍO por defecto: hasta calibrar con caras etiquetadas se usa el umbral
    # uniforme 18.5 (spec 33). No fijar bandas "a ojo": bajan dentro del rango
    # de nucas/postes medido y reintroducirían la persona-imán.
    identity_min_emb_norm_bands: str = ""  # RF_IDENTITY_MIN_EMB_NORM_BANDS
    # Lado mínimo (px) de una cara para NO descartarla como "no cara" cuando
    # cae por faceness: una cara grande y bien detectada es una cara real
    # (perfil, mirada baja, borrosa) y se conserva como evidencia pendiente de
    # mejora en vez de perderse (REJECTED_NON_FACE definitivo).
    identity_faceness_keep_min_side: float = 24.0  # RF_IDENTITY_FACENESS_KEEP_MIN_SIDE
    # Coherencia entre observaciones de la MISMA sesión (misma cámara/pista):
    # dos caras compatibles por encima de esto son la misma persona. La
    # comparación se hace contra el CENTROIDE de la sesión, no contra una
    # observación representante que cambia.
    # 0.42 -> 0.55 (2026-12-03): el impostor medido en producción alcanza 0.43
    # entre personas DISTINTAS; con 0.42 la sesión mezclaba personas. 0.55 es
    # el mismo suelo anti-mezcla que `secure_threshold`/`cluster_confirm`.
    identity_session_cos: float = 0.55
    identity_session_ttl_s: float = 120.0     # vida de una sesión sin actividad
    identity_session_min_obs: int = 2         # observaciones para crear identidad
    # Una sola observación EXCEPCIONAL (muy nítida) basta para alta provisional,
    # de modo que una persona que pasa una única vez no se pierda.
    identity_excellent_sharpness: float = 60.0
    # Confirmación por tiempo: una provisional sin pareja segura deja de estar
    # "pendiente de consolidación" tras este plazo (no queda colgando nunca).
    identity_confirm_after_s: float = 900.0
    # Scoring del camino autónomo de stream. "max" mantiene el comportamiento
    # histórico (mejor coseno contra cualquier encoding); "centroid" puntúa
    # contra el centroide de la galería (separación medida genuino 0.402 vs
    # impostor 0.186 vs 0.363/0.258 del max); "blend" mezcla ambos con
    # `face_centroid_w`. Un valor inválido degrada a "centroid".
    # "blend" (2026-12-04): 0.5*centroide + 0.5*mejor coseno. Simulación sobre
    # el banco etiquetado: 95.9 % de acierto y 0 falsos match (centroide puro
    # 94.5 %; max puro 95.2 % con más falsos). Peso en `identity_centroid_w`.
    identity_score_mode: str = "blend"        # RF_IDENTITY_SCORE_MODE
    identity_centroid_w: float = 0.5          # RF_IDENTITY_CENTROID_W
    # Tracks por cámara (IoU bbox): la clave de sesión incluye la pista, de modo
    # que dos personas en la misma cámara no comparten sesión.
    identity_track_iou: float = 0.3           # RF_IDENTITY_TRACK_IOU
    # Encoding casi idéntico a uno ya guardado en la persona -> no se añade.
    identity_dup_cosine: float = 0.97         # RF_IDENTITY_DUP_COSINE
    # Lado mínimo de cara para GUARDAR un encoding en galería (distinto de
    # `identity_min_face_side`, que solo decide si la cara existe).
    identity_gallery_min_side: float = 56.0   # RF_IDENTITY_GALLERY_MIN_SIDE
    # Por debajo de este lado la cara NUNCA hace `match` (se trata como
    # low_quality), pero sí puede acumularse en sesión para reforzar/provisional.
    identity_match_min_side: float = 40.0     # RF_IDENTITY_MATCH_MIN_SIDE
    # Tope de encodings por persona para las altas del stream (independiente de
    # `max_encodings_per_person=500` del store). Al alcanzarlo se sustituye el
    # encoding de menor calidad en vez de descartar la observación nueva.
    identity_max_encodings: int = 60          # RF_IDENTITY_MAX_ENCODINGS
    # Interruptor de la bandeja manual en el camino del stream (0 = apagada).
    review_enabled: bool = False              # RF_REVIEW_ENABLED

    # --- nacimiento de caras pequeñas (2026-12-04) ---
    # El 42 % de las personas de la captura anterior nacieron con una cara de
    # <= 26 px de ancho (cámaras 17/18/21) y otro 27 % de 27-36 px. La guarda
    # de match empieza a los 40 px, así que esas caras NO podían hacer match
    # pero SÍ crear identidad con 2 observaciones: origen de los fragmentos
    # (kenia 20 vs 6 con 0.49; nuevo 22 vs 3 con 0.47).
    # Regla: una cara < identity_birth_min_side no crea identidad sola; solo
    # con evidencia sostenida (nº de observaciones y segundos de pista).
    identity_birth_min_side: float = 40.0     # RF_IDENTITY_BIRTH_MIN_SIDE
    # V4.12: lado mínimo de la cara en el stream ANALIZADO (px reales, no
    # equivalentes del principal) para crear una ficha. El análisis en
    # substream (704x576) se escala x2,7 al tamaño del principal; una cara de
    # 20 px reales pasaba por 54 px y creaba identidad siendo ruido. Con esto
    # una cara pequeña no nace: queda diferida y debe llegar por HQ o con
    # varias observaciones coherentes. 0 = desactivado.
    identity_birth_min_stream_side: float = 0.0  # RF_IDENTITY_BIRTH_MIN_STREAM_SIDE
    identity_birth_min_obs_small: int = 4     # RF_IDENTITY_BIRTH_MIN_OBS_SMALL
    identity_birth_min_track_s: float = 3.0   # RF_IDENTITY_BIRTH_MIN_TRACK_S
    # Pero si una cara pequeña hace un match CONTUNDENTE (seguro) con una
    # persona existente, se asigna sin más (decisión de producto 2026-12-04):
    # antes se difería y el pase no se publicaba nunca.
    identity_small_face_match: bool = True    # RF_IDENTITY_SMALL_FACE_MATCH
    # Estudio 2026-12-04 sobre 398 fotos etiquetadas: para caras menores que
    # `identity_match_min_side`, secure 0,65 + margen 0,10 deja el falso match
    # en 0,8-1,6% (con 0,52 era 4-7%). Se aplica SOLO a caras pequeñas.
    identity_small_face_secure: float = 0.65  # RF_SMALL_FACE_SECURE_THRESHOLD
    identity_small_face_margin: float = 0.10  # RF_SMALL_FACE_MARGIN
    # Confirmación de matches en la BANDA GRIS (score < secure): un solo
    # fotograma a 0.45-0.55 no basta. Medido en la captura del 2026-12-04: una
    # persona con gorra (cara casi oculta, embedding basura) entró en el álbum
    # de otra con 0.446-0.526 en un único frame; al admitirse su encoding,
    # el error se retroalimentó. Se exige que la MISMA pista (track) confirme
    # el mismo candidato en >= RF_IDENTITY_GRAY_MIN_OBS observaciones.
    # 2026-12-04 (2): exigir 2 observaciones de la MISMA pista perdía el 42% de
    # los pases (la pista caduca a los 3 s). Ahora la banda gris se publica si
    # el MARGEN frente al 2º candidato es claro; si no, la sesión se resuelve
    # al caducar/cerrar (nunca se descarta una cara utilizable).
    identity_gray_confirm: bool = True        # RF_IDENTITY_GRAY_CONFIRM
    identity_gray_min_obs: int = 2            # RF_IDENTITY_GRAY_MIN_OBS
    identity_publish_margin: float = 0.10     # RF_IDENTITY_PUBLISH_MARGIN
    # Anti-infiltración (2026-12-15): en banda gris NO basta un fotograma con
    # margen amplio; exige confirmación de la misma pista (`identity_gray_min_obs`).
    identity_gray_margin_publish: bool = False  # RF_IDENTITY_GRAY_MARGIN_PUBLISH
    # Conservar caras pequeñas como evidencia (no descartarlas al nacer).
    identity_keep_small_faces: bool = True     # RF_IDENTITY_KEEP_SMALL_FACES
    # --- V3/F8: separación captura / conservación / identificación ---
    # Estados de evidencia independientes de las acciones de identidad. OFF
    # por defecto: sin flags el comportamiento previo queda intacto.
    evidence_states_v3: bool = False           # RF_EVIDENCE_STATES_V3
    keep_low_quality: bool = False             # RF_KEEP_LOW_QUALITY
    evidence_max_alternatives: int = 3         # RF_EVIDENCE_MAX_ALTERNATIVES
    evidence_max_derived: int = 1              # RF_EVIDENCE_MAX_DERIVED
    evidence_retention_s: float = 30.0         # RF_EVIDENCE_RETENTION_S
    # Consenso multi-observación para match de cara pequeña al resolver sesión:
    # solo con N observaciones coherentes y score de consenso se asigna; una
    # sola cara pequeña nunca basta (era la fuente de infiltraciones).
    identity_small_face_consensus_obs: int = 3      # RF_SMALL_FACE_CONSENSUS_OBS
    # 28-dic: misma persona con caras pequeñas (centroide del pase) da 0,37-0,42
    # y personas distintas <=0,12. 0,42 bloqueaba matches correctos.
    identity_small_face_consensus_threshold: float = 0.35  # RF_SMALL_FACE_CONSENSUS_COS
    # Resolución tardía de caras >= match_min_side: si el score no es seguro,
    # exige también consenso de la pista (evita late_match de un solo frame).
    identity_late_min_obs: int = 2            # RF_IDENTITY_LATE_MIN_OBS
    # Admisión a galería endurecida (anti-contaminación): un encoding solo
    # entra si la cara es frontal, lo bastante grande y con score de match
    # SEGURO. Las altas (bootstrap) mantienen su suelo de existencia.
    # 0,60 -> 0,55 (2026-12-04): con cámaras cenitales y poses dispares el
    # umbral 0,60 congelaba la galería (8 personas con 1 encoding, 3 con 0).
    # La anti-contaminación la da el MARGEN (que se exige siempre), no el nivel.
    # 0,55 -> 0,48 (2026-12-04): con el blend, matches legítimos caen en
    # 0,48-0,55 y no entraban; el margen (siempre exigido) sigue siendo la
    # guarda anti-contaminación.
    identity_admit_min_score: float = 0.48    # RF_IDENTITY_ADMIT_MIN_SCORE
    identity_admit_min_side: float = 45.0     # RF_IDENTITY_ADMIT_MIN_SIDE
    identity_profile_min_track_s: float = 2.0 # RF_IDENTITY_PROFILE_MIN_TRACK_S
    # --- resolución de sesiones y memoria de cámara (2026-12-04) ---
    # Nada utilizable se descarta: al caducar/cerrar una sesión sin identidad se
    # resuelve por el centroide de la sesión, luego VLM, luego provisional de la
    # propia pista (con sus fotos). `identity_session_crops` recortes por sesión.
    identity_session_crops: int = 3           # RF_IDENTITY_SESSION_CROPS
    identity_session_resolve: bool = True     # RF_IDENTITY_SESSION_RESOLVE
    identity_session_resolve_min_side: float = 16.0   # RF_IDENTITY_SESSION_MIN_SIDE
    # Memoria corta por cámara: una cara coherente con un match reciente de la
    # misma cámara hereda la persona (sobrevive a la caducidad de la pista).
    identity_cam_memory: bool = True          # RF_IDENTITY_CAM_MEMORY
    identity_cam_memory_ttl_s: float = 90.0   # RF_IDENTITY_CAM_MEMORY_TTL_S
    identity_cam_memory_cos: float = 0.58     # RF_IDENTITY_CAM_MEMORY_COS
    # Galerías "imán": coherencia interna por debajo de esto deja de ser
    # objetivo de match hasta limpiarse (ver motor/core/gallery_health.py).
    identity_gallery_min_coherence: float = 0.30  # RF_IDENTITY_GALLERY_MIN_COH
    # Anti-imán en el scoring: el término "max" pasa a media de los top-k.
    identity_score_topk: int = 3              # RF_IDENTITY_SCORE_TOPK

    # --- anti-duplicados en caras pequeñas (2026-12-03) ---
    # Medido en producción: 104 de 112 identidades que debieron ser `match` se
    # crearon de nuevo porque su cara medía < 40 px y la guarda
    # `identity_match_min_side` impide el match a ese tamaño. Con esta bandera,
    # una cara pequeña cuyo mejor candidato ya es un match SEGURO no crea
    # identidad: se descarta la observación y se bloquea la sesión de la pista.
    # Preferir no publicar a duplicar (y a mezclar).
    identity_small_face_block: bool = True    # RF_IDENTITY_SMALL_FACE_BLOCK
    # Nitidez normalizada a un tamaño de referencia (`face_sharpness_norm`): la
    # varianza del Laplaciano NO es comparable entre caras de 30 px y de 96 px.
    # El atajo de "una observación excelente basta" pasa a exigir además que la
    # cara sea lo bastante grande para poder hacer match.
    identity_sharpness_normalize: bool = True  # RF_IDENTITY_SHARPNESS_NORMALIZE
    # Pistas: además del IoU, asociar por distancia de centro (en veces el lado
    # mayor de la caja) y caducar por tiempo real, no solo por nº de frames.
    identity_track_center_dist: float = 0.6   # RF_IDENTITY_TRACK_CENTER_DIST
    identity_track_max_age_s: float = 3.0     # RF_IDENTITY_TRACK_MAX_AGE_S
    # Admisión a galería de caras de 40-55 px cuando el match fue SEGURO: sin
    # esto la galería se queda con un único encoding por persona (149 de 162 en
    # producción) y el centroide no aprende poses nuevas.
    identity_secure_admission: bool = True    # RF_IDENTITY_SECURE_ADMISSION
    # Encolar cada `provisional` en la consolidación automática
    # (`motor/consolidar_nacidos.py`). Sin esto la cola queda vacía y los
    # duplicados solo se corrigen a mano con `unir_duplicados.py`.
    consolidation_enqueue: bool = True        # RF_CONSOLIDATION_ENQUEUE

    # --- grupos de duplicados (2026-12-04) ---
    # Medido en producción: 115 de 202 nacimientos tenían un candidato con
    # coseno >= match, y casi todos fallaban por MARGEN porque el 2º candidato
    # era OTRA COPIA del mismo individuo. Con dos copias en la galería el
    # margen top1-top2 nunca se cumple y cada aparición creaba una tercera.
    # Si top1 y top2 están a menos de `margin` y sus galerías se parecen >=
    # `identity_dup_group_cos`, son el mismo individuo: se asigna al canónico
    # (más encodings, luego más antiguo) y se encola la fusión. Nunca se crea
    # una copia más. Reversible con RF_IDENTITY_DUP_GROUP=0.
    identity_dup_group: bool = True           # RF_IDENTITY_DUP_GROUP
    # 0.50 -> 0.45 (2026-12-04): con galerías de 1-2 encodings y poses casi
    # homogéneas, las copias del mismo individuo pueden quedar a 0.44-0.48.
    # El impostor medido entre individuos distintos es p95 0.19 (máx 0.33).
    identity_dup_group_cos: float = 0.35      # RF_IDENTITY_DUP_GROUP_COS (spec 34)
    # Barrido periódico de grupos de duplicados en la galería (la consolidación
    # por nacimiento no los ve si ya existen). Respeta la guarda de coocurrencia.
    consolidation_groups: bool = True         # RF_CONSOLIDATION_GROUPS
    consolidation_sweep_s: float = 900.0      # RF_CONSOLIDATION_SWEEP_S

    # --- poses (2026-12-04) ---
    # El stream no propagaba la pose (Observation.pose=None y store.add(...,[None]))
    # y una cara de perfil entraba en la galería como si fuera frontal: las 5
    # coladas revisadas eran perfiles/oblicuas y varias eran el ÚNICO encoding
    # de su persona. La pose se propaga, se guarda y gobierna la escalera de
    # decisión (no el descarte: un perfil sigue publicándose).
    identity_pose_gate: bool = True           # RF_IDENTITY_POSE_GATE
    # 2026-12-04: medido sobre 297 encodings etiquetados, el scoring
    # pose-consciente EMPEORA el acierto (90 % vs 96 % del centroide/blend):
    # con galerías de una sola pose (p. ej. 60/60 m45d) el filtro esconde la
    # galería y obliga al fallback. Default OFF; el pose se sigue usando para
    # la escalera y para decidir qué entra en la galería.
    identity_pose_aware: bool = False         # RF_IDENTITY_POSE_AWARE
    identity_birth_max_yaw: float = 35.0      # RF_IDENTITY_BIRTH_MAX_YAW
    identity_match_max_yaw: float = 60.0      # RF_IDENTITY_MATCH_MAX_YAW
    # 30 -> 45 (2026-12-04): cámaras cenitales. Con 30 solo el 50% de las caras
    # eran "frontales" y solo el 39% frontales+>=45px: la admisión se bloqueaba
    # y las galerías se quedaban en 1 encoding, multiplicando duplicados.
    identity_max_pitch: float = 45.0          # RF_IDENTITY_MAX_PITCH

    # --- nacimiento con evidencia y candidatos (2026-12-07) ---
    # Medido en producción: 239 de 277 altas eran `late_new` (una observación
    # aislada que caducaba) y 114 de 145 galerías quedaban con 1 encoding.
    # Una cara no reconocida ya no crea persona: se guarda como CANDIDATO y
    # solo nace cuando reaparece (otra observación/pista/evento coherente).
    # `always` recupera el comportamiento anterior (una caducidad = alta).
    identity_late_birth_policy: str = "confirmed"   # RF_IDENTITY_LATE_BIRTH_POLICY
    identity_candidate_cos: float = 0.35      # RF_IDENTITY_CANDIDATE_COS (spec 34)
    identity_candidate_min_obs: int = 2       # RF_IDENTITY_CANDIDATE_MIN_OBS
    identity_candidate_min_span_s: float = 1.0  # RF_IDENTITY_CANDIDATE_MIN_SPAN_S
    identity_candidate_ttl_s: float = 900.0   # RF_IDENTITY_CANDIDATE_TTL_S
    identity_candidate_max: int = 256         # RF_IDENTITY_CANDIDATE_MAX
    # Admisión de matches verificados por memoria de cámara / refuerzo de
    # sesión: la evidencia es la coherencia con la referencia, no `score=0`.
    identity_evidence_admission: bool = True  # RF_IDENTITY_EVIDENCE_ADMISSION

    # --- cascada en el stream (2026-12-04) ---
    # Con RF_STREAM_MODE=authority decide AutonomousIdentityService. Hasta ahora
    # solo usaba la cara: torso/atributos/silueta/VLM/OpenAI estaban activos en
    # .env pero INERTES en el stream (0 de 210 personas con descriptor de torso).
    # Con la cascada activa, una cara oblicua o de perfil se resuelve con
    # torso/atributos/VLM en vez de perderse, y solo el último escalón (OpenAI)
    # se reserva para decisiones irreversibles.
    stream_publish_sin_rostro: bool = True    # RF_STREAM_PUBLISH_SIN_ROSTRO
    # Presencia sin NINGUNA cara detectada (body-track o ROI con movimiento):
    # registra la evidencia del pase sin crear persona. Conservador por diseño.
    stream_publish_presencia_sin_cara: bool = True  # RF_STREAM_PUBLISH_PRESENCIA_SIN_CARA
    stream_presencia_min_motion: float = 0.04       # RF_STREAM_PRESENCIA_MIN_MOTION
    stream_presencia_min_roi: float = 0.02          # RF_STREAM_PRESENCIA_MIN_ROI
    stream_cascade: bool = True               # RF_STREAM_CASCADE
    # Escalera ANTES de crear una persona (spec 34): con los 3 mejores
    # candidatos consulta torso/silueta/atributos y solo asigna con >= 2
    # acuerdos independientes. "off" | "shadow" (calcula y registra, no decide)
    # | "active" (asigna al candidato confirmado en vez de nacer).
    stream_cascade_birth: str = "active"      # RF_STREAM_CASCADE_BIRTH
    stream_cascade_topk: int = 3              # RF_STREAM_CASCADE_TOPK
    # Medido 2026-12-04 sobre 13 personas: el descriptor de color no separa
    # individuos (FPR 38-76% en todas sus variantes). Se apaga como capa de
    # decisión; se conserva el flag por si se cambia el descriptor.
    stream_torso_enabled: bool = False        # RF_STREAM_TORSO_ENABLED
    # Descriptor de torso en cada match frontal seguro: mantiene viva la
    # galería de ropa (ttl torso_ttl_days) para resolver perfiles posteriores.
    stream_torso_admit: bool = False          # RF_STREAM_TORSO_ADMIT
    # Umbral mínimo de acuerdo de torso para confirmar un candidato en la
    # escalera de perfil (apoyo, nunca autoridad de cara).
    # NOTA calibración: la similitud de torso estaba rota (caía a 0 por el
    # término de rejilla) y estos valores se fijaron sobre esa fórmula. Con la
    # fórmula corregida (media L1, ver core/appearance.py) la escala cambia;
    # quedan PENDIENTES de revalidación offline con tools/eval_torso.py.
    # No se cambian a ciegas.
    stream_torso_confirm: float = 0.62        # RF_STREAM_TORSO_CONFIRM
    stream_torso_min_conf: float = 0.50       # RF_STREAM_TORSO_MIN_CONF
    # Sesión de pista con >= N observaciones oblicuas coherentes y torso: puede
    # nacer provisional `perfil_only` (sin encoding de cara). Evita perder pases
    # de alguien que solo aparece de perfil.
    # 2026-12-04: el perfil ya no crea identidades fantasma; se resuelve al
    # caducar la sesión (match por centroide / VLM / provisional de pista).
    identity_profile_min_obs: int = 3         # RF_IDENTITY_PROFILE_MIN_OBS
    # Crédito del pase por perfil: publicado en la persona si la escalera
    # confirma; si no, diferido. Nunca descarta la foto por ser perfil.
    # OpenAI como ÚLTIMO escalón, solo en decisiones irreversibles.
    openai_extreme_only: bool = True          # RF_OPENAI_EXTREME_ONLY
    openai_extreme_daily: int = 20            # RF_OPENAI_EXTREME_DAILY
    openai_extreme_min_obs: int = 2           # RF_OPENAI_EXTREME_MIN_OBS
    # Confianza mínima de la capa VLM local para confirmar en la escalera.
    stream_vlm_confirm: float = 0.75          # RF_STREAM_VLM_CONFIRM
    # 2026-12-04: medido en producción (loadavg 21-26 con 10 cores), qwen2.5vl:3b
    # en CPU no responde ni en 5 min (timeout de 90 s agotado). Usarlo en el
    # camino síncrono bloquearía las decisiones. OFF por defecto: el VLM queda
    # para tareas OFFLINE (consolidación/auditoría). Reversible si se libera CPU
    # o se usa un modelo menor.
    stream_vlm_inline: bool = False           # RF_STREAM_VLM_INLINE
    # ------------------------------------------------------------------
    # MEJORA DEL CLASIFICADOR (2026-12-10): nacimiento, fusión diferida,
    # banco de plantillas, pureza, calibración y representación.
    # Todas las funcionalidades nuevas nacen apagadas o en sombra salvo las
    # correcciones de seguridad; son reversibles por flag.
    # ------------------------------------------------------------------

    # Silueta: NUNCA confirma. `log` la calcula y registra sin votar;
    # `veto_merge` solo puede impedir una fusión automática; `off` la apaga.
    silueta_mode: str = "log"                 # RF_SILUETA_MODE
    silueta_veto: float = 0.70                # RF_SILUETA_VETO
    # Fusión automática por evidencia combinada: `deferred` crea candidatos con
    # TTL y solo fusiona con las guardas; `auto` conserva el comportamiento
    # histórico; `off` desactiva toda fusión automática.
    combined_mode: str = "deferred"           # RF_COMBINED_MODE
    combined_face_min: float = 0.30           # RF_COMBINED_FACE_MIN
    combined_defer_s: float = 900.0           # RF_COMBINED_DEFER_S
    combined_defer_max_reeval: int = 64       # RF_COMBINED_DEFER_MAX_REEVAL

    # Puerta de nacimiento (F2): ninguna vía crea ficha sin pasar por ella.
    birth_gate: bool = True                   # RF_BIRTH_GATE
    birth_pending_s: float = 600.0            # RF_BIRTH_PENDING_S
    birth_max_defer_s: float = 900.0          # RF_BIRTH_MAX_DEFER_S
    birth_require_frontal: bool = True        # RF_BIRTH_REQUIRE_FRONTAL
    birth_min_obs: int = 3                    # RF_BIRTH_MIN_OBS
    birth_min_poses: int = 2                  # RF_BIRTH_MIN_POSES
    birth_min_track_s: float = 3.0            # RF_BIRTH_MIN_TRACK_S
    # Con un candidato de la galería >= esto NO basta una frontal aislada: se
    # exige `birth_min_obs`/`birth_min_track_s` (antes 641/835 altas con obs=1
    # acababan duplicadas). 0 = off (comportamiento antiguo).
    birth_candidate_floor: float = 0.20       # RF_BIRTH_CANDIDATE_FLOOR
    birth_use_evidence: bool = True           # RF_BIRTH_USE_EVIDENCE
    birth_torso_support: bool = True          # RF_BIRTH_TORSO_SUPPORT
    birth_sil_veto: bool = False              # RF_BIRTH_SIL_VETO
    birth_audit: bool = True                  # RF_BIRTH_AUDIT
    # Calidad mínima (energía de gradiente normalizada) para que una ÚNICA
    # observación baste para nacer. Con una sola foto, y por debajo de este
    # umbral, el nacimiento queda `pending` hasta reunir una observación mejor
    # (o hasta el tope `birth_max_defer_s`, que nace `tentative`). 0 = off.
    # Calibrado sobre la captura 2026-12-10/11 (misma densidad que la
    # evidencia a 1280 px, n=1.292 caras publicadas): las fichas duplicadas 4 y
    # 21 dieron 32,3 (p11) y 37,4 (p29); el nacimiento con una sola observación
    # que quedó bien, más flojo, 51,7 (p83). La mediana de lo publicado es 42,6.
    # 44 cae en el hueco medido (37,4 → 51,7) con ~7 puntos por cada lado.
    # 0 = off.
    birth_min_quality_grad: float = 44.0      # RF_BIRTH_MIN_QUALITY_GRAD

    # Banco de plantillas galería ∪ evidencia (read-only para puntuar).
    template_bank: str = "evidence"           # RF_TEMPLATE_BANK
    template_bank_max: int = 32               # RF_TEMPLATE_BANK_MAX
    template_bank_min_side: float = 40.0      # RF_TEMPLATE_BANK_MIN_SIDE
    template_bank_min_norm: float = 0.0       # RF_TEMPLATE_BANK_MIN_NORM
    template_bank_min_sharpness: float = 0.0  # RF_TEMPLATE_BANK_MIN_SHARPNESS
    template_bank_weight: float = 0.5         # RF_TEMPLATE_BANK_WEIGHT
    template_bank_max_age_d: float = 0.0      # RF_TEMPLATE_BANK_MAX_AGE_D (0=sin corte)

    # Auditor de pureza: fichas cuyo percentil 5 interno es menor que su
    # similitud con otra ficha se ponen en cuarentena (sin borrar).
    purity_audit: bool = True                 # RF_PURITY_AUDIT
    purity_quarantine: bool = True            # RF_PURITY_QUARANTINE
    purity_p5: float = 0.20                   # RF_PURITY_P5
    # V4.5 F09 (escalon 1, integridad): activadas GLOBALMENTE por defecto.
    # Son protecciones conservadoras (deferir/re tener) verificadas por D01-D08.
    purity_quarantine_veto: bool = True       # RF_PURITY_QUARANTINE_VETO
    merge_side_moving: bool = True            # RF_MERGE_SIDE_MOVING
    merge_impure_dst_guard: bool = True       # RF_MERGE_IMPURE_DST_GUARD
    merge_impure_neighbor_cos: float = 0.55   # RF_MERGE_IMPURE_NEIGHBOR_COS
    merge_singleton_same_cam: bool = False    # RF_MERGE_SINGLETON_SAME_CAM
    merge_singleton_cos: float = 0.60         # RF_MERGE_SINGLETON_COS

    # Calibración por pose/calidad (offline; `shadow` solo registra).
    pose_calib: str = "active"                # RF_POSE_CALIB
    pose_calib_model: str = ""                # RF_POSE_CALIB_MODEL
    pose_calib_min: float = 0.50              # RF_POSE_CALIB_MIN

    # Representación: proyección métrica, simetría y VLM offline.
    projection: str = "off"                   # RF_PROJECTION
    projection_model: str = ""                # RF_PROJECTION_MODEL
    projection_alpha: float = 0.5             # RF_PROJECTION_ALPHA
    symmetry: str = "off"                     # RF_SYMMETRY
    vlm_offline_merge: bool = False           # RF_VLM_OFFLINE_MERGE
    merge_sil_veto: bool = False              # RF_MERGE_SIL_VETO

    # --- pesos-prior (SOLO desempate/reporte; la decisión usa autoridad/veto) ---
    w_cara: float = 0.70                # peso-prior capa cara (L1a)
    w_torso: float = 0.10               # peso-prior capa torso/ropa (L1b, apoyo)
    w_llm: float = 0.10                 # peso-prior capas LLM (L2 vlm_local + L3 openai)
    perfil_w: float = 0.60              # peso de la cara pose-consciente (perfil)
    silueta_w: float = 0.30             # peso de la silueta geométrica (acuerdo perfil)
    face_conf_secure_floor: float = 0.60  # (legacy) suelo de confianza para c_cara
    early_exit_conf: float = 0.97       # (legacy) early-exit antiguo (mantenido)

    # --- L1a cara: sub-pesos de la confianza de instancia ---
    c_w_sharp: float = 0.25             # nitidez normalizada
    c_w_margin: float = 0.35            # separación top1-top2 normalizada
    c_w_level: float = 0.40             # nivel absoluto del coseno

    # --- torso/ropa (F1, L1b) ---
    # NOTA calibración: TTL independiente de la fórmula de similitud, pero el
    # producto similitud*frescura que usan los consumidores cambió de escala al
    # arreglar appearance_similarity. Revalidar offline (tools/eval_torso.py)
    # antes de ajustar umbrales derivados.
    torso_ttl_days: float = 30.0        # frescura: 1.0 hoy -> 0.0 tras N días
    torso_w_face: float = 2.5           # ancho del crop de torso en veces el ancho de la cara
    torso_h_face: float = 2.0           # alto del crop de torso (desde la barbilla) en veces la cara

    # --- F7: identificar de espaldas (crops de cuerpo sin cara) ---
    body_match_conf: float = 0.9        # OBSOLETO: sin uso lógico (la decisión F7
                                        # usa fuse() + gray_high + conf>=0.35 en
                                        # fusion._decide_body). Se conserva por
                                        # compat; pendiente de eliminar.

    # --- VLM local (F4, L2) — Ollama, UN solo worker compartido ---
    # Nota: el registro de Ollama ya no ofrece qwen2-vl:4b; se usa qwen2.5vl:3b
    # (3.2 GB, orientado a edge AI, ver docs) con el mismo prompt de identidad.
    vlm_enabled: bool = False
    vlm_base_url: str = "http://localhost:11434"
    vlm_model: str = "qwen2.5vl:3b"
    vlm_num_ctx: int = 4096             # mínimo útil: 2 imgs (384px) + prompt ≈ 900 tokens
    vlm_num_gpu: int = 0
    vlm_timeout_s: float = 90.0         # CPU compartida y bajo carga: margen amplio
    vlm_keep_alive_s: float = 300.0     # descarga el modelo tras N s sin peticiones
    vlm_max_pending: int = 20           # cola acotada; si se llena, se degrada (no bloquea)
    vlm_ram_defer_gb: float = 2.0       # RAM libre < esto => diferir (encolar)
    vlm_ram_skip_gb: float = 1.0        # RAM libre < esto => omitir (c_vlm=0)
    # Circuit breaker del worker VLM (Ollama): si N llamadas seguidas fallan
    # (timeout/red/worker colgado), se deja de invocar el VLM durante
    # `vlm_breaker_cooldown_s`. Sin esto, un Ollama colgado cuesta
    # `vlm_timeout_s` (90 s) POR CARA y hunde el ritmo de clasificación.
    vlm_breaker_fails: int = 3
    vlm_breaker_cooldown_s: float = 300.0
    # Timeout del chequeo de salud (chat mínimo) al arrancar/antes de reintentar.
    vlm_health_timeout_s: float = 20.0

    # --- OpenAI (F5, L3) — solo último recurso, con presupuesto diario ---
    openai_enabled: bool = False
    openai_model: str = "gpt-4o-mini"
    openai_daily_budget: int = 100
    openai_timeout_s: float = 45.0
    openai_retries: int = 2

    # P2 (tiempo real): presupuesto del camino SÍNCRONO. Si > 0, las capas de
    # cola larga (VLM/OpenAI) se cortan por tiempo por sub-clúster: pasado el
    # presupuesto se devuelven como "sin señal" (mismo efecto que proveedor sin
    # respuesta), y el caso se registra para revisión posterior. 0 = OFF (actual).
    sync_tail_budget_ms: int = 0

    # --- feedback / calibración (F3) ---
    # ACTIVADOS por defecto (plan refinamiento-autoaprendizaje, F3): el
    # clasificador registra cada decisión y las acciones del panel ("Unir",
    # "mover foto") emiten etiquetas genuino/impostor que alimentan la
    # calibración diaria de pesos/umbrales con validación held-out.
    feedback_enabled: bool = True
    calibration_enabled: bool = True
    calib_lr: float = 0.15              # cap al delta diario de pesos (anti-drift)
    calib_ewma_alpha: float = 0.30      # factor de olvido del EWMA de accuracy
    calib_apply: bool = False           # aplicar calib_model.pkl al arranque/reload
                                        # (off hasta validar; activar RF_CALIB_APPLY=1)

    # --- disparador por VOLUMEN (auto-refinamiento, no horario) ---
    # El timer rf-calibra solo SONDEA; calibrar.py decide con estos valores.
    min_new_labels: int = 20            # etiquetas NUEVAS desde la última calibración
    min_samples: int = 20               # mínimo TOTAL absoluto (primera vez)
    min_interval_min: int = 60          # cooldown mínimo entre calibraciones

    # --- rutas runtime (gitignored: git = código, no datos) ---
    feedback_dir: str = "motor/feedback"
    revision_dir: str = "motor/revision"
    # Crops de CUERPO sin cara (`*_nocara`): NO son caras y no deben aparecer en
    # la bandeja de revisión de identidades (van a un directorio aparte).
    revision_cuerpos_dir: str = "motor/revision_cuerpos"
    backups_dir: str = "motor/backups"
    calib_dir: str = "motor/calib"
    llm_cache_dir: str = "motor/llm_cache"

    # --- secretos / modelo externo (se cargan desde .env, nunca en código) ---
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_daily_budget: int = 100

    # --- VLM override desde .env ---
    vlm_base_url_env: str = ""
    vlm_model_env: str = ""

    def for_camera(self, calib: dict | None) -> "Config":
        """Copia de esta config con los overrides por cámara de `camaras.calib`.

        Reglas (docs/specs/31):
        - Solo se aceptan claves de `CALIB_CAMARA_TIPOS`; el resto se ignora.
        - El valor se coacciona al tipo y se exige dentro de `CALIB_CAMARA_RANGOS`;
          un valor inválido se descarta (nunca se aplica una errata).
        - Sin overrides válidos devuelve `self` (mismo objeto, cero coste y
          comportamiento idéntico al global).
        """
        if not isinstance(calib, dict) or not calib:
            return self
        cambios: dict[str, object] = {}
        for clave, valor in calib.items():
            tipo = CALIB_CAMARA_TIPOS.get(str(clave))
            if tipo is None:
                continue
            try:
                val = tipo(valor)
            except (TypeError, ValueError):
                continue
            rango = CALIB_CAMARA_RANGOS.get(str(clave))
            if rango is not None and not (rango[0] <= float(val) <= rango[1]):
                continue
            cambios[str(clave)] = val
        if not cambios:
            return self
        return dataclasses.replace(self, **cambios)

    @classmethod
    def from_env(cls, ruta: str) -> "Config":
        """Config con los valores del `.env` del proyecto (secretos y VLM)."""
        cfg = cls()
        cfg.llm_api_key = get(ruta, "RF_LLM_API_KEY", cfg.llm_api_key)
        cfg.llm_model = get(ruta, "RF_LLM_MODEL", cfg.llm_model)
        cfg.llm_daily_budget = get_int(ruta, "RF_LLM_DAILY_BUDGET", cfg.llm_daily_budget)
        cfg.vlm_base_url = get(ruta, "RF_VLM_BASE_URL", cfg.vlm_base_url).rstrip("/")
        cfg.vlm_model = get(ruta, "RF_VLM_MODEL", cfg.vlm_model)
        cfg.vlm_num_ctx = get_int(ruta, "RF_VLM_NUM_CTX", cfg.vlm_num_ctx)
        cfg.vlm_num_gpu = get_int(ruta, "RF_VLM_NUM_GPU", cfg.vlm_num_gpu)
        cfg.vlm_timeout_s = get_float(ruta, "RF_VLM_TIMEOUT_S", cfg.vlm_timeout_s)
        cfg.vlm_keep_alive_s = get_float(ruta, "RF_VLM_KEEP_ALIVE_S", cfg.vlm_keep_alive_s)
        cfg.vlm_max_pending = get_int(ruta, "RF_VLM_MAX_PENDING", cfg.vlm_max_pending)
        cfg.vlm_ram_defer_gb = get_float(ruta, "RF_VLM_RAM_DEFER_GB", cfg.vlm_ram_defer_gb)
        cfg.vlm_ram_skip_gb = get_float(ruta, "RF_VLM_RAM_SKIP_GB", cfg.vlm_ram_skip_gb)
        cfg.vlm_breaker_fails = get_int(ruta, "RF_VLM_BREAKER_FAILS", cfg.vlm_breaker_fails)
        cfg.vlm_breaker_cooldown_s = get_float(ruta, "RF_VLM_BREAKER_COOLDOWN_S",
                                               cfg.vlm_breaker_cooldown_s)
        cfg.vlm_health_timeout_s = get_float(ruta, "RF_VLM_HEALTH_TIMEOUT_S",
                                             cfg.vlm_health_timeout_s)

        # Resolución/calidad del pipeline (opcional; por defecto los valores de
        # esta clase). Permite afinar sin tocar código: p. ej. RF_SR_TARGET_SIDE
        # para el tamaño de las fotos finales o RF_SR_EMBED_MIN_FACE para
        # super-resolver más caras pequeñas antes del embedding (mejor matching).
        cfg.sr_target_side = get_int(ruta, "RF_SR_TARGET_SIDE", cfg.sr_target_side)
        cfg.sr_min_side = get_int(ruta, "RF_SR_MIN_SIDE", cfg.sr_min_side)
        cfg.sr_embed_min_face = get_int(ruta, "RF_SR_EMBED_MIN_FACE", cfg.sr_embed_min_face)
        cfg.sr_model = get(ruta, "RF_SR_MODEL", cfg.sr_model)
        cfg.sr_mf_enabled = get_bool(ruta, "RF_SR_MF_ENABLED", cfg.sr_mf_enabled)
        cfg.stream_hq_enabled = get_bool(
            ruta, "RF_STREAM_HQ_ENABLED", cfg.stream_hq_enabled)
        cfg.stream_hq_frames = get_int(
            ruta, "RF_STREAM_HQ_FRAMES", cfg.stream_hq_frames)
        cfg.stream_hq_flush_s = get_float(
            ruta, "RF_STREAM_HQ_FLUSH_S", cfg.stream_hq_flush_s)
        # spec 50: calidad de captura (fases 1, 2, 4 y 5).
        cfg.prefilter_enabled = get_bool(
            ruta, "RF_PREFILTER", cfg.prefilter_enabled)
        cfg.prefilter_denoise = get_bool(
            ruta, "RF_PREFILTER_DENOISE", cfg.prefilter_denoise)
        cfg.prefilter_max_side = get_float(
            ruta, "RF_PREFILTER_MAX_SIDE", cfg.prefilter_max_side)
        cfg.stream_cand_jpeg_q = get_int(
            ruta, "RF_STREAM_CAND_JPEG_Q", cfg.stream_cand_jpeg_q)
        cfg.stream_quality_selector = get_bool(
            ruta, "RF_STREAM_QUALITY_SELECTOR", cfg.stream_quality_selector)
        cfg.body_redetect_enabled = get_bool(
            ruta, "RF_BODY_REDETECT", cfg.body_redetect_enabled)
        cfg.body_redetect_upscale = get_float(
            ruta, "RF_BODY_REDETECT_UPSCALE", cfg.body_redetect_upscale)
        cfg.body_redetect_max_side = get_float(
            ruta, "RF_BODY_REDETECT_MAX_SIDE", cfg.body_redetect_max_side)
        cfg.hq_capture_enabled = get_bool(
            ruta, "RF_HQ_CAPTURE", cfg.hq_capture_enabled)
        cfg.hq_max_concurrent = get_int(
            ruta, "RF_HQ_MAX_CONCURRENT", cfg.hq_max_concurrent)
        # V4.4 U03.06: precedencia entorno del proceso (systemd) > .env >
        # default, igual que el resto de flags operativos.
        cfg.hq_identity_assist = _env_pref_bool(
            ruta, "RF_HQ_IDENTITY_ASSIST", cfg.hq_identity_assist)
        cfg.hq_assist_min_analysis_side = _env_pref_float(
            ruta, "RF_HQ_ASSIST_MIN_ANALYSIS_SIDE",
            cfg.hq_assist_min_analysis_side)
        cfg.hq_assist_wait_birth_s = _env_pref_float(
            ruta, "RF_HQ_ASSIST_WAIT_BIRTH_S", cfg.hq_assist_wait_birth_s)
        cfg.hq_assist_max_age_s = _env_pref_float(
            ruta, "RF_HQ_ASSIST_MAX_AGE_S", cfg.hq_assist_max_age_s)
        cfg.hq_assist_require_same_track = _env_pref_bool(
            ruta, "RF_HQ_ASSIST_REQUIRE_SAME_TRACK",
            cfg.hq_assist_require_same_track)
        cfg.hq_assist_require_hq_offer = _env_pref_bool(
            ruta, "RF_HQ_ASSIST_REQUIRE_HQ_OFFER",
            cfg.hq_assist_require_hq_offer)
        cfg.hq_assist_shadow = _env_pref_bool(
            ruta, "RF_HQ_ASSIST_SHADOW", cfg.hq_assist_shadow)
        _hqf = str(get(ruta, "RF_HQ_FIRST", cfg.hq_first_mode)
                   or "off").strip().lower()
        cfg.hq_first_mode = _hqf if _hqf in ("off", "shadow", "active") else "off"
        cfg.hq_assist_alt_margin = _env_pref_float(
            ruta, "RF_HQ_ASSIST_ALT_MARGIN", cfg.hq_assist_alt_margin)
        cfg.hq_confirm_max_retries = _env_pref_int(
            ruta, "RF_HQ_CONFIRM_MAX_RETRIES", cfg.hq_confirm_max_retries)
        cfg.retro_max_age_s = get_float(
            ruta, "RF_F4_RETRO_MAX_AGE_S", cfg.retro_max_age_s)
        cfg.retro_jpeg_q = get_int(
            ruta, "RF_F4_RETRO_JPEG_Q", cfg.retro_jpeg_q)
        cfg.retro_post_wait_s = get_float(
            ruta, "RF_F4_RETRO_POST_WAIT_S", cfg.retro_post_wait_s)
        cfg.retro_post_wait_max_s = get_float(
            ruta, "RF_F4_RETRO_POST_WAIT_MAX_S", cfg.retro_post_wait_max_s)
        # V4.2/Q03: Environment= de systemd (os.environ) manda sobre .env para
        # los parámetros HQ que son el interruptor de coste global.
        cfg.hq_window_s = _env_pref_float(
            ruta, "RF_HQ_WINDOW_S", cfg.hq_window_s)
        cfg.hq_fps = _env_pref_float(
            ruta, "RF_HQ_FPS", cfg.hq_fps)
        cfg.hq_cooldown_s = _env_pref_float(
            ruta, "RF_HQ_COOLDOWN_S", cfg.hq_cooldown_s)
        cfg.hq_keepalive_s = _env_pref_float(
            ruta, "RF_HQ_KEEPALIVE_S", cfg.hq_keepalive_s)
        cfg.hq_open_timeout_ms = get_int(
            ruta, "RF_HQ_OPEN_TIMEOUT_MS", cfg.hq_open_timeout_ms)
        cfg.hq_max_crop_side = get_float(
            ruta, "RF_HQ_MAX_CROP_SIDE", cfg.hq_max_crop_side)
        # V4.9: flags HQ histórico (precedencia entorno > .env > default).
        cfg.hq_history_enabled = _env_pref_bool(
            ruta, "RF_HQ_HISTORY", cfg.hq_history_enabled)
        cfg.hq_history_window_s = max(30.0, _env_pref_float(
            ruta, "RF_HQ_HISTORY_WINDOW_S", cfg.hq_history_window_s))
        cfg.hq_history_max_window_s = max(
            cfg.hq_history_window_s, _env_pref_float(
                ruta, "RF_HQ_HISTORY_MAX_WINDOW_S",
                cfg.hq_history_max_window_s))
        cfg.hq_history_post_s = _env_pref_float(
            ruta, "RF_HQ_HISTORY_POST_S", cfg.hq_history_post_s)
        cfg.hq_history_clock_tol_s = _env_pref_float(
            ruta, "RF_HQ_HISTORY_CLOCK_TOL_S", cfg.hq_history_clock_tol_s)
        cfg.hq_history_max_age_s = _env_pref_float(
            ruta, "RF_HQ_HISTORY_MAX_AGE_S", cfg.hq_history_max_age_s)
        cfg.hq_history_require_geometry = _env_pref_bool(
            ruta, "RF_HQ_HISTORY_REQUIRE_GEOMETRY",
            cfg.hq_history_require_geometry)
        cfg.recovery_spool_root = _env_pref_str(
            ruta, "RF_RECOVERY_SPOOL_ROOT", cfg.recovery_spool_root)
        cfg.recovery_max_members = max(1, min(8, int(_env_pref_int(
            ruta, "RF_RECOVERY_MAX_MEMBERS", cfg.recovery_max_members) or 4)))
        cfg.recovery_scheduler_max_executions = max(0, int(_env_pref_int(
            ruta, "RF_RECOVERY_MAX_PER_WINDOW",
            cfg.recovery_scheduler_max_executions) or 4))
        _cc_mode = _env_pref_str(
            ruta, "RF_CONTEXTUAL_CORROBORATION",
            cfg.contextual_corroboration_mode).lower()
        cfg.contextual_corroboration_mode = (
            _cc_mode if _cc_mode in ("off", "shadow", "active") else "off")
        cfg.contextual_min_similarity = max(0.0, min(1.0, float(
            _env_pref_float(ruta, "RF_CONTEXTUAL_MIN_SIMILARITY",
                            cfg.contextual_min_similarity))))
        cfg.contextual_min_margin = max(0.0, min(1.0, float(
            _env_pref_float(ruta, "RF_CONTEXTUAL_MIN_MARGIN",
                            cfg.contextual_min_margin))))
        # V4/S01: SOLO la familia RF_RESCUE se resuelve con precedencia
        # entorno de proceso (Environment= de systemd) > `.env` > default.
        # El resto de flags conserva la lectura histórica de `.env`.
        cfg.rescue_enabled = get_bool_pref(
            ruta, "RF_RESCUE", cfg.rescue_enabled)
        cfg.rescue_min_frames = get_int_pref(
            ruta, "RF_RESCUE_MIN_FRAMES", cfg.rescue_min_frames)
        cfg.rescue_min_cos = get_float_pref(
            ruta, "RF_RESCUE_MIN_COS", cfg.rescue_min_cos)
        cfg.rescue_min_score = get_float_pref(
            ruta, "RF_RESCUE_MIN_SCORE", cfg.rescue_min_score)
        cfg.rescue_max_queue = get_int_pref(
            ruta, "RF_RESCUE_MAX_QUEUE", cfg.rescue_max_queue)
        cfg.rescue_max_age_s = get_float_pref(
            ruta, "RF_RESCUE_MAX_AGE_S", cfg.rescue_max_age_s)
        cfg.rescue_max_load = get_float_pref(
            ruta, "RF_RESCUE_MAX_LOAD", cfg.rescue_max_load)
        cfg.rescue_breaker_fails = get_int_pref(
            ruta, "RF_RESCUE_BREAKER_FAILS", cfg.rescue_breaker_fails)
        cfg.rescue_max_retries = get_int_pref(
            ruta, "RF_RESCUE_MAX_RETRIES", cfg.rescue_max_retries)
        cfg.rescue_retry_delay_s = get_float_pref(
            ruta, "RF_RESCUE_RETRY_DELAY_S", cfg.rescue_retry_delay_s)
        cfg.rescue_fusion = get_bool_pref(
            ruta, "RF_RESCUE_FUSION", cfg.rescue_fusion)
        cfg.rescue_fusion_min_frames = get_int_pref(
            ruta, "RF_RESCUE_FUSION_MIN_FRAMES",
            cfg.rescue_fusion_min_frames)
        cfg.rescue_fusion_max_residual = get_float_pref(
            ruta, "RF_RESCUE_FUSION_MAX_RESIDUAL",
            cfg.rescue_fusion_max_residual)
        cfg.rescue_fusion_min_corr = get_float_pref(
            ruta, "RF_RESCUE_FUSION_MIN_CORR", cfg.rescue_fusion_min_corr)
        cfg.apariencia_enabled = get_bool(
            ruta, "RF_APARIENCIA", cfg.apariencia_enabled)
        cfg.apariencia_min_cos = get_float(
            ruta, "RF_APARIENCIA_MIN_COS", cfg.apariencia_min_cos)
        cfg.apariencia_max_age_s = get_float(
            ruta, "RF_APARIENCIA_MAX_AGE_S", cfg.apariencia_max_age_s)
        cfg.calidad_fiable_enabled = get_bool(
            ruta, "RF_CALIDAD_FIABLE", cfg.calidad_fiable_enabled)
        cfg.calidad_fiable_min = get_float(
            ruta, "RF_CALIDAD_FIABLE_MIN", cfg.calidad_fiable_min)
        cfg.calidad_fiable_model = str(
            get(ruta, "RF_CALIDAD_FIABLE_MODEL", cfg.calidad_fiable_model) or "")
        cfg.calidad_fiable_max_ratio = get_float(
            ruta, "RF_CALIDAD_FIABLE_MAX_RATIO", cfg.calidad_fiable_max_ratio)
        cfg.calidad_fiable_window = get_int(
            ruta, "RF_CALIDAD_FIABLE_WINDOW", cfg.calidad_fiable_window)
        cfg.photo_identity_check = get_bool(
            ruta, "RF_PHOTO_IDENTITY_CHECK", cfg.photo_identity_check)
        cfg.photo_identity_min_cos = get_float(
            ruta, "RF_PHOTO_IDENTITY_MIN_COS", cfg.photo_identity_min_cos)
        cfg.sr_mf_k = get_int(ruta, "RF_SR_MF_K", cfg.sr_mf_k)
        cfg.sr_mf_min_face = get_int(ruta, "RF_SR_MF_MIN_FACE", cfg.sr_mf_min_face)
        cfg.sr_face_enabled = get_bool(ruta, "RF_SR_FACE_ENABLED", cfg.sr_face_enabled)
        cfg.sr_face_weight = get_float(ruta, "RF_SR_FACE_WEIGHT", cfg.sr_face_weight)
        cfg.sr_model_photo = get(ruta, "RF_SR_MODEL_PHOTO", cfg.sr_model_photo)
        cfg.hq_enabled = get_bool(ruta, "RF_HQ_ENABLED", cfg.hq_enabled)
        cfg.hq_max_workers = get_int(ruta, "RF_HQ_MAX_WORKERS", cfg.hq_max_workers)
        cfg.hq_load_max = get_float(ruta, "RF_HQ_MAX_LOAD", cfg.hq_load_max)
        cfg.hq_max_queue = get_int(ruta, "RF_HQ_MAX_QUEUE", cfg.hq_max_queue)
        cfg.busto_enabled = get_bool(ruta, "RF_BUSTO_ENABLED", cfg.busto_enabled)
        cfg.save_original_frame = get_bool(ruta, "RF_SAVE_ORIGINAL_FRAME", cfg.save_original_frame)
        cfg.evidence_max_side = get_int(ruta, "RF_EVIDENCE_MAX_SIDE", cfg.evidence_max_side)
        cfg.evidence_jpeg_quality = get_int(ruta, "RF_EVIDENCE_JPEG_QUALITY", cfg.evidence_jpeg_quality)
        cfg.busto_face_fill = get_float(ruta, "RF_BUSTO_FACE_FILL", cfg.busto_face_fill)
        cfg.display_face_min_cosine = get_float(ruta, "RF_DISPLAY_FACE_MIN_COS", cfg.display_face_min_cosine)
        cfg.face_every = get_int(ruta, "RF_FACE_EVERY", cfg.face_every)
        cfg.min_sharpness = get_float(ruta, "RF_MIN_SHARPNESS", cfg.min_sharpness)
        # Fase 2 (recall): capturar≠admitir.
        cfg.capture_keep_all = get_bool(ruta, "RF_CAPTURE_KEEP_ALL", cfg.capture_keep_all)
        cfg.capture_min_sharpness = get_float(ruta, "RF_CAPTURE_MIN_SHARPNESS", cfg.capture_min_sharpness)
        cfg.capture_min_det_score = get_float(ruta, "RF_CAPTURE_MIN_DET", cfg.capture_min_det_score)
        # El suelo de captura nunca debe ser más estricto que el de admisión.
        cfg.capture_min_sharpness = min(cfg.capture_min_sharpness, cfg.min_sharpness)
        cfg.capture_min_det_score = min(cfg.capture_min_det_score, cfg.min_det_score)
        cfg.face_min_side = get_int(ruta, "RF_FACE_MIN_SIDE", cfg.face_min_side)
        cfg.match_min_face_side = get_int(ruta, "RF_MATCH_MIN_FACE_SIDE", cfg.match_min_face_side)
        cfg.face_restore_min_side = get_int(ruta, "RF_FACE_RESTORE_MIN_SIDE", cfg.face_restore_min_side)
        cfg.sr_embed_enabled = get_bool(ruta, "RF_SR_EMBED_ENABLED", cfg.sr_embed_enabled)
        cfg.min_display_side = get_int(ruta, "RF_MIN_DISPLAY_SIDE", cfg.min_display_side)
        cfg.det_size = get_int(ruta, "RF_DET_SIZE", cfg.det_size)
        # A2 (spec 34): pasada baja del stream. Solo se acota a un rango sano;
        # el default sigue siendo 640.
        cfg.stream_det_low = min(1920, max(160, get_int(
            ruta, "RF_STREAM_DET_LOW", cfg.stream_det_low)))
        # V4.12: pasada ALTA del stream (0 = seguir usando `det_size`).
        cfg.stream_det_high = min(1920, max(0, get_int(
            ruta, "RF_STREAM_DET_HIGH", cfg.stream_det_high)))
        # A1 (spec 34): escalado sobre el recorte de la cara.
        cfg.escalate_margin = max(0.0, get_float(
            ruta, "RF_ESCALATE_MARGIN", cfg.escalate_margin))
        cfg.escalate_target_side = max(32.0, get_float(
            ruta, "RF_ESCALATE_TARGET_SIDE", cfg.escalate_target_side))
        cfg.escalate_max_crop = min(1920, max(64, get_int(
            ruta, "RF_ESCALATE_MAX_CROP", cfg.escalate_max_crop)))
        # A3 (spec 34): perfilado por etapa (off = sin coste).
        cfg.profile_enabled = get_bool(ruta, "RF_PROFILE", cfg.profile_enabled)
        cfg.face_gate = get_bool(ruta, "RF_FACE_GATE", cfg.face_gate)
        cfg.face_gate_det_size = get_int(ruta, "RF_FACE_GATE_DET_SIZE", cfg.face_gate_det_size)
        cfg.face_gate_samples = get_int(ruta, "RF_FACE_GATE_SAMPLES", cfg.face_gate_samples)
        cfg.two_stage_det = get_bool(ruta, "RF_TWO_STAGE_DET", cfg.two_stage_det)
        cfg.two_stage_det_size = get_int(ruta, "RF_TWO_STAGE_DET_SIZE", cfg.two_stage_det_size)
        cfg.crop_det_size = get_int(ruta, "RF_CROP_DET_SIZE", cfg.crop_det_size)
        # F2: zonas de caras autocalibradas (spec 34).
        cfg.facezone_enabled = get_bool(
            ruta, "RF_FACEZONE_ENABLED", cfg.facezone_enabled)
        cfg.facezone_min_faces = max(1, get_int(
            ruta, "RF_FACEZONE_MIN_FACES", cfg.facezone_min_faces))
        cfg.facezone_min_hours = max(1, get_int(
            ruta, "RF_FACEZONE_MIN_HOURS", cfg.facezone_min_hours))
        cfg.facezone_explore_every = max(0, get_int(
            ruta, "RF_FACEZONE_EXPLORE_EVERY", cfg.facezone_explore_every))
        cfg.facezone_upscale_max = max(1.0, get_float(
            ruta, "RF_FACEZONE_UPSCALE_MAX", cfg.facezone_upscale_max))
        cfg.facezone_max_zones = max(1, get_int(
            ruta, "RF_FACEZONE_MAX_ZONES", cfg.facezone_max_zones))
        cfg.facezone_target_side_px = max(1.0, get_float(
            ruta, "RF_FACEZONE_TARGET_SIDE", cfg.facezone_target_side_px))
        cfg.face_fill = get_float(ruta, "RF_FACE_FILL", cfg.face_fill)
        cfg.face_min_pad = get_int(ruta, "RF_FACE_MIN_PAD", cfg.face_min_pad)
        cfg.ram_min_free_gb = get_float(ruta, "RF_RAM_MIN_FREE_GB", cfg.ram_min_free_gb)

        # Umbrales de matching configurables (calibrados offline con motor/eval/eval.py
        # o por el ritual E del calibrador guiado; ver docs y libs/calibracion.php).
        cfg.match_threshold = get_float(ruta, "RF_MATCH_THRESHOLD", cfg.match_threshold)
        cfg.margin = get_float(ruta, "RF_MARGIN", cfg.margin)
        cfg.secure_threshold = get_float(ruta, "RF_SECURE_THRESHOLD", cfg.secure_threshold)
        cfg.group_threshold = get_float(ruta, "RF_GROUP_THRESHOLD", cfg.group_threshold)
        cfg.cluster_confirm = get_float(ruta, "RF_CLUSTER_CONFIRM", cfg.cluster_confirm)
        cfg.admission_cosine = get_float(ruta, "RF_ADMISSION_COSINE", cfg.admission_cosine)
        cfg.admission_margin = get_float(ruta, "RF_ADMISSION_MARGIN", cfg.admission_margin)
        cfg.exact_match_cos = get_float(ruta, "RF_EXACT_MATCH_COS", cfg.exact_match_cos)
        cfg.dedup_window_hours = get_float(ruta, "RF_DEDUP_WINDOW_HOURS", cfg.dedup_window_hours)
        cfg.pending_min_poses = get_int(ruta, "RF_PENDING_MIN_POSES", cfg.pending_min_poses)
        cfg.pending_max_wait_s = get_float(ruta, "RF_PENDING_MAX_WAIT_S", cfg.pending_max_wait_s)
        cfg.pending_max_attempts = get_int(ruta, "RF_PENDING_MAX_ATTEMPTS", cfg.pending_max_attempts)
        cfg.pending_merge_review_attempts = get_int(
            ruta, "RF_PENDING_MERGE_REVIEW_ATTEMPTS",
            cfg.pending_merge_review_attempts)
        cfg.pending_hard_deadline_s = get_float(ruta, "RF_PENDING_HARD_DEADLINE_S", cfg.pending_hard_deadline_s)
        cfg.consolidate_min_cos = get_float(ruta, "RF_CONSOLIDATE_MIN_COS", cfg.consolidate_min_cos)
        cfg.consolidate_min_margin = get_float(ruta, "RF_CONSOLIDATE_MIN_MARGIN", cfg.consolidate_min_margin)
        cfg.consolidate_min_face_side = get_float(
            ruta, "RF_CONSOLIDATE_MIN_FACE_SIDE", cfg.consolidate_min_face_side)
        cfg.consolidate_small_face_cos = get_float(
            ruta, "RF_CONSOLIDATE_SMALL_FACE_COS",
            cfg.consolidate_small_face_cos)
        cfg.consolidation_evidence_max = get_int(
            ruta, "RF_CONSOLIDATION_EVIDENCE_MAX",
            cfg.consolidation_evidence_max)
        cfg.consolidation_gallery_max = get_int(
            ruta, "RF_CONSOLIDATION_GALLERY_MAX",
            cfg.consolidation_gallery_max)
        cfg.consolidate_interval_s = get_float(ruta, "RF_CONSOLIDATE_INTERVAL_S", cfg.consolidate_interval_s)
        # Spec 36: continuidad espaciotemporal, evidencia de pases y fusión por
        # corte de pista / segundo persistente (todo reversible por `.env`).
        cfg.identity_evidence = get_bool(
            ruta, "RF_IDENTITY_EVIDENCE", cfg.identity_evidence)
        cfg.identity_evidence_cap = get_int(
            ruta, "RF_IDENTITY_EVIDENCE_CAP", cfg.identity_evidence_cap)
        cfg.continuity_window_s = get_float(
            ruta, "RF_CONTINUITY_WINDOW_S", cfg.continuity_window_s)
        cfg.continuity_max_dist_side = get_float(
            ruta, "RF_CONTINUITY_MAX_DIST_SIDE", cfg.continuity_max_dist_side)
        cfg.continuity_min_iou = get_float(
            ruta, "RF_CONTINUITY_MIN_IOU", cfg.continuity_min_iou)
        cfg.continuity_min_cos = get_float(
            ruta, "RF_CONTINUITY_MIN_COS", cfg.continuity_min_cos)
        cfg.continuity_block_max_dt_s = get_float(
            ruta, "RF_CONTINUITY_BLOCK_MAX_DT_S",
            cfg.continuity_block_max_dt_s)
        cfg.consolidate_continuity = get_bool(
            ruta, "RF_CONSOLIDATE_CONTINUITY", cfg.consolidate_continuity)
        cfg.consolidate_runnerup = get_bool(
            ruta, "RF_CONSOLIDATE_RUNNERUP", cfg.consolidate_runnerup)
        cfg.dup_runnerup_min_obs = get_int(
            ruta, "RF_DUP_RUNNERUP_MIN_OBS", cfg.dup_runnerup_min_obs)
        cfg.dup_runnerup_min_cos = get_float(
            ruta, "RF_DUP_RUNNERUP_MIN_COS", cfg.dup_runnerup_min_cos)
        # Fusión por evidencia combinada (Tarea 3): 2+ señales, sin coocurrencia.
        cfg.combined_evidence = get_bool(
            ruta, "RF_COMBINED_EVIDENCE", cfg.combined_evidence)
        cfg.combined_require_face = get_bool(
            ruta, "RF_COMBINED_REQUIRE_FACE", cfg.combined_require_face)
        cfg.combined_face_band_min = get_float(
            ruta, "RF_COMBINED_FACE_BAND_MIN", cfg.combined_face_band_min)
        cfg.combined_sil_min = get_float(
            ruta, "RF_COMBINED_SIL_MIN", cfg.combined_sil_min)
        cfg.combined_use_sil = get_bool(
            ruta, "RF_COMBINED_USE_SIL", cfg.combined_use_sil)
        cfg.combined_torso_min = get_float(
            ruta, "RF_COMBINED_TORSO_MIN", cfg.combined_torso_min)
        cfg.combined_min_signals = get_int(
            ruta, "RF_COMBINED_MIN_SIGNALS", cfg.combined_min_signals)
        cfg.combined_torso_fresh_min = get_float(
            ruta, "RF_COMBINED_TORSO_FRESH_MIN", cfg.combined_torso_fresh_min)
        cfg.pending_pool_cross_camera = get_bool(
            ruta, "RF_PENDING_POOL_CROSS_CAMERA", cfg.pending_pool_cross_camera)
        cfg.pending_pool_min_signals = get_int(
            ruta, "RF_PENDING_POOL_MIN_SIGNALS", cfg.pending_pool_min_signals)
        cfg.pending_pool_same_frame_dt_s = get_float(
            ruta, "RF_PENDING_POOL_SAME_FRAME_DT_S",
            cfg.pending_pool_same_frame_dt_s)
        cfg.pending_tentative_s = get_float(
            ruta, "RF_PENDING_TENTATIVE_S", cfg.pending_tentative_s)
        cfg.pending_confirm_min_obs = get_int(
            ruta, "RF_PENDING_CONFIRM_MIN_OBS", cfg.pending_confirm_min_obs)
        cfg.consolidation_use_evidence = get_bool(
            ruta, "RF_CONSOLIDATION_USE_EVIDENCE",
            cfg.consolidation_use_evidence)
        cfg.cooccur_window_s = get_float(ruta, "RF_COOCCUR_WINDOW_S", cfg.cooccur_window_s)
        cfg.provisional_backs = get_bool(ruta, "RF_PROVISIONAL_BACKS", cfg.provisional_backs)
        cfg.provisional_min_cos = get_float(ruta, "RF_PROVISIONAL_MIN_COS", cfg.provisional_min_cos)
        # Freno anti-fragmentación: por defecto (False) los verdicts que no son
        # `match` confirmado NO crean identidad persistente; solo revisión.
        cfg.autoenroll_new = get_bool(ruta, "RF_AUTOENROLL_NEW", cfg.autoenroll_new)
        # Ocupante habitual de cámara (2026-12-21).
        cfg.habitual_enabled = get_bool(ruta, "RF_HABITUAL_ENABLED", cfg.habitual_enabled)
        cfg.habitual_window_s = get_float(ruta, "RF_HABITUAL_WINDOW_S", cfg.habitual_window_s)
        cfg.habitual_min_cos = get_float(ruta, "RF_HABITUAL_MIN_COS", cfg.habitual_min_cos)
        cfg.habitual_tolerance = get_float(ruta, "RF_HABITUAL_TOLERANCE", cfg.habitual_tolerance)
        # Identidad autónoma: umbrales de existencia y confirmación.
        cfg.identity_min_sharpness = get_float(
            ruta, "RF_IDENTITY_MIN_SHARPNESS", cfg.identity_min_sharpness)
        cfg.identity_min_face_side = get_float(
            ruta, "RF_IDENTITY_MIN_FACE_SIDE", cfg.identity_min_face_side)
        cfg.identity_hard_floor_side = get_float(
            ruta, "RF_IDENTITY_HARD_FLOOR_SIDE", cfg.identity_hard_floor_side)
        cfg.identity_min_det_score = get_float(
            ruta, "RF_IDENTITY_MIN_DET_SCORE", cfg.identity_min_det_score)
        cfg.identity_min_emb_norm = get_float(
            ruta, "RF_IDENTITY_MIN_EMB_NORM", cfg.identity_min_emb_norm)
        cfg.identity_faceness_keep_min_side = get_float(
            ruta, "RF_IDENTITY_FACENESS_KEEP_MIN_SIDE",
            cfg.identity_faceness_keep_min_side)
        cfg.identity_min_emb_norm_bands = str(
            get(ruta, "RF_IDENTITY_MIN_EMB_NORM_BANDS",
                cfg.identity_min_emb_norm_bands) or "").strip()
        cfg.identity_session_cos = get_float(
            ruta, "RF_IDENTITY_SESSION_COS", cfg.identity_session_cos)
        cfg.identity_session_ttl_s = get_float(
            ruta, "RF_IDENTITY_SESSION_TTL_S", cfg.identity_session_ttl_s)
        cfg.identity_session_min_obs = get_int(
            ruta, "RF_IDENTITY_SESSION_MIN_OBS", cfg.identity_session_min_obs)
        cfg.identity_excellent_sharpness = get_float(
            ruta, "RF_IDENTITY_EXCELLENT_SHARPNESS", cfg.identity_excellent_sharpness)
        cfg.identity_confirm_after_s = get_float(
            ruta, "RF_IDENTITY_CONFIRM_AFTER_S", cfg.identity_confirm_after_s)
        # Scoring del stream autónomo (max|centroid|blend; inválido -> centroid).
        identity_mode = get(
            ruta, "RF_IDENTITY_SCORE_MODE", cfg.identity_score_mode).strip().lower()
        cfg.identity_score_mode = (
            identity_mode if identity_mode in ("max", "centroid", "blend")
            else "centroid")
        cfg.identity_track_iou = get_float(
            ruta, "RF_IDENTITY_TRACK_IOU", cfg.identity_track_iou)
        cfg.identity_dup_cosine = get_float(
            ruta, "RF_IDENTITY_DUP_COSINE", cfg.identity_dup_cosine)
        cfg.identity_gallery_min_side = get_float(
            ruta, "RF_IDENTITY_GALLERY_MIN_SIDE", cfg.identity_gallery_min_side)
        cfg.identity_match_min_side = get_float(
            ruta, "RF_IDENTITY_MATCH_MIN_SIDE", cfg.identity_match_min_side)
        cfg.identity_max_encodings = get_int(
            ruta, "RF_IDENTITY_MAX_ENCODINGS", cfg.identity_max_encodings)
        cfg.review_enabled = get_bool(
            ruta, "RF_REVIEW_ENABLED", cfg.review_enabled)
        # Anti-duplicados en caras pequeñas / pistas / consolidación (2026-12-03).
        cfg.identity_small_face_block = get_bool(
            ruta, "RF_IDENTITY_SMALL_FACE_BLOCK", cfg.identity_small_face_block)
        cfg.identity_sharpness_normalize = get_bool(
            ruta, "RF_IDENTITY_SHARPNESS_NORMALIZE", cfg.identity_sharpness_normalize)
        cfg.identity_track_center_dist = get_float(
            ruta, "RF_IDENTITY_TRACK_CENTER_DIST", cfg.identity_track_center_dist)
        cfg.identity_track_max_age_s = get_float(
            ruta, "RF_IDENTITY_TRACK_MAX_AGE_S", cfg.identity_track_max_age_s)
        cfg.identity_secure_admission = get_bool(
            ruta, "RF_IDENTITY_SECURE_ADMISSION", cfg.identity_secure_admission)
        cfg.object_registry_suppress = get_bool(
            ruta, "RF_OBJECT_REGISTRY_SUPPRESS", cfg.object_registry_suppress)
        cfg.object_registry_margin = get_float(
            ruta, "RF_OBJECT_REGISTRY_MARGIN", cfg.object_registry_margin)
        cfg.consolidation_enqueue = get_bool(
            ruta, "RF_CONSOLIDATION_ENQUEUE", cfg.consolidation_enqueue)
        # Grupos de duplicados y barrido periódico (2026-12-04).
        cfg.identity_dup_group = get_bool(
            ruta, "RF_IDENTITY_DUP_GROUP", cfg.identity_dup_group)
        cfg.identity_dup_group_cos = get_float(
            ruta, "RF_IDENTITY_DUP_GROUP_COS", cfg.identity_dup_group_cos)
        cfg.identity_birth_min_side = get_float(
            ruta, "RF_IDENTITY_BIRTH_MIN_SIDE", cfg.identity_birth_min_side)
        cfg.identity_birth_min_stream_side = get_float(
            ruta, "RF_IDENTITY_BIRTH_MIN_STREAM_SIDE",
            cfg.identity_birth_min_stream_side)
        cfg.identity_birth_min_obs_small = get_int(
            ruta, "RF_IDENTITY_BIRTH_MIN_OBS_SMALL", cfg.identity_birth_min_obs_small)
        cfg.identity_birth_min_track_s = get_float(
            ruta, "RF_IDENTITY_BIRTH_MIN_TRACK_S", cfg.identity_birth_min_track_s)
        cfg.identity_small_face_match = get_bool(
            ruta, "RF_IDENTITY_SMALL_FACE_MATCH", cfg.identity_small_face_match)
        cfg.identity_gray_confirm = get_bool(
            ruta, "RF_IDENTITY_GRAY_CONFIRM", cfg.identity_gray_confirm)
        cfg.identity_gray_min_obs = get_int(
            ruta, "RF_IDENTITY_GRAY_MIN_OBS", cfg.identity_gray_min_obs)
        cfg.identity_gray_margin_publish = get_bool(
            ruta, "RF_IDENTITY_GRAY_MARGIN_PUBLISH",
            cfg.identity_gray_margin_publish)
        cfg.identity_keep_small_faces = get_bool(
            ruta, "RF_IDENTITY_KEEP_SMALL_FACES",
            cfg.identity_keep_small_faces)
        # V3/F8: estados de evidencia y política de conservación (OFF default).
        # `os.environ` (Environment= de systemd) manda sobre `.env` porque las
        # units versionadas son el mecanismo de activación.
        cfg.evidence_states_v3 = _env_pref_bool(
            ruta, "RF_EVIDENCE_STATES_V3", cfg.evidence_states_v3)
        cfg.keep_low_quality = _env_pref_bool(
            ruta, "RF_KEEP_LOW_QUALITY", cfg.keep_low_quality)
        cfg.evidence_max_alternatives = _env_pref_int(
            ruta, "RF_EVIDENCE_MAX_ALTERNATIVES", cfg.evidence_max_alternatives)
        cfg.evidence_max_derived = _env_pref_int(
            ruta, "RF_EVIDENCE_MAX_DERIVED", cfg.evidence_max_derived)
        cfg.evidence_retention_s = _env_pref_float(
            ruta, "RF_EVIDENCE_RETENTION_S", cfg.evidence_retention_s)
        cfg.identity_small_face_consensus_obs = get_int(
            ruta, "RF_SMALL_FACE_CONSENSUS_OBS",
            cfg.identity_small_face_consensus_obs)
        cfg.identity_small_face_consensus_threshold = get_float(
            ruta, "RF_SMALL_FACE_CONSENSUS_COS",
            cfg.identity_small_face_consensus_threshold)
        cfg.identity_late_min_obs = get_int(
            ruta, "RF_IDENTITY_LATE_MIN_OBS", cfg.identity_late_min_obs)
        cfg.identity_admit_min_score = get_float(
            ruta, "RF_IDENTITY_ADMIT_MIN_SCORE", cfg.identity_admit_min_score)
        cfg.identity_admit_min_side = get_float(
            ruta, "RF_IDENTITY_ADMIT_MIN_SIDE", cfg.identity_admit_min_side)
        cfg.identity_profile_min_track_s = get_float(
            ruta, "RF_IDENTITY_PROFILE_MIN_TRACK_S", cfg.identity_profile_min_track_s)
        cfg.identity_publish_margin = get_float(
            ruta, "RF_IDENTITY_PUBLISH_MARGIN", cfg.identity_publish_margin)
        cfg.identity_small_face_secure = get_float(
            ruta, "RF_SMALL_FACE_SECURE_THRESHOLD", cfg.identity_small_face_secure)
        cfg.identity_small_face_margin = get_float(
            ruta, "RF_SMALL_FACE_MARGIN", cfg.identity_small_face_margin)
        cfg.identity_session_crops = get_int(
            ruta, "RF_IDENTITY_SESSION_CROPS", cfg.identity_session_crops)
        cfg.identity_session_resolve = get_bool(
            ruta, "RF_IDENTITY_SESSION_RESOLVE", cfg.identity_session_resolve)
        cfg.identity_session_resolve_min_side = get_float(
            ruta, "RF_IDENTITY_SESSION_MIN_SIDE", cfg.identity_session_resolve_min_side)
        cfg.identity_cam_memory = get_bool(
            ruta, "RF_IDENTITY_CAM_MEMORY", cfg.identity_cam_memory)
        cfg.identity_cam_memory_ttl_s = get_float(
            ruta, "RF_IDENTITY_CAM_MEMORY_TTL_S", cfg.identity_cam_memory_ttl_s)
        cfg.identity_cam_memory_cos = get_float(
            ruta, "RF_IDENTITY_CAM_MEMORY_COS", cfg.identity_cam_memory_cos)
        cfg.identity_gallery_min_coherence = get_float(
            ruta, "RF_IDENTITY_GALLERY_MIN_COH", cfg.identity_gallery_min_coherence)
        cfg.identity_score_topk = get_int(
            ruta, "RF_IDENTITY_SCORE_TOPK", cfg.identity_score_topk)
        cfg.identity_centroid_w = get_float(
            ruta, "RF_IDENTITY_CENTROID_W", cfg.identity_centroid_w)
        cfg.consolidation_groups = get_bool(
            ruta, "RF_CONSOLIDATION_GROUPS", cfg.consolidation_groups)
        cfg.consolidation_sweep_s = get_float(
            ruta, "RF_CONSOLIDATION_SWEEP_S", cfg.consolidation_sweep_s)
        # Poses (2026-12-04).
        cfg.identity_pose_gate = get_bool(
            ruta, "RF_IDENTITY_POSE_GATE", cfg.identity_pose_gate)
        cfg.identity_pose_aware = get_bool(
            ruta, "RF_IDENTITY_POSE_AWARE", cfg.identity_pose_aware)
        cfg.identity_birth_max_yaw = get_float(
            ruta, "RF_IDENTITY_BIRTH_MAX_YAW", cfg.identity_birth_max_yaw)
        cfg.identity_match_max_yaw = get_float(
            ruta, "RF_IDENTITY_MATCH_MAX_YAW", cfg.identity_match_max_yaw)
        cfg.identity_max_pitch = get_float(
            ruta, "RF_IDENTITY_MAX_PITCH", cfg.identity_max_pitch)
        # Nacimiento con evidencia y candidatos (2026-12-07).
        late_policy = get(
            ruta, "RF_IDENTITY_LATE_BIRTH_POLICY",
            cfg.identity_late_birth_policy).strip().lower()
        cfg.identity_late_birth_policy = (
            late_policy if late_policy in ("confirmed", "always", "tentative")
            else "confirmed")
        cfg.identity_candidate_cos = get_float(
            ruta, "RF_IDENTITY_CANDIDATE_COS", cfg.identity_candidate_cos)
        cfg.identity_candidate_min_obs = get_int(
            ruta, "RF_IDENTITY_CANDIDATE_MIN_OBS", cfg.identity_candidate_min_obs)
        cfg.identity_candidate_min_span_s = get_float(
            ruta, "RF_IDENTITY_CANDIDATE_MIN_SPAN_S", cfg.identity_candidate_min_span_s)
        cfg.identity_candidate_ttl_s = get_float(
            ruta, "RF_IDENTITY_CANDIDATE_TTL_S", cfg.identity_candidate_ttl_s)
        cfg.identity_candidate_max = get_int(
            ruta, "RF_IDENTITY_CANDIDATE_MAX", cfg.identity_candidate_max)
        cfg.identity_evidence_admission = get_bool(
            ruta, "RF_IDENTITY_EVIDENCE_ADMISSION", cfg.identity_evidence_admission)
        # Cascada en el stream (2026-12-04).
        cfg.stream_publish_sin_rostro = get_bool(
            ruta, "RF_STREAM_PUBLISH_SIN_ROSTRO", cfg.stream_publish_sin_rostro)
        cfg.stream_publish_presencia_sin_cara = get_bool(
            ruta, "RF_STREAM_PUBLISH_PRESENCIA_SIN_CARA",
            cfg.stream_publish_presencia_sin_cara)
        cfg.stream_presencia_min_motion = get_float(
            ruta, "RF_STREAM_PRESENCIA_MIN_MOTION",
            cfg.stream_presencia_min_motion)
        cfg.stream_presencia_min_roi = get_float(
            ruta, "RF_STREAM_PRESENCIA_MIN_ROI", cfg.stream_presencia_min_roi)
        cfg.stream_cascade = get_bool(
            ruta, "RF_STREAM_CASCADE", cfg.stream_cascade)
        _cb = str(get(ruta, "RF_STREAM_CASCADE_BIRTH", cfg.stream_cascade_birth)
                  or "shadow").strip().lower()
        cfg.stream_cascade_birth = _cb if _cb in ("off", "shadow", "active") else "shadow"
        cfg.stream_cascade_topk = get_int(
            ruta, "RF_STREAM_CASCADE_TOPK", cfg.stream_cascade_topk)
        cfg.stream_torso_enabled = get_bool(
            ruta, "RF_STREAM_TORSO_ENABLED", cfg.stream_torso_enabled)
        cfg.stream_torso_admit = get_bool(
            ruta, "RF_STREAM_TORSO_ADMIT", cfg.stream_torso_admit)
        cfg.stream_torso_confirm = get_float(
            ruta, "RF_STREAM_TORSO_CONFIRM", cfg.stream_torso_confirm)
        cfg.stream_torso_min_conf = get_float(
            ruta, "RF_STREAM_TORSO_MIN_CONF", cfg.stream_torso_min_conf)
        cfg.identity_profile_min_obs = get_int(
            ruta, "RF_IDENTITY_PROFILE_MIN_OBS", cfg.identity_profile_min_obs)
        cfg.openai_extreme_only = get_bool(
            ruta, "RF_OPENAI_EXTREME_ONLY", cfg.openai_extreme_only)
        cfg.openai_extreme_daily = get_int(
            ruta, "RF_OPENAI_EXTREME_DAILY", cfg.openai_extreme_daily)
        cfg.openai_extreme_min_obs = get_int(
            ruta, "RF_OPENAI_EXTREME_MIN_OBS", cfg.openai_extreme_min_obs)
        cfg.stream_vlm_confirm = get_float(
            ruta, "RF_STREAM_VLM_CONFIRM", cfg.stream_vlm_confirm)
        cfg.stream_vlm_inline = get_bool(
            ruta, "RF_STREAM_VLM_INLINE", cfg.stream_vlm_inline)
        # Invariante anti-inconsistencia (G2): secure SIEMPRE por encima de match.
        # Producción llegó a correr secure=0.45 < match=0.48 (el gate s1<match se
        # ejecuta antes y el suelo seguro no rescataba la banda [0.45, 0.48)).
        cfg.secure_threshold = max(cfg.secure_threshold, cfg.match_threshold + 0.03)

        # Motor de decisión situacional: flags de activación gradual y umbrales
        # de confianza por capa (sin tocar código).
        cfg.cascade_enabled = get_bool(ruta, "RF_CASCADE_ENABLED", cfg.cascade_enabled)
        cfg.torso_enabled = get_bool(ruta, "RF_TORSO_ENABLED", cfg.torso_enabled)
        cfg.attributes_enabled = get_bool(ruta, "RF_ATTRIBUTES_ENABLED", cfg.attributes_enabled)
        cfg.attributes_weight = get_float(ruta, "RF_ATTRIBUTES_WEIGHT", cfg.attributes_weight)
        cfg.silueta_enabled = get_bool(ruta, "RF_SILUETA_ENABLED", cfg.silueta_enabled)
        cfg.silueta_confirm_enabled = get_bool(ruta, "RF_SILUETA_CONFIRM", cfg.silueta_confirm_enabled)
        cfg.perfil_layer_enabled = get_bool(ruta, "RF_PERFIL_LAYER_ENABLED", cfg.perfil_layer_enabled)
        cfg.vlm_enabled = get_bool(ruta, "RF_VLM_ENABLED", cfg.vlm_enabled)
        cfg.openai_enabled = get_bool(ruta, "RF_OPENAI_ENABLED", cfg.openai_enabled)
        # V4.12: capa LLM/VLM RETIRADA por decisión del propietario ("descartar
        # el analizar fotos con llm"). El proveedor externo y el VLM local
        # quedan definitivamente OFF aunque el `.env` o la unit los activen:
        # la decisión se toma solo con la cara y las capas locales.
        cfg.vlm_enabled = False
        cfg.openai_enabled = False
        cfg.stream_vlm_inline = False
        cfg.sync_tail_budget_ms = get_int(ruta, "RF_SYNC_TAIL_BUDGET_MS", cfg.sync_tail_budget_ms)
        cfg.external_provider_allowed = get_bool(ruta, "RF_EXTERNAL_PROVIDER_ALLOWED", cfg.external_provider_allowed)
        # V4.12: proveedor externo RETIRADO (ver bloque LLM/VLM arriba).
        cfg.external_provider_allowed = False
        cfg.min_layer_conf = get_float(ruta, "RF_MIN_LAYER_CONF", cfg.min_layer_conf)
        cfg.llm_min_conf = get_float(ruta, "RF_LLM_MIN_CONF", cfg.llm_min_conf)
        cfg.veto_conf = get_float(ruta, "RF_VETO_CONF", cfg.veto_conf)
        cfg.gray_low = get_float(ruta, "RF_GRAY_LOW", cfg.gray_low)
        cfg.gray_high = get_float(ruta, "RF_GRAY_HIGH", cfg.gray_high)
        cfg.escalate_band = get_float(ruta, "RF_ESCALATE_BAND", cfg.escalate_band)
        cfg.silueta_min_score = get_float(ruta, "RF_SILUETA_MIN_SCORE", cfg.silueta_min_score)
        # Validez de pose (una pose fuera de rango o no finita es "desconocida").
        cfg.pose_valid_yaw = get_float(ruta, "RF_POSE_VALID_YAW", cfg.pose_valid_yaw)
        cfg.pose_valid_pitch = get_float(ruta, "RF_POSE_VALID_PITCH", cfg.pose_valid_pitch)
        cfg.pose_valid_roll = get_float(ruta, "RF_POSE_VALID_ROLL", cfg.pose_valid_roll)
        cfg.new_low_floor = get_float(ruta, "RF_NEW_LOW_FLOOR", cfg.new_low_floor)
        cfg.low_band_min_agreements = get_int(ruta, "RF_LOW_BAND_AGREEMENTS", cfg.low_band_min_agreements)
        cfg.early_exit_min_margin = get_float(ruta, "RF_EARLY_EXIT_MIN_MARGIN", cfg.early_exit_min_margin)
        # Scoring por centroide (configurable y retrocompatible). En modo "max"
        # NO se toca ningún umbral RF_* histórico: los centroid_* se leen para
        # auditoría, pero solo se APLICAN si face_score_mode != "max".
        mode = get(ruta, "RF_FACE_SCORE_MODE", cfg.face_score_mode).strip().lower()
        cfg.face_score_mode = mode if mode in ("max", "centroid", "blend") else "max"
        cfg.face_centroid_w = get_float(ruta, "RF_FACE_CENTROID_W", cfg.face_centroid_w)
        cfg.centroid_match_threshold = get_float(
            ruta, "RF_CENTROID_MATCH_THRESHOLD", cfg.centroid_match_threshold)
        cfg.centroid_secure_threshold = get_float(
            ruta, "RF_CENTROID_SECURE_THRESHOLD", cfg.centroid_secure_threshold)
        cfg.centroid_margin = get_float(ruta, "RF_CENTROID_MARGIN", cfg.centroid_margin)
        cfg.centroid_admission_cosine = get_float(
            ruta, "RF_CENTROID_ADMISSION_COSINE", cfg.centroid_admission_cosine)
        cfg.centroid_gray_low = get_float(ruta, "RF_CENTROID_GRAY_LOW", cfg.centroid_gray_low)
        cfg.centroid_gray_high = get_float(ruta, "RF_CENTROID_GRAY_HIGH", cfg.centroid_gray_high)
        cfg.centroid_new_low_floor = get_float(
            ruta, "RF_CENTROID_NEW_LOW_FLOOR", cfg.centroid_new_low_floor)
        if cfg.face_score_mode != "max":
            # Escala centroide: los umbrales EFECTIVOS pasan a los centroid_*
            # (a su vez configurables vía RF_CENTROID_*).
            cfg.match_threshold = cfg.centroid_match_threshold
            cfg.secure_threshold = cfg.centroid_secure_threshold
            cfg.margin = cfg.centroid_margin
            cfg.admission_cosine = cfg.centroid_admission_cosine
            cfg.gray_low = cfg.centroid_gray_low
            cfg.gray_high = cfg.centroid_gray_high
            cfg.new_low_floor = cfg.centroid_new_low_floor
            # Invariante G2 reaplicado tras el override de escala.
            cfg.secure_threshold = max(cfg.secure_threshold, cfg.match_threshold + 0.03)
        cfg.calib_apply = get_bool(ruta, "RF_CALIB_APPLY", cfg.calib_apply)
        # Enrolamiento: umbral de nitidez de las caras del registro (ajustable sin código).
        cfg.enrollment_min_sharpness = get_float(ruta, "RF_ENROLL_MIN_SHARPNESS", cfg.enrollment_min_sharpness)

        # --- Mejora del clasificador (2026-12-10) ---
        _sm = str(get(ruta, "RF_SILUETA_MODE", cfg.silueta_mode) or "log").strip().lower()
        cfg.silueta_mode = _sm if _sm in ("log", "veto_merge", "off") else "log"
        # Compatibilidad: el modo decide si la silueta puede votar.
        cfg.silueta_enabled = (cfg.silueta_mode != "off")
        cfg.silueta_confirm_enabled = False
        cfg.silueta_veto = get_float(ruta, "RF_SILUETA_VETO", cfg.silueta_veto)

        _cm = str(get(ruta, "RF_COMBINED_MODE", cfg.combined_mode) or "deferred").strip().lower()
        cfg.combined_mode = _cm if _cm in ("deferred", "off", "auto") else "deferred"
        cfg.combined_face_min = get_float(
            ruta, "RF_COMBINED_FACE_MIN", cfg.combined_face_min)
        cfg.combined_defer_s = get_float(
            ruta, "RF_COMBINED_DEFER_S", cfg.combined_defer_s)
        cfg.combined_defer_max_reeval = get_int(
            ruta, "RF_COMBINED_DEFER_MAX_REEVAL", cfg.combined_defer_max_reeval)

        cfg.birth_gate = get_bool(ruta, "RF_BIRTH_GATE", cfg.birth_gate)
        cfg.birth_pending_s = get_float(
            ruta, "RF_BIRTH_PENDING_S", cfg.birth_pending_s)
        cfg.birth_max_defer_s = get_float(
            ruta, "RF_BIRTH_MAX_DEFER_S", cfg.birth_max_defer_s)
        if cfg.birth_max_defer_s < cfg.birth_pending_s:
            cfg.birth_max_defer_s = cfg.birth_pending_s
        cfg.birth_require_frontal = get_bool(
            ruta, "RF_BIRTH_REQUIRE_FRONTAL", cfg.birth_require_frontal)
        cfg.birth_min_obs = get_int(ruta, "RF_BIRTH_MIN_OBS", cfg.birth_min_obs)
        cfg.birth_min_poses = get_int(
            ruta, "RF_BIRTH_MIN_POSES", cfg.birth_min_poses)
        cfg.birth_min_track_s = get_float(
            ruta, "RF_BIRTH_MIN_TRACK_S", cfg.birth_min_track_s)
        cfg.birth_candidate_floor = get_float(
            ruta, "RF_BIRTH_CANDIDATE_FLOOR", cfg.birth_candidate_floor)
        cfg.birth_use_evidence = get_bool(
            ruta, "RF_BIRTH_USE_EVIDENCE", cfg.birth_use_evidence)
        cfg.birth_torso_support = get_bool(
            ruta, "RF_BIRTH_TORSO_SUPPORT", cfg.birth_torso_support)
        cfg.birth_sil_veto = get_bool(
            ruta, "RF_BIRTH_SIL_VETO", cfg.birth_sil_veto)
        cfg.birth_audit = get_bool(ruta, "RF_BIRTH_AUDIT", cfg.birth_audit)
        cfg.birth_min_quality_grad = get_float(
            ruta, "RF_BIRTH_MIN_QUALITY_GRAD", cfg.birth_min_quality_grad)

        _tb = str(get(ruta, "RF_TEMPLATE_BANK", cfg.template_bank) or "evidence").strip().lower()
        cfg.template_bank = _tb if _tb in ("evidence", "off") else "evidence"
        cfg.template_bank_max = get_int(
            ruta, "RF_TEMPLATE_BANK_MAX", cfg.template_bank_max)
        cfg.template_bank_min_side = get_float(
            ruta, "RF_TEMPLATE_BANK_MIN_SIDE", cfg.template_bank_min_side)
        cfg.template_bank_min_norm = get_float(
            ruta, "RF_TEMPLATE_BANK_MIN_NORM", cfg.template_bank_min_norm)
        cfg.template_bank_min_sharpness = get_float(
            ruta, "RF_TEMPLATE_BANK_MIN_SHARPNESS", cfg.template_bank_min_sharpness)
        cfg.template_bank_weight = get_float(
            ruta, "RF_TEMPLATE_BANK_WEIGHT", cfg.template_bank_weight)
        cfg.template_bank_max_age_d = _env_pref_float(
            ruta, "RF_TEMPLATE_BANK_MAX_AGE_D", cfg.template_bank_max_age_d)

        cfg.purity_audit = get_bool(ruta, "RF_PURITY_AUDIT", cfg.purity_audit)
        cfg.purity_quarantine = get_bool(
            ruta, "RF_PURITY_QUARANTINE", cfg.purity_quarantine)
        cfg.purity_p5 = get_float(ruta, "RF_PURITY_P5", cfg.purity_p5)
        # V4.4 U03.06: precedencia entorno > .env > default.
        cfg.purity_quarantine_veto = _env_pref_bool(
            ruta, "RF_PURITY_QUARANTINE_VETO", cfg.purity_quarantine_veto)
        cfg.merge_side_moving = _env_pref_bool(
            ruta, "RF_MERGE_SIDE_MOVING", cfg.merge_side_moving)
        cfg.merge_impure_dst_guard = _env_pref_bool(
            ruta, "RF_MERGE_IMPURE_DST_GUARD", cfg.merge_impure_dst_guard)
        cfg.merge_impure_neighbor_cos = _env_pref_float(
            ruta, "RF_MERGE_IMPURE_NEIGHBOR_COS", cfg.merge_impure_neighbor_cos)
        cfg.merge_singleton_same_cam = _env_pref_bool(
            ruta, "RF_MERGE_SINGLETON_SAME_CAM", cfg.merge_singleton_same_cam)
        cfg.merge_singleton_cos = _env_pref_float(
            ruta, "RF_MERGE_SINGLETON_COS", cfg.merge_singleton_cos)

        _pc = str(get(ruta, "RF_POSE_CALIB", cfg.pose_calib) or "shadow").strip().lower()
        cfg.pose_calib = _pc if _pc in ("off", "shadow", "active") else "shadow"
        cfg.pose_calib_model = str(
            get(ruta, "RF_POSE_CALIB_MODEL", cfg.pose_calib_model) or "")
        cfg.pose_calib_min = get_float(
            ruta, "RF_POSE_CALIB_MIN", cfg.pose_calib_min)

        _pj = str(get(ruta, "RF_PROJECTION", cfg.projection) or "off").strip().lower()
        cfg.projection = _pj if _pj in ("off", "shadow", "active") else "off"
        cfg.projection_model = str(
            get(ruta, "RF_PROJECTION_MODEL", cfg.projection_model) or "")
        cfg.projection_alpha = get_float(
            ruta, "RF_PROJECTION_ALPHA", cfg.projection_alpha)
        _sym = str(get(ruta, "RF_SYMMETRY", cfg.symmetry) or "off").strip().lower()
        cfg.symmetry = _sym if _sym in ("off", "shadow", "aux") else "off"
        cfg.vlm_offline_merge = get_bool(
            ruta, "RF_VLM_OFFLINE_MERGE", cfg.vlm_offline_merge)
        cfg.merge_sil_veto = get_bool(
            ruta, "RF_MERGE_SIL_VETO", cfg.merge_sil_veto)
        return cfg
