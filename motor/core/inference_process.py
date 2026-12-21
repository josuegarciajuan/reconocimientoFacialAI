"""Proceso de inferencia aislado (V4.3/T03).

Los modelos pesados (RetinaFace + ArcFace de buffalo_l) se cargan y ejecutan
en uno o varios procesos hijos (``multiprocessing`` con contexto ``spawn``).
El runner conserva broker, selección, sesiones, identidad, decisiones y
publicación (escritor único); sus hilos de inferencia pasan a ser clientes de
este proceso mediante trabajos:

    {id opaco, op, shm, shape, det_size, min_score}  ->
    {id, ok, faces: [bbox, det_score, embedding, pose, landmarks, kps,
                     emb_norm], wall_s, thread_s, proc_s}

Motivación medida (T02): la inferencia OpenVINO/TBB se ejecutaba en hilos
nativos del proceso del runner, con el mismo Nice=10 que los hilos de captura,
y bajo hambre de CPU del planificador (run_delay/on_cpu 3,1-4,5). El proceso
hijo arranca con prioridad propia (``RF_INFER_NICE``, por defecto -5) y sin el
resto de hilos Python del runner compitiendo por el GIL.

Robustez:
- Imágenes por memoria compartida (sin copiar cuadros por el pipe).
- Timeout por trabajo: el trabajo en vuelo se devuelve con error terminal
  ``DetectorError`` (el worker lo marca ``detector_error``, M2 de V4).
- Cola acotada (``RF_INFER_MAX_PENDING``): exceso => ``DetectorError``.
- Reinicio supervisado del hijo si muere (sin tumbar el runner), con backoff
  acotado y tope de reinicios por ventana.
- Apagado ordenado y sin hijos huérfanos (hijos ``daemon`` + stop explícito).
"""
from __future__ import annotations

import multiprocessing as mp
import os
import sys
import threading
import time
from dataclasses import dataclass

try:  # evitar cargar numpy en importadores sin numpy
    import numpy as _np
except Exception:  # noqa: BLE001
    _np = None


class DetectorError(RuntimeError):
    """Fallo terminal de un trabajo de inferencia (hijo caído, timeout, cola)."""


# ---------------------------------------------------------------------------
# Utilidades comunes
# ---------------------------------------------------------------------------

def _env_float(name: str, default: float) -> float:
    try:
        v = os.environ.get(name)
        if v is None or str(v).strip() == "":
            return float(default)
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _env_int(name: str, default: int) -> int:
    try:
        v = os.environ.get(name)
        if v is None or str(v).strip() == "":
            return int(default)
        return int(float(v))
    except (TypeError, ValueError):
        return int(default)


def _proc_cpu_s(pid: int | None = None) -> float:
    """CPU de proceso en segundos (utime+stime) desde /proc/<pid>/stat."""
    try:
        path = f"/proc/{pid or 'self'}/stat"
        with open(path, "r", encoding="utf-8") as fh:
            data = fh.read()
        r = data.rindex(")")
        fields = data[r + 2:].split()
        hz = float(os.sysconf("SC_CLK_TCK"))
        return (int(fields[11]) + int(fields[12])) / hz
    except Exception:  # noqa: BLE001
        return 0.0


def _face_to_payload(face) -> dict:
    return {
        "bbox": [int(round(float(v))) for v in tuple(face.bbox)],
        "det_score": float(face.det_score),
        "embedding": _np.asarray(face.embedding, dtype=_np.float32),
        "pose": tuple(float(v) for v in tuple(face.pose or (0.0, 0.0, 0.0))),
        "landmarks": (None if getattr(face, "landmarks", None) is None
                      else _np.asarray(face.landmarks, dtype=_np.float32)),
        "kps": (None if getattr(face, "kps", None) is None
                else _np.asarray(face.kps, dtype=_np.float32)),
        "emb_norm": (None if getattr(face, "emb_norm", None) is None
                     else float(face.emb_norm)),
    }


def _payload_to_face(d: dict):
    from motor.core.model import Face

    bbox = tuple(int(v) for v in d.get("bbox") or (0, 0, 0, 0))
    emb = _np.asarray(d.get("embedding"), dtype=_np.float32)
    pose = tuple(float(v) for v in (d.get("pose") or (0.0, 0.0, 0.0)))
    lm = d.get("landmarks")
    kps = d.get("kps")
    return Face(
        bbox=bbox, det_score=float(d.get("det_score", 0.0)), embedding=emb,
        pose=pose,
        landmarks=(None if lm is None else _np.asarray(lm, dtype=_np.float32)),
        kps=(None if kps is None else _np.asarray(kps, dtype=_np.float32)),
        emb_norm=(None if d.get("emb_norm") is None else float(d.get("emb_norm"))),
    )


# ---------------------------------------------------------------------------
# Proceso hijo
# ---------------------------------------------------------------------------

def _stub_analyze(img, det_size, min_score):
    """Analizador determinista para pruebas (sin modelos)."""
    from motor.core.model import Face

    h, w = int(img.shape[0]), int(img.shape[1])
    seed = int(img.reshape(-1)[::max(1, img.size // 64)].astype("uint64").sum()) \
        if img.size else 0
    out = []
    n = 1 + (seed % 2)
    for i in range(n):
        x1 = min(w - 1, int((w * 0.1) + (seed % max(1, w // 4))))
        y1 = min(h - 1, int((h * 0.1) + (i * 7) + (seed % max(1, h // 4))))
        x2 = min(w, x1 + max(4, w // 5))
        y2 = min(h, y1 + max(4, h // 5))
        emb = _np.zeros(512, dtype=_np.float32)
        emb[0] = 1.0
        emb[1] = float(seed % 1000) / 1000.0
        emb = emb / _np.linalg.norm(emb)
        out.append(Face(bbox=(x1, y1, x2, y2), det_score=0.9,
                        embedding=emb, pose=(0.0, 0.0, 0.0),
                        landmarks=None, kps=None, emb_norm=float(_np.linalg.norm(emb))))
    return out


def _stub_reembed(img, kps):
    emb = _np.ones(512, dtype=_np.float32)
    emb[2] = float(int(img.reshape(-1)[0]) % 7) / 7.0
    return emb / _np.linalg.norm(emb)


def _load_impls(cfg: dict):
    if cfg.get("stub"):
        return _stub_analyze, _stub_reembed

    def _analyze(img, det_size, min_score):
        from motor.core.model import analyze

        return analyze(img, det_size=(int(det_size), int(det_size)),
                       min_score=float(min_score))

    def _reembed(img, kps):
        from motor.core.model import reembed_face

        return reembed_face(img, kps)

    return _analyze, _reembed


def _attach_shm(state: dict, name: str):
    from multiprocessing import shared_memory

    cur = state.get("shm")
    if cur is not None and state.get("shm_name") == name:
        return cur
    if cur is not None:
        try:
            cur.close()
        except Exception:  # noqa: BLE001
            pass
    shm = shared_memory.SharedMemory(name=str(name))
    state["shm"] = shm
    state["shm_name"] = name
    return shm


def _lane_loop(conn, cfg: dict, analyze_impl, reembed_impl) -> None:
    import numpy as np

    state: dict = {"shm": None, "shm_name": None}
    try:
        while True:
            try:
                if not conn.poll(0.5):
                    continue
                msg = conn.recv()
            except (EOFError, OSError):
                break
            except Exception:  # noqa: BLE001 — pipe roto equivale a parar
                break
            if not isinstance(msg, dict):
                continue
            op = msg.get("op")
            if op == "stop":
                break
            t0 = time.perf_counter()
            c0 = time.thread_time()
            p0 = _proc_cpu_s()
            res: dict = {"id": msg.get("id"), "ok": True}
            try:
                if op == "ping":
                    res["pong"] = True
                elif op == "warmup":
                    blank = np.zeros((160, 120, 3), dtype=np.uint8)
                    for ds in msg.get("sizes") or [640]:
                        analyze_impl(blank, int(ds), 0.9)
                elif op == "analyze":
                    shm = _attach_shm(state, msg["shm"])
                    shape = tuple(int(v) for v in msg["shape"])
                    arr = np.ndarray(shape=shape, dtype=np.uint8, buffer=shm.buf)
                    faces = analyze_impl(arr, int(msg.get("det_size") or 640),
                                         float(msg.get("min_score") or 0.0))
                    res["faces"] = [_face_to_payload(f) for f in (faces or [])]
                elif op == "reembed":
                    shm = _attach_shm(state, msg["shm"])
                    shape = tuple(int(v) for v in msg["shape"])
                    arr = np.ndarray(shape=shape, dtype=np.uint8, buffer=shm.buf)
                    kps = np.asarray(msg.get("kps"), dtype=np.float32)
                    emb = reembed_impl(arr, kps)
                    res["embedding"] = (None if emb is None
                                        else np.asarray(emb, dtype=np.float32))
                else:
                    res = {"id": msg.get("id"), "ok": False,
                           "error": f"op desconocida: {op}"}
            except BaseException as exc:  # noqa: BLE001 — nunca tumba el lane
                res = {"id": msg.get("id"), "ok": False,
                       "error": f"{type(exc).__name__}: {exc}"[:400]}
            res["wall_s"] = time.perf_counter() - t0
            res["thread_s"] = time.thread_time() - c0
            res["proc_s"] = _proc_cpu_s() - p0
            try:
                conn.send(res)
            except Exception:  # noqa: BLE001
                break
    finally:
        shm = state.get("shm")
        if shm is not None:
            try:
                shm.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def child_process_entry(cfg: dict, child_conns: list) -> None:
    """Entrada del proceso hijo (nivel de módulo: importable por ``spawn``)."""
    try:
        nice = int(cfg.get("nice", -5))
        cur = os.getpriority(os.PRIO_PROCESS, 0)
        if nice != cur:
            os.setpriority(os.PRIO_PROCESS, 0, nice)
    except Exception:  # noqa: BLE001 — sin CAP_SYS_NICE sigue funcionando
        pass
    try:
        # Topes de hilos (ORT/CV/OpenMP/BLAS) antes de cargar modelos.
        from motor.core.threads import limit_threads

        limit_threads()
    except Exception:  # noqa: BLE001
        pass
    if cfg.get("stub") and cfg.get("stub_sleep"):
        _sleep = float(cfg["stub_sleep"])

        def _slow(img, det_size, min_score):
            time.sleep(_sleep)
            return _stub_analyze(img, det_size, min_score)

        analyze_impl, reembed_impl = _slow, _stub_reembed
    elif cfg.get("stub_die_on") is not None:
        _die = int(cfg["stub_die_on"])

        def _dying(img, det_size, min_score):
            if int(det_size) == _die:
                os._exit(9)
            return _stub_analyze(img, det_size, min_score)

        analyze_impl, reembed_impl = _dying, _stub_reembed
    else:
        analyze_impl, reembed_impl = _load_impls(cfg)
    # Precalentado de modelos ANTES de aceptar trabajos (default True): evita
    # que el primer trabajo tras un reinicio del hijo agote el timeout mientras
    # se cargan los modelos (bucle de reinicios observado con carga alta).
    if cfg.get("preload", True):
        try:
            from motor.core.threads import ort_threads
            import numpy as np

            blank = np.zeros((160, 120, 3), dtype=np.uint8)
            for ds in (int(cfg.get("det_low") or 640),
                       int(cfg.get("det_high") or 0)):
                if ds > 0:
                    analyze_impl(blank, ds, 0.9)
        except Exception:  # noqa: BLE001
            pass
    # Aviso de disponibilidad (el padre no envía trabajos hasta recibirlo).
    try:
        child_conns[0].send({"hello": True, "pid": os.getpid()})
    except Exception:  # noqa: BLE001
        pass
    lanes = []
    for i, conn in enumerate(child_conns):
        th = threading.Thread(target=_lane_loop,
                              args=(conn, cfg, analyze_impl, reembed_impl),
                              name=f"infer-lane-{i}", daemon=True)
        th.start()
        lanes.append(th)
    try:
        # Sin Event compartido: si el padre muere, los pipes se cierran y los
        # lanes terminan solos; con "stop" ordenado también. Un Event de
        # multiprocessing puede bloquearse en notify si un hijo muere mientras
        # espera en él.
        while any(th.is_alive() for th in lanes):
            time.sleep(0.2)
    finally:
        for conn in child_conns:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Cliente (runner)
# ---------------------------------------------------------------------------

@dataclass
class _Lane:
    proc_idx: int
    lane_idx: int
    conn: object
    busy: bool = False
    dead: bool = False
    shm: object = None
    shm_name: str = ""
    shm_cap: int = 0
    shm_gen: int = 0


class _ProcSlot:
    def __init__(self, idx: int, ctx, cfg: dict, lanes_n: int):
        self.idx = idx
        self.ctx = ctx
        self.cfg = cfg
        self.lanes_n = lanes_n
        self.proc = None
        self.lanes: list[_Lane] = []
        self.ready = False
        self.started_at = 0.0
        self.restarts = 0

    def start(self):
        child_conns = []
        parent_conns = []
        for _ in range(self.lanes_n):
            a, b = self.ctx.Pipe(duplex=True)
            parent_conns.append(a)
            child_conns.append(b)
        proc = self.ctx.Process(
            target=child_process_entry,
            args=(self.cfg, child_conns),
            name=f"rf-infer-{self.idx}", daemon=True)
        proc.start()
        # El padre no usa los extremos del hijo.
        for c in child_conns:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
        self.proc = proc
        self.ready = False
        self.started_at = time.time()
        self.lanes = []
        for j, conn in enumerate(parent_conns):
            self.lanes.append(_Lane(proc_idx=self.idx, lane_idx=j, conn=conn))

    def check_ready(self) -> bool:
        """Consume el ``hello`` del hijo y marca el proceso como disponible."""
        if self.ready:
            return True
        try:
            if not self.lanes:
                return False
            conn = self.lanes[0].conn
            if conn.poll(0):
                msg = conn.recv()
                if isinstance(msg, dict) and msg.get("hello"):
                    self.ready = True
        except Exception:  # noqa: BLE001 — pipe roto: el supervisor reinicia
            pass
        return self.ready

    def alive(self) -> bool:
        try:
            return bool(self.proc is not None and self.proc.is_alive())
        except Exception:  # noqa: BLE001
            return False

    def pid(self):
        try:
            return int(self.proc.pid) if self.proc is not None else None
        except Exception:  # noqa: BLE001
            return None

    def stop(self, timeout: float = 5.0):
        try:
            for lane in self.lanes:
                try:
                    lane.conn.send({"op": "stop"})
                except Exception:  # noqa: BLE001
                    pass
            if self.proc is not None:
                self.proc.join(timeout=timeout)
                if self.proc.is_alive():
                    self.proc.terminate()
                    self.proc.join(timeout=2.0)
                if self.proc.is_alive():
                    self.proc.kill()
                    self.proc.join(timeout=1.0)
        except Exception:  # noqa: BLE001
            pass
        for lane in self.lanes:
            try:
                lane.conn.close()
            except Exception:  # noqa: BLE001
                pass
            if lane.shm is not None:
                try:
                    lane.shm.close()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    lane.shm.unlink()
                except Exception:  # noqa: BLE001
                    pass
        self.lanes = []
        self.ready = False


class InferenceProcessClient:
    """Cliente multi-hilo del proceso de inferencia (1..N procesos)."""

    def __init__(
        self,
        *,
        processes: int | None = None,
        lanes_per_process: int | None = None,
        timeout_s: float | None = None,
        queue_timeout_s: float | None = None,
        max_pending: int | None = None,
        nice: int | None = None,
        shm_mb: int | None = None,
        stub: bool = False,
        stub_sleep: float = 0.0,
        stub_die_on: int | None = None,
        preload: bool = False,
        det_low: int = 640,
        det_high: int = 1280,
        max_restarts: int = 20,
        restart_window_s: float = 300.0,
        start: bool = True,
        clock=time.time,
    ):
        self.processes = int(processes if processes is not None else _env_int(
            "RF_INFER_PROCESSES", 1))
        self.lanes_per_process = int(
            lanes_per_process if lanes_per_process is not None else _env_int(
                "RF_INFER_LANES", 3))
        self.timeout_s = float(timeout_s if timeout_s is not None else _env_float(
            "RF_INFER_TIMEOUT_S", 8.0))
        self.queue_timeout_s = float(
            queue_timeout_s if queue_timeout_s is not None else _env_float(
                "RF_INFER_QUEUE_TIMEOUT_S", 3.0))
        self.max_pending = int(max_pending if max_pending is not None else _env_int(
            "RF_INFER_MAX_PENDING", 12))
        self.nice = int(nice if nice is not None else _env_int("RF_INFER_NICE", -5))
        self.shm_mb = int(shm_mb if shm_mb is not None else _env_int(
            "RF_INFER_SHM_MB", 24))
        self.max_restarts = int(max_restarts)
        self.restart_window_s = float(restart_window_s)
        self.clock = clock
        self._ctx = mp.get_context("spawn")
        self._cfg = {
            "nice": self.nice, "stub": bool(stub),
            "stub_sleep": float(stub_sleep), "stub_die_on": stub_die_on,
            "preload": bool(preload), "det_low": int(det_low),
            "det_high": int(det_high),
        }
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._slots: list[_ProcSlot] = []
        self._stopping = False
        self._id = 0
        self._restart_times: list[float] = []
        self._supervisor = None
        # Métricas
        self.requests = 0
        self.ok = 0
        self.errors = 0
        self.timeouts = 0
        self.queue_full = 0
        self.queue_timeouts = 0
        self.restarts = 0
        self.waiting = 0
        self._wall_sum = 0.0
        self._proc_sum = 0.0
        self._send_sum = 0.0
        self._last_error = ""
        self._last_wall_s = 0.0
        self._last_proc_s = 0.0
        if start:
            self.start()

    # -- ciclo de vida --------------------------------------------------

    def start(self) -> None:
        with self._lock:
            self._stopping = False
        for idx in range(self.processes):
            slot = _ProcSlot(idx, self._ctx, self._cfg, self.lanes_per_process)
            slot.start()
            with self._lock:
                self._slots.append(slot)
        self._supervisor = threading.Thread(
            target=self._supervise, name="infer-supervisor", daemon=True)
        self._supervisor.start()

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
            slots = list(self._slots)
            self._slots = []
            self._cond.notify_all()
        for slot in slots:
            slot.stop()
        th = self._supervisor
        if th is not None and th is not threading.current_thread():
            th.join(timeout=3.0)

    def _supervise(self) -> None:
        while True:
            with self._lock:
                if self._stopping:
                    return
                slots = list(self._slots)
            dead = [s for s in slots if not s.alive()]
            for slot in dead:
                if self._stopping:
                    return
                self._restart_slot(slot)
            ready_changed = False
            for slot in slots:
                if slot.alive() and not slot.ready:
                    if slot.check_ready():
                        ready_changed = True
            if ready_changed:
                with self._cond:
                    self._cond.notify_all()
            time.sleep(0.2)

    def _restart_slot(self, slot: _ProcSlot) -> None:
        now = self.clock()
        with self._lock:
            if self._stopping or slot not in self._slots:
                return
            self._restart_times = [t for t in self._restart_times
                                   if now - t <= self.restart_window_s]
            if len(self._restart_times) >= self.max_restarts:
                self._last_error = "demasiados reinicios del proceso hijo"
                # Marcar lanes muertos para que las peticiones fallen rápido.
                for lane in slot.lanes:
                    lane.dead = True
                self._cond.notify_all()
                return
            self._restart_times.append(now)
            self.restarts += 1
            for lane in slot.lanes:
                lane.dead = True
        pid = slot.pid()
        self._last_error = f"hijo muerto (pid {pid}); reiniciando"
        try:
            slot.stop(timeout=1.0)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(min(5.0, 0.5 * (1.0 + self.restarts % 3)))
        if self._stopping:
            return
        try:
            slot.idx = slot.idx
            slot.start()
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"reinicio fallido: {exc}"
            return
        with self._lock:
            if slot not in self._slots and not self._stopping:
                self._slots.append(slot)
            self._cond.notify_all()

    # -- memoria compartida --------------------------------------------

    def _prepare_shm(self, lane: _Lane, nbytes: int):
        from multiprocessing import shared_memory

        if lane.shm is not None and lane.shm_cap >= nbytes:
            return lane.shm_name
        old = lane.shm
        old_name = lane.shm_name
        lane.shm_gen += 1
        name = f"rf-inf-{os.getpid()}-{lane.proc_idx}-{lane.lane_idx}-{lane.shm_gen}"
        size = max(nbytes, self.shm_mb * 1024 * 1024)
        shm = shared_memory.SharedMemory(name=name, create=True, size=size)
        lane.shm = shm
        lane.shm_name = name
        lane.shm_cap = size
        if old is not None:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                old.unlink()
            except Exception:  # noqa: BLE001
                pass
        return name

    # -- petición -------------------------------------------------------

    def _request(self, op: str, img=None, payload: dict | None = None,
                 timeout_s: float | None = None,
                 queue_timeout_s: float | None = None) -> dict:
        payload = dict(payload or {})
        timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        qtimeout = (self.queue_timeout_s if queue_timeout_s is None
                    else float(queue_timeout_s))
        if img is not None:
            if _np is None:
                raise DetectorError("numpy no disponible")
            arr = _np.ascontiguousarray(img)
            if arr.dtype != _np.uint8:
                arr = arr.astype(_np.uint8, copy=False)
            nbytes = int(arr.nbytes)
            shape = list(arr.shape)
        else:
            arr = None
            nbytes = 0
            shape = []
        acquire_deadline = time.monotonic() + qtimeout
        lane = None
        with self._cond:
            self.requests += 1
            while lane is None:
                if self._stopping:
                    raise DetectorError("cliente detenido")
                for slot in self._slots:
                    if not slot.ready:
                        continue
                    for cand in slot.lanes:
                        if not cand.dead and not cand.busy and slot.alive():
                            cand.busy = True
                            lane = cand
                            break
                    if lane is not None:
                        break
                if lane is not None:
                    break
                if self.waiting >= self.max_pending:
                    self.queue_full += 1
                    self.errors += 1
                    self._last_error = "cola de inferencia llena"
                    raise DetectorError("queue_full")
                remaining = acquire_deadline - time.monotonic()
                if remaining <= 0:
                    self.queue_timeouts += 1
                    self.errors += 1
                    self._last_error = "timeout esperando lane de inferencia"
                    raise DetectorError("queue_timeout")
                self.waiting += 1
                try:
                    self._cond.wait(min(remaining, 0.1))
                finally:
                    self.waiting -= 1
        try:
            t0 = time.perf_counter()
            if arr is not None:
                name = self._prepare_shm(lane, nbytes)
                view = _np.ndarray(shape=tuple(arr.shape), dtype=arr.dtype,
                                   buffer=lane.shm.buf)
                view[:] = arr
                payload["shm"] = name
                payload["shape"] = shape
            with self._lock:
                self._id += 1
                rid = self._id
            payload["id"] = rid
            payload["op"] = op
            try:
                lane.conn.send(payload)
            except Exception as exc:  # noqa: BLE001
                self._fail_lane(lane)
                self._note_error(f"child_dead: {exc}")
                raise DetectorError(f"child_dead: {exc}") from exc
            send_s = time.perf_counter() - t0
            deadline = time.monotonic() + timeout
            while True:
                try:
                    if lane.conn.poll(0.05):
                        res = lane.conn.recv()
                        break
                except (EOFError, OSError) as exc:
                    self._fail_lane(lane)
                    self._note_error(f"child_dead: {exc}")
                    raise DetectorError(f"child_dead: {exc}") from exc
                except Exception as exc:  # noqa: BLE001
                    self._fail_lane(lane)
                    self._note_error(f"child_error: {exc}")
                    raise DetectorError(f"child_error: {exc}") from exc
                if time.monotonic() >= deadline:
                    self.timeouts += 1
                    self.errors += 1
                    self._last_error = f"timeout de trabajo ({timeout:.1f}s)"
                    # El lane queda desincronizado: se mata el proceso y el
                    # supervisor lo reinicia; el trabajo es terminal.
                    self._kill_lane_process(lane)
                    raise DetectorError("timeout")
                if self._stopping:
                    raise DetectorError("cliente detenido")
                if not lane.conn.poll(0.0):
                    # Comprobar si el proceso murió mientras esperaba.
                    try:
                        slot = self._slots[lane.proc_idx]
                        if not slot.alive():
                            self._fail_lane(lane)
                            self._note_error("child_dead")
                            raise DetectorError("child_dead")
                    except IndexError:
                        self._fail_lane(lane)
                        self._note_error("child_dead")
                        raise DetectorError("child_dead")
            if not isinstance(res, dict) or not res.get("ok"):
                err = (res or {}).get("error") if isinstance(res, dict) else res
                self.errors += 1
                self._last_error = f"error del hijo: {err}"
                raise DetectorError(f"child_error: {err}")
            wall = float(res.get("wall_s", 0.0) or 0.0)
            proc = float(res.get("proc_s", 0.0) or 0.0)
            with self._lock:
                self.ok += 1
                self._wall_sum += wall
                self._proc_sum += proc
                self._send_sum += send_s
                self._last_wall_s = wall
                self._last_proc_s = proc
            res["_wall"] = wall
            res["_proc"] = proc
            return res
        finally:
            with self._cond:
                lane.busy = False
                self._cond.notify_all()

    def _fail_lane(self, lane: _Lane) -> None:
        lane.dead = True

    def _note_error(self, msg: str) -> None:
        with self._lock:
            self.errors += 1
            self._last_error = str(msg)[:200]

    def _kill_lane_process(self, lane: _Lane) -> None:
        try:
            slot = self._slots[lane.proc_idx]
        except Exception:  # noqa: BLE001
            return
        for ln in slot.lanes:
            ln.dead = True
        try:
            if slot.proc is not None and slot.proc.is_alive():
                slot.proc.kill()
        except Exception:  # noqa: BLE001
            pass
        with self._cond:
            self._cond.notify_all()

    # -- API de alto nivel ---------------------------------------------

    def analyze(self, img, det_size: int = 640, min_score: float = 0.5,
                timeout_s: float | None = None):
        res = self._request(
            "analyze", img=img,
            payload={"det_size": int(det_size), "min_score": float(min_score)},
            timeout_s=timeout_s)
        return [_payload_to_face(d) for d in (res.get("faces") or [])]

    def reembed(self, img, kps, timeout_s: float | None = None):
        payload = {"kps": _np.asarray(kps, dtype=_np.float32).tolist()
                   if _np is not None else list(kps)}
        res = self._request("reembed", img=img, payload=payload,
                            timeout_s=timeout_s)
        emb = res.get("embedding")
        return None if emb is None else _np.asarray(emb, dtype=_np.float32)

    def warmup(self, sizes=None, timeout_s: float | None = None) -> bool:
        sizes = list(sizes or [640])
        t = timeout_s if timeout_s is not None else 300.0
        try:
            self._request("warmup", payload={"sizes": [int(s) for s in sizes]},
                          timeout_s=t, queue_timeout_s=t)
            return True
        except DetectorError:
            return False

    def ping(self, timeout_s: float = 2.0) -> bool:
        try:
            self._request("ping", timeout_s=timeout_s)
            return True
        except DetectorError:
            return False

    # -- métricas -------------------------------------------------------

    def snapshot(self) -> dict:
        with self._lock:
            slots = []
            for slot in self._slots:
                pid = slot.pid()
                rss_mb = None
                nthreads = None
                if pid:
                    try:
                        with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
                            for line in fh:
                                if line.startswith("VmRSS:"):
                                    rss_mb = round(int(line.split()[1]) / 1024.0, 1)
                                    break
                        nthreads = len(os.listdir(f"/proc/{pid}/task"))
                    except Exception:  # noqa: BLE001
                        pass
                slots.append({
                    "idx": slot.idx, "pid": pid, "alive": slot.alive(),
                    "rss_mb": rss_mb, "threads": nthreads,
                    "restarts": slot.restarts,
                    "lanes_busy": sum(1 for ln in slot.lanes
                                      if ln.busy and not ln.dead),
                    "uptime_s": round(max(0.0, time.time() - slot.started_at), 1),
                })
            ok = max(1, self.ok)
            return {
                "enabled": True,
                "processes": self.processes,
                "lanes_per_process": self.lanes_per_process,
                "nice": self.nice,
                "timeout_s": self.timeout_s,
                "queue_timeout_s": self.queue_timeout_s,
                "max_pending": self.max_pending,
                "requests": self.requests,
                "ok": self.ok,
                "errors": self.errors,
                "timeouts": self.timeouts,
                "queue_full": self.queue_full,
                "queue_timeouts": self.queue_timeouts,
                "restarts": self.restarts,
                "waiting": self.waiting,
                "last_error": self._last_error,
                "last_wall_s": round(self._last_wall_s, 3),
                "last_proc_cpu_s": round(self._last_proc_s, 3),
                "avg_job_wall_s": round(self._wall_sum / ok, 4),
                "avg_job_proc_s": round(self._proc_sum / ok, 4),
                "avg_send_s": round(self._send_sum / ok, 4),
                "children": slots,
            }
