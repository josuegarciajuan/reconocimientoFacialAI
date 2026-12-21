#!/usr/bin/env python3
"""Verifica que el proceso rf-labui sirve la revision REALMENTE cargada.

Un `systemctl is-active` o un `git pull` correcto no prueban que el proceso haya
cargado el codigo nuevo. Este verificador consulta el estado del servidor
(``/api/status``) y compara lo que el proceso capturo al arrancar
(``env.loaded``) con el checkout actual.

Codigos de salida:
  0  revision cargada == checkout
  1  proceso obsoleto (revision o huella distinta)
  2  no se pudo consultar el estado
  3  el estado no incluye la marca de revision cargada
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request


def _load_status(url: str, timeout: float) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def check_status(status: dict, repo_root: str | None) -> dict:
    env = status.get("env") or {}
    loaded = env.get("loaded")
    if not isinstance(loaded, dict) or "revision" not in loaded:
        return {"ok": False, "code": 3, "reason": "loaded_marker_missing",
                "loaded": None, "check": None}
    check = env.get("loaded_check")
    if repo_root:
        # Se recalcula contra el disco: no se confia en un check guardado por el propio servidor.
        sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))
        from josvision_lab import versioning
        check = versioning.compare_loaded(loaded, repo_root)
    if not isinstance(check, dict):
        return {"ok": False, "code": 3, "reason": "loaded_check_missing",
                "loaded": loaded, "check": None}
    ok = bool(check.get("ok"))
    return {"ok": ok, "code": 0 if ok else 1,
            "reason": "" if ok else ("revision_mismatch" if check.get("revision_mismatch")
                                     else "fingerprint_mismatch"),
            "loaded": loaded, "check": check}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default="http://127.0.0.1:8790/rf/lab/api/status")
    ap.add_argument("--status-file", help="lee el estado de un fichero JSON (pruebas/offline)")
    ap.add_argument("--repo-root", default=None)
    ap.add_argument("--timeout", type=float, default=5.0)
    args = ap.parse_args(argv)
    try:
        if args.status_file:
            with open(args.status_file, encoding="utf-8") as fh:
                status = json.load(fh)
        else:
            status = _load_status(args.url, args.timeout)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "code": 2, "reason": f"unreachable: {type(exc).__name__}"}))
        return 2
    result = check_status(status, args.repo_root)
    print(json.dumps(result, ensure_ascii=False))
    return int(result["code"])


if __name__ == "__main__":
    sys.exit(main())
