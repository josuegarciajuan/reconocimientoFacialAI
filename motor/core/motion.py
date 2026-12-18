"""Detección de movimiento por diferencia de frames — motor/core/motion.py

Lógica pura y testeable extraída de `guarda_movimientosV3.py` (mismo patrón que
`cruces.py`): la decisión "¿hay movimiento en este frame?" y "¿dispara la
grabación?" sin acoplamiento a cámara/argv/BD. El worker de captura instancia
`MotionDetector` por cámara y lo alimenta con los frames ya redimensionados.

Reglas:
- Sin acoplamiento a BD/PHP: `guarda_movimientosV3.py` mantiene el estado de
  grabación (pre-roll, writer, parando/grabando); aquí solo la matemática.
- Parámetros globales configurables (`.env` RF_MOV_*): umbral de diferencia,
  kernel de blur e iteraciones de dilate (antes hardcodeados 21/21/2).
  `dontCare`, `segundos_analizar`, `porcentaje_mov`, `fps` y `sensibilidad`
  siguen siendo por cámara (argv de capturador.php).
- `sensibilidad > 1` NO rompe la detección: el buffer sigue llenándose hasta
  `frames_a_analizar` entradas (solo tarda `sensibilidad`× más), por lo que la
  ventana de reloj pasa a `segundos_analizar × sensibilidad` y se muestrea 1 de
  cada N frames (menos CPU, menor resolución temporal). Comportamiento
  preservado idéntico al legacy.
"""
from __future__ import annotations

from dataclasses import dataclass

import cv2


@dataclass
class MotionConfig:
    segundos_analizar: int = 2      # ventana de decisión (segundos)
    porcentaje_mov: int = 60        # % de frames con movimiento para disparar
    dontCare: int = 220             # área mínima del contorno (px², frame redimensionado)
    fps: int = 14                   # frecuencia de muestreo (throttle + fps del MP4)
    sensibilidad: int = 1           # analizar 1 de cada N frames (más alto = menos CPU)
    threshold: int = 21             # umbral de diferencia de píxel (RF_MOV_THRESHOLD)
    blur: int = 21                  # kernel GaussianBlur (RF_MOV_BLUR)
    dilate: int = 2                 # iteraciones de dilate (RF_MOV_DILATE)
    # Multicontorno (recall): si el contorno MAYOR no llega a `dontCare`, dispara
    # igual cuando la SUMA de los contornos significativos (>= `count_min_area`)
    # alcanza `dontCare_total`. Recupera varias personas pequeñas/lejanas que,
    # por separado, no superaban el área mínima. None = desactivado.
    dontCare_total: int | None = None
    count_min_area: float = 0.0      # área mínima por contorno para sumar (0 => dontCare/4)
    dontCare_boost: int | None = None                # área mínima en modo asedio (None = sin cambio)
    frames_con_movimiento_boost: int | None = None   # frames para disparar en modo asedio (None = sin cambio)

    @property
    def frames_a_analizar(self) -> int:
        """Tamaño del buffer de decisión (en frames ANALIZADOS).

        Se mantiene la semántica legacy (`segundos_analizar × fps`): con
        `sensibilidad > 1` el buffer solo recibe 1 de cada N frames, por lo que
        cubre `segundos_analizar × sensibilidad` segundos de reloj. No se divide
        por `sensibilidad` para no alterar el comportamiento actual.
        """
        return int(self.segundos_analizar * self.fps)

    @property
    def frames_con_movimiento(self) -> int:
        """Nº de frames con movimiento necesarios en el buffer para disparar."""
        return max(1, round(self.frames_a_analizar * self.porcentaje_mov / 100))

    @property
    def tiempo_espera_fps_ms(self) -> int:
        return int(1000 / self.fps)


def hay_movimiento(motion_list, frames_con_movimiento: int) -> bool:
    """True si hay >= `frames_con_movimiento` frames con movimiento en el buffer.

    Los valores no-1 del buffer (None/0) no cuentan: mismo criterio que el
    `hay_movimiento()` legacy de guarda_movimientosV3.py.
    """
    num = sum(1 for m in motion_list if m == 1)
    return num >= frames_con_movimiento


class MotionDetector:
    """Detector de movimiento frame a frame (absdiff + umbral + contorno máximo).

    Uso (idéntico al bucle legacy de guarda_movimientosV3.py):

        det = MotionDetector(MotionConfig(...))
        while True:
            frame = cv2.resize(frame_original, ...)   # el worker redimensiona
            motion, hay = det.process(frame)          # motion None solo el 1er frame
            if motion is not None:
                haymovimiento = hay                   # actualizar solo si se analizó
            if haymovimiento and not grabando:
                ... empieza a grabar ...

    El gate de `sensibilidad` (analizar 1 de cada N frames) lo aplica el WORKER
    llamando a process() solo cuando toca (igual que el legacy): así el pre-roll
    y el buffer conservan exactamente la cadencia original. Esta clase analiza
    SIEMPRE el frame que recibe (apto también para replay de calibración).
    """

    def __init__(self, cfg: MotionConfig | None = None):
        self.cfg = cfg or MotionConfig()
        self.prevFrame = None
        self.motion_list: list = []      # buffer rodante (tamaño frames_a_analizar)
        self.boost = False               # modo asedio: umbral fino (alarmas)
        # Unión normalizada (x1, y1, x2, y2) de los contornos significativos
        # del ÚLTIMO frame analizado, o None. Lo usa el detector de caras para
        # recortar a resolución nativa la zona donde realmente hay movimiento
        # (spec 34, F2). No altera la firma de `process()`.
        self.last_bbox_norm: tuple[float, float, float, float] | None = None

    def set_boost(self, activo: bool) -> None:
        """Activa/desactiva el modo asedio (alarmas "La Almenara").

        En modo asedio el detector baja el área mínima (dontCare_boost) y el nº
        de frames para disparar (frames_con_movimiento_boost): así cualquier
        mínimo movimiento cuenta y la grabación continua es posible.
        """
        self.boost = bool(activo)

    def _dontCare(self) -> int:
        if self.boost and self.cfg.dontCare_boost is not None:
            return self.cfg.dontCare_boost
        return self.cfg.dontCare

    def _frames_con_movimiento(self) -> int:
        if self.boost and self.cfg.frames_con_movimiento_boost is not None:
            return self.cfg.frames_con_movimiento_boost
        return self.cfg.frames_con_movimiento

    def hay_ahora(self) -> bool:
        """Re-lectura del buffer actual (equivalente a `hay_movimiento(motion_list)`
        de guarda_movimientosV3.py en sus re-comprobaciones)."""
        return hay_movimiento(self.motion_list, self._frames_con_movimiento())

    def process(self, frame):
        """Analiza un frame (BGR, ya redimensionado). Devuelve `(motion, hay)`.

        - `motion`: 0/1 tras el análisis; None solo en el primer frame (que solo
          inicializa prevFrame).
        - `hay`: decisión de disparo con el buffer tras este análisis. Solo es
          válida cuando `motion` no es None.
        """
        cfg = self.cfg
        # V4/S06: el suavizado y la diferencia se hacen en gris (1 canal) en vez
        # de BGR (3 canales). cvtColor es lineal y conmuta con el blur/absdiff
        # salvo redondeo de ±1 nivel; la decisión de movimiento es la misma y
        # el coste de GaussianBlur/absdiff baja ~3x (medido en 1080p y 704x576).
        gray = (cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                if getattr(frame, "ndim", 2) == 3 else frame)
        output = cv2.GaussianBlur(gray, (cfg.blur, cfg.blur), 0)

        if self.prevFrame is None:
            self.prevFrame = output
            return None, False

        frameDelta = cv2.absdiff(self.prevFrame, output)
        thresh = cv2.threshold(frameDelta, cfg.threshold, 255, cv2.THRESH_BINARY)[1]
        thresh = cv2.dilate(thresh, None, iterations=cfg.dilate)
        # OpenCV >= 3.2 no modifica la imagen de entrada en findContours: la
        # copia previa de la máscara era redundante (~0,5 MB por fotograma).
        cnts, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)

        # Contorno MAYOR: como la decisión es un umbral (`area >= dontCare`),
        # comprobar el máximo equivale a "¿alguno supera dontCare?". Si el mayor
        # no llega, se prueba la SUMA de contornos significativos (multicontorno):
        # varias personas pequeñas/lejanas juntas sí disparan aunque ninguna
        # supere `dontCare` por sí sola.
        if cnts:
            areas = [cv2.contourArea(c) for c in cnts]
            max_area = max(areas)
            motion = 1 if max_area >= self._dontCare() else 0
            total = self.cfg.dontCare_total
            if not motion and total is not None:
                floor = (self.cfg.count_min_area if self.cfg.count_min_area > 0
                         else max(1.0, self._dontCare() / 4.0))
                if sum(a for a in areas if a >= floor) >= total:
                    motion = 1
            # BBox de movimiento (unión de contornos significativos). Los
            # "significativos" son los que el detector ya considera señal: área
            # >= el mismo suelo que usa el multicontorno. Es barato (ya se
            # calcularon las áreas) y no cambia la decisión de arriba.
            floor = (self.cfg.count_min_area if self.cfg.count_min_area > 0
                     else max(1.0, self._dontCare() / 4.0))
            h, w = frame.shape[:2]
            bx1 = by1 = float("inf")
            bx2 = by2 = float("-inf")
            for c, a in zip(cnts, areas):
                if a < floor:
                    continue
                x, y, cw, ch = cv2.boundingRect(c)
                bx1 = min(bx1, x)
                by1 = min(by1, y)
                bx2 = max(bx2, x + cw)
                by2 = max(by2, y + ch)
            if w > 0 and h > 0 and bx2 > bx1:
                self.last_bbox_norm = (
                    max(0.0, bx1 / w), max(0.0, by1 / h),
                    min(1.0, bx2 / w), min(1.0, by2 / h),
                )
            else:
                self.last_bbox_norm = None
        else:
            motion = 0
            self.last_bbox_norm = None

        self.prevFrame = output
        self.motion_list.append(motion)
        self.motion_list = self.motion_list[-cfg.frames_a_analizar:]

        return motion, hay_movimiento(self.motion_list, self._frames_con_movimiento())
