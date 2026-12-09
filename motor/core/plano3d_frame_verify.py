"""Verificación en directo "¿sigue enfocando la cámara lo mismo?".

Una línea virtual NO existe físicamente en la imagen: es un trazo que una
persona dibujó sobre el vídeo. Por eso la verificación no "busca la línea";
comprueba que el ENCUADRE de la cámara no se ha movido respecto al fotograma
usado al calibrar. Si el encuadre coincide, la posición 3D guardada sigue siendo
válida; si derivó, se avisa y se ofrece recalibrar.

Se apoya en ORB + homografía/afín. Si OpenCV no está disponible, degrada a una
comparación de miniaturas en escala de grises (menos sensible pero sin romper).

CLI: lee {"ref": "/ruta/ref.jpg", "cur": "/ruta/cur.jpg"} por stdin y responde
{"ok":true, "confidence":0..1, "drift_px":N, "metodo":"orb|thumb|none"}.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

try:  # OpenCV es opcional: el panel no debe caerse si falta.
    import cv2  # type: ignore
    import numpy as np  # type: ignore
except Exception:  # noqa: BLE001
    cv2 = None  # type: ignore
    np = None  # type: ignore

# Umbrales explícitos y testeables.
MIN_BUENOS = 12            # correspondencias ORB mínimas para fiarse
MAX_DRIFT_PX = 28.0        # desplazamiento máximo tolerado del encuadre
UMBRAL_VERIFICADA = 0.62   # confianza mínima para marcar "verificada"


def _leer_img(path: str):
    if cv2 is None or not path or not os.path.isfile(path):
        return None
    img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
    if img is None:
        return None
    # Normaliza tamaño para que el coste no dependa de la resolución de origen.
    h, w = img.shape[:2]
    if w > 640:
        f = 640.0 / w
        img = cv2.resize(img, (640, max(1, int(h * f))), interpolation=cv2.INTER_AREA)
    return img


def _verificar_orb(ref, cur) -> dict[str, Any]:
    orb = cv2.ORB_create(nfeatures=1200)
    k1, d1 = orb.detectAndCompute(ref, None)
    k2, d2 = orb.detectAndCompute(cur, None)
    if d1 is None or d2 is None or len(k1) < MIN_BUENOS or len(k2) < MIN_BUENOS:
        return {"ok": True, "confidence": 0.35, "drift_px": None,
                "matches": 0, "metodo": "orb"}
    bf = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=False)
    try:
        pares = bf.knnMatch(d1, d2, k=2)
    except cv2.error:
        return {"ok": True, "confidence": 0.35, "drift_px": None, "matches": 0, "metodo": "orb"}
    buenos = []
    for par in pares:
        if len(par) == 2:
            m, n = par
            if m.distance < 0.75 * n.distance:
                buenos.append(m)
    if len(buenos) < MIN_BUENOS:
        # Pocos puntos fiables: no se puede afirmar ni negar la deriva.
        return {"ok": True, "confidence": 0.4, "drift_px": None,
                "matches": len(buenos), "metodo": "orb"}

    p1 = np.float32([k1[m.queryIdx].pt for m in buenos]).reshape(-1, 1, 2)
    p2 = np.float32([k2[m.trainIdx].pt for m in buenos]).reshape(-1, 1, 2)
    try:
        M, inliers = cv2.estimateAffinePartial2D(p1, p2, method=cv2.RANSAC,
                                                 ransacReprojThreshold=3.0)
    except cv2.error:
        M, inliers = None, None
    if M is None:
        return {"ok": True, "confidence": 0.4, "drift_px": None,
                "matches": len(buenos), "metodo": "orb"}

    inl = int(inliers.sum()) if inliers is not None else len(buenos)
    ratio_inl = inl / max(1.0, float(len(buenos)))
    tx, ty = float(M[0, 2]), float(M[1, 2])
    drift = float((tx * tx + ty * ty) ** 0.5)
    # Escala/rotación fuera de rango también indican encuadre cambiado.
    escala = float((M[0, 0] ** 2 + M[0, 1] ** 2) ** 0.5)
    rot = abs(float(np.degrees(np.arctan2(M[1, 0], M[0, 0]))))
    penal = 1.0
    if abs(escala - 1.0) > 0.05:
        penal *= 0.7
    if rot > 6.0:
        penal *= 0.7

    if drift <= MAX_DRIFT_PX:
        conf = min(0.99, 0.55 + 0.35 * ratio_inl + 0.15 * (1.0 - drift / MAX_DRIFT_PX))
    else:
        conf = max(0.05, 0.45 * (1.0 - min(1.0, (drift - MAX_DRIFT_PX) / MAX_DRIFT_PX)))
    conf *= penal
    return {
        "ok": True,
        "confidence": round(max(0.0, min(1.0, conf)), 3),
        "drift_px": round(drift, 2),
        "rot_deg": round(rot, 2),
        "escala": round(escala, 3),
        "matches": len(buenos),
        "inliers": inl,
        "metodo": "orb",
    }


def _verificar_thumb(ref, cur) -> dict[str, Any]:
    """Fallback sin ORB: diferencia de miniaturas normalizadas."""
    w, h = 96, 72
    a = cv2.resize(ref, (w, h), interpolation=cv2.INTER_AREA).astype("float32")
    b = cv2.resize(cur, (w, h), interpolation=cv2.INTER_AREA).astype("float32")
    # Normaliza brillo/contraste para no penalizar cambios de iluminación.
    a = (a - a.mean()) / (a.std() + 1e-3)
    b = (b - b.mean()) / (b.std() + 1e-3)
    diff = float(np.mean(np.abs(a - b)))
    conf = max(0.0, min(1.0, 1.0 - diff / 1.2))
    return {"ok": True, "confidence": round(conf, 3), "drift_px": None,
            "matches": 0, "metodo": "thumb"}


def verificar(ref_path: str, cur_path: str) -> dict[str, Any]:
    ref = _leer_img(ref_path)
    cur = _leer_img(cur_path)
    if ref is None or cur is None:
        return {"ok": True, "confidence": 0.0, "drift_px": None, "matches": 0,
                "metodo": "none", "motivo": "falta la imagen de referencia o la actual"}
    if cv2 is None:
        return {"ok": True, "confidence": 0.0, "drift_px": None, "matches": 0,
                "metodo": "none", "motivo": "OpenCV no disponible"}
    res = _verificar_orb(ref, cur)
    if res.get("metodo") == "orb" and res.get("drift_px") is None:
        # ORB no concluyente: probar miniatura como señal secundaria.
        alt = _verificar_thumb(ref, cur)
        alt["metodo"] = "thumb"
        return alt
    return res


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        print(json.dumps({"ok": False, "error": f"JSON inválido: {exc}"}))
        return 2
    try:
        res = verificar(str(payload.get("ref") or ""), str(payload.get("cur") or ""))
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 3
    print(json.dumps(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
