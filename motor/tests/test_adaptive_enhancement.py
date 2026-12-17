"""Pruebas de la restauración adaptativa aislada (F10L).

Todo sintético y determinista: sin red, sin modelos, sin datos reales.
Cubren el plan F10.5: imágenes oscuras, sobreexpuestas, con ruido, ligeramente
borrosas, ya de buena calidad, sobreenfoque/artefactos, no procesar de más,
comparar original vs derivado con embed/scorer inyectados, fusión temporal,
flags, límites de variantes, saturación y aprendizaje con conjunto reservado.
"""
from __future__ import annotations

import inspect

import cv2
import numpy as np
import pytest

from motor.core import adaptive_enhancement as ae
from motor.core.adaptive_enhancement import (
    EVALUATION_ONLY,
    TREATMENTS,
    AdaptiveEnhancementConfig,
    enhance,
    fuse_frames,
    learn_enabled_treatments,
    plan_treatments,
)
from motor.core.enhancement_metrics import measure


# --------------------------------------------------------------------------- fixtures sintéticas
def _face(side: int = 96) -> np.ndarray:
    """Recorte facial sintético realista (gradiente + rasgos + textura fija)."""
    yy, xx = np.mgrid[0:side, 0:side].astype(np.float32)
    g = 70 + 120 * (xx / side)
    img = np.stack([g, g * 0.98, g * 0.92], axis=2).astype(np.float32)
    cv2.ellipse(img, (side // 2, side // 2), (side // 3, int(side / 2.6)),
                0, 0, 360, (190, 180, 175), -1)
    cv2.ellipse(img, (side // 2, side // 2 - int(side / 7)),
                (int(side / 4.2), int(side / 5.5)), 0, 0, 360,
                (95, 85, 80), -1)
    cv2.circle(img, (side // 3 + 2, side // 2 - 2), max(3, side // 14),
               (35, 30, 30), -1)
    cv2.circle(img, (2 * side // 3 - 2, side // 2 - 2), max(3, side // 14),
               (35, 30, 30), -1)
    cv2.line(img, (side // 3, 2 * side // 3), (2 * side // 3, 2 * side // 3),
             (120, 60, 60), max(2, side // 20))
    rng = np.random.default_rng(7)
    img = np.clip(img + rng.normal(0, 10, (side, side, 3)), 0, 255)
    return img.astype(np.uint8)


def _good() -> np.ndarray:
    return _face(96)


def _dark() -> np.ndarray:
    return np.clip(_face(96).astype(np.float32) * 0.2, 0, 255).astype(np.uint8)


def _low_contrast() -> np.ndarray:
    return np.clip(128 + (_face(96).astype(np.float32) - 128) * 0.20,
                   0, 255).astype(np.uint8)


def _noisy(seed: int = 3, sigma: float = 20.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = _face(96).astype(np.float32)
    return np.clip(base + rng.normal(0, sigma, base.shape), 0, 255).astype(np.uint8)


def _blur_light() -> np.ndarray:
    return cv2.GaussianBlur(_face(96), (0, 0), 0.7)


def _blur_strong() -> np.ndarray:
    return cv2.GaussianBlur(_face(96), (0, 0), 2.0)


def _small() -> np.ndarray:
    return cv2.resize(_face(96), (32, 32), interpolation=cv2.INTER_AREA)


def _over_exposed() -> np.ndarray:
    return np.clip(_face(96).astype(np.float32) * 1.6 + 80, 0, 255).astype(np.uint8)


def _over_sharpened() -> np.ndarray:
    img = _face(96)
    for _ in range(2):
        blur = cv2.GaussianBlur(img, (0, 0), 1.5)
        img = cv2.addWeighted(img, 3.0, blur, -2.0, 0)
    return img


# --------------------------------------------------------------------------- métricas
def test_metrics_forma_y_campos():
    d = measure(_good())
    assert d.width == 96 and d.height == 96 and d.side == 96
    assert 0.0 <= d.lum_mean <= 255.0
    assert d.lum_p05 <= d.lum_p50 <= d.lum_p95
    assert d.lum_std > 0.0
    assert abs(d.lum_range - (d.lum_p95 - d.lum_p05)) < 1e-6
    assert d.saturated_ratio == pytest.approx(
        min(1.0, d.saturated_bright_ratio + d.saturated_dark_ratio))
    assert d.laplacian_var > 0.0 and d.sharpness_norm > 0.0
    out = d.as_dict()
    assert isinstance(out, dict) and out["side"] == 96


def test_metrics_orientacion():
    img = _good()
    assert measure(img).orientation == "desconocida"
    assert measure(img, yaw=10, pitch=5).orientation == "frontal"
    assert measure(img, yaw=60, pitch=0).orientation == "perfil"
    assert measure(img, yaw=0, pitch=-40).orientation == "perfil"


def test_metrics_entrada_invalida():
    with pytest.raises(ValueError):
        measure(None)
    with pytest.raises(ValueError):
        measure(np.zeros((0, 0, 3), dtype=np.uint8))


def test_metrics_gris_y_ruido():
    img = _noisy()
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    d_bgr = measure(img)
    d_gray = measure(gray)
    assert d_gray.lum_mean == pytest.approx(d_bgr.lum_mean, abs=0.5)
    clean = measure(_good())
    assert d_bgr.noise_sigma > clean.noise_sigma


# --------------------------------------------------------------------------- selección
def test_imagen_oscura_dispara_gamma():
    d = measure(_dark())
    plan = plan_treatments(d)
    assert not plan.good_enough
    assert plan.steps and plan.steps[0].name == "gamma"
    assert plan.steps[0].primary
    assert d.lum_mean < AdaptiveEnhancementConfig().dark_mean_max


def test_bajo_contraste_dispara_clahe():
    plan = plan_treatments(measure(_low_contrast()))
    names = [s.name for s in plan.steps]
    assert names and names[0] == "clahe"


def test_ruido_dispara_denoise():
    plan = plan_treatments(measure(_noisy()))
    assert [s.name for s in plan.steps] == ["denoise"]
    assert "sharpen" not in [s.name for s in plan.steps]


def test_desenfoque_ligero_dispara_sharpen():
    plan = plan_treatments(measure(_blur_light()))
    assert [s.name for s in plan.steps] == ["sharpen"]


def test_desenfoque_fuerte_no_se_enfoca():
    d = measure(_blur_strong())
    plan = plan_treatments(d)
    assert "sharpen" not in [s.name for s in plan.steps]
    assert plan.skipped.get("sharpen") == "too_blurry"
    assert plan.steps == ()


def test_imagen_buena_no_se_procesa():
    img = _good()
    res = enhance(img)
    assert res.plan.good_enough is True
    assert res.plan.steps == ()
    assert res.derivatives == []
    assert res.chosen is None
    assert np.array_equal(res.original, img)
    assert res.chosen_image() is res.original


def test_sobreexpuesta_no_se_procesa():
    res = enhance(_over_exposed())
    assert "over_exposed" in res.plan.artifacts
    assert res.derivatives == []
    assert res.chosen is None


def test_sobreenfoque_y_artefactos_detectados():
    d = measure(_over_sharpened())
    plan = plan_treatments(d)
    assert "over_sharpened" in plan.artifacts
    assert "sharpen" not in [s.name for s in plan.steps]
    assert plan.skipped.get("sharpen") == "over_sharpened"


def test_max_dos_variantes_y_saturacion_una():
    # Imagen oscura + ruidosa + pequeña: dispara varias señales.
    base = cv2.resize(_dark(), (32, 32), interpolation=cv2.INTER_AREA)
    rng = np.random.default_rng(11)
    multi = np.clip(base.astype(np.float32)
                    + rng.normal(0, 30, base.shape), 0, 255).astype(np.uint8)
    d = measure(multi)
    cfg = AdaptiveEnhancementConfig()
    plan = plan_treatments(d, cfg)
    assert len(plan.steps) <= cfg.max_variants
    assert len(plan.steps) >= 2
    assert plan.steps[0].primary and not plan.steps[1].primary
    assert any(v in ("max_variants", "saturated")
               for v in plan.skipped.values())
    sat = plan_treatments(d, cfg, saturated=True)
    assert len(sat.steps) == 1
    assert sat.steps[0].primary
    assert sat.skipped.get("__nope__") is None  # sanity
    res = enhance(multi, config=cfg, saturated=True)
    assert len(res.derivatives) <= 1


def test_rendimiento_variantes_solo_con_su_senal():
    # Imagen buena (aunque pequeña no): no debe ejecutar todas las variantes.
    res = enhance(_good())
    assert res.derivatives == []
    # Ruido: solo denoise, no gamma/clahe/lanczos.
    res_n = enhance(_noisy())
    assert res_n.labels() == ["denoise"]


def test_flags_por_tratamiento():
    cfg = AdaptiveEnhancementConfig(gamma_enabled=False)
    plan = plan_treatments(measure(_dark()), cfg)
    assert plan.skipped.get("gamma") == "disabled"
    assert "gamma" not in [s.name for s in plan.steps]

    off = AdaptiveEnhancementConfig(enabled=False)
    plan_off = plan_treatments(measure(_dark()), off)
    assert plan_off.steps == ()
    assert plan_off.good_enough is True
    res_off = enhance(_dark(), config=off)
    assert res_off.derivatives == [] and res_off.chosen is None


def test_defaults_conservadores():
    cfg = AdaptiveEnhancementConfig()
    assert cfg.enabled is True
    assert cfg.temporal_fusion_enabled is False
    assert 1 <= cfg.max_variants <= 2
    assert cfg.identity_min_cos >= 0.85
    assert cfg.score_min_improvement > 0.0
    assert set(EVALUATION_ONLY) == {"lanczos"}


# --------------------------------------------------------------------------- original + derivados
def test_original_siempre_conservado_y_derivados_etiquetados():
    img = _dark()
    res = enhance(img)
    assert np.array_equal(res.original, img)
    assert res.derivatives, "una imagen oscura debe tener al menos un derivado"
    labels = res.labels()
    assert all(lbl in TREATMENTS for lbl in labels)
    deriv = res.derivatives[0]
    assert deriv.image is not res.original
    assert not np.array_equal(deriv.image, res.original)
    # Mutar el derivado no altera el original.
    deriv.image[:] = 0
    assert np.array_equal(res.original, img)


# --------------------------------------------------------------------------- identidad / scorer
def _emb_constant(_img):
    return np.array([1.0, 2.0, 3.0], dtype=np.float32)


def _emb_break_on_bright(img):
    # Original oscuro -> [0,1]; derivado más luminoso -> [1,0] => coseno 0.
    return (np.array([0.0, 1.0]) if float(measure(img).lum_mean) < 50.0
            else np.array([1.0, 0.0]))


def _scorer_lum(img):
    return float(measure(img).lum_mean) / 255.0


def test_identidad_compatible_y_scorer_mejora_recomienda():
    res = enhance(_dark(), embedding_fn=_emb_constant,
                  scorer=_scorer_lum)
    d = res.derivatives[0]
    assert d.identity_compatible is True
    assert d.identity_cos == pytest.approx(1.0, abs=1e-6)
    assert d.score_derivative > d.score_original
    assert d.recommended is True
    assert res.chosen == d.label


def test_identidad_incompatible_no_recomienda():
    cfg = AdaptiveEnhancementConfig(clahe_enabled=False)
    res = enhance(_dark(), config=cfg, embedding_fn=_emb_break_on_bright,
                  scorer=_scorer_lum)
    d = res.derivatives[0]
    assert d.identity_compatible is False
    assert d.identity_cos is not None and d.identity_cos < 0.9
    assert d.recommended is False
    assert d.reason == "identity_incompatible"
    assert res.chosen is None


def test_scorer_que_empeora_no_recomienda():
    worse = lambda img: -float(measure(img).lum_mean)  # noqa: E731
    res = enhance(_dark(), embedding_fn=_emb_constant, scorer=worse)
    d = res.derivatives[0]
    assert d.recommended is False
    assert d.reason == "no_improvement"
    assert res.chosen is None


def test_sin_verificacion_no_recomienda_automaticamente():
    res = enhance(_dark())
    assert res.derivatives
    assert all(d.recommended is False for d in res.derivatives)
    assert res.chosen is None


def test_embedding_que_lanza_no_rompe():
    def explota(_img):
        raise RuntimeError("boom")

    res = enhance(_dark(), embedding_fn=explota)
    assert res.derivatives
    assert all(d.identity_compatible is False for d in res.derivatives)


# --------------------------------------------------------------------------- fusión temporal
def test_fuse_frames_solo_alineados():
    a = _good()
    b = _noisy(seed=5)
    fused = fuse_frames([a, b], aligned=True)
    assert fused is not None and fused.shape == a.shape
    esperado = np.median(np.stack([a, b], axis=0), axis=0)
    assert np.array_equal(fused, esperado.astype(np.uint8))
    assert fuse_frames([a, b], aligned=False) is None
    assert fuse_frames([a, b], aligned=True) is not None
    other = cv2.resize(a, (48, 48))
    assert fuse_frames([a, other], aligned=True) is None
    assert fuse_frames([a], aligned=True) is None


def test_hook_fusion_en_plan():
    cfg = AdaptiveEnhancementConfig(temporal_fusion_enabled=True)
    frames = [_noisy(seed=3), _noisy(seed=4)]
    res_ok = enhance(_noisy(seed=3), config=cfg, temporal_frames=frames,
                     aligned_frames=True)
    assert "temporal_fusion" in res_ok.labels()
    res_no = enhance(_noisy(seed=3), config=cfg, temporal_frames=frames,
                     aligned_frames=False)
    assert "temporal_fusion" not in res_no.labels()
    assert res_no.plan.skipped.get("temporal_fusion") == "unaligned_frames"


def test_fusion_desactivada_por_defecto():
    cfg = AdaptiveEnhancementConfig()
    frames = [_noisy(seed=3), _noisy(seed=4)]
    res = enhance(_noisy(seed=3), config=cfg, temporal_frames=frames,
                  aligned_frames=True)
    assert "temporal_fusion" not in res.labels()


# --------------------------------------------------------------------------- aprendizaje
def test_aprendizaje_desactiva_tratamiento_que_empeora():
    samples = [_blur_light() for _ in range(9)]
    # Scorer que PREMIA perder nitidez: el enfoque empeora -> se desactiva.
    scorer_malo = lambda img: -float(measure(img).laplacian_var)  # noqa: E731
    new_cfg, report = learn_enabled_treatments(samples, scorer_malo,
                                               min_samples=6)
    assert "sharpen" in report["treatments"]
    assert report["treatments"]["sharpen"]["kept"] is False
    assert new_cfg.sharpen_enabled is False


def test_aprendizaje_mantiene_tratamiento_que_mejora():
    samples = [_blur_light() for _ in range(9)]
    scorer_bueno = lambda img: float(measure(img).laplacian_var)  # noqa: E731
    new_cfg, report = learn_enabled_treatments(samples, scorer_bueno,
                                               min_samples=6)
    assert report["treatments"]["sharpen"]["kept"] is True
    assert new_cfg.sharpen_enabled is True


def test_aprendizaje_datos_insuficientes_no_cambia():
    cfg = AdaptiveEnhancementConfig()
    new_cfg, report = learn_enabled_treatments(
        [_blur_light()], lambda img: 0.0, config=cfg, min_samples=6)
    assert new_cfg == cfg
    assert report.get("skipped") == "insufficient_samples"


# --------------------------------------------------------------------------- determinismo y alcance
def test_determinismo_mismas_entradas_mismo_resultado():
    img = _dark()
    r1 = enhance(img, embedding_fn=_emb_constant, scorer=_scorer_lum)
    r2 = enhance(img, embedding_fn=_emb_constant, scorer=_scorer_lum)
    assert r1.diagnostics.as_dict() == r2.diagnostics.as_dict()
    assert r1.labels() == r2.labels()
    assert r1.chosen == r2.chosen
    assert np.array_equal(r1.original, r2.original)
    for d1, d2 in zip(r1.derivatives, r2.derivatives):
        assert np.array_equal(d1.image, d2.image)
        assert d1.diagnostics.as_dict() == d2.diagnostics.as_dict()


def test_sin_restauracion_generativa_ni_acoplamiento_a_modelos():
    src = inspect.getsource(ae)
    assert "from motor.core.gfpgan" not in src
    assert "import motor.core.gfpgan" not in src
    assert "from motor.core.superres" not in src
    assert "import motor.core.superres" not in src
    assert "import torch" not in src
    assert "from torch" not in src
    assert not hasattr(ae, "restore_face")
