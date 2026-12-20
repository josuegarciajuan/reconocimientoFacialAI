#!/usr/bin/env python3
"""Presupuesto global de recursos entre motores (V3/F2 + F14A).

Ambos motores (oficina y viavalentia) comparten una visión del presupuesto
global para no creer cada uno que dispone de toda la capacidad libre. La
coordinación es local, atómica (``flock`` sobre un fichero de bloqueo) y con:

- **propietario** (``owner_id``, p. ej. ``rf:1:12345``) y ``pid`` del proceso;
- **caducidad (TTL)** de cada reserva: si un motor muere sin liberar, la
  reserva caduca y se recupera automáticamente;
- **recuperación de procesos terminados**: si el ``pid`` ya no existe, su
  presupuesto se libera en la siguiente operación.

Categorías y límites por defecto (configurables por entorno, ``os.environ`` >
``.env`` > default):

| Categoría | Default | Variable |
|---|---:|---|
| búfer comprimido global | 512 MB (ampliable a 2 GB) | ``RF_RESOURCE_BUFFER_MB`` |
| fotogramas decodificados temporales | 2 GB | ``RF_RESOURCE_DECODED_MB`` |
| candidatas faciales temporales | 512 MB | ``RF_RESOURCE_CANDIDATES_MB`` |
| cola diferida temporal en disco | 5 GB | ``RF_RESOURCE_DEFERRED_GB`` |
| reserva mínima de disco | 30 GB | ``RF_DISK_RESERVE_GB`` |

Uso::

    pres = PresupuestoGlobal("/tmp/rf_budget.json")
    r = pres.reservar("rf:1:123", "buffer", 4 * 1024 * 1024, pid=os.getpid())
    if r["ok"]:
        ...
        pres.liberar("rf:1:123", "buffer", 4 * 1024 * 1024)
"""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time

VERSION = 1
MB = 1024 * 1024
GB = 1024 * 1024 * 1024

#: Tiempo máximo de espera para adquirir el ``flock`` compartido (V4.1/R02).
#: Antes el ``flock`` era bloqueante sin límite: si otro motor lo retenía (o se
#: auto-bloqueaba) TODOS los hilos —incluido el bucle principal y el de estado—
#: quedaban colgados, el estado se volvía obsoleto y el watchdog reiniciaba en
#: bucle. Ahora la adquisición es acotada y, si vence, se devuelve una respuesta
#: conservadora (no se reserva / no se libera) en lugar de bloquear.
DEFAULT_LOCK_TIMEOUT_S = 2.0


class LockTimeout(Exception):
    """No se pudo adquirir el ``flock`` del presupuesto dentro del tiempo máximo."""

DEFAULT_BUFFER_MB = 512
MAX_BUFFER_MB = 2048
DEFAULT_DECODED_MB = 2048
DEFAULT_CANDIDATES_MB = 512
DEFAULT_DEFERRED_GB = 5.0
DEFAULT_DISK_RESERVE_GB = 30.0
DEFAULT_TTL_S = 15.0

CATEGORIAS = ("buffer", "decoded", "candidates", "deferred")


def _cfg(nombre: str, defecto: float, tipo=float):
    """``os.environ`` > ``.env`` > default (coherente con systemd)."""
    raw = os.environ.get(nombre)
    if raw is not None and str(raw).strip() != "":
        try:
            return tipo(float(raw))
        except (TypeError, ValueError):
            pass
    try:
        from motor.core.env import load_env

        valor = load_env(None).get(nombre)
        if valor is not None and str(valor).strip() != "":
            return tipo(float(valor))
    except Exception:  # noqa: BLE001
        pass
    return tipo(defecto)


def _cfg_bool(nombre: str, defecto: bool = False) -> bool:
    raw = os.environ.get(nombre)
    if raw is None:
        try:
            from motor.core.env import load_env

            raw = load_env(None).get(nombre)
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None:
        return bool(defecto)
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def limites_desde_entorno() -> dict[str, int]:
    """Límites en bytes de las categorías de memoria (búfer/candidatas/etc.)."""
    buf_mb = int(_cfg("RF_RESOURCE_BUFFER_MB", DEFAULT_BUFFER_MB))
    buf_mb = max(1, min(MAX_BUFFER_MB, buf_mb))
    return {
        "buffer": buf_mb * MB,
        "decoded": max(1, int(_cfg("RF_RESOURCE_DECODED_MB",
                                   DEFAULT_DECODED_MB))) * MB,
        "candidates": max(1, int(_cfg("RF_RESOURCE_CANDIDATES_MB",
                                      DEFAULT_CANDIDATES_MB))) * MB,
        "deferred": int(max(0.0, _cfg("RF_RESOURCE_DEFERRED_GB",
                                      DEFAULT_DEFERRED_GB)) * GB),
    }


def reserva_disco_gb() -> float:
    return max(0.0, _cfg("RF_DISK_RESERVE_GB", DEFAULT_DISK_RESERVE_GB))


def _leer_json(path: str, defecto: dict) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else dict(defecto)
    except (OSError, json.JSONDecodeError):
        return dict(defecto)


def _escribir_json_atomico(path: str, data: dict) -> None:
    directorio = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directorio, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directorio, prefix=".tmp_budget_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, sort_keys=True)
            # V4/S09: sin fsync dentro del flock. Con 42 taps sincronizando el
            # presupuesto compartido, fsync por operación bloqueaba el lock y
            # frenaba la captura; el fichero es estado reconstruible y se
            # reemplaza atómicamente.
            fh.flush()
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def pid_vivo(pid: int | None) -> bool:
    """¿Existe el proceso? Tolerante (permiso ⇒ vivo)."""
    if pid is None:
        return True
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return True
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class PresupuestoGlobal:
    """Estado compartido de presupuesto en un fichero JSON con ``flock``."""

    def __init__(self, ruta: str, *, limites: dict[str, int] | None = None,
                 ttl_s: float = DEFAULT_TTL_S, reloj=time.time,
                 comprobador_pid=pid_vivo) -> None:
        self.ruta = os.path.abspath(ruta)
        self.limites = dict(limites) if limites is not None else \
            limites_desde_entorno()
        for cat in CATEGORIAS:
            self.limites.setdefault(cat, 0)
        self.ttl_s = max(0.15, float(ttl_s or DEFAULT_TTL_S))
        self.reloj = reloj
        self.pid_vivo = comprobador_pid
        self._lock_path = self.ruta + ".lock"
        # V4.1/R02: espera acotada para el flock (configurable por entorno).
        self.lock_timeout_s = max(
            0.0, float(_cfg("RF_BUDGET_LOCK_TIMEOUT_S", DEFAULT_LOCK_TIMEOUT_S)))

    # -- bloqueo atómico -------------------------------------------------
    @staticmethod
    def _adquirir(lf, timeout_s: float) -> bool:
        """``flock`` exclusivo con espera acotada (devuelve False si vence)."""
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            pass
        except OSError:
            return False
        limite = time.monotonic() + max(0.0, float(timeout_s))
        while time.monotonic() < limite:
            time.sleep(0.005)
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                continue
            except OSError:
                return False
        return False

    def _con_bloqueo(self, fn, *, timeout_s: float | None = None):
        directorio = os.path.dirname(self.ruta) or "."
        os.makedirs(directorio, exist_ok=True)
        tope = self.lock_timeout_s if timeout_s is None else max(0.0, float(timeout_s))
        with open(self._lock_path, "a+", encoding="utf-8") as lf:
            if not self._adquirir(lf, tope):
                raise LockTimeout("presupuesto global ocupado")
            try:
                estado = _leer_json(self.ruta, {"version": VERSION,
                                                "owners": {}})
                estado.setdefault("owners", {})
                self._purgar(estado)
                res = fn(estado)
                _escribir_json_atomico(self.ruta, estado)
                return res
            finally:
                try:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass

    def limite_efectivo(self, categoria: str,
                        solicitado: int | None = None) -> int:
        """Límite efectivo de una categoría (``min(global, solicitado)``).

        F14B: las features que ya tienen presupuesto local (F4 búfer, F5
        referencias decodificadas) lo acotan al techo global compartido F2.
        """
        try:
            global_ = int(self.limites.get(categoria, 0) or 0)
        except (TypeError, ValueError):
            global_ = 0
        try:
            local = int(solicitado or 0)
        except (TypeError, ValueError):
            local = 0
        if global_ > 0 and local > 0:
            return min(global_, local)
        return global_ or max(0, local)

    # -- depuración de reservas caducadas / procesos muertos -------------
    def _purgar(self, estado: dict) -> dict:
        ahora = float(self.reloj())
        owners = estado.get("owners") or {}
        muertos: list[str] = []
        liberado = 0
        for owner, rec in list(owners.items()):
            if not isinstance(rec, dict):
                muertos.append(owner)
                continue
            expira = rec.get("expires_at")
            if expira is not None and float(expira) <= ahora:
                muertos.append(owner)
                liberado += sum(int(v or 0) for v in
                                (rec.get("reservas") or {}).values())
                continue
            pid = rec.get("pid")
            if pid is not None and not self.pid_vivo(pid):
                muertos.append(owner)
                liberado += sum(int(v or 0) for v in
                                (rec.get("reservas") or {}).values())
        for owner in muertos:
            owners.pop(owner, None)
        estado["owners"] = owners
        rec_global = estado.get("stats") if isinstance(estado.get("stats"),
                                                       dict) else {}
        if muertos:
            rec_global["recuperados"] = int(
                rec_global.get("recuperados", 0)) + len(muertos)
            rec_global["bytes_recuperados"] = int(
                rec_global.get("bytes_recuperados", 0)) + liberado
        estado["stats"] = rec_global
        estado["version"] = VERSION
        return {"owners_liberados": muertos, "bytes_liberados": liberado}

    @staticmethod
    def _usado(estado: dict) -> dict[str, int]:
        usado = {cat: 0 for cat in CATEGORIAS}
        for rec in (estado.get("owners") or {}).values():
            for cat, valor in (rec.get("reservas") or {}).items():
                if cat in usado:
                    usado[cat] += int(valor or 0)
        return usado

    # -- API pública -----------------------------------------------------
    def _owner(self, estado: dict, owner_id: str, pid, ttl_s, prioridad,
               crear: bool = False) -> dict | None:
        owner_id = str(owner_id)
        owners = estado.setdefault("owners", {})
        rec = owners.get(owner_id)
        ahora = float(self.reloj())
        pid_eff = pid if pid is not None else _pid_de_owner(owner_id)
        if rec is None:
            if not crear:
                return None
            rec = {"pid": pid_eff, "created_at": ahora,
                   "updated_at": ahora, "expires_at": ahora + self._ttl(ttl_s),
                   "prioridad": prioridad, "reservas": {}}
            owners[owner_id] = rec
        else:
            if pid_eff is not None:
                rec["pid"] = pid_eff
            rec["expires_at"] = ahora + self._ttl(ttl_s)
            rec["updated_at"] = ahora
            if prioridad is not None:
                rec["prioridad"] = prioridad
        return rec

    def _ttl(self, ttl_s) -> float:
        try:
            v = float(ttl_s) if ttl_s is not None else self.ttl_s
        except (TypeError, ValueError):
            v = self.ttl_s
        return max(0.05, v)

    def reservar(self, owner_id: str, categoria: str, cantidad: int, *,
                 pid: int | None = None, ttl_s: float | None = None,
                 prioridad: int | None = None) -> dict:
        """Añade una reserva de ``cantidad`` bytes si cabe en el presupuesto global.

        Devuelve ``{ok, concedido, usado, limite, disponible, categoria}``.
        Nunca reserva de más: si no cabe, no cambia el estado.
        """
        cantidad = max(0, int(cantidad or 0))
        if categoria not in CATEGORIAS:
            return {"ok": False, "concedido": 0, "motivo": "categoria_invalida",
                    "usado": 0, "limite": 0, "disponible": 0,
                    "categoria": categoria}

        def _op(estado):
            usado = self._usado(estado)
            limite = int(self.limites.get(categoria, 0))
            if usado[categoria] + cantidad > limite:
                return {"ok": False, "concedido": 0,
                        "motivo": "presupuesto_agotado",
                        "usado": usado[categoria], "limite": limite,
                        "disponible": max(0, limite - usado[categoria]),
                        "categoria": categoria}
            rec = self._owner(estado, owner_id, pid, ttl_s, prioridad,
                              crear=True)
            reservas = rec.setdefault("reservas", {})
            reservas[categoria] = int(reservas.get(categoria, 0)) + cantidad
            usado[categoria] += cantidad
            return {"ok": True, "concedido": cantidad, "usado": usado[categoria],
                    "limite": limite,
                    "disponible": max(0, limite - usado[categoria]),
                    "categoria": categoria,
                    "expires_at": rec["expires_at"]}

        try:
            return self._con_bloqueo(_op)
        except LockTimeout:
            return {"ok": False, "concedido": 0, "motivo": "lock_timeout",
                    "usado": 0,
                    "limite": int(self.limites.get(categoria, 0) or 0),
                    "disponible": 0, "categoria": categoria}

    def fijar(self, owner_id: str, categoria: str, cantidad: int, *,
              pid: int | None = None, ttl_s: float | None = None,
              prioridad: int | None = None) -> dict:
        """Fija la reserva del propietario en ``cantidad`` (0 libera)."""
        cantidad = max(0, int(cantidad or 0))
        if categoria not in CATEGORIAS:
            return {"ok": False, "concedido": 0, "motivo": "categoria_invalida",
                    "categoria": categoria}

        def _op(estado):
            usado = self._usado(estado)
            owners = estado.setdefault("owners", {})
            previo = int(((owners.get(str(owner_id)) or {})
                          .get("reservas") or {}).get(categoria, 0))
            delta = cantidad - previo
            limite = int(self.limites.get(categoria, 0))
            if delta > 0 and usado[categoria] + delta > limite:
                return {"ok": False, "concedido": previo,
                        "motivo": "presupuesto_agotado",
                        "usado": usado[categoria], "limite": limite,
                        "disponible": max(0, limite - usado[categoria]),
                        "categoria": categoria}
            if cantidad == 0:
                if str(owner_id) in owners:
                    reservas = owners[str(owner_id)].setdefault("reservas", {})
                    reservas.pop(categoria, None)
                    if not reservas:
                        owners.pop(str(owner_id), None)
                usado[categoria] = max(0, usado[categoria] - previo)
                return {"ok": True, "concedido": 0, "usado": usado[categoria],
                        "limite": limite,
                        "disponible": max(0, limite - usado[categoria]),
                        "categoria": categoria}
            rec = self._owner(estado, owner_id, pid, ttl_s, prioridad,
                              crear=True)
            rec.setdefault("reservas", {})[categoria] = cantidad
            usado[categoria] = max(0, usado[categoria] + delta)
            return {"ok": True, "concedido": cantidad,
                    "usado": usado[categoria], "limite": limite,
                    "disponible": max(0, limite - usado[categoria]),
                    "categoria": categoria, "expires_at": rec["expires_at"]}

        try:
            return self._con_bloqueo(_op)
        except LockTimeout:
            return {"ok": False, "concedido": 0, "motivo": "lock_timeout",
                    "usado": 0,
                    "limite": int(self.limites.get(categoria, 0) or 0),
                    "disponible": 0, "categoria": categoria}

    def liberar(self, owner_id: str, categoria: str | None = None,
                cantidad: int | None = None) -> dict:
        """Libera total o parcialmente las reservas de un propietario."""

        def _op(estado):
            owners = estado.setdefault("owners", {})
            rec = owners.get(str(owner_id))
            if rec is None:
                return {"liberado": 0, "owner": str(owner_id)}
            reservas = rec.get("reservas") or {}
            liberado = 0
            if categoria is None:
                liberado = sum(int(v or 0) for v in reservas.values())
                owners.pop(str(owner_id), None)
            else:
                previo = int(reservas.get(categoria, 0))
                if cantidad is None or int(cantidad) >= previo:
                    quitar = previo
                    reservas.pop(categoria, None)
                else:
                    quitar = max(0, int(cantidad))
                    reservas[categoria] = previo - quitar
                liberado = quitar
                if not reservas:
                    owners.pop(str(owner_id), None)
            usado = self._usado(estado)
            return {"liberado": liberado, "owner": str(owner_id),
                    "categoria": categoria, "usado": usado}

        try:
            return self._con_bloqueo(_op)
        except LockTimeout:
            return {"liberado": 0, "owner": str(owner_id),
                    "categoria": categoria, "motivo": "lock_timeout"}

    def renovar(self, owner_id: str, *, pid: int | None = None,
                ttl_s: float | None = None) -> dict:
        """Amplía el TTL de un propietario (latido)."""

        def _op(estado):
            rec = self._owner(estado, owner_id, pid, ttl_s, None)
            if rec is None:
                # Reaparición tras caducidad: se registra vacío para seguir vivo.
                rec = self._owner(estado, owner_id, pid, ttl_s, None,
                                  crear=True)
            return {"ok": True, "owner": str(owner_id),
                    "expires_at": rec["expires_at"]}

        try:
            return self._con_bloqueo(_op)
        except LockTimeout:
            return {"ok": False, "owner": str(owner_id),
                    "motivo": "lock_timeout"}

    def renovar_proceso(self, *, pid: int | None = None,
                        prefijo=None, ttl_s: float | None = None) -> dict:
        """Renueva el TTL de todas las reservas de un proceso vivo.

        V4/S07: el presupuesto global es un fichero compartido por ``flock``
        entre los procesos del mismo servidor. Sin este latido, una reserva
        viva caducaría a los ``ttl_s`` (15 s) y otro motor la consideraría
        libre, sobrecomprometiendo la memoria. Se renueva por ``pid`` y/o por
        prefijo de ``owner_id`` (``broker:``, ``storage:``, ...).
        """
        pid_i = None if pid is None else int(pid)
        prefijos = ()
        if prefijo is not None:
            prefijos = ((prefijo,) if isinstance(prefijo, str)
                        else tuple(str(p) for p in prefijo))

        def _op(estado):
            ahora = float(self.reloj())
            n = 0
            for owner, rec in list((estado.get("owners") or {}).items()):
                if not isinstance(rec, dict):
                    continue
                pid_rec = rec.get("pid")
                if pid_rec is None and pid_i is not None:
                    pid_rec = _pid_de_owner(owner)
                    if pid_rec == pid_i:
                        rec["pid"] = pid_rec
                match = (pid_i is not None and pid_rec == pid_i)
                if not match and prefijos:
                    match = str(owner).startswith(prefijos)
                if not match:
                    continue
                rec["expires_at"] = ahora + self._ttl(ttl_s)
                rec["updated_at"] = ahora
                n += 1
            if n:
                st = (estado.get("stats")
                      if isinstance(estado.get("stats"), dict) else {})
                st["renovaciones"] = int(st.get("renovaciones", 0)) + n
                estado["stats"] = st
            return {"ok": True, "renovados": n}

        try:
            return self._con_bloqueo(_op)
        except LockTimeout:
            return {"ok": False, "renovados": 0, "motivo": "lock_timeout"}

    def recuperar(self) -> dict:
        """Fuerza la recuperación de reservas caducadas o de procesos muertos."""
        # `_con_bloqueo` ya purga; devolvemos el resultado de esa purga con
        # adquisición acotada del flock.
        directorio = os.path.dirname(self.ruta) or "."
        os.makedirs(directorio, exist_ok=True)
        with open(self._lock_path, "a+", encoding="utf-8") as lf:
            if not self._adquirir(lf, self.lock_timeout_s):
                return {"owners_liberados": [], "bytes_liberados": 0,
                        "motivo": "lock_timeout"}
            try:
                estado = _leer_json(self.ruta, {"version": VERSION,
                                                "owners": {}})
                estado.setdefault("owners", {})
                res = self._purgar(estado)
                _escribir_json_atomico(self.ruta, estado)
                return res
            finally:
                try:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass

    def snapshot(self) -> dict:
        """Estado actual: límites, usado, disponible y propietarios."""
        def _op(estado):
            usado = self._usado(estado)
            return {
                "ok": True,
                "limites": {k: int(v) for k, v in self.limites.items()},
                "usado": usado,
                "disponible": {cat: max(0, int(self.limites.get(cat, 0))
                                        - usado.get(cat, 0))
                               for cat in CATEGORIAS},
                "propietarios": {
                    owner: {"pid": rec.get("pid"),
                            "prioridad": rec.get("prioridad"),
                            "expires_at": rec.get("expires_at"),
                            "reservas": dict(rec.get("reservas") or {})}
                    for owner, rec in (estado.get("owners") or {}).items()
                },
                "stats": dict(estado.get("stats") or {}),
            }

        try:
            return self._con_bloqueo(_op)
        except LockTimeout:
            return {
                "ok": False, "motivo": "lock_timeout",
                "limites": {k: int(v) for k, v in self.limites.items()},
                "usado": {c: 0 for c in CATEGORIAS},
                "disponible": {c: int(self.limites.get(c, 0))
                               for c in CATEGORIAS},
                "propietarios": {}, "stats": {},
            }


#: Alias en español usado por el governor/runner.
PresupuestoRecursos = PresupuestoGlobal


def owner_id(local_id, pid: int | None = None) -> str:
    """Identificador estable de propietario ``rf:<local>:<pid>``."""
    return f"rf:{local_id}:{int(pid if pid is not None else os.getpid())}"


def _pid_de_owner(owner: str) -> int | None:
    """Extrae el PID final de un owner ``prefijo:...:<pid>`` si existe.

    Permite recuperar reservas de procesos muertos aunque el llamador no
    pasara ``pid`` explícito (el broker antiguo no lo hacía).
    """
    partes = str(owner or "").rsplit(":", 1)
    if len(partes) != 2:
        return None
    try:
        pid = int(partes[1])
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None
