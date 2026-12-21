#!/usr/bin/env python3
"""Manifiesto tecnico reproducible de JosVision (COR-08).

Distingue y fija:
  * revision Git del conjunto (HEAD)
  * revision de codigo cargado (labui: versioning.capture_loaded)
  * fingerprint del runtime (RuntimeMarker.capture)
  * fingerprint del laboratorio (versioning)
  * version + hash del modelo autorizado
  * version del perfil GENERAL_REALTIME

Uso:
  python3 labs/josvision/tools/technical_manifest.py [--out <json>]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
RUNTIME_SRC = os.path.join(REPO, "packages", "josvision-runtime", "src")
JOSVISION_SRC = os.path.join(REPO, "packages", "josvision", "src")
LAB_SRC = os.path.join(LAB, "src")
for p in (RUNTIME_SRC, JOSVISION_SRC, LAB_SRC):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _git_head(root: str) -> str:
    try:
        out = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def build_manifest(repo_root: str = REPO) -> dict:
    manifest = {"schema": "josvision.technical-manifest/1", "repo_root": repo_root}
    manifest["git_revision"] = _git_head(repo_root)
    try:
        from josvision_runtime.revision import RuntimeMarker
        marker = RuntimeMarker.capture(repo_root, ["packages/josvision-runtime/src/josvision_runtime"],
                                       component="josvision-runtime")
        manifest["runtime"] = {"revision": marker.revision, "fingerprint": marker.fingerprint}
    except Exception as exc:  # noqa: BLE001
        manifest["runtime"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        from josvision_lab import versioning
        loaded = versioning.capture_loaded(repo_root)
        manifest["labui"] = {"revision": loaded["revision"], "fingerprint": loaded["fingerprint"]}
    except Exception as exc:  # noqa: BLE001
        manifest["labui"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        from josvision_runtime.inference import POSE_LANDMARKER_LITE_SHA256
        model = os.path.join(repo_root, "labs", "josvision", "src", "josvision_lab",
                             "labui-assets", "pose_landmarker_lite.task")
        manifest["model"] = {
            "name": "pose_landmarker_lite", "version": "pose_landmarker_lite/float16/1",
            "path": "labs/josvision/src/josvision_lab/labui-assets/pose_landmarker_lite.task",
            "sha256": _sha256(model) if os.path.isfile(model) else None,
            "expected_sha256": POSE_LANDMARKER_LITE_SHA256,
            "hash_ok": (os.path.isfile(model) and _sha256(model) == POSE_LANDMARKER_LITE_SHA256),
        }
    except Exception as exc:  # noqa: BLE001
        manifest["model"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        from josvision_runtime.profiles import get_profile, profile_summary
        manifest["profile"] = profile_summary(get_profile("GENERAL_REALTIME"))
    except Exception as exc:  # noqa: BLE001
        manifest["profile"] = {"error": f"{type(exc).__name__}: {exc}"}
    blob = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    manifest["fingerprint"] = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    return manifest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default="")
    ap.add_argument("--repo-root", default=REPO)
    args = ap.parse_args(argv)
    manifest = build_manifest(args.repo_root)
    text = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
