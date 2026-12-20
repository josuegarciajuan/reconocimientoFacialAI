"""LAB04.2 · Calibración del suelo: homografía pura (sin numpy), errores y cámara movida.

* ``compute_homography``: DLT de 4 pares (mínimo) resuelto con eliminación gaussiana.
* ``calibrate_floor`` / ``validate_floor``: ajuste y error medio/p95 en unidades del mundo
  (declarar si son cm).
* ``FloorCalibration``: estado ``valid``/``invalidated``; ``check_references`` invalida si
  los puntos fijos se desplazan más que el umbral en píxeles.
* ``ground_points``: solo tobillos con calidad suficiente (una mano elevada NUNCA se proyecta
  como apoyo de pies).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional


def _solve_linear(a, b):
    n = len(b)
    m = [list(map(float, a[i])) + [float(b[i])] for i in range(n)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            return None
        m[col], m[piv] = m[piv], m[col]
        pv = m[col][col]
        for j in range(col, n + 1):
            m[col][j] /= pv
        for r in range(n):
            if r == col:
                continue
            f = m[r][col]
            if f:
                for j in range(col, n + 1):
                    m[r][j] -= f * m[col][j]
    return [m[i][n] for i in range(n)]


def compute_homography(src_pts, dst_pts) -> Optional[list]:
    """Homografía 3x3 (lista de 9, h22=1) que lleva ``src`` (imagen) -> ``dst`` (suelo)."""
    if len(src_pts) < 4 or len(src_pts) != len(dst_pts):
        return None
    rows, rhs = [], []
    for (x, y), (u, v) in zip(src_pts, dst_pts):
        rows.append([x, y, 1, 0, 0, 0, -u * x, -u * y]); rhs.append(u)
        rows.append([0, 0, 0, x, y, 1, -v * x, -v * y]); rhs.append(v)
    # sistema 8x8 con los 4 primeros pares; si hay más, mínimos cuadrados normales
    if len(rows) == 8:
        h = _solve_linear(rows, rhs)
    else:
        ata = [[sum(rows[k][i] * rows[k][j] for k in range(len(rows))) for j in range(8)]
               for i in range(8)]
        atb = [sum(rows[k][i] * rhs[k] for k in range(len(rows))) for i in range(8)]
        h = _solve_linear(ata, atb)
    if h is None:
        return None
    return h + [1.0]


def project(H, pt, *, eps: float = 1e-9) -> Optional[tuple]:
    x, y = float(pt[0]), float(pt[1])
    w = H[6] * x + H[7] * y + H[8]
    if abs(w) < eps:
        return None
    return ((H[0] * x + H[1] * y + H[2]) / w, (H[3] * x + H[4] * y + H[5]) / w)


@dataclass
class FloorCalibration:
    H: list
    reference_points: list
    reference_world: list
    ref_threshold_px: float = 20.0
    status: str = "valid"
    reason: str = ""

    def check_references(self, current_points, *, threshold_px: Optional[float] = None) -> bool:
        """Invalida si algún punto fijo se desplaza más que el umbral (cámara movida)."""
        thr = self.ref_threshold_px if threshold_px is None else float(threshold_px)
        if len(current_points) != len(self.reference_points):
            self.status, self.reason = "invalidated", "reference_count_mismatch"
            return False
        max_d = 0.0
        for (x0, y0), (x1, y1) in zip(self.reference_points, current_points):
            max_d = max(max_d, math.hypot(x1 - x0, y1 - y0))
        if max_d > thr:
            self.status, self.reason = "invalidated", f"camera_moved:{max_d:.1f}px"
            return False
        if self.status == "invalidated" and self.reason.startswith("camera_moved"):
            return False
        self.status, self.reason = "valid", ""
        return True

    def project_feet(self, image_pt) -> Optional[tuple]:
        if self.status != "valid":
            return None
        return project(self.H, image_pt)


def calibrate_floor(image_pts, world_pts, *, reference_points=None, ref_threshold_px: float = 20.0):
    H = compute_homography(image_pts, world_pts)
    if H is None:
        return None
    refs = list(reference_points) if reference_points is not None else list(image_pts)
    return FloorCalibration(H=H, reference_points=refs, reference_world=list(world_pts),
                            ref_threshold_px=ref_threshold_px)


def validate_floor(calib: FloorCalibration, image_pts, world_pts) -> dict:
    """Error de reproyección sobre puntos NO usados para calibrar (unidades del mundo)."""
    errs = []
    for ip, wp in zip(image_pts, world_pts):
        got = project(calib.H, ip)
        if got is None:
            continue
        errs.append(math.hypot(got[0] - wp[0], got[1] - wp[1]))
    errs.sort()
    if not errs:
        return {"n": 0, "mean": None, "p95": None, "max": None}
    p95 = errs[max(0, math.ceil(0.95 * len(errs)) - 1)]
    return {"n": len(errs), "mean": sum(errs) / len(errs), "p95": p95, "max": errs[-1]}


def ground_points(obs, *, min_q: float = 0.5) -> dict:
    """Puntos de apoyo de pies: SOLO tobillos visibles con q suficiente (nunca manos)."""
    out = {}
    if obs.status != "ok":
        return out
    js = obs.joints()
    for name in ("left_ankle", "right_ankle"):
        j = js.get(name)
        if j is not None and j.visible and j.q >= min_q and j.x is not None:
            out[name] = (j.x, j.y)
    return out
