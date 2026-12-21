#!/usr/bin/env python3
"""Renovacion tecnica auditada de la preparacion de un gate (COR-08).

No edita lab-state.json a mano: usa la operacion de dominio
``LabStore.renew_gate_ready``, que conserva historial, no fabrica rechazos ni
decisiones humanas y exige revision, fingerprint, checks y motivo.

Uso:
  python3 labs/josvision/tools/renew_gate.py --gate GL \
      --state /var/lib/josvision-labui/lab-state.json \
      --revision <git sha> --manifest <manifest.json> \
      --check "pytest runtime 95 passed" --check "pytest lab N passed" \
      --reason "revision tecnica vigente tras COR-01..COR-08"
"""
from __future__ import annotations

import argparse
import json
import os
import sys

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
for p in (os.path.join(REPO, "packages", "josvision", "src"),
          os.path.join(REPO, "packages", "josvision-runtime", "src"),
          os.path.join(LAB, "src")):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)

from josvision_lab.labui.store import LabError, LabStore  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--gate", required=True)
    ap.add_argument("--state", default="/var/lib/josvision-labui/lab-state.json")
    ap.add_argument("--revision", required=True)
    ap.add_argument("--manifest", default="",
                    help="manifest.json de technical_manifest.py (fingerprint + componentes)")
    ap.add_argument("--fingerprint", default="")
    ap.add_argument("--check", action="append", default=[])
    ap.add_argument("--note", default="")
    ap.add_argument("--reason", required=True)
    ap.add_argument("--actor", default="opencode")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    components = {}
    fingerprint = args.fingerprint
    if args.manifest:
        with open(args.manifest, encoding="utf-8") as fh:
            manifest = json.load(fh)
        fingerprint = fingerprint or str(manifest.get("fingerprint") or "")
        components = {
            "git_revision": manifest.get("git_revision"),
            "runtime_fingerprint": (manifest.get("runtime") or {}).get("fingerprint"),
            "labui_fingerprint": (manifest.get("labui") or {}).get("fingerprint"),
            "model_sha256": (manifest.get("model") or {}).get("sha256"),
            "model_hash_ok": (manifest.get("model") or {}).get("hash_ok"),
            "profile_version": (manifest.get("profile") or {}).get("version"),
        }
    if args.dry_run:
        print(json.dumps({"ok": True, "dry_run": True, "gate": args.gate,
                          "revision": args.revision, "fingerprint": fingerprint,
                          "checks": args.check, "reason": args.reason,
                          "components": components}, ensure_ascii=False, indent=2))
        return 0
    store = LabStore(args.state)
    try:
        ready = store.renew_gate_ready(
            args.gate, revision=args.revision, checks=args.check, notes=args.note,
            actor=args.actor, fingerprint=fingerprint, components=components,
            reason=args.reason)
    except LabError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "message": exc.message},
                         ensure_ascii=False))
        return 1
    snap = store.status({})
    gates = {g["id"]: g["status"] for g in snap["gates"]}
    print(json.dumps({"ok": True, "ready": ready, "current_gate": snap["current_gate"],
                      "gate_states": gates}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
