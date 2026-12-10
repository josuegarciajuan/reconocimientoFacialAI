#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Aplica el VLM local SOLO a la cola de fusiones pendientes (F4.2.3).

Nunca inline, nunca en el nacimiento. Lee `motor/merge_candidates/<local>.json`
y pide a Ollama un veredicto MISMA/DISTINTA/DUDA por par. Solo un "misma" muy
seguro y sin coexistencia permite fusionar, y siempre por la vía oficial
(`consolidar_nacidos._merge_pair`).

Mientras no haya recortes por persona accesibles, el script NO fusiona nada:
informa y deja el par para el barrido. Sin `--apply` es dry-run.
Si `RF_VLM_OFFLINE_MERGE=0`, no hace nada.

Uso:
    python tools/vlm_merge_pending.py --ruta . --local 1 [--apply]
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")))

from motor.core.config import Config  # noqa: E402
from motor.core import vlm_offline  # noqa: E402


def _ollama_compare(cfg):
    """Proveedor Ollama: compara dos imágenes y devuelve veredicto."""
    def _cmp(a: str, b: str) -> dict:
        try:
            import requests
            with open(a, "rb") as fa:
                ia = base64.b64encode(fa.read()).decode("ascii")
            with open(b, "rb") as fb:
                ib = base64.b64encode(fb.read()).decode("ascii")
            prompt = ("Responde SOLO con una palabra: MISMA si las dos imágenes "
                      "son la misma persona, DISTINTA si no, DUDA si no lo sabes.")
            r = requests.post(
                str(getattr(cfg, "vlm_base_url", "http://localhost:11434")
                    ).rstrip("/") + "/api/generate",
                json={"model": str(getattr(cfg, "vlm_model", "qwen2.5vl:3b")),
                      "prompt": prompt, "images": [ia, ib], "stream": False},
                timeout=float(getattr(cfg, "vlm_timeout_s", 90.0)))
            txt = str((r.json() or {}).get("response", "")).upper()
            if "MISMA" in txt:
                return {"verdict": "same", "confidence": 0.95}
            if "DISTINTA" in txt:
                return {"verdict": "different", "confidence": 0.95}
            return {"verdict": "unknown", "confidence": 0.0}
        except Exception:  # noqa: BLE001 — sin VLM no decide
            return {"verdict": "unknown", "confidence": 0.0}
    return _cmp


def _crop_for(ruta: str, local: str, cod: str) -> str | None:
    """Primer recorte disponible de una persona (portraits/caras_procesadas)."""
    for base in (os.path.join(ruta, "motor", "portraits", local, cod),
                 os.path.join(ruta, "admin", "caras_procesadas")):
        if not os.path.isdir(base):
            continue
        for name in sorted(os.listdir(base)):
            if name.lower().endswith((".jpg", ".jpeg", ".png")):
                return os.path.join(base, name)
    return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="VLM offline para fusiones")
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local", default="1")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    cfg = Config.from_env(args.ruta)
    if not vlm_offline.enabled(cfg):
        print("RF_VLM_OFFLINE_MERGE=0: nada que hacer")
        return 0
    path = os.path.join(args.ruta, "motor", "merge_candidates",
                        f"{args.local}.json")
    if not os.path.isfile(path):
        print("sin cola de fusiones")
        return 0
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    cmp = _ollama_compare(cfg)
    applied = 0
    for c in data.get("candidates") or []:
        ca = _crop_for(args.ruta, args.local, str(c.get("src")))
        cb = _crop_for(args.ruta, args.local, str(c.get("dst")))
        res = vlm_offline.decide(cfg, cmp, ca, cb)
        print(c.get("src"), "->", c.get("dst"), res)
        if res.get("merge") and args.apply:
            from motor.consolidar_nacidos import _merge_pair
            from motor.core.store import FaceStore
            store = FaceStore(os.path.join(
                args.ruta, "motor/bbdd_reconocimiento", args.local,
                "face_enc_v2"))
            if _merge_pair(args.ruta, args.local, store, str(c["src"]),
                           str(c["dst"]), op="merge_vlm", cfg=cfg):
                applied += 1
    print(f"aplicadas={applied}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
