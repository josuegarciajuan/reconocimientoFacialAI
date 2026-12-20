"""Proveedor de pose con backend falso (oráculo sintético): mapeo JOINTS, lados anatómicos,
contador de llamadas, criterio de escena y fallos explícitos. Sin onnxruntime."""
import os

import pytest

from josvision import JOINTS
from josvision_lab.providers.geometry import frame_geometry
from josvision_lab.providers.pose_onnx import (
    COCO17, ModelUnavailableError, PoseProvider, ProviderForbiddenError, RawKeypoints, Frame,
)
from josvision_lab.providers.pose_onnx import assess_scene

SRC = (640, 480)
INPUT = (192, 256)


def _source_points():
    """Puntos sintéticos en píxeles del original con lados anatómicos correctos.

    Persona de frente: su hombro IZQUIERDO está a la DERECHA de la imagen (x=420).
    """
    pts = {
        "nose": (320, 90), "left_eye": (335, 80), "right_eye": (305, 80),
        "left_ear": (350, 90), "right_ear": (290, 90),
        "left_shoulder": (420, 170), "right_shoulder": (220, 170),
        "left_elbow": (450, 250), "right_elbow": (190, 250),
        "left_wrist": (470, 330), "right_wrist": (170, 330),
        "left_hip": (380, 290), "right_hip": (260, 290),
        "left_knee": (385, 380), "right_knee": (255, 380),
        "left_ankle": (390, 460), "right_ankle": (250, 460),
    }
    return pts


class FakeBackend:
    """Devuelve los 17 puntos en coordenadas de ENTRADA del modelo (mapea a COCO17)."""

    def __init__(self, quality=0.9, boxes=(), scale_points=1.0, empty=False):
        self.quality = quality
        self.boxes = boxes
        self.scale_points = scale_points
        self.empty = empty
        self.calls = 0

    def infer(self, frame, geom, config):
        self.calls += 1
        if self.empty:
            return RawKeypoints(points=(), person_boxes=self.boxes)
        src_pts = _source_points()
        out = []
        for name in COCO17:
            x, y = src_pts[name]
            # Permite simular cuerpo pequeño encogiendo respecto del centro.
            if self.scale_points != 1.0:
                cx, cy = SRC[0] / 2, SRC[1] / 2
                x = cx + (x - cx) * self.scale_points
                y = cy + (y - cy) * self.scale_points
            xi, yi = geom.to_input(x, y)
            out.append((xi, yi, self.quality))
        return RawKeypoints(points=tuple(out), person_boxes=self.boxes)


def _provider(**kw):
    return PoseProvider(backend=FakeBackend(**kw), config={"input_size": list(INPUT)})


def test_mapping_covers_all_17_coco_names_and_anatomical_sides():
    p = _provider()
    est = p.infer(Frame(image=object(), size=SRC))
    assert est.status == "ok" and est.reason == ""
    assert set(est.joints) == set(JOINTS) == set(COCO17)
    # Persona de frente: hombro izquierdo anatómico a la DERECHA de la imagen.
    assert est.joints["left_shoulder"].x > est.joints["right_shoulder"].x
    assert est.joints["left_shoulder"].x == pytest.approx(420 / 640, abs=1e-4)
    assert est.joints["left_shoulder"].y == pytest.approx(170 / 480, abs=1e-4)
    assert est.joints["left_wrist"].x > est.joints["right_wrist"].x
    assert p.calls == 1 and p.info()["calls"] == 1


def test_one_call_per_infer():
    p = _provider()
    for _ in range(5):
        p.infer(Frame(image=object(), size=SRC))
    assert p.calls == 5


def test_scene_rejections():
    # cuerpo < 30 % del alto => body_cut
    small = _provider(scale_points=0.25)
    est = small.infer(Frame(image=object(), size=SRC))
    assert est.status == "degraded" and est.reason == "body_cut"
    # q media < 0.5 => low_quality
    lowq = _provider(quality=0.3)
    est = lowq.infer(Frame(image=object(), size=SRC))
    assert est.status == "degraded" and est.reason == "low_quality"
    # dos personas => multiple_persons (nunca coordenadas "ok")
    two = _provider(boxes=((0, 0, 100, 100), (100, 0, 200, 100)))
    est = two.infer(Frame(image=object(), size=SRC))
    assert est.status == "degraded" and est.reason == "multiple_persons"
    # escena vacía => no_subject, sin joints inventados
    empty = _provider(empty=True)
    est = empty.infer(Frame(image=object(), size=SRC))
    assert est.status == "no_subject" and est.joints == {}


def test_assess_scene_border_cut():
    from josvision import Joint
    js = {name: Joint(0.5, 0.5, True, 0.9) for name in JOINTS}
    js["nose"] = Joint(0.001, 0.05, True, 0.9)     # toca el borde izquierdo
    status, reason, _ = assess_scene(js, SRC)
    assert status == "degraded" and reason == "body_cut"


def test_missing_model_and_forbidden_provider_fail_explicitly(monkeypatch, tmp_path):
    with pytest.raises(ModelUnavailableError):
        PoseProvider(str(tmp_path / "no-existe.onnx"),
                     backend=None, config={"input_size": list(INPUT)})
    monkeypatch.setenv("JOSVISION_FORBID_PROVIDER", "1")
    with pytest.raises(ProviderForbiddenError):
        PoseProvider(backend=FakeBackend(), config={"input_size": list(INPUT)})


def test_import_does_not_load_onnxruntime():
    import subprocess, sys
    p = subprocess.run([sys.executable, "-c",
                        "import sys, josvision_lab.providers.pose_onnx;"
                        "print(int('onnxruntime' in sys.modules))"],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() == "0"
