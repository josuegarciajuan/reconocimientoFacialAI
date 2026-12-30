"""Regresión del interbloqueo del 29-dic (oficina parada ~18 h).

En producción `_handle` tomaba `_decision_lock` y, con la cola opcional llena,
ejecutaba la publicación obligatoria EN LÍNEA (`_apply_decision`), que pedía
`_publish_lock`. A la vez el hilo opcional ejecutaba una publicación tardía:
pedía `_publish_lock` y dentro `_decision_lock`. Ninguno de los dos podía
avanzar.

Regla V4.12: los dos candados NUNCA se tienen a la vez. Las mutaciones usan
`_decision_lock`; la escritura al sink y la post-publicación, solo
`_publish_lock`. Estas pruebas reproducen el orden exacto y exigen que termine.
"""
import threading
import time
import types

from motor.core.config import Config
from motor.stream_inference_worker import InferenceWorker


def _worker():
    w = InferenceWorker.__new__(InferenceWorker)
    w._base_cfg = Config()
    w._tls = threading.local()
    w._decision_lock = threading.RLock()
    w._publish_lock = threading.RLock()
    w.cfg = Config()
    w._applied = []
    w.identity = types.SimpleNamespace(
        release_hq_confirmation=lambda *a, **k: None,
        close=lambda *a, **k: None)
    for name in ("hq_assist_confirmed", "hq_assist_direct_confirmed"):
        setattr(w, name, 0)

    def _apply_locked(decision, ctx):
        # El sink se escribe con `_publish_lock`; nunca con `_decision_lock`
        # tomado a la vez.
        with w._publish_lock:
            time.sleep(0.05)
            w._applied.append(ctx.get("who"))
        return "applied"

    w._apply_decision_locked = _apply_locked
    w._publish_best_photo_update = lambda *a, **k: None
    w._verify_evidence_readback = lambda *a, **k: None
    return w


def test_publicacion_en_linea_y_opcional_no_se_bloquean():
    w = _worker()
    disp = threading.Barrier(2)
    errores = []

    def hilo_inmediato():
        try:
            # `_handle` sujeta `_decision_lock` y publica en línea (cola llena).
            with w._decision_lock:
                disp.wait(timeout=5)
                w._apply_decision(
                    types.SimpleNamespace(person="P", action="match"),
                    {"who": "inmediato"})
        except Exception as exc:  # noqa: BLE001
            errores.append(exc)

    def hilo_opcional():
        try:
            disp.wait(timeout=5)
            w._apply_decision(
                types.SimpleNamespace(person="P", action="match"),
                {"who": "opcional"})
        except Exception as exc:  # noqa: BLE001
            errores.append(exc)

    a = threading.Thread(target=hilo_inmediato, daemon=True)
    b = threading.Thread(target=hilo_opcional, daemon=True)
    a.start()
    b.start()
    a.join(timeout=5)
    b.join(timeout=5)
    assert not a.is_alive() and not b.is_alive(), "publicación bloqueada"
    assert not errores
    assert sorted(w._applied) == ["inmediato", "opcional"]


def test_orden_de_candados_en_el_codigo():
    """`_apply_decision` ya no envuelve todo con `_publish_lock`."""
    import inspect
    src = inspect.getsource(InferenceWorker._apply_decision)
    assert "status = self._apply_decision_locked(decision, ctx)" in src
    assert "with lock:" in src
    # La llamada a locked va ANTES del candado de publicación (no dentro).
    assert src.index("_apply_decision_locked(decision, ctx)") < src.index(
        "with lock:")
    # En el camino de escritura se suelta el candado de decisión antes de
    # tomar el de publicación y se vuelve a tomar después de soltarlo.
    src2 = inspect.getsource(InferenceWorker._apply_decision_locked)
    assert src2.index("self._release_decision(_dl, _held)\n        _held = False") < src2.index(
        '_plock.acquire()')
    # El candado de publicación se suelta ANTES de volver a adquirir decisión.
    assert src2.index("_plock.release()") < src2.rindex(
        "_dl, _held = self._acquire_decision(5.0)")
