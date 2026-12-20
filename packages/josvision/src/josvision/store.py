"""Persistencia de laboratorio: un directorio por ejecución, manifiesto JSON + JSONL.

Layout (todo dentro de ``<root>/<run_id>/``)::

    manifest.json   formato, versión, config efectiva, fuente, perfil, capacidades, estado, huellas
    samples.jsonl   observaciones admitidas y avances de reloj ("tick"), una por línea
    events.jsonl    registros de eventos
    (y, escritos por el laboratorio) diagnostics.json, consumers/*.json, metrics.json, report.html

El escritor es incremental: nunca acumula la sesión en memoria. No sobrescribe ejecuciones.
Una ejecución solo es válida si ``manifest.status == "complete"`` y las huellas/recuentos coinciden.
La lectura no ejecuta código de los archivos (solo JSON estricto).
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import time
from typing import Any, Iterator, Mapping, Optional

from .errors import ContractError, IncompleteRunError, UnsupportedVersion
from .jsonio import dumps, loads
from .types import Event, Observation, Tick

RUN_FORMAT = "josvision.run/1"
SOFTWARE_VERSION = "0.1.0"


def _atomic_write(path: str, text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class RunWriter:
    def __init__(self, root: str, run_id: str, manifest: Mapping[str, Any]):
        if not run_id or any(c in run_id for c in "/\\") or run_id in (".", ".."):
            raise ContractError("run_id inválido", "bad_run_id")
        self.dir = os.path.join(root, run_id)
        os.makedirs(root, exist_ok=True)
        os.mkdir(self.dir)  # FileExistsError si ya existe: no se sobrescribe
        self.run_id = run_id
        self._manifest = dict(manifest)
        self._manifest.update({"format": RUN_FORMAT, "software_version": SOFTWARE_VERSION,
                               "run_id": run_id, "status": "open"})
        self._manifest.setdefault("calibration", {"status": "absent"})
        self._manifest["diagnostic"] = {"created_unix": time.time(), "python": sys.version.split()[0],
                                         "platform": platform.platform()}
        self._files = {n: open(os.path.join(self.dir, n), "w", encoding="utf-8", newline="\n")
                       for n in ("samples.jsonl", "events.jsonl")}
        self._hash = {n: hashlib.sha256() for n in self._files}
        self._count = {n: 0 for n in self._files}
        self._finalized = False
        self._write_manifest()

    def _write_manifest(self) -> None:
        _atomic_write(os.path.join(self.dir, "manifest.json"), json.dumps(self._manifest, sort_keys=True, indent=2, allow_nan=False) + "\n")

    def _line(self, name: str, obj: Any) -> None:
        text = dumps(obj) + "\n"
        f = self._files[name]
        f.write(text)
        f.flush()
        self._hash[name].update(text.encode("utf-8"))
        self._count[name] += 1

    def write_sample(self, obs: Observation) -> None:
        self._line("samples.jsonl", obs.to_dict())

    def write_tick(self, t_us: int) -> None:
        self._line("samples.jsonl", {"schema": "josvision.tick/1", "tick_us": int(t_us)})

    def write_event(self, ev: Event) -> None:
        self._line("events.jsonl", ev.to_dict())

    def write_aux(self, relpath: str, obj: Any = None, text: Optional[str] = None) -> str:
        path = os.path.normpath(os.path.join(self.dir, relpath))
        if not path.startswith(self.dir + os.sep):
            raise ContractError("ruta fuera de la ejecución", "bad_path")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if text is None:
            text = json.dumps(obj, sort_keys=True, indent=2, allow_nan=False) + "\n"
        _atomic_write(path, text)
        return path

    def finalize(self, status: str, reason: str, summary: Mapping[str, Any], end_us: int) -> None:
        if self._finalized:
            return
        self._finalized = True
        for f in self._files.values():
            f.close()
        self.write_aux("diagnostics.json", dict(summary))
        self._manifest.update({
            "status": status, "close_reason": reason, "end_us": end_us,
            "files": {n: {"sha256": self._hash[n].hexdigest(), "lines": self._count[n]} for n in self._files},
        })
        self._write_manifest()

    def abandon(self) -> None:
        """Cierra descriptores sin finalizar (simula/gestiona una interrupción): status queda 'open'."""
        for f in self._files.values():
            try:
                f.close()
            except Exception:  # noqa: BLE001
                pass
        self._finalized = True


class RunReader:
    def __init__(self, path: str, *, require_complete: bool = True):
        self.dir = path
        mpath = os.path.join(path, "manifest.json")
        if not os.path.isfile(mpath):
            raise IncompleteRunError("falta manifest.json", "no_manifest")
        with open(mpath, encoding="utf-8") as fh:
            self.manifest = loads(fh.read())
        fmt = self.manifest.get("format", "")
        if not isinstance(fmt, str) or fmt.partition("/")[0] != "josvision.run":
            raise ContractError("no es una ejecución JosVision", "bad_format")
        if fmt.partition("/")[2] != "1":
            raise UnsupportedVersion(f"formato de ejecución no soportado: {fmt}")
        if require_complete:
            self.verify()

    def verify(self) -> None:
        st = self.manifest.get("status")
        if st != "complete":
            raise IncompleteRunError(f"la ejecución no está completa (status={st!r})", "not_complete")
        files = self.manifest.get("files") or {}
        for name in ("samples.jsonl", "events.jsonl"):
            meta = files.get(name)
            p = os.path.join(self.dir, name)
            if meta is None or not os.path.isfile(p):
                raise IncompleteRunError(f"falta {name}", "missing_file")
            h, n = hashlib.sha256(), 0
            with open(p, "rb") as fh:
                for line in fh:
                    h.update(line)
                    n += 1
            if h.hexdigest() != meta["sha256"] or n != meta["lines"]:
                raise IncompleteRunError(f"{name} no coincide con el manifiesto (alterado o truncado)", "checksum_mismatch")

    def _lines(self, name: str) -> Iterator[Any]:
        with open(os.path.join(self.dir, name), encoding="utf-8") as fh:
            for i, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    yield loads(line)
                except ContractError as exc:
                    raise ContractError(f"{name}:{i}: {exc}", exc.code) from exc

    def iter_samples(self) -> Iterator:
        for d in self._lines("samples.jsonl"):
            if isinstance(d, Mapping) and str(d.get("schema", "")).startswith("josvision.tick"):
                yield Tick(int(d["tick_us"]))
            else:
                yield Observation.from_dict(d)

    def iter_events(self) -> Iterator[Event]:
        for d in self._lines("events.jsonl"):
            yield Event.from_dict(d)
