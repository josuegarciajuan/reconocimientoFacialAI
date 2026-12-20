"""Adaptador vídeo -> ``Observation(origin="recorded")`` (LAB01.2).

Reglas:
* Una inferencia por fotograma SELECCIONADO (política ``every_n``); contador explícito.
* Tiempo de origen = PTS del contenedor si está disponible (``clock="pts:<toma>"``,
  ``t_err_us`` declarado); si faltan PTS, índice/FPS con ``t_err_us`` >= 1 periodo.
* Geometría de entrada invertible (letterbox) para devolver puntos normalizados del
  fotograma original.
* Fotograma ilegible => hueco declarado (``gaps``), sin observación inventada.
* Cuerpo ausente => ``status="no_subject"``. Punto no fiable => ``visible=false`` sin coords.
* No usa ``LatestFrameCapture`` ni importa ``motor.*``. ``cv2``/``ffprobe`` son perezosos.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Iterable, Optional

from josvision import JOINTS, Observation

from .pose_onnx import ProviderForbiddenError, PoseProvider, SKELETON_EDGES, Frame


def ffprobe_pts_us(video_path: str) -> Optional[list]:
    """Lee los PTS de vídeo con ffprobe (µs enteros). ``None`` si no hay o no son fiables."""
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "frame=best_effort_timestamp_time", "-of", "csv=p=0", video_path],
            capture_output=True, text=True, timeout=120,
        )
    except Exception:  # noqa: BLE001
        return None
    if p.returncode != 0:
        return None
    out = []
    for line in p.stdout.splitlines():
        line = line.strip().rstrip(",")
        if not line:
            return None
        try:
            out.append(int(round(float(line) * 1_000_000)))
        except ValueError:
            return None
    if not out or any(b < a for a, b in zip(out, out[1:])):
        return None
    return out


class OpenCVDecoder:
    """Decodificador real perezoso (OpenCV). No se importa ``cv2`` hasta iterar."""

    def __init__(self, video_path: str):
        self.path = video_path
        self._cv2 = None
        self._cap = None
        self.size = (0, 0)
        self.fps = 0.0
        self.pts_us = ffprobe_pts_us(video_path)

    def _open(self):
        if self._cap is not None:
            return
        import cv2  # perezoso
        self._cv2 = cv2
        self._cap = cv2.VideoCapture(self.path)
        if not self._cap.isOpened():
            raise RuntimeError(f"no se pudo abrir el vídeo: {self.path}")
        w = int(self._cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(self._cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        self.size = (w, h)
        self.fps = float(self._cap.get(cv2.CAP_PROP_FPS) or 0.0)

    def __iter__(self):
        self._open()
        i = 0
        while True:
            ok, frame = self._cap.read()
            if not ok:
                break
            yield i, frame
            i += 1
        # Si hay PTS declarados y faltan fotogramas al final, se declaran como huecos.
        if self.pts_us and i < len(self.pts_us):
            for j in range(i, len(self.pts_us)):
                yield j, None

    def close(self):
        if self._cap is not None:
            try:
                self._cap.release()
            finally:
                self._cap = None


@dataclass
class ListDecoder:
    """Decodificador en memoria para pruebas (sin OpenCV)."""
    frames: list
    size: tuple = (640, 480)
    fps: Optional[float] = 30.0
    pts_us: Optional[list] = None

    def __iter__(self):
        for i, f in enumerate(self.frames):
            yield i, f

    def close(self):
        pass


def review_draw_plan(joints: dict, t_origin_us: int, *, min_q: float = 0.5) -> dict:
    """Plan de dibujo independiente de OpenCV: esqueleto, puntos no fiables y tiempo."""
    js = joints
    segments, unreliable = [], []
    for a, b in SKELETON_EDGES:
        ja, jb = js.get(a), js.get(b)
        if ja and jb and ja.visible and jb.visible and ja.q >= min_q and jb.q >= min_q:
            segments.append([a, b])
    for name in JOINTS:
        j = js.get(name)
        if j is None or not j.visible or j.q < min_q:
            unreliable.append(name)
    return {"skeleton_segments": segments, "unreliable_points": unreliable,
            "time_label_us": int(t_origin_us), "min_q": min_q}


def annotate_frame(cv2, image, joints: dict, t_origin_us: int, frame_size, *, min_q: float = 0.5):
    """Dibuja esqueleto (verde), puntos no fiables (rojo), lados y tiempo sobre una copia."""
    import copy
    out = copy.deepcopy(image)
    w, h = int(frame_size[0]), int(frame_size[1])
    plan = review_draw_plan(joints, t_origin_us, min_q=min_q)

    def pt(name):
        j = joints[name]
        return int(round(j.x * w)), int(round(j.y * h))

    for a, b in plan["skeleton_segments"]:
        cv2.line(out, pt(a), pt(b), (0, 200, 0), 2)
    for name in JOINTS:
        j = joints.get(name)
        if j and j.visible:
            color = (0, 200, 0) if j.q >= min_q else (0, 0, 255)
            cv2.circle(out, pt(name), 4, color, -1)
    for name in ("left_wrist", "right_wrist", "left_shoulder", "right_shoulder"):
        j = joints.get(name)
        if j and j.visible:
            cv2.putText(out, name, (pt(name)[0] + 4, pt(name)[1] - 4), cv2.FONT_HERSHEY_SIMPLEX,
                        0.4, (255, 255, 0), 1, cv2.LINE_AA)
    cv2.putText(out, f"t={t_origin_us} us", (8, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                (255, 255, 255), 2, cv2.LINE_AA)
    return out


class VideoPoseSource:
    """Fuente JosVision sobre un vídeo grabado, con proveedor de pose inyectado."""

    def __init__(self, video_path: str, provider: PoseProvider, *, every_n: int = 1,
                 decoder=None, session_id: str = "lab01", source_id: Optional[str] = None,
                 track_id: str = "t0", generation: int = 0, take_name: Optional[str] = None,
                 t_err_pts_us: int = 1000, fps: Optional[float] = None,
                 review_video: Optional[str] = None, min_q_review: float = 0.5):
        if os.environ.get("JOSVISION_FORBID_PROVIDER"):
            raise ProviderForbiddenError("proveedor de pose prohibido por JOSVISION_FORBID_PROVIDER")
        if int(every_n) < 1:
            raise ValueError("every_n debe ser >= 1")
        self.video_path = video_path
        self.provider = provider
        self.every_n = int(every_n)
        self.decoder = decoder if decoder is not None else OpenCVDecoder(video_path)
        self.session_id = session_id
        self.source_id = source_id or f"video:{take_name or os.path.basename(video_path)}"
        self.track_id = track_id
        self.generation = generation
        self.take_name = take_name or os.path.splitext(os.path.basename(video_path))[0]
        self.clock = f"pts:{self.take_name}"
        self.t_err_pts_us = int(t_err_pts_us)
        self.fps = fps if fps is not None else float(getattr(self.decoder, "fps", 0.0) or 0.0)
        self.review_video = review_video
        self.min_q_review = min_q_review
        self.inference_calls = 0
        self.selected_frames = 0
        self.gaps: list = []
        self.closed = False
        self._review_writer = None
        self.pts_mode = "pts" if getattr(self.decoder, "pts_us", None) else "index_fps"

    def _timestamp(self, index: int) -> tuple:
        pts = getattr(self.decoder, "pts_us", None)
        if pts and index < len(pts):
            return int(pts[index]), self.t_err_pts_us, "pts"
        if not self.fps or self.fps <= 0:
            raise ValueError("sin PTS y sin FPS declarado: no se puede asignar tiempo")
        period_us = int(round(1_000_000.0 / self.fps))
        return int(round(index * 1_000_000.0 / self.fps)), max(1, period_us), "index_fps"

    def info(self) -> dict:
        return {
            "source_id": self.source_id, "origin": "recorded", "provider": self.provider.PROVIDER_NAME,
            "clock": self.clock, "every_n": self.every_n, "pts_mode": self.pts_mode,
            "t_err_pts_us": self.t_err_pts_us, "fps_declared": self.fps,
            "take": self.take_name,
        }

    def _obs(self, seq: int, index: int, t_us: int, t_err_us: int, t_mode: str,
             result, frame_size) -> Observation:
        data_joints = {}
        for name, j in result.joints.items():
            data_joints[name] = {"x": j.x, "y": j.y, "visible": bool(j.visible), "q": float(j.q)}
        data = {"joints": data_joints}
        # Si no hay sujeto se respeta el contrato: pose sin joints.
        if result.status == "no_subject":
            data = {"joints": {}}
        return Observation(
            obs_id=f"{self.source_id}:g{self.generation}:{seq}", seq=seq,
            session_id=self.session_id, source_id=self.source_id, generation=self.generation,
            track_id=self.track_id, kind="body.pose2d", origin="recorded", nature="observed",
            t_origin_us=t_us, clock=self.clock, t_err_us=t_err_us, frame="image_norm",
            frame_size=tuple(frame_size), data=data, status=result.status,
            quality=(None if result.status == "no_subject" else float(result.quality)),
            provenance={
                "provider": self.provider.PROVIDER_NAME, "provider_config": {
                    "input_size": list(self.provider.input_size),
                    "channel_order": self.provider.channel_order,
                },
                "time_basis": t_mode, "frame_index": index, "selected_every_n": self.every_n,
                "scene_reason": result.reason, "geometry": result.geometry,
            },
        )

    def _open_review(self, frame_size, fps):
        if not self.review_video:
            return
        import cv2
        os.makedirs(os.path.dirname(os.path.abspath(self.review_video)), exist_ok=True)
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        out_fps = (fps / self.every_n) if fps and fps > 0 else 30.0 / self.every_n
        self._review_writer = cv2.VideoWriter(self.review_video, fourcc, max(1.0, out_fps),
                                              (int(frame_size[0]), int(frame_size[1])))

    def __iter__(self):
        size = tuple(getattr(self.decoder, "size", (0, 0)) or (0, 0))
        if size == (0, 0):
            raise ValueError("el decodificador debe declarar size=(ancho, alto)")
        selected = 0
        try:
            for index, image in self.decoder:
                if index % self.every_n != 0:
                    continue
                seq = selected
                selected += 1
                t_us, t_err_us, t_mode = self._timestamp(index)
                if image is None:
                    self.gaps.append({"seq": seq, "frame_index": index, "t_us": t_us,
                                      "reason": "unreadable_frame"})
                    continue
                frame = Frame(image=image, size=size)
                result = self.provider.infer(frame)
                self.inference_calls += 1
                self.selected_frames += 1
                obs = self._obs(seq, index, t_us, t_err_us, t_mode, result, size)
                if self.review_video:
                    try:
                        import cv2
                        if self._review_writer is None:
                            self._open_review(size, self.fps)
                        annotated = annotate_frame(cv2, image, result.joints, t_us, size,
                                                   min_q=self.min_q_review)
                        self._review_writer.write(annotated)
                    except Exception as exc:  # noqa: BLE001
                        self.gaps.append({"seq": seq, "frame_index": index, "t_us": t_us,
                                          "reason": f"review_failed:{exc}"})
                yield obs
        finally:
            if self._review_writer is not None:
                self._review_writer.release()
                self._review_writer = None

    def close(self) -> None:
        self.closed = True
        closer = getattr(self.decoder, "close", None)
        if callable(closer):
            closer()
