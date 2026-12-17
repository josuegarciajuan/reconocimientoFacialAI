"""Tests V3/F14A: protección de almacenamiento y memoria.

Sin datos reales ni disco real: proveedores de disco/memoria/reloj inyectados.
"""
from __future__ import annotations

import os
import types

import pytest

from motor.core import storage_protection as spm
from motor.core.storage_protection import (POLITICA_LIBERACION,
                                           ReferenciasTemporales,
                                           StorageProtection,
                                           comprobar_memoria_proceso,
                                           es_evidencia_definitiva,
                                           memoria_global, memoria_proceso_kb,
                                           planificar_liberacion,
                                           presupuestos_desde_entorno)


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, d: float) -> None:
        self.t += float(d)


def _disco(libre_gb: float, total_gb: float = 500.0):
    return lambda ruta: {
        "total": int(total_gb * 1024 ** 3),
        "free": int(libre_gb * 1024 ** 3),
        "used": int((total_gb - libre_gb) * 1024 ** 3),
    }


def _meminfo(mem_gb: float, swap_total_gb: float = 8.0,
             swap_usado_gb: float = 2.0):
    mem_kb = int(mem_gb * 1024 * 1024)
    st = int(swap_total_gb * 1024 * 1024)
    su = int(swap_usado_gb * 1024 * 1024)
    txt = (
        f"MemTotal: {16 * 1024 * 1024} kB\n"
        f"MemAvailable: {mem_kb} kB\n"
        f"SwapTotal: {st} kB\n"
        f"SwapFree: {st - su} kB\n"
    )
    return lambda path: txt if str(path).endswith("meminfo") else None


def _sp(tmp_path, *, libre_gb=100.0, mem_gb=16.0, limites=None,
        swap_usado_gb=2.0) -> StorageProtection:
    return StorageProtection(
        str(tmp_path), limites=limites,
        disco_fn=_disco(libre_gb),
        lector_meminfo=_meminfo(mem_gb, swap_usado_gb=swap_usado_gb),
        reloj=Clock())


# ---------------------------------------------------------------------------
# Presupuestos y protección de escritura
# ---------------------------------------------------------------------------


def test_disco_lleno_y_memoria_insuficiente_bloquean_escrituras(tmp_path):
    lleno = _sp(tmp_path, libre_gb=0.0)
    est = lleno.estado()
    assert est["disco"]["nivel"] == "lleno"
    assert est["ok"] is False
    r = lleno.puede_escribir(1024, categoria="buffer")
    assert r["ok"] is False and r["motivo"] == "disco_lleno"

    # Bajo la reserva mínima (30 GB) tampoco se escribe.
    poco = _sp(tmp_path, libre_gb=10.0)
    r = poco.puede_escribir(1024, categoria="buffer")
    assert r["ok"] is False and r["motivo"] == "reserva_disco"
    # Una escritura que cruza la reserva se rechaza.
    justo = _sp(tmp_path, libre_gb=31.0)
    r = justo.puede_escribir(int(2 * 1024 ** 3), categoria="buffer")
    assert r["ok"] is False and r["motivo"] == "reserva_disco"
    r_ok = justo.puede_escribir(1024, categoria="buffer")
    assert r_ok["ok"] is True

    # Memoria crítica (<4 GB): no se aceptan decodificados ni candidatas.
    sin_mem = _sp(tmp_path, libre_gb=100.0, mem_gb=3.0)
    est = sin_mem.estado()
    assert est["memoria"]["nivel"] == "critico"
    r = sin_mem.puede_escribir(1024, categoria="decoded")
    assert r["ok"] is False and r["motivo"] == "memoria_critica"
    r2 = sin_mem.puede_escribir(1024, categoria="candidates")
    assert r2["ok"] is False and r2["motivo"] == "memoria_critica"
    # Evidencia definitiva: el límite de memoria temporal no la bloquea
    # (sí sigue aplicando el disco).
    r3 = sin_mem.puede_escribir(1024, categoria="decoded",
                                evidencia_definitiva=True)
    assert r3["ok"] is True

    # Memoria alta (6 GB) se reporta pero no bloquea.
    mem_alta = _sp(tmp_path, libre_gb=100.0, mem_gb=6.0)
    assert mem_alta.estado()["memoria"]["nivel"] == "alto"
    assert mem_alta.puede_escribir(1024, categoria="decoded")["ok"] is True


def test_presupuestos_iniciales_y_flags_entorno(tmp_path, monkeypatch):
    for k in ("RF_RESOURCE_BUFFER_MB", "RF_RESOURCE_DECODED_MB",
              "RF_RESOURCE_CANDIDATES_MB", "RF_RESOURCE_DEFERRED_GB",
              "RF_DISK_RESERVE_GB", "RF_RESOURCE_MEM_ALTO_GB",
              "RF_RESOURCE_MEM_CRITICO_GB"):
        monkeypatch.delenv(k, raising=False)
    p = presupuestos_desde_entorno()
    assert p["buffer_mb"] == 512 and p["buffer_bytes"] == 512 * spm.MB
    assert p["decoded_mb"] == 2048
    assert p["candidates_mb"] == 512
    assert p["deferred_gb"] == 5.0 and p["deferred_bytes"] == 5 * spm.GB
    assert p["disk_reserve_gb"] == 30.0
    assert p["disk_reserve_bytes"] == 30 * spm.GB
    assert p["mem_alto_gb"] == 8.0 and p["mem_critico_gb"] == 4.0

    monkeypatch.setenv("RF_RESOURCE_BUFFER_MB", "2048")
    monkeypatch.setenv("RF_RESOURCE_DECODED_MB", "2048")
    monkeypatch.setenv("RF_RESOURCE_CANDIDATES_MB", "512")
    monkeypatch.setenv("RF_RESOURCE_DEFERRED_GB", "5")
    monkeypatch.setenv("RF_DISK_RESERVE_GB", "30")
    monkeypatch.setenv("RF_RESOURCE_MEM_ALTO_GB", "10")
    monkeypatch.setenv("RF_RESOURCE_MEM_CRITICO_GB", "5")
    p2 = presupuestos_desde_entorno()
    assert p2["buffer_mb"] == 2048 and p2["mem_alto_gb"] == 10.0
    assert p2["mem_critico_gb"] == 5.0
    # Búfer ampliable hasta 2 GB como máximo.
    monkeypatch.setenv("RF_RESOURCE_BUFFER_MB", "8192")
    assert presupuestos_desde_entorno()["buffer_mb"] == 2048

    # Presupuesto de categoría: 512 MB por defecto; exacto entra, +1 byte no.
    sp = _sp(tmp_path, limites={"buffer_bytes": 1000,
                                "decoded_bytes": 1000,
                                "candidates_bytes": 1000,
                                "deferred_bytes": 1000,
                                "disk_reserve_bytes": 30 * spm.GB})
    assert sp.puede_escribir(1000, categoria="buffer",
                             en_uso_bytes=0)["ok"] is True
    r = sp.puede_escribir(1, categoria="buffer", en_uso_bytes=1000)
    assert r["ok"] is False and r["motivo"] == "presupuesto_buffer"
    r2 = sp.puede_escribir(1, categoria="candidates", en_uso_bytes=1000)
    assert r2["ok"] is False and r2["motivo"] == "presupuesto_candidates"
    # Swap nunca es almacenamiento normal.
    r3 = sp.puede_escribir(1, categoria="swap")
    assert r3["ok"] is False and r3["motivo"] == "swap_no_permitido"
    r4 = sp.puede_escribir(1, categoria="inventada")
    assert r4["ok"] is False and r4["motivo"] == "categoria_invalida"


def test_cola_diferida_bloqueada_no_escribe_indefinidamente(tmp_path):
    reloj = Clock(1000.0)
    sp = StorageProtection(
        str(tmp_path), limites={"deferred_bytes": 5000, "queue_stall_s": 60.0,
                                "disk_reserve_bytes": 30 * spm.GB},
        disco_fn=_disco(100.0), lector_meminfo=_meminfo(16.0), reloj=reloj)
    st = sp.registrar_cola(10, 1000, ahora=1000.0)
    assert st["bloqueada"] is False
    assert sp.puede_escribir(100, categoria="deferred")["ok"] is True
    # Sin progreso durante 60 s -> cola bloqueada; no se encola más.
    st = sp.registrar_cola(10, 1000, ahora=1030.0)
    assert st["bloqueada"] is False
    st = sp.registrar_cola(10, 1000, ahora=1061.0)
    assert st["bloqueada"] is True and st["motivo"] == "sin_progreso"
    r = sp.puede_escribir(100, categoria="deferred")
    assert r["ok"] is False and r["motivo"] == "cola_bloqueada"
    # Progreso (baja el pendiente) desbloquea y reinicia el temporizador.
    st = sp.registrar_cola(4, 500, ahora=1062.0)
    assert st["bloqueada"] is False
    assert sp.puede_escribir(100, categoria="deferred")["ok"] is True
    # Superar el presupuesto de cola diferida también la bloquea.
    st = sp.registrar_cola(100, 6000, ahora=1063.0)
    assert st["bloqueada"] is True and st["motivo"] == "presupuesto_cola"
    assert sp.puede_escribir(10, categoria="deferred")["ok"] is False
    # Cola vacía: nunca bloqueada.
    st = sp.registrar_cola(0, 0, ahora=1200.0)
    assert st["bloqueada"] is False


# ---------------------------------------------------------------------------
# Política de liberación y evidencias definitivas
# ---------------------------------------------------------------------------


def _item(i, categoria, bytes_=100, **kw):
    d = {"id": i, "categoria": categoria, "bytes": bytes_}
    d.update(kw)
    return d


def test_liberacion_en_orden_estricto_y_evidencias_protegidas():
    assert [x["orden"] for x in POLITICA_LIBERACION] == [1, 2, 3, 4, 5]
    items = [
        _item("foto1", "foto", 1000, evidencia_definitiva=True),
        _item("foto2", "derivado_temporal", 500, evidencia_definitiva=True),
        _item("c5", "cache_reconstruible", 100),
        _item("c4", "trabajo_diferido_caducado", 100, caducado=True),
        _item("c4no", "trabajo_diferido_caducado", 100,
              expires_at=9999999999.0),
        _item("c3", "candidata_alternativa_cerrada", 100,
              evento_cerrado=True),
        _item("c3no", "candidata_alternativa_cerrada", 100,
              evento_cerrado=False),
        _item("c2", "fotograma_redundante", 100),
        _item("c1", "derivado_temporal", 100),
        _item("u", "tipo_desconocido", 100),
    ]
    plan = planificar_liberacion(items)
    assert [x["id"] for x in plan.liberar] == ["c1", "c2", "c3", "c4", "c5"]
    assert {x["id"] for x in plan.protegidos} == {"foto1", "foto2", "u"}
    assert {x["id"] for x in plan.no_elegibles} == {"c4no", "c3no"}
    assert plan.bytes_liberables == 500

    # Objetivo parcial: solo lo primero hasta cubrir bytes (c1+c2 = 200).
    plan2 = planificar_liberacion(items, objetivo_bytes=200)
    assert [x["id"] for x in plan2.liberar] == ["c1", "c2"]

    sp = _sp(tmp_path=None) if False else StorageProtection(
        "/tmp", limites={"disk_reserve_bytes": 30 * spm.GB,
                         "max_items_liberacion": 500},
        disco_fn=_disco(100.0), lector_meminfo=_meminfo(16.0))
    borrados = []
    rep = sp.liberar(items, borrar_fn=lambda it: borrados.append(it["id"]))
    assert rep["ok"] is True
    assert borrados == ["c1", "c2", "c3", "c4", "c5"]
    assert "foto1" not in borrados and "foto2" not in borrados
    assert rep["evidencias_protegidas"] == 3
    assert rep["items_liberados"] == 5
    assert rep["bytes_liberados"] == 500

    # dry_run y borrar_fn=None no borran nada.
    borrados2 = []
    rep2 = sp.liberar(items, borrar_fn=lambda it: borrados2.append(it["id"]),
                      dry_run=True)
    assert borrados2 == []
    assert rep2["dry_run"] is True and rep2["items_liberados"] == 5
    assert rep2["bytes_liberados"] == 0 and rep2["bytes_planificados"] == 500

    # Si borrar_fn falla en un elemento, continúa con el resto.
    intentos = []
    def falla_uno(it):
        intentos.append(it["id"])
        if it["id"] == "c2":
            raise OSError("disco")
    rep3 = sp.liberar(items, borrar_fn=falla_uno)
    assert rep3["items_fallidos"] == 1
    assert rep3["items_liberados"] == 4
    assert rep3["bytes_liberados"] == 400


def test_no_borrado_masivo_sin_confirmacion():
    sp = StorageProtection(
        "/tmp", limites={"disk_reserve_bytes": 30 * spm.GB,
                         "max_items_liberacion": 10},
        disco_fn=_disco(100.0), lector_meminfo=_meminfo(16.0))
    items = [_item(f"t{i}", "derivado_temporal", 10) for i in range(25)]
    borrados = []
    rep = sp.liberar(items, borrar_fn=lambda it: borrados.append(it["id"]))
    assert rep["ok"] is False
    assert rep["motivo"] == "borrado_masivo_bloqueado"
    assert borrados == []
    rep2 = sp.liberar(items, borrar_fn=lambda it: borrados.append(it["id"]),
                      confirmar_masivo=True)
    assert rep2["ok"] is True and len(borrados) == 25


def test_clasificacion_evidencia_definitiva():
    assert es_evidencia_definitiva(
        {"evidencia_definitiva": True, "categoria": "derivado_temporal"})
    assert es_evidencia_definitiva({"tipo": "foto"})
    assert es_evidencia_definitiva({"retencion": "definitiva"})
    assert not es_evidencia_definitiva(
        {"categoria": "derivado_temporal", "evidencia_definitiva": False})
    assert not es_evidencia_definitiva({"categoria": "cache_reconstruible"})
    assert es_evidencia_definitiva(None)


# ---------------------------------------------------------------------------
# Referencias temporales, memoria, swap y diagnóstico
# ---------------------------------------------------------------------------


def test_referencias_temporales_liberan_al_cerrar_pista():
    refs = ReferenciasTemporales()
    refs.abrir_pista("cam14:t1")
    refs.abrir_pista("cam14:t2")
    r1 = refs.registrar("cam14:t1", "frame0", 1000)
    refs.registrar("cam14:t1", "frame1", 2000)
    refs.registrar("cam14:t2", "frame0", 500)
    assert r1["referencias"] == 1
    assert refs.bytes_en_uso() == 3500
    assert refs.activas() == ["cam14:t1", "cam14:t2"]
    cerrada = refs.cerrar_pista("cam14:t1")
    assert cerrada["liberadas"] == 2 and cerrada["bytes_liberados"] == 3000
    assert refs.bytes_en_uso() == 500
    assert refs.activas() == ["cam14:t2"]
    # Cierre inesperado / apagado: se liberan todas las referencias restantes.
    total = refs.cerrar_todas()
    assert total["liberadas"] == 1 and total["bytes_liberados"] == 500
    assert refs.bytes_en_uso() == 0 and refs.activas() == []
    assert refs.snapshot()["pistas"] == 0
    # Cerrar una pista inexistente es idempotente.
    assert refs.cerrar_pista("no-existe")["liberadas"] == 0


def test_memoria_proceso_global_y_no_swap_como_almacen(tmp_path):
    proc = tmp_path / "proc"
    (proc / "4321").mkdir(parents=True)
    (proc / "4321" / "status").write_text(
        "Name:\tpython\nVmRSS:\t  12345 kB\n", encoding="utf-8")
    assert memoria_proceso_kb(4321, str(proc)) == 12345
    assert comprobar_memoria_proceso(4321, 20000, proc_root=str(proc))["ok"]
    assert not comprobar_memoria_proceso(4321, 10000,
                                         proc_root=str(proc))["ok"]
    (proc / "meminfo").write_text(
        "MemTotal: 16777216 kB\nMemAvailable: 8388608 kB\n"
        "SwapTotal: 8388608 kB\nSwapFree: 6291456 kB\n",
        encoding="utf-8")
    mem = memoria_global(str(proc))
    assert mem["disponible_gb"] == pytest.approx(8.0, abs=0.01)
    assert mem["swap_total_gb"] == pytest.approx(8.0, abs=0.01)
    assert mem["swap_usado_gb"] == pytest.approx(2.0, abs=0.01)
    assert mem["swap_permitido_como_almacen"] is False


def test_rotacion_y_limite_de_trazas_diagnostico(tmp_path):
    sp = StorageProtection(
        str(tmp_path), limites={
            "diag_max_bytes": 200, "diag_max_archivos": 2,
            "disk_reserve_bytes": 30 * spm.GB},
        disco_fn=_disco(100.0), lector_meminfo=_meminfo(16.0))
    log = tmp_path / "diag.log"
    linea = "x" * 60 + "\n"
    for _ in range(30):
        r = sp.escribir_diagnostico(str(log), linea)
        assert r["ok"] is True
    # El fichero activo nunca supera max_bytes y solo hay 2 backups.
    assert log.stat().st_size <= 200
    backups = sorted(p.name for p in tmp_path.glob("diag.log.*"))
    assert backups == ["diag.log.1", "diag.log.2"]
    for p in tmp_path.glob("diag.log*"):
        assert p.stat().st_size <= 200
    # Rotación explícita respeta el máximo de archivos.
    r = sp.rotar_diagnostico(str(log), max_bytes=1, max_archivos=2)
    assert r["rotado"] is True
    assert sorted(p.name for p in tmp_path.glob("diag.log.*")) == [
        "diag.log.1", "diag.log.2"]


def test_prueba_prolongada_sin_crecimiento_monotonico():
    """Simulación acotada (200 ciclos) de captura/liberación de temporales.

    El 24 h real no es viable en dev; esta prueba verifica que referencias y
    presupuestos vuelven a cero en cada ciclo y no crecen de forma monótona.
    """
    refs = ReferenciasTemporales()
    max_uso = 0
    for i in range(200):
        tid = f"track-{i % 10}"
        refs.abrir_pista(tid)
        for j in range(4):
            refs.registrar(tid, f"img{j}", 1024)
        max_uso = max(max_uso, refs.bytes_en_uso())
        refs.cerrar_pista(tid)
        assert refs.bytes_en_uso() == 0
    assert refs.activas() == []
    assert max_uso <= 4 * 1024
    # Y la política de liberación es estable en bucle: los temporales se
    # liberan y las evidencias definitivas permanecen.
    sp = StorageProtection(
        "/tmp", limites={"disk_reserve_bytes": 30 * spm.GB},
        disco_fn=_disco(100.0), lector_meminfo=_meminfo(16.0))
    evidencia = {"id": "ev", "tipo": "foto", "bytes": 5000}
    for i in range(50):
        temps = [{"id": f"t{j}", "categoria": "derivado_temporal",
                  "bytes": 100} for j in range(5)]
        borrados = []
        rep = sp.liberar(temps, borrar_fn=lambda it: borrados.append(it["id"]))
        assert rep["ok"] and len(borrados) == 5
        rep_ev = sp.liberar([evidencia],
                            borrar_fn=lambda it: borrados.append(it["id"]))
        assert rep_ev["evidencias_protegidas"] == 1
        assert "ev" not in borrados
