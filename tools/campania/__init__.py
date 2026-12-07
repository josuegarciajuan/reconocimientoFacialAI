"""Campaña de seguimiento de recall — oráculo independiente de pases.

Paquete que implementa el método de debug descrito en
`docs/specs/38-campania-recall.md`:

- `recorder`  (en producción): graba snapshots independientes de cada cámara
  (substream RTSP) en segmentos MJPG con manifiesto de tiempos reales.
- `puller`    (en desarrollo): trae los segmentos y un snapshot de la BD de
  producción a `liveyourdre2`, mantiene el anillo de retención y el guard de
  disco.
- `oracle`:   detección densa sobre los segmentos → pases de referencia, sin
  depender del propio `rf-stream`.
- `correlate`: cruza los pases de referencia con avistamientos, fotos y cruces
  guardados en producción y clasifica PASS / FAIL / NO_EVALUABLE.
- `report`:   informe agregado por cámara y gate global.

Nada de este paquete se ejecuta durante el arranque normal del motor: es una
herramienta operativa que se arranca y se para a mano.
"""

__all__ = ["version"]

version = "1.0.0"
