#!/usr/bin/env python3
"""Protección de almacenamiento y memoria (V3/F14A).

Evita que el aumento de capturas agote disco o memoria. Principios:

- Presupuestos iniciales configurables (``RF_RESOURCE_*`` / ``RF_DISK_RESERVE_GB``):
  búfer comprimido global 512 MB (ampliable a 2 GB), fotogramas decodificados
  temporales 2 GB, candidatas faciales temporales 512 MB, cola diferida
  temporal en disco 5 GB, reserva mínima de disco 30 GB.
- Política de liberación por orden estricto:
  1 derivados temporales regenerables → 2 fotogramas redundantes →
  3 candidatas alternativas de eventos cerrados → 4 material de trabajos
  diferidos caducados → 5 cachés reconstruibles.
  **Las evidencias definitivas nunca se borran por esta política** (siguen la
  retención del proyecto).
- Protecciones: no escribir ante cola diferida bloqueada; no eliminación masiva
  de fotografías; nunca usar swap como almacenamiento; liberar referencias de
  imágenes al cerrar pistas; controlar memoria por proceso y global; limitar y
  rotar trazas de diagnóstico.

```python
sp = StorageProtection(".")
r = sp.puede_escribir(120 * 1024 * 1024, categoria="candidates")
if r["ok"]:
    ...
lib = sp.liberar(temporales, objetivo_bytes=200 * 1024 * 1024,
                 borrar_fn=lambda it: os.unlink(it["ruta"]))
```
"""
from __future__ import annotations

import collections
import dataclasses
import os
import shutil
import time

from motor.core.resource_budget import (CATEGORIAS as _RB_CATEGORIAS,
                                        _cfg as _cfg_num, _cfg_bool,
                                        MB, GB, reserva_disco_gb)

_CAT_FIELD = {
    "buffer": "buffer_bytes",
    "decoded": "decoded_bytes",
    "candidates": "candidates_bytes",
    "deferred": "deferred_bytes",
}

#: Orden estricto de liberación (1 = primero). Solo categorías temporales.
POLITICA_LIBERACION = (
    {"orden": 1, "clave": "derivados_temporales",
     "descripcion": "Derivados temporales regenerables"},
    {"orden": 2, "clave": "fotogramas_redundantes",
     "descripcion": "Fotogramas redundantes"},
    {"orden": 3, "clave": "candidatas_alternativas_cerradas",
     "descripcion": "Candidatas alternativas de eventos cerrados"},
    {"orden": 4, "clave": "trabajos_diferidos_caducados",
     "descripcion": "Material de trabajos diferidos caducados"},
    {"orden": 5, "clave": "caches_reconstruibles",
     "descripcion": "Cachés reconstruibles"},
)

#: Alias de tipo/categoría → orden de liberación.
_ALIAS_LIBERACION = {
    "derivado_temporal": 1, "derivados_temporales": 1, "regenerable": 1,
    "temporal_regenerable": 1,
    "fotograma_redundante": 2, "fotogramas_redundantes": 2,
    "frame_redundante": 2,
    "candidata_alternativa": 3, "candidata_alternativa_cerrada": 3,
    "candidatas_alternativas": 3, "candidata_cerrada": 3,
    "trabajo_diferido_caducado": 4, "trabajos_diferidos_caducados": 4,
    "diferido_caducado": 4,
    "cache_reconstruible": 5, "cache": 5, "caches_reconstruibles": 5,
}

#: Evidencias definitivas (nunca se eliminan por esta política).
_TOKENS_DEFINITIVOS = {
    "evidencia", "evidencia_definitiva", "definitiva", "foto", "fotografia",
    "fotografía", "clip", "avistamiento", "estancia", "cruce",
}

#: Categorías de presupuesto de memoria/escritura válidas.
_CATEGORIA_PRESUPUESTO = {
    "buffer": "buffer_mb",
    "decoded": "decoded_mb",
    "candidates": "candidates_mb",
    "deferred": "deferred_gb",
}


def _cfg_bool_storage(nombre: str, defecto: bool = False) -> bool:
    return _cfg_bool(nombre, defecto)


def protection_enabled() -> bool:
    """Flag de activación (`RF_STORAGE_PROTECTION`, off por defecto)."""
    return _cfg_bool_storage("RF_STORAGE_PROTECTION", False)


def presupuestos_desde_entorno() -> dict:
    """Presupuestos y umbrales de almacenamiento/memoria (valores y bytes)."""
    buf_mb = max(1, min(2048, int(_cfg_num("RF_RESOURCE_BUFFER_MB", 512))))
    dec_mb = max(1, int(_cfg_num("RF_RESOURCE_DECODED_MB", 2048)))
    cand_mb = max(1, int(_cfg_num("RF_RESOURCE_CANDIDATES_MB", 512)))
    def_gb = max(0.0, _cfg_num("RF_RESOURCE_DEFERRED_GB", 5.0))
    reserva_gb = reserva_disco_gb()
    return {
        "buffer_mb": buf_mb,
        "decoded_mb": dec_mb,
        "candidates_mb": cand_mb,
        "deferred_gb": def_gb,
        "buffer_bytes": buf_mb * MB,
        "decoded_bytes": dec_mb * MB,
        "candidates_bytes": cand_mb * MB,
        "deferred_bytes": int(def_gb * GB),
        "disk_reserve_gb": reserva_gb,
        "disk_reserve_bytes": int(reserva_gb * GB),
        "mem_alto_gb": _cfg_num("RF_RESOURCE_MEM_ALTO_GB", 8.0),
        "mem_critico_gb": _cfg_num("RF_RESOURCE_MEM_CRITICO_GB", 4.0),
        "queue_stall_s": _cfg_num("RF_RESOURCE_QUEUE_STALL_S", 60.0),
        "max_items_liberacion": int(_cfg_num("RF_STORAGE_MAX_ITEMS_LIBERACION",
                                             500)),
        "diag_max_bytes": int(_cfg_num("RF_DIAG_MAX_BYTES", 1024 * 1024)),
        "diag_max_archivos": int(_cfg_num("RF_DIAG_MAX_ARCHIVOS", 3)),
    }


def presupuestos_efectivos(presupuesto=None) -> dict:
    """Presupuestos vigentes (entorno/local) acotados por el global F2.

    Si se pasa un ``PresupuestoGlobal`` (o compatible con ``.limites``), el
    límite efectivo de cada categoría es ``min(local, global)`` para que F4/F11
    nunca escriban por encima del techo compartido.
    """
    p = presupuestos_desde_entorno()
    gl = getattr(presupuesto, "limites", None) if presupuesto is not None else None
    if isinstance(gl, dict):
        for cat, field in _CAT_FIELD.items():
            try:
                lim = int(gl.get(cat, 0) or 0)
            except (TypeError, ValueError):
                lim = 0
            if lim > 0:
                p[f"{cat}_global_bytes"] = lim
                local = int(p.get(field, 0) or 0)
                p[field] = min(local, lim) if local > 0 else lim
    return p


def controlar_memoria_procesos(procesos: dict, *,
                               proc_root: str = "/proc") -> dict:
    """Control de memoria por proceso: ``{pid/nombre: limite_kb}`` → estado."""
    out = {}
    ok_all = True
    for nombre, limite_kb in (procesos or {}).items():
        try:
            pid = int(nombre)
        except (TypeError, ValueError):
            pid = None
        r = comprobar_memoria_proceso(pid, int(limite_kb or 0),
                                      proc_root=proc_root)
        r["nombre"] = str(nombre)
        ok_all = ok_all and bool(r.get("ok"))
        out[str(nombre)] = r
    return {"ok": ok_all, "procesos": out}


def _leer_meminfo(proc_root: str = "/proc", lector=None) -> dict:
    path = os.path.join(proc_root, "meminfo")
    try:
        if lector is not None:
            txt = lector(path)
        else:
            with open(path, encoding="utf-8") as fh:
                txt = fh.read()
    except (OSError, TypeError):
        return {}
    out: dict[str, int] = {}
    for linea in (txt or "").splitlines():
        partes = linea.split()
        if len(partes) >= 2 and partes[0].endswith(":"):
            try:
                out[partes[0][:-1]] = int(partes[1])
            except ValueError:
                continue
    return out


def memoria_global(proc_root: str = "/proc", lector=None) -> dict:
    """Memoria disponible/total y swap desde ``/proc/meminfo`` (sin swap como almacén)."""
    info = _leer_meminfo(proc_root, lector)
    total_kb = int(info.get("MemTotal", 0))
    disp_kb = int(info.get("MemAvailable", info.get("MemFree", 0)))
    swap_total_kb = int(info.get("SwapTotal", 0))
    swap_free_kb = int(info.get("SwapFree", 0))
    return {
        "disponible_gb": round(disp_kb / (1024 * 1024), 3),
        "total_gb": round(total_kb / (1024 * 1024), 3),
        "swap_total_gb": round(swap_total_kb / (1024 * 1024), 3),
        "swap_usado_gb": round(max(0, swap_total_kb - swap_free_kb)
                               / (1024 * 1024), 3),
        # Regla: nunca usar swap como almacenamiento normal.
        "swap_permitido_como_almacen": False,
    }


def memoria_proceso_kb(pid: int | None = None, proc_root: str = "/proc") -> int | None:
    """RSS del proceso en kB (``None`` si no se puede leer)."""
    pid = os.getpid() if pid is None else int(pid)
    try:
        with open(os.path.join(proc_root, str(pid), "status"),
                  encoding="utf-8") as fh:
            for linea in fh:
                if linea.startswith("VmRSS:"):
                    try:
                        return int(linea.split()[1])
                    except (IndexError, ValueError):
                        break
    except OSError:
        pass
    try:
        with open(os.path.join(proc_root, str(pid), "statm"),
                  encoding="utf-8") as fh:
            paginas = int(fh.read().split()[1])
        return paginas * (os.sysconf("SC_PAGE_SIZE") // 1024)
    except (OSError, IndexError, ValueError):
        return None


def comprobar_memoria_proceso(pid: int | None, limite_kb: int, *,
                              proc_root: str = "/proc") -> dict:
    rss = memoria_proceso_kb(pid, proc_root)
    ok = rss is not None and rss <= int(limite_kb)
    return {"ok": ok, "rss_kb": rss, "limite_kb": int(limite_kb)}


def es_evidencia_definitiva(item) -> bool:
    """¿El elemento es evidencia definitiva (no borrar por presión temporal)?"""
    if item is None:
        return True
    get = item.get if isinstance(item, dict) else (lambda k, d=None: getattr(item, k, d))
    for clave in ("evidencia_definitiva", "definitiva",
                  "retencion_definitiva"):
        if get(clave, False) is True:
            return True
    retencion = str(get("retencion", "") or "").strip().lower()
    if retencion in ("definitiva", "permanente", "evidencia"):
        return True
    tipo = str(get("tipo", get("categoria", get("kind", ""))) or "").strip().lower()
    if tipo in _TOKENS_DEFINITIVOS:
        return True
    return False


def categoria_liberacion(item) -> int | None:
    """Orden 1..5 de liberación, o ``None`` si no es temporal conocido."""
    get = item.get if isinstance(item, dict) else (lambda k, d=None: getattr(item, k, d))
    for clave in ("categoria", "tipo", "kind", "clase"):
        valor = str(get(clave, "") or "").strip().lower()
        if valor in _ALIAS_LIBERACION:
            return _ALIAS_LIBERACION[valor]
    return None


@dataclasses.dataclass
class PlanLiberacion:
    liberar: list
    protegidos: list
    no_elegibles: list
    bytes_liberables: int
    bytes_objetivo: int

    def to_dict(self) -> dict:
        return {
            "liberar": [self._id(x) for x in self.liberar],
            "protegidos": [self._id(x) for x in self.protegidos],
            "no_elegibles": [self._id(x) for x in self.no_elegibles],
            "bytes_liberables": self.bytes_liberables,
            "bytes_objetivo": self.bytes_objetivo,
        }

    @staticmethod
    def _id(item):
        if isinstance(item, dict):
            return {"id": item.get("id"), "categoria": item.get("categoria")
                    or item.get("tipo"), "bytes": item.get("bytes")}
        return getattr(item, "id", str(item))


def planificar_liberacion(items, *, objetivo_bytes: int = 0,
                          ahora: float | None = None) -> PlanLiberacion:
    """Ordena por política y elige hasta cubrir ``objetivo_bytes`` (0 = todo)."""
    ahora = time.time() if ahora is None else float(ahora)
    liberables: list[tuple[int, float, object, int]] = []
    protegidos: list = []
    no_elegibles: list = []
    for item in items or []:
        if es_evidencia_definitiva(item):
            protegidos.append(item)
            continue
        orden = categoria_liberacion(item)
        if orden is None:
            # Tipo desconocido: nunca se borra por esta política.
            protegidos.append(item)
            continue
        get = item.get if isinstance(item, dict) else (
            lambda k, d=None: getattr(item, k, d))
        # Reglas de elegibilidad por categoría.
        if orden == 4:
            caducado = get("caducado", None)
            expira = get("expires_at", get("caduca_ts", None))
            if caducado is False or (caducado is None and expira is not None
                                     and float(expira) > ahora):
                no_elegibles.append(item)
                continue
        if orden == 3:
            if get("evento_cerrado", None) is False:
                no_elegibles.append(item)
                continue
        try:
            tam = max(0, int(get("bytes", 0) or 0))
        except (TypeError, ValueError):
            tam = 0
        ts = get("created_at", get("ts", 0.0)) or 0.0
        try:
            ts = float(ts)
        except (TypeError, ValueError):
            ts = 0.0
        liberables.append((orden, ts, item, tam))
    liberables.sort(key=lambda x: (x[0], x[1]))
    elegidos: list = []
    total = 0
    objetivo = max(0, int(objetivo_bytes or 0))
    for _orden, _ts, item, tam in liberables:
        if objetivo and total >= objetivo:
            break
        elegidos.append(item)
        total += tam
    return PlanLiberacion(liberar=elegidos, protegidos=protegidos,
                          no_elegibles=no_elegibles, bytes_liberables=total,
                          bytes_objetivo=objetivo)


class StorageProtection:
    """Presupuestos, cola diferida, liberación y protecciones F14A."""

    def __init__(self, ruta: str = ".", *, limites: dict | None = None,
                 disco_fn=None, lector_meminfo=None, proc_root: str = "/proc",
                 reloj=time.time, presupuesto=None, owner_id: str | None = None,
                 pid: int | None = None) -> None:
        self.ruta = ruta
        self.limites = dict(presupuestos_desde_entorno())
        if limites:
            self.limites.update(limites)
        self.presupuesto = presupuesto
        self.owner_id = str(owner_id or
                            f"rf:storage:{int(pid if pid is not None else os.getpid())}")
        self.pid = int(pid if pid is not None else os.getpid())
        if presupuesto is not None and hasattr(presupuesto, "limites"):
            gl = getattr(presupuesto, "limites", {}) or {}
            for cat, field in _CAT_FIELD.items():
                try:
                    lim = int(gl.get(cat, 0) or 0)
                except (TypeError, ValueError):
                    lim = 0
                if lim > 0:
                    self.limites[f"{cat}_global_bytes"] = lim
                    local = int(self.limites.get(field, 0) or 0)
                    self.limites[field] = min(local, lim) if local > 0 else lim
        self._disco_fn = disco_fn or shutil.disk_usage
        self._lector = lector_meminfo
        self.proc_root = proc_root
        self.reloj = reloj
        self._cola = {
            "pendiente": 0, "bytes": 0, "ultimo_progreso": None,
            "bloqueada": False, "motivo": "",
        }

    # -- estado ----------------------------------------------------------
    def _disco(self) -> dict:
        try:
            uso = self._disco_fn(self.ruta)
            total = float(getattr(uso, "total", None)
                          if not isinstance(uso, dict) else uso.get("total"))
            free = float(getattr(uso, "free", None)
                         if not isinstance(uso, dict) else uso.get("free"))
            used = total - free
            return {"total_bytes": int(total), "free_bytes": int(free),
                    "used_bytes": int(used),
                    "free_gb": round(free / GB, 3),
                    "pct": round((used / total * 100.0) if total else 0.0, 2)}
        except (OSError, TypeError, ValueError):
            return {"total_bytes": 0, "free_bytes": 0, "used_bytes": 0,
                    "free_gb": 0.0, "pct": 0.0, "error": "disco_no_disponible"}

    def estado(self) -> dict:
        disco = self._disco()
        mem = memoria_global(self.proc_root, self._lector)
        reserva_bytes = int(self.limites.get("disk_reserve_bytes", 0))
        libre = int(disco.get("free_bytes", 0))
        if libre <= 0 or disco.get("error"):
            disco_nivel = "lleno"
        elif libre < reserva_bytes:
            disco_nivel = "reserva"
        else:
            disco_nivel = "ok"
        mem_gb = mem.get("disponible_gb")
        if mem_gb is None:
            mem_nivel = "desconocido"
        elif mem_gb < float(self.limites.get("mem_critico_gb", 4.0)):
            mem_nivel = "critico"
        elif mem_gb < float(self.limites.get("mem_alto_gb", 8.0)):
            mem_nivel = "alto"
        else:
            mem_nivel = "ok"
        return {
            "disco": {**disco, "nivel": disco_nivel,
                      "reserva_gb": round(reserva_bytes / GB, 3)},
            "memoria": {**mem, "nivel": mem_nivel,
                        "alto_gb": self.limites.get("mem_alto_gb"),
                        "critico_gb": self.limites.get("mem_critico_gb")},
            "cola": dict(self._cola),
            "presupuestos": {k: self.limites.get(k) for k in (
                "buffer_bytes", "decoded_bytes", "candidates_bytes",
                "deferred_bytes", "disk_reserve_bytes", "deferred_gb",
                "disk_reserve_gb")},
            "global": self._global_estado(),
            "ok": disco_nivel == "ok" and mem_nivel in ("ok", "desconocido")
            and not self._cola.get("bloqueada"),
        }

    def _global_estado(self):
        if self.presupuesto is None:
            return None
        try:
            snap = self.presupuesto.snapshot()
            return {"limites": dict(snap.get("limites") or {}),
                    "usado": dict(snap.get("usado") or {}),
                    "disponible": dict(snap.get("disponible") or {}),
                    "propietarios": len(snap.get("propietarios") or {})}
        except Exception:  # noqa: BLE001
            return None

    # -- escritura / presupuestos ----------------------------------------
    def puede_escribir(self, bytes_nuevos: int, *, categoria: str = "buffer",
                       en_uso_bytes: int = 0,
                       evidencia_definitiva: bool = False) -> dict:
        """Comprueba disco, presupuesto de categoría, cola y memoria."""
        try:
            cantidad = int(bytes_nuevos or 0)
            en_uso = int(en_uso_bytes or 0)
        except (TypeError, ValueError):
            return {"ok": False, "motivo": "bytes_invalidos"}
        if cantidad < 0:
            return {"ok": False, "motivo": "bytes_invalidos"}
        if categoria == "swap":
            return {"ok": False, "motivo": "swap_no_permitido"}
        disco = self._disco()
        reserva = int(self.limites.get("disk_reserve_bytes", 0))
        libre = int(disco.get("free_bytes", 0))
        if libre <= 0 or disco.get("error"):
            return {"ok": False, "motivo": "disco_lleno",
                    "libre_bytes": libre, "reserva_bytes": reserva}
        if libre - cantidad < reserva:
            return {"ok": False, "motivo": "reserva_disco",
                    "libre_bytes": libre, "reserva_bytes": reserva}

        if categoria not in _CATEGORIA_PRESUPUESTO:
            return {"ok": False, "motivo": "categoria_invalida"}
        if not evidencia_definitiva:
            # Presupuesto global F2 (compartido entre motores): comprobar el
            # disponible real sin reservar (reservar_escritura reserva).
            if self.presupuesto is not None and categoria in _RB_CATEGORIAS:
                try:
                    snap = self.presupuesto.snapshot()
                    disp = int((snap.get("disponible") or {}).get(categoria,
                                                                  0))
                    if cantidad > disp:
                        return {"ok": False, "motivo": "presupuesto_f2",
                                "categoria": categoria,
                                "disponible_global": disp,
                                "solicitado": cantidad}
                except Exception:  # noqa: BLE001
                    pass
            campo = _CATEGORIA_PRESUPUESTO[categoria]
            limite = int(self.limites.get(campo.replace("_mb", "_bytes")
                                          .replace("_gb", "_bytes"), 0))
            if limite <= 0:
                limite = int(self.limites.get(
                    {"buffer_mb": "buffer_bytes",
                     "decoded_mb": "decoded_bytes",
                     "candidates_mb": "candidates_bytes",
                     "deferred_gb": "deferred_bytes"}[campo], 0))
            if limite > 0 and en_uso + cantidad > limite:
                return {"ok": False, "motivo": f"presupuesto_{categoria}",
                        "en_uso_bytes": en_uso, "limite_bytes": limite}

        if categoria == "deferred" and self._cola.get("bloqueada"):
            return {"ok": False, "motivo": "cola_bloqueada",
                    "detalle": self._cola.get("motivo")}
        if categoria == "deferred":
            limite = int(self.limites.get("deferred_bytes", 0))
            if limite > 0 and int(self._cola.get("bytes", 0)) + cantidad > limite:
                return {"ok": False, "motivo": "presupuesto_deferred",
                        "limite_bytes": limite}

        if not evidencia_definitiva and categoria in ("decoded", "candidates"):
            mem = memoria_global(self.proc_root, self._lector)
            mem_gb = mem.get("disponible_gb")
            if mem_gb is not None and mem_gb < float(
                    self.limites.get("mem_critico_gb", 4.0)):
                return {"ok": False, "motivo": "memoria_critica",
                        "mem_disponible_gb": mem_gb}
        return {"ok": True, "motivo": ""}

    def reservar_escritura(self, bytes_nuevos: int, *,
                           categoria: str = "buffer",
                           en_uso_bytes: int = 0,
                           evidencia_definitiva: bool = False) -> dict:
        """Comprueba y reserva en el presupuesto global F2 (si está inyectado).

        Nunca reserva si falla disco/memoria/cola/límite. La liberación se hace
        con :meth:`liberar_escritura` (idempotente si no había reserva).
        """
        chk = self.puede_escribir(bytes_nuevos, categoria=categoria,
                                  en_uso_bytes=en_uso_bytes,
                                  evidencia_definitiva=evidencia_definitiva)
        if not chk.get("ok"):
            return {**chk, "reservado": 0}
        cantidad = max(0, int(bytes_nuevos or 0))
        reservado = 0
        if (self.presupuesto is not None and not evidencia_definitiva
                and categoria in _RB_CATEGORIAS and cantidad > 0):
            try:
                r = self.presupuesto.reservar(
                    self.owner_id, categoria, cantidad, pid=self.pid)
            except Exception:  # noqa: BLE001
                r = {"ok": False, "motivo": "error_presupuesto"}
            if not r.get("ok"):
                return {"ok": False, "motivo": "presupuesto_f2",
                        "categoria": categoria, "reservado": 0,
                        "detalle": r.get("motivo")}
            reservado = cantidad
        return {**chk, "ok": True, "reservado": reservado}

    def liberar_escritura(self, cantidad: int, *, categoria: str = "buffer"
                          ) -> dict:
        cantidad = max(0, int(cantidad or 0))
        if (self.presupuesto is None or cantidad <= 0
                or categoria not in _RB_CATEGORIAS):
            return {"liberado": 0, "categoria": categoria}
        try:
            r = self.presupuesto.liberar(self.owner_id, categoria, cantidad)
            return {"liberado": int(r.get("liberado", 0) or 0),
                    "categoria": categoria, "detalle": r}
        except Exception:  # noqa: BLE001
            return {"liberado": 0, "categoria": categoria,
                    "error": "presupuesto_no_disponible"}

    # -- cola diferida ---------------------------------------------------
    def registrar_cola(self, pendiente: int, bytes_cola: int, *,
                       ahora: float | None = None) -> dict:
        """Actualiza el estado de la cola diferida y detecta bloqueo.

        Bloqueada si hay pendientes y no hay progreso (pendiente/bytes sin
        bajar) durante ``queue_stall_s`` (default 60 s), o si supera su
        presupuesto de disco. Nunca se escribe indefinidamente en ese estado.
        """
        now = float(self.reloj() if ahora is None else ahora)
        pend = max(0, int(pendiente or 0))
        tam = max(0, int(bytes_cola or 0))
        prev = self._cola
        prev_pend = int(prev.get("pendiente", 0))
        prev_bytes = int(prev.get("bytes", 0))
        progreso = (prev.get("ultimo_progreso") is None
                    or pend < prev_pend or tam < prev_bytes or pend == 0)
        if progreso:
            self._cola["ultimo_progreso"] = now
        self._cola["pendiente"] = pend
        self._cola["bytes"] = tam
        limite = int(self.limites.get("deferred_bytes", 0))
        stall = float(self.limites.get("queue_stall_s", 60.0))
        motivo = ""
        if pend == 0:
            motivo = ""
        elif limite > 0 and tam > limite:
            motivo = "presupuesto_cola"
        elif (self._cola.get("ultimo_progreso") is not None
              and (now - float(self._cola["ultimo_progreso"])) >= stall):
            motivo = "sin_progreso"
        self._cola["bloqueada"] = bool(motivo)
        self._cola["motivo"] = motivo
        return dict(self._cola)

    def cola_estado(self) -> dict:
        return dict(self._cola)

    # -- liberación ------------------------------------------------------
    def planificar_liberacion(self, items, *, objetivo_bytes: int = 0,
                              ahora: float | None = None) -> PlanLiberacion:
        return planificar_liberacion(items, objetivo_bytes=objetivo_bytes,
                                     ahora=ahora)

    def liberar(self, items, *, objetivo_bytes: int = 0, borrar_fn=None,
                dry_run: bool = False, ahora: float | None = None,
                confirmar_masivo: bool = False) -> dict:
        """Ejecuta la política de liberación sobre ``items`` temporales.

        Nunca borra evidencias definitivas. Si el plan supera el tope de
        elementos y no hay ``confirmar_masivo`` se bloquea (anti-borrado masivo).
        """
        plan = planificar_liberacion(items, objetivo_bytes=objetivo_bytes,
                                     ahora=ahora)
        max_items = int(self.limites.get("max_items_liberacion", 500))
        if (len(plan.liberar) > max_items and not confirmar_masivo
                and not dry_run):
            return {
                "ok": False, "motivo": "borrado_masivo_bloqueado",
                "limite_items": max_items, "planificados": len(plan.liberar),
                "bytes_planificados": plan.bytes_liberables,
                "evidencias_protegidas": len(plan.protegidos),
                "items_liberados": 0, "bytes_liberados": 0,
                "items_fallidos": 0, "no_elegibles": len(plan.no_elegibles),
                "liberados": [], "protegidos": plan.to_dict()["protegidos"],
            }
        liberados: list = []
        fallidos: list = []
        bytes_liberados = 0
        for item in plan.liberar:
            get = item.get if isinstance(item, dict) else (
                lambda k, d=None: getattr(item, k, d))
            tam = int(get("bytes", 0) or 0)
            if dry_run or borrar_fn is None:
                liberados.append(item)
                continue
            try:
                res = borrar_fn(item)
            except Exception:  # noqa: BLE001 — un fallo no detiene el resto
                fallidos.append(item)
                continue
            if res is False:
                fallidos.append(item)
                continue
            liberados.append(item)
            bytes_liberados += tam
        return {
            "ok": True, "dry_run": bool(dry_run or borrar_fn is None),
            "items_liberados": len(liberados),
            "bytes_liberados": bytes_liberados if not dry_run else 0,
            "bytes_planificados": plan.bytes_liberables,
            "items_fallidos": len(fallidos),
            "no_elegibles": len(plan.no_elegibles),
            "evidencias_protegidas": len(plan.protegidos),
            "liberados": plan.to_dict()["liberar"] if dry_run else
            [PlanLiberacion._id(x) for x in liberados],
            "fallidos": [PlanLiberacion._id(x) for x in fallidos],
            "protegidos": plan.to_dict()["protegidos"],
        }

    # -- rotación de diagnóstico -----------------------------------------
    def rotar_diagnostico(self, path: str, *, max_bytes: int | None = None,
                          max_archivos: int | None = None,
                          forzar: bool = False) -> dict:
        """Rota ``path`` de forma acotada (``path`` -> ``path.1`` ...)."""
        max_bytes = int(self.limites.get("diag_max_bytes", 1024 * 1024)
                        if max_bytes is None else max_bytes)
        max_archivos = int(self.limites.get("diag_max_archivos", 3)
                           if max_archivos is None else max_archivos)
        rotado = False
        try:
            if max_bytes > 0 and os.path.exists(path) and (
                    forzar or os.path.getsize(path) >= max_bytes):
                # Borra el más antiguo y desplaza .N -> .N+1
                antiguo = f"{path}.{max_archivos}"
                if max_archivos <= 0:
                    os.remove(path)
                else:
                    if os.path.exists(antiguo):
                        os.remove(antiguo)
                    for i in range(max_archivos - 1, 0, -1):
                        origen = f"{path}.{i}"
                        if os.path.exists(origen):
                            os.replace(origen, f"{path}.{i + 1}")
                    os.replace(path, f"{path}.1")
                rotado = True
        except OSError:
            rotado = False
        return {"rotado": rotado, "max_bytes": max_bytes,
                "max_archivos": max_archivos}

    def rotar_trazas(self, rutas, *, max_bytes: int | None = None,
                     max_archivos: int | None = None) -> dict:
        """Rota una lista de trazas de diagnóstico (acotado, best-effort)."""
        res = {}
        for ruta in rutas or ():
            try:
                res[str(ruta)] = self.rotar_diagnostico(
                    str(ruta), max_bytes=max_bytes,
                    max_archivos=max_archivos)
            except Exception:  # noqa: BLE001
                res[str(ruta)] = {"rotado": False}
        return {"rutas": res,
                "rotadas": sum(1 for v in res.values()
                               if isinstance(v, dict) and v.get("rotado"))}

    def escribir_diagnostico(self, path: str, linea: str) -> dict:
        """Añade una línea de traza respetando rotación y tamaño máximo."""
        datos = (str(linea).rstrip("\n") + "\n").encode("utf-8")
        max_bytes = int(self.limites.get("diag_max_bytes", 1024 * 1024))
        rot = {"rotado": False}
        try:
            if os.path.exists(path) and (
                    os.path.getsize(path) + len(datos) > max_bytes):
                rot = self.rotar_diagnostico(path, max_bytes=max_bytes,
                                             forzar=True)
            with open(path, "ab") as fh:
                fh.write(datos)
            return {"ok": True, "bytes": len(datos), **rot}
        except OSError as exc:
            return {"ok": False, "error": str(exc), **rot}


class ReferenciasTemporales:
    """Referencias a imágenes/recursos temporales por pista.

    Al cerrar una pista se liberan TODAS sus referencias (evita fugas de
    memoria); ``snapshot()`` permite auditar que no quedan abiertas.
    """

    def __init__(self) -> None:
        self._pistas: dict[str, dict[str, int]] = {}

    def abrir_pista(self, track_id: str) -> dict:
        tid = str(track_id)
        self._pistas.setdefault(tid, {})
        return {"track_id": tid, "abiertas": len(self._pistas)}

    def registrar(self, track_id: str, clave: str, bytes_: int = 0) -> dict:
        tid = str(track_id)
        self._pistas.setdefault(tid, {})
        self._pistas[tid][str(clave)] = max(0, int(bytes_ or 0))
        return {"track_id": tid, "referencias": len(self._pistas[tid]),
                "bytes": sum(self._pistas[tid].values())}

    def cerrar_pista(self, track_id: str) -> dict:
        tid = str(track_id)
        refs = self._pistas.pop(tid, {})
        return {"track_id": tid, "liberadas": len(refs),
                "bytes_liberados": sum(refs.values()),
                "pistas_abiertas": len(self._pistas)}

    def cerrar_todas(self) -> dict:
        total = sum(len(r) for r in self._pistas.values())
        by = sum(sum(r.values()) for r in self._pistas.values())
        self._pistas.clear()
        return {"liberadas": total, "bytes_liberados": by,
                "pistas_abiertas": 0}

    def activas(self) -> list[str]:
        return sorted(self._pistas)

    def bytes_en_uso(self) -> int:
        return sum(sum(r.values()) for r in self._pistas.values())

    def snapshot(self) -> dict:
        return {
            "pistas": len(self._pistas),
            "referencias": sum(len(r) for r in self._pistas.values()),
            "bytes": self.bytes_en_uso(),
            "detalle": {k: dict(v) for k, v in self._pistas.items()},
        }
