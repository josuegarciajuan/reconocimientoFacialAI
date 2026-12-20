"""RF V4.1/R04 — la limpieza periódica de almacenamiento no debe destruir
trabajo en vuelo (no invocar la rutina de shutdown ``release_temp_resources``).
"""
from __future__ import annotations

import os

from motor.stream_runner import StreamRunner


class _SP:
    def estado(self):
        return {"ok": True, "disco": {"nivel": "ok", "free_gb": 100},
                "memoria": {"nivel": "ok", "disponible_gb": 10},
                "cola": {"bloqueada": False}}

    def escribir_diagnostico(self, path, linea):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(linea + "\n")


class _W:
    def __init__(self):
        self.calls = 0

    def release_temp_resources(self):
        self.calls += 1
        return {}


def _runner(tmp_path):
    r = StreamRunner.__new__(StreamRunner)
    r.storage_protection = _SP()
    r.project_root = str(tmp_path)
    w = _W()
    r.inference_worker = w
    return r, w


def test_storage_cleanup_periodico_no_llama_release_temp_resources(tmp_path):
    r, w = _runner(tmp_path)
    r._storage_cleanup(final=False)
    assert w.calls == 0, "la limpieza periódica (600 s) no debe cerrar la cola diferida"


def test_storage_cleanup_final_tampoco_lo_duplica(tmp_path):
    # En la parada real la liberación la hace run() finally, no _storage_cleanup.
    r, w = _runner(tmp_path)
    r._storage_cleanup(final=True)
    assert w.calls == 0
