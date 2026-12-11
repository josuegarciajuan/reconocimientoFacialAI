"""Tests de quality.py (pose_label): bandas contiguas sin hueco 'other'."""
import numpy as np

from motor.core.quality import pose_label


class _Face:
    def __init__(self, yaw=0.0, pitch=0.0, roll=0.0):
        self.pose = (yaw, pitch, roll)


def test_pose_label_frontal():
    assert pose_label(_Face(yaw=0.0, pitch=0.0)) == "f"
    assert pose_label(_Face(yaw=10.0, pitch=5.0)) == "f"


def test_pose_label_m45_no_gap():
    """fix 2026-08-21: el giro suave 15-22.5° ya NO es 'other' (era una banda
    hueca entre 'f' y 'm45' que fragmentaba identidades)."""
    assert pose_label(_Face(yaw=18.0, pitch=0.0)) == "m45i"
    assert pose_label(_Face(yaw=-18.0, pitch=0.0)) == "m45d"


def test_pose_label_boundaries():
    assert pose_label(_Face(yaw=15.0, pitch=0.0)) == "f"        # justo frontal
    assert pose_label(_Face(yaw=15.1, pitch=0.0)) == "m45i"     # justo fuera
    assert pose_label(_Face(yaw=30.0, pitch=0.0)) == "m45i"
    assert pose_label(_Face(yaw=70.0, pitch=0.0)) == "pi"       # perfil


def test_pose_label_pitch_extremes():
    assert pose_label(_Face(yaw=0.0, pitch=-30.0)) == "arr"
    assert pose_label(_Face(yaw=0.0, pitch=30.0)) == "aba"


# ---------------------------------------------------------------------------
# Energía de gradiente (2026-12-11): separa detalle real de bloques JPEG/HEVC.
# ---------------------------------------------------------------------------
class _FaceBox:
    def __init__(self, bbox):
        self.bbox = bbox


def _synthetic(side=64, seed=7):
    """Cara sintética con textura fina (ruido suave + bordes)."""
    rng = np.random.default_rng(seed)
    base = (rng.random((side, side)) * 60 + 90).astype(np.uint8)
    img = np.dstack([base, base, base])
    for i in range(0, side, 8):
        img[i:i + 2, :, :] = 30
    return img


def test_face_gradient_energy_premia_textura_y_castiga_el_desenfoque():
    import cv2

    from motor.core.quality import face_gradient_energy

    img = _synthetic()
    face = _FaceBox([0, 0, img.shape[1], img.shape[0]])
    nitida = face_gradient_energy(img, face)
    borrosa = face_gradient_energy(cv2.GaussianBlur(img, (9, 9), 3.0), face)
    assert nitida > borrosa * 1.5


def test_face_gradient_energy_no_depende_del_tamano():
    """El recorte se normaliza: 128 px y 64 px del mismo patrón no divergen."""
    import cv2

    from motor.core.quality import face_gradient_energy

    chico = _synthetic(48)
    grande = cv2.resize(chico, (144, 144), interpolation=cv2.INTER_NEAREST)
    a = face_gradient_energy(
        chico, _FaceBox([0, 0, chico.shape[1], chico.shape[0]]))
    b = face_gradient_energy(
        grande, _FaceBox([0, 0, grande.shape[1], grande.shape[0]]))
    assert 0.4 < (a / b) < 2.5


def test_face_gradient_energy_comparable_entre_resoluciones_de_camara():
    """La densidad fija hace que 1920 y 2688 den el mismo valor para la misma
    cara: el umbral no depende de la cámara (1920 en la mayoría, 2688 en 19/22/23)."""
    import cv2

    from motor.core.quality import face_gradient_energy

    # Escena sintética y la misma escena "grabada" a 1280 (como la evidencia).
    scene = _synthetic(320)
    native = cv2.resize(scene, (1920, 1080), interpolation=cv2.INTER_CUBIC)
    saved = cv2.resize(native, (1280, 720), interpolation=cv2.INTER_AREA)
    box_native = [800, 380, 1040, 700]          # 240x320 px en 1920
    s = 1280 / 1920.0
    box_saved = [int(round(v * s)) for v in box_native]
    a = face_gradient_energy(native, _FaceBox(box_native))
    b = face_gradient_energy(saved, _FaceBox(box_saved))
    assert b > 0
    assert 0.7 < (a / b) < 1.4


def test_face_gradient_energy_vacio_es_cero():
    from motor.core.quality import face_gradient_energy

    img = np.zeros((10, 10, 3), dtype=np.uint8)
    assert face_gradient_energy(img, _FaceBox([0, 0, 0, 0])) == 0.0
