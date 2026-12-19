"""Restauración adaptativa de recortes faciales (F10, librería aislada).

Principio: **solo mejorar imágenes que realmente se benefician** y **nunca
sustituir el original**. Todo el procesado es OpenCV clásico (gamma adaptativa,
CLAHE, reducción de ruido bilateral, enfoque moderado, Lanczos y fusión
temporal por mediana). **No** hay restauración generativa (nada de GFPGAN ni
Real-ESRGAN) en este módulo: las decisiones automáticas de identidad no deben
pasar por caras sintéticas.

Uso típico (el cableado en el motor lo hará `main` en F10 integración):

    cfg = AdaptiveEnhancementConfig()
    res = enhance(recorte, config=cfg, embedding_fn=mi_embedding,
                  scorer=mi_score, saturated=cola_saturada)
    res.original            # siempre disponible, intacto
    res.derivatives         # 0..2 derivados etiquetados (más el original)
    res.chosen              # etiqueta recomendada o None (= conservar original)

Reglas de diseño (contrato congelado):
- Se evalúan **solo** los tratamientos cuya señal de diagnóstico está presente
  (tabla de decisión), en orden de prioridad: oscura -> gamma, bajo contraste ->
  CLAHE, ruido -> denoise, desenfoque ligero -> sharpen, varios fotogramas
  compatibles -> fusión temporal, tamaño pequeño -> Lanczos.
- Como máximo **dos variantes adicionales** por candidata en condiciones
  normales (`max_variants=2`). Bajo saturación (estado inyectado por el
  llamador, esta librería nunca consulta el sistema) se desactivan las
  variantes secundarias: queda solo la primaria (la primera de la tabla).
- Cada derivado se verifica contra el original con la función de embedding
  **inyectada** (coseno >= `identity_min_cos`); si no hay embedding, no se
  recomienda automáticamente ningún derivado. Si además se inyecta un `scorer`
  (puntuación 0..1, mayor = mejor), un derivado solo se recomienda si mejora
  al original en `score_min_improvement`.
- Antes de tratar una imagen degradada, el llamador puede recuperar otro
  original mejor de la misma pista con `select_best_original`; si ya sirve, no
  se procesa. Las variantes se rechazan si añaden clipping, halos o pérdida de
  detalle respecto al original.
- La fusión temporal (**hook**) solo actúa si el llamador declara los
  fotogramas **alineados**; nunca promedia recortes desalineados o de distinto
  tamaño.
- Flags booleanos por tratamiento en la configuración; defaults conservadores.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Callable, Iterable, Sequence

import cv2
import numpy as np

from motor.core.enhancement_metrics import EnhancementDiagnostics, measure

# Nombres canónicos de tratamiento (orden = prioridad de la tabla de decisión).
TREATMENTS: tuple[str, ...] = (
    "gamma",
    "clahe",
    "denoise",
    "sharpen",
    "temporal_fusion",
    "lanczos",
)

# Tratamientos que solo son de evaluación adicional (no cambian la decisión).
EVALUATION_ONLY: frozenset[str] = frozenset({"lanczos"})


@dataclass(frozen=True)
class AdaptiveEnhancementConfig:
    """Flags y umbrales de la restauración adaptativa (inyectables).

    Todos los flags de tratamiento están **activos por defecto** pero solo se
    disparan si su señal de diagnóstico supera el umbral; el umbral es
    conservador y los procesados son suaves. `temporal_fusion_enabled` es
    ``False`` por defecto (hook opt-in).
    """

    enabled: bool = True
    gamma_enabled: bool = True
    clahe_enabled: bool = True
    denoise_enabled: bool = True
    sharpen_enabled: bool = True
    lanczos_enabled: bool = True
    temporal_fusion_enabled: bool = False

    # Cuántas variantes adicionales como máximo (en condiciones normales).
    max_variants: int = 2

    # Umbrales de diagnóstico (calibrados con imágenes sintéticas en los tests;
    # el cableado de F10 puede reajustarlos por cámara).
    dark_mean_max: float = 70.0
    bright_mean_min: float = 200.0
    saturated_bright_ratio_max: float = 0.10
    artifact_saturated_ratio: float = 0.35
    low_contrast_std_max: float = 20.0
    low_contrast_range_max: float = 70.0
    noise_sigma_max: float = 12.0
    blur_sharpness_norm_max: float = 400.0
    blur_sharpness_norm_floor: float = 30.0
    over_sharpen_sharpness_norm: float = 8000.0
    small_side_max: int = 48

    # Parámetros de los tratamientos (suaves).
    gamma_min: float = 0.6
    gamma_max: float = 1.8
    gamma_target_mean: float = 110.0
    clahe_clip: float = 2.0
    clahe_grid: int = 8
    denoise_h: int = 5
    denoise_sigma_color: float = 25.0
    denoise_sigma_space: float = 25.0
    sharpen_amount: float = 0.35
    sharpen_radius: float = 1.0
    lanczos_target_side: int = 128

    # Rechazo conservador de artefactos en derivados.
    max_clip_increase: float = 0.02
    max_bright_ratio_after: float = 0.25
    max_dark_ratio_after: float = 0.45
    halo_sharpness_ratio_max: float = 3.0
    min_detail_ratio: float = 0.72
    compression_score_min: float = 0.55

    # Verificación de identidad / mejora (inyectadas).
    identity_min_cos: float = 0.90
    score_min_improvement: float = 0.02

    def is_treatment_enabled(self, name: str) -> bool:
        flag = {
            "gamma": self.gamma_enabled,
            "clahe": self.clahe_enabled,
            "denoise": self.denoise_enabled,
            "sharpen": self.sharpen_enabled,
            "lanczos": self.lanczos_enabled,
            "temporal_fusion": self.temporal_fusion_enabled,
        }.get(name, False)
        return bool(self.enabled and flag)

    def disabled_treatments(self) -> tuple[str, ...]:
        return tuple(t for t in TREATMENTS if not self.is_treatment_enabled(t))


@dataclass(frozen=True)
class PlannedStep:
    name: str
    reason: str
    primary: bool


@dataclass(frozen=True)
class TreatmentPlan:
    steps: tuple[PlannedStep, ...]
    skipped: dict[str, str]          # tratamiento -> por qué no se aplica
    good_enough: bool                # imagen suficiente: no se procesa
    saturated: bool
    artifacts: tuple[str, ...]       # p. ej. ("over_sharpened", "clipped_high")
    reasons: tuple[str, ...]


@dataclass
class Derivative:
    """Una variante etiquetada; el original nunca se modifica."""

    label: str
    steps: tuple[str, ...]
    image: np.ndarray
    diagnostics: EnhancementDiagnostics
    identity_cos: float | None = None
    identity_compatible: bool | None = None
    evaluation_only: bool = False
    score_original: float | None = None
    score_derivative: float | None = None
    recommended: bool = False
    reason: str = ""
    derivative_id: str = ""
    original_id: str = ""
    params: dict | None = None
    artifacts: tuple[str, ...] = ()


@dataclass
class EnhancementResult:
    """Resultado completo: original intacto + derivados etiquetados."""

    original: np.ndarray
    diagnostics: EnhancementDiagnostics
    plan: TreatmentPlan
    derivatives: list[Derivative]
    chosen: str | None               # etiqueta recomendada o None (original)
    config: AdaptiveEnhancementConfig
    original_id: str = ""
    derivative_id: str = ""
    selected_original_id: str = ""

    def labels(self) -> list[str]:
        return [d.label for d in self.derivatives]

    def chosen_image(self) -> np.ndarray:
        for d in self.derivatives:
            if d.label == self.chosen:
                return d.image
        return self.original


# --------------------------------------------------------------------------- plan
def is_good_enough(diag: EnhancementDiagnostics,
                   cfg: AdaptiveEnhancementConfig | None = None) -> bool:
    """¿La imagen ya es suficiente y no debe procesarse?"""
    c = cfg or AdaptiveEnhancementConfig()
    return not (
        diag.lum_mean < c.dark_mean_max
        or diag.lum_mean >= c.bright_mean_min
        or diag.saturated_bright_ratio > c.saturated_bright_ratio_max
        or diag.saturated_dark_ratio > c.artifact_saturated_ratio
        or _low_contrast(diag, c)
        or diag.noise_sigma > c.noise_sigma_max
        or diag.sharpness_norm < c.blur_sharpness_norm_floor
        or c.blur_sharpness_norm_floor <= diag.sharpness_norm
        < c.blur_sharpness_norm_max
        or diag.sharpness_norm > c.over_sharpen_sharpness_norm
        or diag.compression_score < c.compression_score_min
        or diag.side < c.small_side_max
    )


def _low_contrast(d: EnhancementDiagnostics, c: AdaptiveEnhancementConfig) -> bool:
    return d.lum_std < c.low_contrast_std_max and d.lum_range < c.low_contrast_range_max


def plan_treatments(diag: EnhancementDiagnostics,
                    cfg: AdaptiveEnhancementConfig | None = None, *,
                    saturated: bool = False,
                    aligned_frames: bool = False,
                    temporal_frames_available: bool = False
                    ) -> TreatmentPlan:
    """Tabla de decisión: qué tratamientos se aplican y cuáles se omiten.

    - Imagen oscura -> gamma adaptativa.
    - Bajo contraste -> CLAHE sobre luminancia.
    - Ruido -> reducción de ruido (bilateral ligero).
    - Desenfoque ligero -> enfoque moderado (no se enfoca si ya está
      sobreenfocada ni si está demasiado borrosa para recuperarla).
    - Tamaño pequeño -> Lanczos (solo evaluación adicional).
    - Varios fotogramas compatibles -> fusión temporal (hook; solo si están
      alineados).
    - Calidad suficiente -> ningún procesamiento.

    Bajo `saturated=True` se conserva solo la variante primaria (la primera de
    la tabla) y se omiten las secundarias. `good_enough` implicará plan vacío.
    """
    c = cfg or AdaptiveEnhancementConfig()
    skipped: dict[str, str] = {}
    artifacts: list[str] = []
    reasons: list[str] = []
    if not c.enabled:
        return TreatmentPlan(steps=(), skipped={"*": "disabled"},
                             good_enough=True, saturated=bool(saturated),
                             artifacts=(), reasons=("disabled",))

    # Artefactos / casos extremos primero.
    over_exposed = (diag.lum_mean >= c.bright_mean_min
                    or diag.saturated_bright_ratio > c.saturated_bright_ratio_max)
    if over_exposed:
        artifacts.append("over_exposed")
    if diag.saturated_ratio > c.artifact_saturated_ratio:
        artifacts.append("clipped")
    over_sharpened = diag.sharpness_norm > c.over_sharpen_sharpness_norm
    if over_sharpened:
        artifacts.append("over_sharpened")
    if diag.compression_score < c.compression_score_min:
        artifacts.append("compressed")

    if is_good_enough(diag, c):
        return TreatmentPlan(steps=(), skipped={}, good_enough=True,
                             saturated=bool(saturated),
                             artifacts=tuple(artifacts),
                             reasons=("good_enough",))

    candidates: list[tuple[str, str]] = []

    # 1) oscura -> gamma adaptativa
    if diag.lum_mean < c.dark_mean_max:
        if diag.saturated_dark_ratio > c.artifact_saturated_ratio:
            skipped["gamma"] = "clipped_dark"
        elif not c.is_treatment_enabled("gamma"):
            skipped["gamma"] = "disabled"
        else:
            candidates.append(("gamma", f"lum_mean={diag.lum_mean:.1f}<{c.dark_mean_max}"))

    # 2) bajo contraste -> CLAHE sobre luminancia
    if _low_contrast(diag, c):
        if over_exposed:
            skipped["clahe"] = "over_exposed"
        elif not c.is_treatment_enabled("clahe"):
            skipped["clahe"] = "disabled"
        else:
            candidates.append(("clahe",
                               f"lum_std={diag.lum_std:.1f}/range={diag.lum_range:.1f}"))

    # 3) ruido -> bilateral ligero
    if diag.noise_sigma > c.noise_sigma_max:
        if not c.is_treatment_enabled("denoise"):
            skipped["denoise"] = "disabled"
        else:
            candidates.append(("denoise",
                               f"noise_sigma={diag.noise_sigma:.1f}>{c.noise_sigma_max}"))

    # 4) desenfoque ligero -> enfoque moderado
    blur_light = (c.blur_sharpness_norm_floor <= diag.sharpness_norm
                  < c.blur_sharpness_norm_max)
    if blur_light and not over_sharpened:
        if not c.is_treatment_enabled("sharpen"):
            skipped["sharpen"] = "disabled"
        else:
            candidates.append(("sharpen",
                               f"sharpness_norm={diag.sharpness_norm:.1f}<{c.blur_sharpness_norm_max}"))
    elif over_sharpened:
        skipped["sharpen"] = "over_sharpened"
    elif diag.sharpness_norm < c.blur_sharpness_norm_floor:
        skipped["sharpen"] = "too_blurry"

    # 5) fusión temporal (hook): solo con fotogramas alineados declarados
    if c.temporal_fusion_enabled and temporal_frames_available:
        if not aligned_frames:
            skipped["temporal_fusion"] = "unaligned_frames"
        else:
            candidates.append(("temporal_fusion", "aligned_frames"))

    # 6) tamaño pequeño -> Lanczos (evaluación adicional)
    if diag.side < c.small_side_max:
        if not c.is_treatment_enabled("lanczos"):
            skipped["lanczos"] = "disabled"
        else:
            candidates.append(("lanczos", f"side={diag.side}<{c.small_side_max}"))

    limit = 1 if saturated else max(0, int(c.max_variants))
    steps: list[PlannedStep] = []
    for i, (name, reason) in enumerate(candidates):
        if i < limit:
            steps.append(PlannedStep(name=name, reason=reason, primary=(i == 0)))
        else:
            skipped[name] = "saturated" if saturated else "max_variants"
    if steps:
        reasons_out: tuple[str, ...] = tuple(s.reason for s in steps)
    else:
        reasons_out = tuple(sorted(set(skipped.values()))) or ("no_treatment",)
    return TreatmentPlan(steps=tuple(steps), skipped=skipped,
                         good_enough=False, saturated=bool(saturated),
                         artifacts=tuple(artifacts),
                         reasons=reasons_out)


# --------------------------------------------------------------------------- tratamientos
def _to_bgr_u8(image) -> np.ndarray:
    arr = image if isinstance(image, np.ndarray) else np.asarray(image)
    if arr.size == 0 or arr.ndim not in (2, 3):
        raise ValueError("imagen vacía o con dimensiones inválidas")
    if arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    if arr.ndim == 2:
        arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
    elif arr.shape[2] == 4:
        arr = cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR)
    elif arr.shape[2] == 1:
        arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
    return np.ascontiguousarray(arr)


def apply_gamma(image, cfg: AdaptiveEnhancementConfig | None = None) -> np.ndarray:
    """Gamma adaptativa: lleva la luminancia media hacia `gamma_target_mean`.

    Aplica una LUT por canal (conserva el color) con gamma acotado a
    ``[gamma_min, gamma_max]``. Determinista; no modifica la entrada.
    """
    c = cfg or AdaptiveEnhancementConfig()
    arr = _to_bgr_u8(image)
    gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
    mean = float(np.mean(gray))
    if mean <= 1.0 or mean >= 254.0:
        return arr.copy()
    target = float(min(254.0, max(1.0, c.gamma_target_mean)))
    gamma = float(np.log(target / 255.0) / np.log(mean / 255.0))
    if not np.isfinite(gamma):
        return arr.copy()
    gamma = float(min(c.gamma_max, max(c.gamma_min, gamma)))
    if abs(gamma - 1.0) < 1e-3:
        return arr.copy()
    lut = (np.power(np.arange(256, dtype=np.float32) / 255.0, gamma)
           * 255.0).astype(np.uint8)
    return cv2.LUT(arr, lut)


def apply_clahe(image, cfg: AdaptiveEnhancementConfig | None = None) -> np.ndarray:
    """CLAHE sobre el canal L de LAB (contraste local sin tocar el croma)."""
    c = cfg or AdaptiveEnhancementConfig()
    arr = _to_bgr_u8(image)
    lab = cv2.cvtColor(arr, cv2.COLOR_BGR2LAB)
    l_ch, a_ch, b_ch = cv2.split(lab)
    grid = max(1, int(c.clahe_grid))
    clahe = cv2.createCLAHE(clipLimit=float(c.clahe_clip),
                            tileGridSize=(grid, grid))
    l2 = clahe.apply(l_ch)
    return cv2.cvtColor(cv2.merge((l2, a_ch, b_ch)), cv2.COLOR_LAB2BGR)


def apply_denoise(image, cfg: AdaptiveEnhancementConfig | None = None) -> np.ndarray:
    """Reducción de ruido ligera (bilateral): suaviza ruido sin borrar bordes."""
    c = cfg or AdaptiveEnhancementConfig()
    arr = _to_bgr_u8(image)
    return cv2.bilateralFilter(arr, max(3, int(c.denoise_h)),
                               float(c.denoise_sigma_color),
                               float(c.denoise_sigma_space))


def apply_sharpen(image, cfg: AdaptiveEnhancementConfig | None = None) -> np.ndarray:
    """Enfoque moderado por máscara de enfoque (unsharp mask)."""
    c = cfg or AdaptiveEnhancementConfig()
    arr = _to_bgr_u8(image)
    blur = cv2.GaussianBlur(arr, (0, 0), max(0.1, float(c.sharpen_radius)))
    return cv2.addWeighted(arr, 1.0 + float(c.sharpen_amount), blur,
                           -float(c.sharpen_amount), 0)


def apply_lanczos(image, cfg: AdaptiveEnhancementConfig | None = None) -> np.ndarray:
    """Amplía con Lanczos hasta `lanczos_target_side` (mismo aspecto).

    Es una variante de **evaluación adicional** (para que el embebedor o el
    clasificador la puntúen); nunca se usa sola para decidir identidad.
    """
    c = cfg or AdaptiveEnhancementConfig()
    arr = _to_bgr_u8(image)
    side = max(arr.shape[0], arr.shape[1])
    target = int(c.lanczos_target_side)
    if target <= side:
        return arr.copy()
    f = float(target) / float(max(1, side))
    nh = max(1, int(round(arr.shape[0] * f)))
    nw = max(1, int(round(arr.shape[1] * f)))
    out = cv2.resize(arr, (nw, nh), interpolation=cv2.INTER_LANCZOS4)
    return np.ascontiguousarray(out)


def fuse_frames(frames: Sequence[np.ndarray], *, aligned: bool = False
                ) -> np.ndarray | None:
    """Fusión temporal por mediana de fotogramas **alineados**.

    Hook de la tabla de decisión: **nunca** promedia fotogramas desalineados o
    de distinta forma (devuelve ``None`` en esos casos). Exige ``aligned=True``
    (lo declara el llamador que ya los alineó por kps) y al menos 2 fotogramas
    del mismo tamaño. Mediana -> robusta a un fotograma con movimiento puntual.
    """
    if not aligned:
        return None
    valid = [f for f in (frames or ())
             if isinstance(f, np.ndarray) and f.size > 0 and f.ndim == 3]
    if len(valid) < 2:
        return None
    shape = valid[0].shape
    if any(v.shape != shape for v in valid[1:]):
        return None
    stack = np.stack([v.astype(np.float32) for v in valid], axis=0)
    fused = np.median(stack, axis=0)
    return np.clip(fused, 0, 255).astype(np.uint8)


# --------------------------------------------------------------------------- identidad/score
def _cosine(a, b) -> float | None:
    va = np.asarray(a, dtype=np.float32).reshape(-1)
    vb = np.asarray(b, dtype=np.float32).reshape(-1)
    if va.size == 0 or va.size != vb.size:
        return None
    na, nb = float(np.linalg.norm(va)), float(np.linalg.norm(vb))
    if na <= 1e-9 or nb <= 1e-9:
        return None
    return float(np.dot(va, vb) / (na * nb))


def _apply_step(image: np.ndarray, name: str,
                cfg: AdaptiveEnhancementConfig,
                temporal_frames: Sequence[np.ndarray] | None,
                aligned_frames: bool) -> np.ndarray | None:
    if name == "gamma":
        return apply_gamma(image, cfg)
    if name == "clahe":
        return apply_clahe(image, cfg)
    if name == "denoise":
        return apply_denoise(image, cfg)
    if name == "sharpen":
        return apply_sharpen(image, cfg)
    if name == "lanczos":
        return apply_lanczos(image, cfg)
    if name == "temporal_fusion":
        return fuse_frames(temporal_frames or (), aligned=aligned_frames)
    return None


def enhance(
    image,
    *,
    config: AdaptiveEnhancementConfig | None = None,
    embedding_fn: Callable[[np.ndarray], object] | None = None,
    scorer: Callable[[np.ndarray], float] | None = None,
    saturated: bool = False,
    temporal_frames: Sequence[np.ndarray] | None = None,
    aligned_frames: bool = False,
    yaw: float | None = None,
    pitch: float | None = None,
    original_id: str = "",
) -> EnhancementResult:
    """Ejecuta el plan adaptativo sobre un recorte y devuelve original + derivados.

    - `embedding_fn`: función inyectada imagen(BGR) -> vector; se usa para
      comprobar que el derivado conserva las características faciales del
      original (coseno >= `identity_min_cos`). Si lanza, el derivado se marca
      incompatible (nunca rompe la llamada).
    - `scorer`: función inyectada imagen(BGR) -> float (mayor = mejor); si se
      aporta, un derivado solo se recomienda si mejora al original.
    - `saturated`: estado de saturación del sistema inyectado por el llamador;
      con `True` solo se evalúa la variante primaria.
    - `temporal_frames` + `aligned_frames`: hook de fusión temporal; con
      `aligned_frames=False` no se promedia nada.
    """
    cfg = config or AdaptiveEnhancementConfig()
    arr = _to_bgr_u8(image)
    diag = measure(arr, yaw=yaw, pitch=pitch)
    plan = plan_treatments(
        diag, cfg, saturated=saturated, aligned_frames=aligned_frames,
        temporal_frames_available=bool(temporal_frames
                                       and len(temporal_frames) >= 2))
    if not plan.steps:
        return EnhancementResult(original=arr.copy(), diagnostics=diag,
                                 plan=plan, derivatives=[], chosen=None,
                                 config=cfg, original_id=str(original_id or ""),
                                 selected_original_id=str(original_id or ""))

    e0 = None
    if embedding_fn is not None:
        try:
            e0 = embedding_fn(arr)
        except Exception:  # noqa: BLE001 — la verificación nunca rompe el flujo
            e0 = None
    s0 = None
    if scorer is not None:
        try:
            s0 = float(scorer(arr))
        except Exception:  # noqa: BLE001
            s0 = None

    derivatives: list[Derivative] = []
    for step in plan.steps:
        try:
            out = _apply_step(arr, step.name, cfg, temporal_frames,
                              aligned_frames)
        except Exception:  # noqa: BLE001 — un tratamiento fallido no rompe
            out = None
        if out is None:
            continue
        out = _to_bgr_u8(out)
        d_diag = measure(out, yaw=yaw, pitch=pitch)
        cos = None
        compatible = None
        if embedding_fn is not None:
            if e0 is None:
                # La verificación de identidad está disponible pero falló para
                # el original: no se puede aprobar el derivado (conservador).
                compatible = False
            else:
                try:
                    e1 = embedding_fn(out)
                    cos = _cosine(e0, e1) if e1 is not None else None
                except Exception:  # noqa: BLE001
                    cos = None
                compatible = bool(cos is not None
                                  and cos >= cfg.identity_min_cos)
        s1 = None
        if scorer is not None:
            try:
                s1 = float(scorer(out))
            except Exception:  # noqa: BLE001
                s1 = None
        art = diagnose_derivative(
            diag, d_diag, original_shape=arr.shape, derivative_shape=out.shape,
            step=step.name, cfg=cfg)
        oid = str(original_id or "")
        did = f"{oid + ':' if oid else ''}{step.name}"
        deriv = Derivative(
            label=step.name, steps=(step.name,), image=out,
            diagnostics=d_diag, identity_cos=cos,
            identity_compatible=compatible,
            evaluation_only=step.name in EVALUATION_ONLY,
            score_original=s0, score_derivative=s1,
            derivative_id=did, original_id=oid,
            params=_treatment_params(step.name, cfg),
            artifacts=art,
        )
        deriv.reason = _decide_recommendation(deriv, cfg)
        derivatives.append(deriv)

    chosen_d = next((d for d in derivatives if d.recommended), None)
    chosen = chosen_d.label if chosen_d is not None else None
    return EnhancementResult(original=arr.copy(), diagnostics=diag, plan=plan,
                             derivatives=derivatives, chosen=chosen,
                             config=cfg, original_id=str(original_id or ""),
                             derivative_id=(chosen_d.derivative_id
                                            if chosen_d is not None else ""),
                             selected_original_id=str(original_id or ""))


def diagnose_derivative(orig_diag: EnhancementDiagnostics,
                        deriv_diag: EnhancementDiagnostics, *,
                        original_shape: tuple[int, ...],
                        derivative_shape: tuple[int, ...],
                        step: str,
                        cfg: AdaptiveEnhancementConfig | None = None
                        ) -> tuple[str, ...]:
    """Artefactos introducidos por un derivado respecto al original.

    Conservador: rechaza clipping nuevo, halos/sobreenfoque, pérdida de
    detalle y cambios de geometría (la ampliación Lanczos es evaluación).
    """
    c = cfg or AdaptiveEnhancementConfig()
    out: list[str] = []
    if step != "lanczos" and tuple(original_shape[:2]) != tuple(derivative_shape[:2]):
        out.append("shape_mismatch")
    if deriv_diag.lum_std < 0.5:
        out.append("flat_output")
    if (deriv_diag.saturated_ratio - orig_diag.saturated_ratio
            > c.max_clip_increase
            or deriv_diag.saturated_bright_ratio > c.max_bright_ratio_after
            or deriv_diag.saturated_dark_ratio > c.max_dark_ratio_after):
        out.append("clipping")
    if step == "sharpen":
        if (deriv_diag.sharpness_norm
                > max(c.over_sharpen_sharpness_norm,
                      orig_diag.sharpness_norm * c.halo_sharpness_ratio_max)):
            out.append("halo")
    if step != "denoise":
        if (orig_diag.detail_energy > 1e-6
                and deriv_diag.detail_energy
                < orig_diag.detail_energy * c.min_detail_ratio):
            out.append("detail_loss")
    elif orig_diag.detail_energy > 1e-6:
        # El denoise suaviza ruido; no debe destruir los bordes reales.
        if deriv_diag.detail_energy < orig_diag.detail_energy * 0.55:
            out.append("detail_loss")
    return tuple(out)


def _treatment_params(step: str,
                      cfg: AdaptiveEnhancementConfig) -> dict:
    if step == "gamma":
        return {"gamma_min": cfg.gamma_min, "gamma_max": cfg.gamma_max,
                "target_mean": cfg.gamma_target_mean}
    if step == "clahe":
        return {"clip": cfg.clahe_clip, "grid": cfg.clahe_grid,
                "channel": "L"}
    if step == "denoise":
        return {"h": cfg.denoise_h, "sigma_color": cfg.denoise_sigma_color,
                "sigma_space": cfg.denoise_sigma_space, "method": "bilateral"}
    if step == "sharpen":
        return {"amount": cfg.sharpen_amount, "radius": cfg.sharpen_radius,
                "method": "unsharp_mask"}
    if step == "lanczos":
        return {"target_side": cfg.lanczos_target_side,
                "interpolation": "LANCZOS4", "evaluation_only": True}
    if step == "temporal_fusion":
        return {"method": "median", "aligned": True}
    return {}


def _decide_recommendation(d: Derivative,
                           cfg: AdaptiveEnhancementConfig) -> str:
    """Regla conservadora: solo se recomienda lo que no pierde identidad y mejora."""
    if d.evaluation_only:
        # La ampliación solo se evalúa; nunca se recomienda ni aplica sola.
        d.recommended = False
        return "evaluation_only"
    if d.identity_compatible is False:
        return "embedding_error" if d.identity_cos is None else "identity_incompatible"
    if d.artifacts:
        return "artifact:" + ",".join(d.artifacts)
    if d.score_original is not None and d.score_derivative is not None:
        if d.score_derivative < d.score_original + cfg.score_min_improvement:
            return "no_improvement"
        if d.identity_compatible is None:
            return "no_identity_check"
        d.recommended = True
        return "recommended"
    if d.evaluation_only:
        return "evaluation_only"
    if d.identity_compatible is True:
        d.recommended = True
        return "recommended"
    return "unverified"


# --------------------------------------------------------------------------- aprendizaje
def learn_enabled_treatments(
    samples: Iterable,
    scorer: Callable[[np.ndarray], float],
    *,
    config: AdaptiveEnhancementConfig | None = None,
    holdout_fraction: float = 0.34,
    min_samples: int = 6,
) -> tuple[AdaptiveEnhancementConfig, dict]:
    """Desactiva tratamientos que **empeoran** al original en un conjunto reservado.

    `samples` se ordena tal cual se recibe (determinista, sin RNG); el último
    tramo (`holdout_fraction`) es el conjunto reservado. Para cada tratamiento
    habilitado se calcula la mejora media del `scorer` (derivado - original)
    sobre el reservado; si la media es <= 0 el tratamiento se desactiva en la
    configuración devuelta. Devuelve `(new_config, report)` donde `report`
    indica muestras, delta medio y si quedó activo.
    """
    cfg = config or AdaptiveEnhancementConfig()
    imgs = [_to_bgr_u8(x) for x in samples]
    n = len(imgs)
    report: dict = {"n": n, "holdout": 0, "treatments": {}, "min_samples": min_samples}
    if n < max(1, int(min_samples)):
        report["skipped"] = "insufficient_samples"
        return cfg, report
    frac = float(min(0.9, max(0.0, holdout_fraction)))
    n_hold = max(1, int(round(n * frac)))
    holdout = imgs[n - n_hold:]
    report["holdout"] = len(holdout)
    new_cfg = cfg
    for name in TREATMENTS:
        if name == "temporal_fusion" or not cfg.is_treatment_enabled(name):
            continue
        deltas: list[float] = []
        for img in holdout:
            try:
                base = float(scorer(img))
                out = _apply_step(img, name, cfg, None, False)
                if out is None:
                    continue
                deltas.append(float(scorer(out)) - base)
            except Exception:  # noqa: BLE001
                continue
        if not deltas:
            report["treatments"][name] = {"kept": True, "reason": "sin_datos"}
            continue
        mean_delta = float(np.mean(deltas))
        keep = mean_delta > 0.0
        report["treatments"][name] = {
            "kept": bool(keep), "mean_delta": round(mean_delta, 5),
            "n": len(deltas),
        }
        if not keep:
            flag = f"{name}_enabled"
            if hasattr(new_cfg, flag):
                new_cfg = replace(new_cfg, **{flag: False})
    return new_cfg, report


# --------------------------------------------------------------------------- otro original mejor
def _original_quality_score(diag: EnhancementDiagnostics,
                            cfg: AdaptiveEnhancementConfig) -> float:
    """Puntuación determinista y conservadora de un original (mayor = mejor)."""
    exposure = max(0.0, 1.0 - abs(diag.lum_mean - 125.0) / 125.0)
    contrast = min(1.0, diag.lum_std / 60.0)
    sharp = min(1.0, diag.sharpness_norm / max(1.0, cfg.blur_sharpness_norm_max))
    noise = max(0.0, 1.0 - diag.noise_sigma / max(1.0, cfg.noise_sigma_max * 2.0))
    comp = float(diag.compression_score)
    clip = max(0.0, 1.0 - diag.saturated_ratio * 2.0)
    return (0.25 * exposure + 0.15 * contrast + 0.30 * sharp
            + 0.15 * noise + 0.10 * comp + 0.05 * clip)


def select_best_original(originals,
                         *,
                         config: AdaptiveEnhancementConfig | None = None,
                         scorer: Callable[[np.ndarray], float] | None = None,
                         yaw: float | None = None,
                         pitch: float | None = None) -> dict:
    """Elige primero el mejor original ANTES de modificar una imagen degradada.

    `originals` es una secuencia de `(id, imagen)` o dicts con `id`/`image`.
    Diagnostica cada original; si alguno ya es suficiente (`good_enough`) gana
    el mejor de ellos y no debe tratarse. Si ninguno sirve, devuelve el de
    mayor calidad (o scorer inyectado) para tratarlo solo a él. Devuelve
    `{"selected_id", "selected", "diagnostics", "good_enough", "evaluated"}`.
    """
    c = config or AdaptiveEnhancementConfig()
    evaluated: list[dict] = []
    for item in originals or ():
        if isinstance(item, dict):
            oid = str(item.get("id") or item.get("original_id") or "")
            img = item.get("image", item.get("crop", item.get("payload")))
        else:
            try:
                oid, img = item
            except Exception:  # noqa: BLE001
                continue
            oid = str(oid or "")
        if img is None:
            continue
        try:
            arr = _to_bgr_u8(img)
            diag = measure(arr, yaw=yaw, pitch=pitch)
        except Exception:  # noqa: BLE001
            continue
        good = bool(is_good_enough(diag, c))
        base = _original_quality_score(diag, c)
        sc = None
        if scorer is not None:
            try:
                sc = float(scorer(arr))
            except Exception:  # noqa: BLE001
                sc = None
        rank = (float(sc) if sc is not None else base)
        evaluated.append({
            "id": oid, "image": arr, "diagnostics": diag,
            "good_enough": good, "quality": base, "scorer": sc,
            "rank": rank,
        })
    if not evaluated:
        return {"selected_id": "", "selected": None, "diagnostics": None,
                "good_enough": False, "evaluated": []}
    good = [e for e in evaluated if e["good_enough"]]
    pool = good if good else evaluated
    best = max(pool, key=lambda e: (e["rank"], e["quality"]))
    return {
        "selected_id": best["id"],
        "selected": best["image"],
        "diagnostics": best["diagnostics"],
        "good_enough": bool(best["good_enough"]),
        "evaluated": evaluated,
        "recovered_other_original": bool(
            best["good_enough"] and len(evaluated) > 1),
    }
