"""Captura de varios fotogramas de una cámara para la autoubicación del plano 3D.

Uso:
    python3 motor/capturar_frames.py <camara_id> <url> <ruta_proyecto> \
            <dest_dir> [n] [ancho] [ms_entre]

- un solo `VideoCapture` para RTSP/MJPEG (TCP, con timeout);
- para cámaras `camaraip` se descarga `latest.jpg` del bridge en cada toma;
- escribe `cam<id>_auto_<k>.jpg` en `dest_dir` (runtime, gitignored);
- sale 0 si ha guardado al menos un fotograma.

Se ejecuta desde el panel (no desde el motor) y nunca toca el snapshot
compartido de la rejilla de cámaras en directo.
"""

from __future__ import annotations

import os
import sys
import time
import urllib.request

import cv2
import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from motor.core.camara_perfil import camera_id_from_url, latest_jpeg_url  # noqa: E402

CALIDAD = int(os.environ.get("RF_AUTOCALIB_JPEG_Q", "85"))


def _args() -> dict:
    a = sys.argv
    cam_id = a[1] if len(a) > 1 else "0"
    url = a[2] if len(a) > 2 else ""
    proyecto = a[3] if len(a) > 3 else os.getcwd()
    destino = a[4] if len(a) > 4 else os.path.join(proyecto, "admin/pages/config/planos/lineas3d")
    n = int(a[5]) if len(a) > 5 and a[5].isdigit() else 3
    ancho = int(a[6]) if len(a) > 6 and a[6].isdigit() else 1280
    pausa = int(a[7]) if len(a) > 7 and a[7].isdigit() else 350
    return {"cam": cam_id, "url": url, "proyecto": proyecto, "destino": destino,
            "n": max(1, min(6, n)), "ancho": max(320, min(1920, ancho)),
            "pausa": max(0, min(5000, pausa))}


def _guardar(frame, destino: str, k: int, cam: str, ancho: int) -> bool:
    alto, ancho_orig = frame.shape[:2]
    if ancho_orig > ancho:
        frame = cv2.resize(frame, (ancho, max(1, int(round(alto * ancho / ancho_orig)))),
                           interpolation=cv2.INTER_AREA)
    ruta = os.path.join(destino, f"cam{cam}_auto_{k}.jpg")
    tmp = ruta + ".tmp.jpg"
    ok = cv2.imwrite(tmp, frame, [int(cv2.IMWRITE_JPEG_QUALITY), CALIDAD])
    if not ok:
        return False
    os.replace(tmp, ruta)
    return True


def _desde_bridge(o: dict) -> int:
    url = latest_jpeg_url(o["url"])
    if not url:
        return 2
    n = 0
    for k in range(o["n"]):
        try:
            with urllib.request.urlopen(url, timeout=6) as r:
                data = r.read()
        except Exception:  # noqa: BLE001
            data = b""
        if len(data) > 4 and data[:2] == b"\xff\xd8":
            frame = cv2.imdecode(np.frombuffer(data, dtype="uint8"), cv2.IMREAD_COLOR)
            if frame is not None and _guardar(frame, o["destino"], k, o["cam"], o["ancho"]):
                n += 1
        if o["pausa"]:
            time.sleep(o["pausa"] / 1000.0)
    return 0 if n > 0 else 2


def _desde_stream(o: dict) -> int:
    os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS",
                          "rtsp_transport;tcp|timeout;5000000")
    cap = cv2.VideoCapture(o["url"])
    if not cap.isOpened():
        return 2
    n = 0
    try:
        # Descarta los primeros fotogramas: suelen venir negros o con el
        # códec todavía arrancando.
        for _ in range(3):
            cap.read()
        for k in range(o["n"]):
            ret, frame = cap.read()
            if not ret or frame is None:
                continue
            if _guardar(frame, o["destino"], k, o["cam"], o["ancho"]):
                n += 1
            if o["pausa"]:
                time.sleep(o["pausa"] / 1000.0)
    finally:
        cap.release()
    return 0 if n > 0 else 2


def main() -> int:
    o = _args()
    if not o["url"]:
        return 2
    os.makedirs(o["destino"], exist_ok=True)
    if camera_id_from_url(o["url"]):
        return _desde_bridge(o)
    return _desde_stream(o)


if __name__ == "__main__":
    raise SystemExit(main())
