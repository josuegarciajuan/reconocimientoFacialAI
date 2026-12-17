"""Límite de hilos de CPU del motor — anti-sobresuscripción (V3/F1).

El host de producción (10 cores) mantiene a la vez varios procesos del motor
(captura aislada por cámara, 2 runners de stream, photo worker, web/DB...).
Sin límites, cada proceso levanta pools de hilos propios:

- ONNX Runtime usa por defecto un pool *intra-op* del tamaño de cores FÍSICOS
  por cada sesión; `buffalo_l` crea 5 sesiones (det_10g, 2d106det, 1k3d68,
  genderage, w600k_r50) -> ~50 hilos por proceso.
- OpenCV, OpenBLAS/MKL (numpy/scipy) y Torch también crean sus propios pools.

Este módulo centraliza los topes, todos por variable de entorno para afinarlos
sin tocar código:

- RF_ORT_THREADS        : hilos intra-op por sesión ONNX (default 2). Lo aplica
                          `motor/core/model.py` inyectando SessionOptions,
                          porque insightface 0.7.3 no propaga `sess_options`.
- RF_ORT_INTEROP_THREADS: hilos inter-op de ONNX (default 1; ONNX en modo
                          secuencial no los usa, pero se fija para que ninguna
                          sesión herede el tamaño de cores).
- RF_CV_THREADS         : hilos internos de OpenCV (default 1). `cv2.setNumThreads`.
- RF_TORCH_THREADS      : hilos de torch (default 1; rf-photo lo sube).
- RF_OMP_THREADS        : hilos OpenMP (default: valor de OMP_NUM_THREADS o 1).
- RF_BLAS_THREADS       : hilos OpenBLAS/MKL (default 1).

Los valores de entorno (OMP_NUM_THREADS, OPENBLAS_NUM_THREADS, MKL_NUM_THREADS,
NUMEXPR_NUM_THREADS, VECLIB_MAXIMUM_THREADS) deben existir **antes** de que se
carguen las bibliotecas: `apply_thread_env()` los fija con `setdefault` al
inicio del proceso (sin pisar lo que ya venga del `.env`/systemd). Si las
bibliotecas ya estaban cargadas, `limit_threads()` aplica además el tope en
caliente con `threadpoolctl` (si está disponible) y `setNumThreads`/`set_num_threads`.

Ninguno de estos topes cambia el RESULTADO numérico: solo cómo se reparte el
trabajo entre hilos. La precisión (TAR/FAR) es idéntica.

`effective_thread_limits()` devuelve la evidencia de los límites efectivos
(variables, OpenCV/Torch cargados, threadpoolctl y configuración ONNX) que el
runner expone en `status()["threads"]`.
"""
from __future__ import annotations

import os
import sys

_TRUTHY = {"1", "true", "yes", "on", "si", "sí"}

#: Variables de entorno de BLAS que se fijan si no vienen ya del entorno.
_BLAS_ENV = (
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "BLIS_NUM_THREADS",
)

#: Controladores threadpoolctl creados (se retienen para que no se restauren).
_TP_CONTROLLERS: list = []


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def ort_threads() -> int:
    """Hilos intra-op por sesión ONNX (RF_ORT_THREADS, default 2)."""
    return _int_env("RF_ORT_THREADS", 2)


def ort_interop_threads() -> int:
    """Hilos inter-op de ONNX (RF_ORT_INTEROP_THREADS, default 1)."""
    return _int_env("RF_ORT_INTEROP_THREADS", 1)


def cv_threads() -> int:
    return _int_env("RF_CV_THREADS", 1)


def torch_threads() -> int:
    return _int_env("RF_TORCH_THREADS", 1)


def omp_threads() -> int:
    """Hilos OpenMP: RF_OMP_THREADS si existe, si no OMP_NUM_THREADS, si no 1."""
    if os.environ.get("RF_OMP_THREADS") is not None:
        return _int_env("RF_OMP_THREADS", 1)
    return _int_env("OMP_NUM_THREADS", 1)


def blas_threads() -> int:
    return _int_env("RF_BLAS_THREADS", 1)


def apply_thread_env() -> dict[str, str]:
    """Fija las variables de hilos ANTES de cargar BLAS/OpenMP/OpenCV/Torch.

    Usa ``setdefault``: nunca pisa un valor explícito del `.env` o de la unit
    systemd (p. ej. `rf-photo` sube OMP a 4). Devuelve las variables que ha
    tenido que fijar (útil para diagnóstico).
    """
    aplicadas: dict[str, str] = {}
    valores = [("OMP_NUM_THREADS", str(omp_threads()))]
    valores += [(k, str(blas_threads())) for k in _BLAS_ENV]
    for clave, valor in valores:
        if os.environ.get(clave) is None:
            os.environ[clave] = valor
            aplicadas[clave] = valor
    return aplicadas


def _aplicar_threadpoolctl() -> list[dict]:
    """Aplica topes BLAS/OpenMP en caliente si threadpoolctl está disponible."""
    try:
        import threadpoolctl
    except Exception:  # noqa: BLE001 — sin threadpoolctl se queda solo el env
        return []
    hechos: list[dict] = []
    for user_api, limite in (("blas", blas_threads()),
                             ("openmp", omp_threads())):
        try:
            ctl = threadpoolctl.threadpool_limits(limits=limite,
                                                  user_api=user_api)
            _TP_CONTROLLERS.append(ctl)
            hechos.append({"user_api": user_api, "limits": limite})
        except Exception:  # noqa: BLE001
            continue
    return hechos


def limit_threads(limit_cv: bool = True, limit_torch: bool = True) -> dict:
    """Fija los topes de hilos del proceso actual (idempotente).

    Llamar al inicio del worker **antes** de cargar modelos/abrir capturas.
    Si cv2/torch no están instalados, se ignora ese tope sin romper el
    pipeline. Devuelve la evidencia de límites efectivos.
    """
    apply_thread_env()
    _aplicar_threadpoolctl()
    if limit_cv:
        try:
            import cv2

            cv2.setNumThreads(cv_threads())
        except Exception:  # noqa: BLE001
            pass
    if limit_torch:
        try:
            import torch

            torch.set_num_threads(torch_threads())
            try:
                torch.set_num_interop_threads(1)
            except Exception:  # noqa: BLE001 — ya inicializado o sin soporte
                pass
        except Exception:  # noqa: BLE001
            pass
    return effective_thread_limits()


#: Alias explícito usado por los puntos de arranque nuevos (V3).
apply_thread_limits = limit_threads


def _threadpoolctl_resumen() -> list[dict]:
    try:
        import threadpoolctl
    except Exception:  # noqa: BLE001
        return []
    try:
        info = threadpoolctl.threadpool_info()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for item in info:
        out.append({
            "user_api": item.get("user_api"),
            "internal_api": item.get("internal_api"),
            "num_threads": item.get("num_threads"),
            "prefix": item.get("prefix"),
        })
    return out


def effective_thread_limits() -> dict:
    """Evidencia de límites efectivos (configuración + runtime cargado).

    Solo consulta bibliotecas ya importadas en el proceso (no las carga):
    así es barato llamarlo al construir el estado del runner.
    """
    runtime: dict = {}
    cv2_mod = sys.modules.get("cv2")
    if cv2_mod is not None:
        try:
            runtime["cv2_get_num_threads"] = int(cv2_mod.getNumThreads())
        except Exception:  # noqa: BLE001
            pass
    torch_mod = sys.modules.get("torch")
    if torch_mod is not None:
        try:
            runtime["torch_num_threads"] = int(torch_mod.get_num_threads())
        except Exception:  # noqa: BLE001
            pass
        try:
            runtime["torch_num_interop_threads"] = int(
                torch_mod.get_num_interop_threads())
        except Exception:  # noqa: BLE001
            pass
    ort_mod = sys.modules.get("onnxruntime")
    if ort_mod is not None:
        try:
            runtime["ort_providers"] = list(ort_mod.get_available_providers())
        except Exception:  # noqa: BLE001
            pass
    return {
        "config": {
            "RF_ORT_THREADS": ort_threads(),
            "RF_ORT_INTEROP_THREADS": ort_interop_threads(),
            "RF_CV_THREADS": cv_threads(),
            "RF_TORCH_THREADS": torch_threads(),
            "RF_OMP_THREADS": omp_threads(),
            "RF_BLAS_THREADS": blas_threads(),
            "RF_STREAM_DECODER_THREADS": os.environ.get(
                "RF_STREAM_DECODER_THREADS", "1"),
        },
        "env": {
            k: os.environ.get(k) for k in (
                "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                "NUMEXPR_NUM_THREADS", "RF_ORT_THREADS",
                "RF_ORT_INTEROP_THREADS", "RF_CV_THREADS",
                "RF_TORCH_THREADS", "RF_STREAM_DECODER_THREADS")
        },
        "runtime": runtime,
        "onnx": {"intra_op": ort_threads(),
                 "inter_op": ort_interop_threads(),
                 "execution_mode": "sequential"},
        "threadpoolctl": _threadpoolctl_resumen(),
    }


if __name__ == "__main__":  # pragma: no cover — CLI de diagnóstico
    import json

    print(json.dumps(effective_thread_limits(), ensure_ascii=False, indent=1))
