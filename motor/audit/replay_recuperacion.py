#!/usr/bin/env python3
"""Orquestador determinista A0–A3 de replay de recuperación (sin producción).

Este módulo **no** ejecuta el motor real, no abre BD, no usa red/RTSP y no
deserializa pickles.  Reproduce, de forma determinista y auditable, las
variantes A0/A1/A2/A3 sobre *fixtures sintéticas* JSON documentadas más abajo.
Es una herramienta de orquestación/evaluación histórica: no sustituye una
ejecución real con modelos y no afirma métricas de producción.

Garantías
---------
- Reloj congelado tomado del manifiesto (nunca ``time.time()``).
- Galería aislada: cada variante recibe copias profundas independientes; en
  modo ``paired`` cada paso parte del mismo snapshot congelado; en modo
  ``chronological`` cada variante evoluciona su propia copia.
- Sin mutación de originales: los ficheros de entrada son solo lectura y se
  verifican sus hashes antes/después.
- Workdir exclusivo (se crea con ``mkdir`` y falla si ya existe) fuera de la
  galería/originales/rutas reales de producción.
- Sin ``--apply`` ni escritura en BD/producción.
- Determinismo por semilla, orden ``(ts, step_id)`` y desempate por hash
  estable; mismo manifiesto+semilla => mismo JSON.
- Manifiesto validado: partición sin fuga, embargo temporal, galería de
  referencia estrictamente anterior a cada query (sin futuro), etiquetas
  humanas seudónimas.

Para ejecutar desde CLI (contrato de §13.2 del plan)::

    python3 -m motor.audit.replay_recuperacion \\
      --manifest "$RF_EVAL_MANIFEST" \\
      --gallery-snapshot "$RF_EVAL_GALLERY" \\
      --labels "$RF_EVAL_LABELS" \\
      --variants A0,A1,A2,A3 \\
      --mode paired \\
      --seed 7 \\
      --work-dir "$RF_EVAL_RUN_DIR" \\
      --out "$RF_EVAL_PAIRED_REPORT"

Formatos de fixtures sintéticas
------------------------------
Todos son JSON UTF-8 (nunca ``.pkl``/``.pickle``; se rechaza el magic pickle).
Las rutas de etiquetas/galería se pasan por CLI; el manifiesto referencia la
fixture relativa a su propio directorio (o absoluta).

**Manifiesto** (``schema`` obligatorio)::

    {
      "schema": "rf.replay_recuperacion.manifest.v1",
      "version": 1,
      "fixture": "fixture.json",
      "fixture_sha256": "<opcional: hash esperado del fixture>",
      "gallery_snapshot_sha256": "<opcional>",
      "labels_sha256": "<opcional>",
      "embargo_s": 0.0,              # separación temporal mínima
      "max_originals": 5,            # tope de originales distintos en A2/A3
      "umbral_aceptacion": 0.0,      # umbral facial congelado A0–A3
      "min_casos_independientes": 20 # muestra mínima para no bloquear
    }

**Fixture** (evidencia observada; NO contiene la etiqueta de verdad)::

    {
      "schema": "rf.replay_recuperacion.fixture.v1",
      "steps": [
        {
          "step_id": "s1",          # único
          "pass_id": "p1",
          "ts": 1000.0,             # instante congelado de la query
          "partition": "fit",       # "fit" | "validation"
          "track_id": "t1",         # opcional; agrupa anti-fuga
          "visit_id": "v1",         # opcional; agrupa anti-fuga
          "sequence_id": "q1",      # opcional; agrupa anti-fuga
          "camera_id": "cam-1",     # opcional
          "local_id": "1",          # opcional
          "publicado": true,        # opcional (default true)
          "consumido": true,        # opcional (default = publicado)
          "resuelto": null,         # opcional (default = hubo asignación)
          "mezcla": false,          # opcional, evento sintético conocido
          "duplicado": false,       # opcional, evento sintético conocido
          "explicacion": null,      # opcional, para regresión justificada
          "revisado": false,        # opcional, revisión humana de la regresión
          "recuperable": true,      # opcional, verdad de recuperabilidad
          "incertidumbre_temporal_ms": null,
          "originales_disponibles": null,
          "frames": [
            {
              "frame_id": "f1",
              "original_id": "orig-1",   # default frame_id
              "image_sha256": null,      # si existe, clave anti-repetición
              "ts_offset": 0.0,          # ts del frame = step.ts + offset
              "face_present": true,
              "decodable": true,
              "candidate_persona": "PSEUDO-A",  # Top-1 facial observado
              "candidatos": ["PSEUDO-A", "PSEUDO-B"],  # ranking opcional
              "score": 0.9,
              "appearance_agrees": false,
              "clothing_compatible": false,
              "clothing_incompatible": false,
              "contextual_persona": null
            }
          ]
        }
      ]
    }

**Galería congelada** (snapshot inicial; toda entrada debe ser estrictamente
anterior a todas las queries con el embargo aplicado)::

    {
      "schema": "rf.replay_recuperacion.gallery.v1",
      "entries": [
        {"entry_id": "g1", "persona_id": "PSEUDO-A", "ts": 900.0}
      ]
    }

**Etiquetas humanas seudónimas** (verdad usada solo para medir, nunca para
decidir)::

    {
      "schema": "rf.replay_recuperacion.labels.v1",
      "labels": [
        {"step_id": "s1", "persona_id": "PSEUDO-A",
         "identificable": true, "dudosa": false, "recuperable": true},
        {"step_id": "s2", "persona_id": null, "identificable": false}
      ]
    }

También se acepta ``"labels": {"s1": "PSEUDO-A", "s2": null}`` como forma
abreviada (se normaliza a la lista anterior).

Políticas sintéticas de las variantes (modelo determinista del fixture)
-----------------------------------------------------------------------
A0 usa solo el primer frame tal como viene listado (comportamiento legado).
A1 selecciona el primer frame utilizable por ``(ts, frame_id)`` (un único
candidato; corrige reloj/decode/cola/material). A2 considera hasta
``max_originals`` originales distintos (deduplicados por ``image_sha256`` u
``original_id``; una imagen repetida no cuenta dos veces), exige consenso de
candidato y no promueve si hay dos candidatos distintos. A3 aplica A2 y, solo
si A2 no asigna, admite corroboración contextual restringida cuando hay un
único ``contextual_persona`` con ``appearance_agrees`` y
``clothing_compatible``, sin ``clothing_incompatible``, sin candidato facial
distinto, y con ancla previa en la galería disponible. La configuración
facial (umbral y snapshot) es la misma en A0–A3.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import sys
from typing import Any

from . import recovery_report as rr

VERSION = 1

MANIFEST_SCHEMA = "rf.replay_recuperacion.manifest.v1"
FIXTURE_SCHEMA = "rf.replay_recuperacion.fixture.v1"
GALLERY_SCHEMA = "rf.replay_recuperacion.gallery.v1"
LABELS_SCHEMA = "rf.replay_recuperacion.labels.v1"
OUTPUT_SCHEMA = "rf.replay_recuperacion.report.v1"

VARIANTES = ("A0", "A1", "A2", "A3")
MODOS = ("paired", "chronological")
PARTICIONES = ("fit", "validation")

DEFAULT_MAX_ORIGINALS = 5
DEFAULT_EMBARGO_S = 0.0
DEFAULT_UMBRAL = 0.0
DEFAULT_MIN_CASOS = rr.DEFAULT_MIN_CASOS_INDEPENDIENTES

REPO_ROOT = os.path.realpath(os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..")))
RUTAS_PROHIBIDAS_FIJAS = (
    REPO_ROOT,
    "/root/reconocimientoFacial",
    "/tmp/rf_replay",
)

NOMBRES_DIR_PROTEGIDOS = frozenset({
    "galeria", "gallery", "originales", "originals", "data",
    "inputs", "fixtures", "banco",
})


class ReplayError(ValueError):
    """Error base de replay."""


class ManifiestoInvalido(ReplayError):
    """Manifiesto/fixture/etiquetas inválidos o con fuga/futuro."""


class AislamientoInvalido(ReplayError):
    """Workdir/salida fuera de las reglas de aislamiento."""


# ---------------------------------------------------------------------------
# Utilidades de ficheros / hashing
# ---------------------------------------------------------------------------


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hash_archivo(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for bloque in iter(lambda: fh.read(1 << 20), b""):
            h.update(bloque)
    return h.hexdigest()


def hash_canonico(obj: Any) -> str:
    texto = json.dumps(obj, sort_keys=True, ensure_ascii=False,
                       separators=(",", ":"), default=str)
    return hash_bytes(texto.encode("utf-8"))


def cargar_json_seguro(path: str, descripcion: str = "json") -> Any:
    """Carga JSON sin deserializar pickle ni formatos ejecutables."""
    if not path:
        raise ManifiestoInvalido(f"{descripcion}: ruta vacía")
    ext = os.path.splitext(path)[1].lower()
    if ext in (".pkl", ".pickle", ".npy", ".pt", ".pth"):
        raise ManifiestoInvalido(
            f"{descripcion}: formato no seguro/no permitido ({ext}); solo JSON")
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        raise ManifiestoInvalido(f"{descripcion}: no se pudo leer: {exc}") from exc
    if data[:1] == b"\x80":
        raise ManifiestoInvalido(
            f"{descripcion}: posible pickle/format binario no permitido")
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifiestoInvalido(f"{descripcion}: JSON inválido: {exc}") from exc


def _es_numero(x: Any) -> bool:
    return (isinstance(x, (int, float)) and not isinstance(x, bool)
            and math.isfinite(float(x)))


def _texto(x: Any) -> str | None:
    if x is None:
        return None
    s = str(x).strip()
    return s or None


def _bool(x: Any, default: bool = False) -> bool:
    if x is None:
        return default
    if isinstance(x, bool):
        return x
    return bool(x)


def _hash_galeria(entries: list[dict]) -> str:
    norm = sorted(
        ({"entry_id": e.get("entry_id"), "persona_id": e.get("persona_id"),
          "ts": float(e.get("ts", 0.0))} for e in entries or []),
        key=lambda e: (str(e.get("ts")), str(e.get("entry_id"))))
    return hash_canonico(norm)


# ---------------------------------------------------------------------------
# Aislamiento de workdir/salida
# ---------------------------------------------------------------------------


def rutas_protegidas_para_entradas(paths: list[str]) -> list[str]:
    """Raíces que un workdir/salida no puede igualar ni contener."""
    roots: list[str] = list(RUTAS_PROHIBIDAS_FIJAS)
    for p in paths:
        if not p:
            continue
        rp = os.path.realpath(os.path.abspath(p))
        roots.append(rp)
        if os.path.isdir(rp):
            roots.append(rp)
            continue
        parent = os.path.dirname(rp)
        if os.path.basename(parent).lower() in NOMBRES_DIR_PROTEGIDOS:
            roots.append(parent)
        if parent.startswith(REPO_ROOT + os.sep) or parent == REPO_ROOT:
            roots.append(parent)
    # Deduplicar preservando orden.
    vistos = set()
    salida = []
    for r in roots:
        r2 = os.path.realpath(os.path.abspath(r))
        if r2 not in vistos:
            vistos.add(r2)
            salida.append(r2)
    return salida


def _esta_dentro_de(path: str, raiz: str) -> bool:
    p = os.path.realpath(os.path.abspath(path))
    r = os.path.realpath(os.path.abspath(raiz))
    return p == r or p.startswith(r + os.sep)


def validar_workdir(workdir: str, *, rutas_protegidas: list[str] | None = None,
                    crear: bool = True) -> str:
    """Valida y crea (``mkdir`` exclusivo) el directorio de ejecución."""
    if not workdir or not isinstance(workdir, str):
        raise AislamientoInvalido("workdir vacío")
    real = os.path.realpath(os.path.abspath(workdir))
    if real == os.sep:
        raise AislamientoInvalido("workdir no puede ser la raíz del sistema")
    protected = list(rutas_protegidas or []) + list(RUTAS_PROHIBIDAS_FIJAS)
    for root in protected:
        if _esta_dentro_de(real, root):
            raise AislamientoInvalido(
                "workdir dentro/igual a ruta protegida (galería/originales/"
                "raíz real)")
    # Evitar el directorio temporal fijo compartido y cualquier hijo suyo.
    if _esta_dentro_de(real, "/tmp/rf_replay"):
        raise AislamientoInvalido("workdir no puede usar /tmp/rf_replay")
    if os.path.lexists(workdir):
        raise AislamientoInvalido(
            "workdir ya existe: debe ser un directorio exclusivo nuevo")
    if crear:
        parent = os.path.dirname(real)
        os.makedirs(parent, exist_ok=True)
        try:
            os.mkdir(real)
        except FileExistsError as exc:
            raise AislamientoInvalido(
                "workdir creado por otra sesión; exclusividad violada") from exc
    return real


def validar_salida(path: str, *, rutas_protegidas: list[str]) -> str:
    if not path:
        raise AislamientoInvalido("salida vacía")
    real = os.path.realpath(os.path.abspath(path))
    for root in rutas_protegidas:
        if _esta_dentro_de(real, root):
            raise AislamientoInvalido(
                "la salida no puede quedar dentro de galería/originales/"
                "repo/producción")
    return real


# ---------------------------------------------------------------------------
# Carga y validación de manifiesto/fixture/galería/etiquetas
# ---------------------------------------------------------------------------


def _normalizar_label(entrada: Any) -> dict:
    if not isinstance(entrada, dict):
        raise ManifiestoInvalido("etiqueta inválida: se esperaba objeto")
    step_id = _texto(entrada.get("step_id"))
    if not step_id:
        raise ManifiestoInvalido("etiqueta sin step_id")
    persona = _texto(entrada.get("persona_id"))
    identificable = _bool(entrada.get("identificable"),
                          default=persona is not None)
    if identificable and persona is None:
        raise ManifiestoInvalido(
            f"etiqueta {step_id}: identificable=true sin persona_id")
    rec = entrada.get("recuperable")
    return {
        "step_id": step_id,
        "persona_id": persona,
        "identificable": bool(identificable),
        "dudosa": _bool(entrada.get("dudosa"), False),
        "recuperable": None if rec is None else bool(rec),
    }


def _normalizar_labels(data: Any) -> dict[str, dict]:
    if not isinstance(data, dict):
        raise ManifiestoInvalido("labels: se esperaba objeto JSON")
    if data.get("schema") != LABELS_SCHEMA:
        raise ManifiestoInvalido(
            f"labels: schema inválido (esperado {LABELS_SCHEMA})")
    crudo = data.get("labels")
    salida: dict[str, dict] = {}
    if isinstance(crudo, list):
        for e in crudo:
            n = _normalizar_label(e)
            if n["step_id"] in salida:
                raise ManifiestoInvalido(
                    f"labels: step_id duplicado {n['step_id']}")
            salida[n["step_id"]] = n
    elif isinstance(crudo, dict):
        for sid, val in crudo.items():
            if isinstance(val, dict):
                e = dict(val)
                e.setdefault("step_id", sid)
                n = _normalizar_label(e)
            else:
                n = _normalizar_label({"step_id": sid, "persona_id": val})
            if n["step_id"] in salida:
                raise ManifiestoInvalido(f"labels: step_id duplicado {sid}")
            salida[n["step_id"]] = n
    else:
        raise ManifiestoInvalido("labels: campo labels ausente/inválido")
    return salida


def _normalizar_frames(step_id: str, frames_crudos: Any) -> list[dict]:
    if frames_crudos is None:
        frames_crudos = []
    if not isinstance(frames_crudos, list):
        raise ManifiestoInvalido(f"step {step_id}: frames debe ser lista")
    frames: list[dict] = []
    vistos_id: set[str] = set()
    for i, f in enumerate(frames_crudos):
        if not isinstance(f, dict):
            raise ManifiestoInvalido(f"step {step_id}: frame inválido")
        frame_id = _texto(f.get("frame_id")) or f"{step_id}-f{i}"
        if frame_id in vistos_id:
            raise ManifiestoInvalido(
                f"step {step_id}: frame_id duplicado {frame_id}")
        vistos_id.add(frame_id)
        original_id = _texto(f.get("original_id")) or frame_id
        image_sha = _texto(f.get("image_sha256"))
        ts_offset = f.get("ts_offset", 0.0)
        if not _es_numero(ts_offset):
            raise ManifiestoInvalido(
                f"step {step_id}/{frame_id}: ts_offset inválido")
        candidato = _texto(f.get("candidate_persona"))
        cands_crudos = f.get("candidatos")
        candidatos: list[str] = []
        if isinstance(cands_crudos, list):
            for c in cands_crudos:
                t = _texto(c)
                if t is not None and t not in candidatos:
                    candidatos.append(t)
        if candidato is not None:
            if not candidatos or candidatos[0] != candidato:
                candidatos = [candidato] + [c for c in candidatos
                                            if c != candidato]
        elif candidatos:
            candidato = candidatos[0]
        score = f.get("score", 1.0)
        if not _es_numero(score):
            raise ManifiestoInvalido(
                f"step {step_id}/{frame_id}: score inválido")
        frames.append({
            "frame_id": frame_id,
            "original_id": original_id,
            "image_sha256": image_sha,
            "clave_original": image_sha or original_id,
            "ts_offset": float(ts_offset),
            "face_present": _bool(f.get("face_present"), False),
            "decodable": _bool(f.get("decodable"), True),
            "candidate_persona": candidato,
            "candidatos": candidatos,
            "score": float(score),
            "appearance_agrees": _bool(f.get("appearance_agrees"), False),
            "clothing_compatible": _bool(f.get("clothing_compatible"), False),
            "clothing_incompatible": _bool(
                f.get("clothing_incompatible"), False),
            "contextual_persona": _texto(f.get("contextual_persona")),
            "_indice": i,
        })
    return frames


def _normalizar_steps(fixture: Any) -> tuple[list[dict], dict]:
    if not isinstance(fixture, dict):
        raise ManifiestoInvalido("fixture: se esperaba objeto JSON")
    if fixture.get("schema") != FIXTURE_SCHEMA:
        raise ManifiestoInvalido(
            f"fixture: schema inválido (esperado {FIXTURE_SCHEMA})")
    steps_crudos = fixture.get("steps")
    if not isinstance(steps_crudos, list):
        raise ManifiestoInvalido("fixture: steps debe ser lista")
    steps: list[dict] = []
    vistos: set[str] = set()
    for s in steps_crudos:
        if not isinstance(s, dict):
            raise ManifiestoInvalido("fixture: step inválido")
        step_id = _texto(s.get("step_id"))
        if not step_id:
            raise ManifiestoInvalido("fixture: step sin step_id")
        if step_id in vistos:
            raise ManifiestoInvalido(f"fixture: step_id duplicado {step_id}")
        vistos.add(step_id)
        ts = s.get("ts")
        if not _es_numero(ts):
            raise ManifiestoInvalido(f"step {step_id}: ts inválido")
        pasada = _texto(s.get("pass_id")) or step_id
        partition = _texto(s.get("partition"))
        if partition not in PARTICIONES:
            raise ManifiestoInvalido(
                f"step {step_id}: partition debe ser fit|validation")
        frames = _normalizar_frames(step_id, s.get("frames"))
        incert = s.get("incertidumbre_temporal_ms")
        if incert is not None and not _es_numero(incert):
            raise ManifiestoInvalido(
                f"step {step_id}: incertidumbre_temporal_ms inválido")
        orig_disp = s.get("originales_disponibles")
        if orig_disp is not None and (
                isinstance(orig_disp, bool)
                or not isinstance(orig_disp, int) or orig_disp < 0):
            raise ManifiestoInvalido(
                f"step {step_id}: originales_disponibles inválido")
        step = {
            "step_id": step_id,
            "pass_id": pasada,
            "ts": float(ts),
            "partition": partition,
            "track_id": _texto(s.get("track_id")),
            "visit_id": _texto(s.get("visit_id")),
            "sequence_id": _texto(s.get("sequence_id")),
            "camera_id": _texto(s.get("camera_id")),
            "local_id": _texto(s.get("local_id")),
            "publicado": _bool(s.get("publicado"), True),
            "consumido": s.get("consumido"),
            "resuelto": s.get("resuelto"),
            "mezcla": _bool(s.get("mezcla"), False),
            "duplicado": _bool(s.get("duplicado"), False),
            "explicacion": _texto(s.get("explicacion")),
            "revisado": _bool(s.get("revisado"), False),
            "recuperable": (None if s.get("recuperable") is None
                            else _bool(s.get("recuperable"), False)),
            "incertidumbre_temporal_ms": (
                None if incert is None else float(incert)),
            "originales_disponibles": orig_disp,
            "frames": frames,
        }
        steps.append(step)
    info = {
        "pasos_total": len(steps),
        "fit": sum(1 for s in steps if s["partition"] == "fit"),
        "validation": sum(1 for s in steps
                          if s["partition"] == "validation"),
    }
    return steps, info


def _normalizar_galeria(data: Any) -> list[dict]:
    if not isinstance(data, dict):
        raise ManifiestoInvalido("gallery: se esperaba objeto JSON")
    if data.get("schema") != GALLERY_SCHEMA:
        raise ManifiestoInvalido(
            f"gallery: schema inválido (esperado {GALLERY_SCHEMA})")
    entries_crudas = data.get("entries")
    if not isinstance(entries_crudas, list):
        raise ManifiestoInvalido("gallery: entries debe ser lista")
    entries: list[dict] = []
    vistos: set[str] = set()
    for e in entries_crudas:
        if not isinstance(e, dict):
            raise ManifiestoInvalido("gallery: entrada inválida")
        entry_id = _texto(e.get("entry_id"))
        persona = _texto(e.get("persona_id"))
        ts = e.get("ts")
        if not entry_id or not persona:
            raise ManifiestoInvalido(
                "gallery: entrada requiere entry_id y persona_id")
        if entry_id in vistos:
            raise ManifiestoInvalido(
                f"gallery: entry_id duplicado {entry_id}")
        vistos.add(entry_id)
        if not _es_numero(ts):
            raise ManifiestoInvalido(
                f"gallery: ts inválido en entrada {entry_id}")
        entries.append({
            "entry_id": entry_id,
            "persona_id": persona,
            "ts": float(ts),
        })
    entries.sort(key=lambda e: (e["ts"], e["entry_id"]))
    return entries


def _validar_particiones(steps: list[dict], embargo_s: float) -> dict:
    # 1) Ningún grupo/pista/visita/paso/secuencia puede cruzar particiones.
    for campo in ("track_id", "visit_id", "pass_id", "sequence_id"):
        mapa: dict[str, set[str]] = {}
        for s in steps:
            val = s.get(campo)
            if val is None:
                continue
            mapa.setdefault(str(val), set()).add(s["partition"])
        for val, parts in mapa.items():
            if len(parts) > 1:
                raise ManifiestoInvalido(
                    f"fuga_particion: {campo}={val} aparece en {sorted(parts)}")
    fit = [s for s in steps if s["partition"] == "fit"]
    val = [s for s in steps if s["partition"] == "validation"]
    info = {"fuga_particion": False, "futuro_en_galeria": False,
            "separacion_temporal": True, "embargo_s": embargo_s}
    if fit and val:
        fit_max = max(s["ts"] for s in fit)
        val_min = min(s["ts"] for s in val)
        if fit_max >= val_min:
            raise ManifiestoInvalido(
                "fuga_temporal: fit no es estrictamente anterior a validation")
        if (val_min - fit_max) < embargo_s:
            raise ManifiestoInvalido(
                f"fuga_embargo: separación {val_min - fit_max} < embargo "
                f"{embargo_s}")
    return info


def _validar_galeria_sin_futuro(steps: list[dict], entries: list[dict],
                                embargo_s: float) -> None:
    for s in steps:
        limite = s["ts"] - embargo_s
        for e in entries:
            # Referencia debe ser estrictamente anterior a la query (con embargo).
            if e["ts"] >= limite:
                raise ManifiestoInvalido(
                    f"futuro_en_galeria: entrada {e['entry_id']} ts={e['ts']} "
                    f"no es anterior a step {s['step_id']} ts={s['ts']} "
                    f"(embargo={embargo_s})")


def validar_entradas(manifest: dict, fixture: Any, gallery: Any,
                     labels: Any) -> dict:
    """Valida manifiesto, fixture, galería y etiquetas; devuelve bundle."""
    if not isinstance(manifest, dict):
        raise ManifiestoInvalido("manifest: se esperaba objeto JSON")
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise ManifiestoInvalido(
            f"manifest: schema inválido (esperado {MANIFEST_SCHEMA})")
    if manifest.get("version") != VERSION:
        raise ManifiestoInvalido(
            f"manifest: version no soportada {manifest.get('version')}")
    embargo = manifest.get("embargo_s", DEFAULT_EMBARGO_S)
    if not _es_numero(embargo) or float(embargo) < 0:
        raise ManifiestoInvalido("manifest: embargo_s inválido")
    embargo = float(embargo)
    max_orig = manifest.get("max_originals", DEFAULT_MAX_ORIGINALS)
    if isinstance(max_orig, bool) or not isinstance(max_orig, int) \
            or max_orig < 1:
        raise ManifiestoInvalido("manifest: max_originals inválido")
    umbral = manifest.get("umbral_aceptacion", DEFAULT_UMBRAL)
    if not _es_numero(umbral):
        raise ManifiestoInvalido("manifest: umbral_aceptacion inválido")
    min_casos = manifest.get("min_casos_independientes", DEFAULT_MIN_CASOS)
    if isinstance(min_casos, bool) or not isinstance(min_casos, int) \
            or min_casos < 0:
        raise ManifiestoInvalido(
            "manifest: min_casos_independientes inválido")

    steps, info = _normalizar_steps(fixture)
    entries = _normalizar_galeria(gallery)
    labels_map = _normalizar_labels(labels)
    step_ids = {s["step_id"] for s in steps}
    desconocidos = sorted(set(labels_map) - step_ids)
    if desconocidos:
        raise ManifiestoInvalido(
            f"labels: step_id desconocidos en fixture: {desconocidos[:5]}")

    part_info = _validar_particiones(steps, embargo)
    _validar_galeria_sin_futuro(steps, entries, embargo)

    info.update(part_info)
    info["galeria_entradas"] = len(entries)
    info["etiquetas_total"] = len(labels_map)
    info["etiquetas_ausentes"] = sorted(step_ids - set(labels_map))
    info["ok"] = True
    cfg = {
        "embargo_s": embargo,
        "max_originals": int(max_orig),
        "umbral_aceptacion": float(umbral),
        "min_casos_independientes": int(min_casos),
    }
    return {
        "manifest": manifest,
        "steps": steps,
        "gallery_entries": entries,
        "labels": labels_map,
        "config": cfg,
        "validacion": info,
    }


# ---------------------------------------------------------------------------
# Reloj congelado y políticas sintéticas A0–A3
# ---------------------------------------------------------------------------


class RelojCongelado:
    """Reloj determinista derivado del manifiesto (sin reloj del sistema)."""

    def __init__(self, steps: list[dict]):
        self._ts = {s["step_id"]: s["ts"] for s in steps}

    def ahora(self, step_id: str) -> float:
        return self._ts[step_id]

    def describir(self) -> dict:
        return {
            "tipo": "congelado",
            "fuente": "manifiesto",
            "usa_reloj_sistema": False,
            "pasos": len(self._ts),
        }


def _frames_ordenados(step: dict) -> list[dict]:
    return sorted(step["frames"],
                  key=lambda f: (step["ts"] + f["ts_offset"], f["frame_id"]))


def _dedup_por_original(frames: list[dict]) -> tuple[list[dict], int]:
    """Deduplica originales repetidos (misma imagen no cuenta dos veces)."""
    vistos: set[str] = set()
    salida: list[dict] = []
    duplicados = 0
    for f in frames:
        key = f["clave_original"]
        if key in vistos:
            duplicados += 1
            continue
        vistos.add(key)
        salida.append(f)
    return salida, duplicados


def _candidato_top(frame: dict, umbral: float) -> str | None:
    if not frame["face_present"] or not frame["decodable"]:
        return None
    cand = frame.get("candidate_persona")
    if cand is None:
        return None
    if frame.get("score", 1.0) < umbral:
        return None
    return cand


def _decision_a0(step: dict, umbral: float) -> dict:
    frames = step["frames"]
    if not frames:
        return {"persona": None, "candidatos": [], "razon": "sin_frames",
                "frame": None, "frames_unicos": 0, "frames_duplicados": 0}
    f = frames[0]  # comportamiento legado: siempre el primer frame listado
    cand = _candidato_top(f, umbral)
    return {
        "persona": cand,
        "candidatos": list(f.get("candidatos") or ([cand] if cand else [])),
        "razon": "asignado" if cand else "sin_candidato_a0",
        "frame": f if cand else None,
        "frames_unicos": 1,
        "frames_duplicados": 0,
    }


def _decision_a1(step: dict, umbral: float) -> dict:
    frames = _frames_ordenados(step)
    unicos, dups = _dedup_por_original(frames)
    # A1 corrige reloj/decode y usa el primer frame con cara real en orden
    # temporal, pero sigue con un único candidato (no busca otro original).
    primero = next((f for f in unicos
                    if f["face_present"] and f["decodable"]), None)
    if primero is None:
        return {"persona": None, "candidatos": [], "razon": "sin_cara_a1",
                "frame": None, "frames_unicos": len(unicos),
                "frames_duplicados": dups}
    cand = _candidato_top(primero, umbral)
    if cand is None:
        return {"persona": None, "candidatos": [], "razon": "sin_candidato_a1",
                "frame": None, "frames_unicos": len(unicos),
                "frames_duplicados": dups}
    return {
        "persona": cand,
        "candidatos": list(primero.get("candidatos") or [cand]),
        "razon": "asignado",
        "frame": primero,
        "frames_unicos": len(unicos),
        "frames_duplicados": dups,
    }


def _seleccion_seed(frames: list[dict], step_id: str, seed: int,
                    max_originals: int) -> list[dict]:
    if len(frames) <= max_originals:
        return list(frames)
    orden = sorted(
        frames,
        key=lambda f: (hash_bytes(
            f"{seed}|{step_id}|{f['clave_original']}".encode("utf-8")),
            f["clave_original"], f["frame_id"]))
    return orden[:max_originals]


def _decision_a2(step: dict, umbral: float, seed: int,
                 max_originals: int) -> dict:
    frames = _frames_ordenados(step)
    unicos, dups = _dedup_por_original(frames)
    elegibles = []
    for f in unicos:
        cand = _candidato_top(f, umbral)
        if cand is not None:
            item = dict(f)
            item["_cand_top"] = cand
            elegibles.append(item)
    seleccion = _seleccion_seed(elegibles, step["step_id"], seed,
                                max_originals)
    personajes = []
    for f in seleccion:
        if f["_cand_top"] not in personajes:
            personajes.append(f["_cand_top"])
    if not personajes:
        return {"persona": None, "candidatos": [], "razon": "sin_candidato_a2",
                "frame": None, "frames_unicos": len(unicos),
                "frames_duplicados": dups}
    if len(personajes) > 1:
        return {"persona": None, "candidatos": personajes,
                "razon": "candidato_multiple", "frame": None,
                "frames_unicos": len(unicos), "frames_duplicados": dups}
    persona = personajes[0]
    frame_origen = next(f for f in seleccion if f["_cand_top"] == persona)
    # Recuperado por multiframe si A1 (un candidato) no habría acertado.
    a1 = _decision_a1(step, umbral)
    rec = "multiframe" if a1["persona"] != persona else None
    cands = list(frame_origen.get("candidatos") or [persona])
    return {"persona": persona, "candidatos": cands, "razon": "asignado",
            "frame": frame_origen, "recuperado_por": rec,
            "frames_unicos": len(unicos), "frames_duplicados": dups}


def _decision_a3(step: dict, umbral: float, seed: int, max_originals: int,
                 galeria_disponible: list[dict]) -> dict:
    a2 = _decision_a2(step, umbral, seed, max_originals)
    if a2["persona"] is not None:
        return a2
    frames = _frames_ordenados(step)
    unicos, dups = _dedup_por_original(frames)
    base = {
        "persona": None, "candidatos": list(a2.get("candidatos") or []),
        "razon": a2.get("razon"), "frame": None,
        "frames_unicos": len(unicos), "frames_duplicados": dups,
    }
    # Veto físico/ropa incompatible es prioritario.
    if any(f.get("clothing_incompatible") for f in unicos):
        base["razon"] = "ropa_incompatible"
        return base
    # Candidatos faciales presentes (aunque no aceptados) que contradicen.
    faciales = {
        f["candidate_persona"] for f in unicos
        if f["face_present"] and f["decodable"]
        and f.get("candidate_persona") is not None
    }
    contextos = []
    for f in unicos:
        ctx = f.get("contextual_persona")
        if (ctx is not None and f["face_present"] and f["decodable"]
                and f.get("appearance_agrees")
                and f.get("clothing_compatible")
                and not f.get("clothing_incompatible")):
            contextos.append((ctx, f))
    if not contextos:
        base["razon"] = a2.get("razon") or "sin_contexto"
        return base
    ctx_personas = sorted({c for c, _ in contextos})
    if len(ctx_personas) > 1:
        base["razon"] = "contexto_multiple"
        return base
    ctx = ctx_personas[0]
    if any(fp != ctx for fp in faciales):
        base["razon"] = "candidato_facial_distinto"
        return base
    ancla = any(e.get("persona_id") == ctx
                for e in galeria_disponible)
    if not ancla:
        base["razon"] = "sin_ancla_previa"
        return base
    frame_ctx = next(f for c, f in contextos if c == ctx)
    base.update({
        "persona": ctx,
        "candidatos": [ctx],
        "razon": "asignado_contexto",
        "frame": frame_ctx,
        "recuperado_por": "contexto",
    })
    return base


def _galeria_disponible(entries: list[dict], ts: float,
                        embargo: float) -> list[dict]:
    limite = ts - embargo
    return [e for e in entries if e["ts"] < limite]


# ---------------------------------------------------------------------------
# Replay por variante
# ---------------------------------------------------------------------------


def reproducir_variante(variante: str, steps: list[dict],
                        gallery_entries: list[dict], *,
                        modo: str, seed: int, config: dict) -> dict:
    """Ejecuta una variante de forma aislada y determinista."""
    if variante not in VARIANTES:
        raise ReplayError(f"variante desconocida: {variante}")
    if modo not in MODOS:
        raise ReplayError(f"modo desconocido: {modo}")
    embargo = float(config["embargo_s"])
    max_orig = int(config["max_originals"])
    umbral = float(config["umbral_aceptacion"])

    inicial = copy.deepcopy(gallery_entries)
    galeria_variante = copy.deepcopy(gallery_entries)
    reloj = RelojCongelado(steps)
    # Orden determinista independiente del orden de entrada de la fixture.
    ordenados = sorted(steps, key=lambda s: (s["ts"], s["step_id"]))
    resultados: list[dict] = []

    for step in ordenados:
        paso_id = step["step_id"]
        if modo == "paired":
            galeria_ref = copy.deepcopy(inicial)
            galeria_visible = _galeria_disponible(galeria_ref, step["ts"],
                                                  embargo)
        else:
            galeria_ref = galeria_variante
            galeria_visible = _galeria_disponible(galeria_ref, step["ts"],
                                                  embargo)
        hash_antes = _hash_galeria(galeria_visible)

        if variante == "A0":
            dec = _decision_a0(step, umbral)
        elif variante == "A1":
            dec = _decision_a1(step, umbral)
        elif variante == "A2":
            dec = _decision_a2(step, umbral, seed, max_orig)
        else:
            dec = _decision_a3(step, umbral, seed, max_orig,
                               galeria_visible)

        asignada = dec.get("persona")
        publicado = bool(step["publicado"])
        persona_publicada = asignada if publicado else None
        consumido = (bool(step["consumido"]) if step["consumido"] is not None
                     else publicado)
        resuelto = (bool(step["resuelto"]) if step["resuelto"] is not None
                    else asignada is not None)
        frame = dec.get("frame")
        imagen = frame["clave_original"] if frame else None
        # Pendiente si hay cara real y no hubo asignación de identidad.
        hay_cara = any(f["face_present"] for f in step["frames"])
        pendiente = asignada is None and hay_cara

        # Evolución de galería solo en modo cronológico, y solo en la copia
        # privada de esta variante.
        if modo == "chronological" and asignada is not None:
            galeria_variante.append({
                "entry_id": f"replay:{variante}:{paso_id}",
                "persona_id": asignada,
                "ts": step["ts"],
                "origen": "decision_replay",
            })

        resultados.append({
            "variante": variante,
            "step_id": paso_id,
            "pass_id": step["pass_id"],
            "ts": reloj.ahora(paso_id),
            "partition": step["partition"],
            "track_id": step["track_id"],
            "visit_id": step["visit_id"],
            "sequence_id": step["sequence_id"],
            "grupo_id": (step["track_id"] or step["visit_id"]
                         or step["pass_id"]),
            "camera_id": step["camera_id"],
            "local_id": step["local_id"],
            "persona_asignada": asignada,
            "candidatos": list(dec.get("candidatos") or []),
            "razon": dec.get("razon"),
            "recuperado_por": dec.get("recuperado_por"),
            "imagen": imagen,
            "frames_unicos": dec.get("frames_unicos", 0),
            "frames_duplicados": dec.get("frames_duplicados", 0),
            "publicado": publicado,
            "persona_publicada": persona_publicada,
            "consumido": consumido,
            "resuelto": resuelto,
            "mezcla": bool(step["mezcla"]),
            "duplicado": bool(step["duplicado"]),
            "pendiente": pendiente,
            "galeria_disponible_antes": len(galeria_visible),
            "galeria_hash_antes": hash_antes,
            "explicacion": step["explicacion"],
            "revisado": step["revisado"],
            "recuperable": step["recuperable"],
            "incertidumbre_temporal_ms": step["incertidumbre_temporal_ms"],
            "originales_disponibles": step["originales_disponibles"],
        })

    final = copy.deepcopy(galeria_variante if modo == "chronological"
                          else inicial)
    final.sort(key=lambda e: (e["ts"], e.get("entry_id", "")))
    return {
        "variante": variante,
        "resultados": resultados,
        "galeria_inicial_sha256": _hash_galeria(inicial),
        "galeria_final_sha256": _hash_galeria(final),
        "galeria_final": final,
        "galeria_aislada": True,
        "mutaciones_persistidas": modo == "chronological",
        "pasos": len(resultados),
    }


def _casos_para_informe(resultados: list[dict],
                        labels_map: dict[str, dict]) -> list[dict]:
    casos: list[dict] = []
    for r in resultados:
        label = labels_map.get(r["step_id"])
        if label is None:
            casos.append({
                "step_id": r["step_id"],
                "pass_id": r["pass_id"],
                "persona_id": None,
                "identificable": False,
                "disponible": False,
                "persona_asignada": r["persona_asignada"],
                "publicado": r["publicado"],
                "persona_publicada": r["persona_publicada"],
                "consumido": r["consumido"],
                "resuelto": r["resuelto"],
                "candidatos": r["candidatos"],
                "grupo_id": r["grupo_id"],
                "camara_id": r["camera_id"],
                "local_id": r["local_id"],
            })
            continue
        rec = label.get("recuperable")
        if rec is None:
            rec = r.get("recuperable")
        casos.append({
            "step_id": r["step_id"],
            "pass_id": r["pass_id"],
            "persona_id": label["persona_id"],
            "identificable": label["identificable"],
            "dudosa": label["dudosa"],
            "persona_asignada": r["persona_asignada"],
            "publicado": r["publicado"],
            "persona_publicada": r["persona_publicada"],
            "consumido": r["consumido"],
            "resuelto": r["resuelto"],
            "candidatos": r["candidatos"],
            "mezcla": r["mezcla"],
            "duplicado": r["duplicado"],
            "pendiente": r["pendiente"],
            "recuperado_por": r["recuperado_por"],
            "imagen": r["imagen"],
            "grupo_id": r["grupo_id"],
            "camara_id": r["camera_id"],
            "local_id": r["local_id"],
            "recuperable": rec,
            "incertidumbre_temporal_ms": r["incertidumbre_temporal_ms"],
            "originales_disponibles": r["originales_disponibles"],
            "disponible": True,
            "explicacion": r.get("explicacion"),
            "revisado": r.get("revisado", False),
        })
    return casos


# ---------------------------------------------------------------------------
# Orquestación completa desde ficheros
# ---------------------------------------------------------------------------


def _parse_variantes(variantes: Any) -> list[str]:
    if isinstance(variantes, str):
        lista = [v.strip().upper() for v in variantes.split(",") if v.strip()]
    elif isinstance(variantes, (list, tuple)):
        lista = [str(v).strip().upper() for v in variantes]
    else:
        raise ReplayError("variantes inválidas")
    if not lista:
        raise ReplayError("se requiere al menos una variante")
    desconocidas = [v for v in lista if v not in VARIANTES]
    if desconocidas:
        raise ReplayError(f"variantes desconocidas: {desconocidas}")
    if len(set(lista)) != len(lista):
        raise ReplayError("variantes duplicadas")
    return lista


def _resolver_fixture(manifest_path: str, manifest: dict) -> str:
    ref = _texto(manifest.get("fixture"))
    if not ref:
        raise ManifiestoInvalido("manifest: falta campo fixture")
    if os.path.isabs(ref):
        path = ref
    else:
        path = os.path.normpath(
            os.path.join(os.path.dirname(os.path.abspath(manifest_path)), ref))
    if not os.path.isfile(path):
        raise ManifiestoInvalido(f"fixture no encontrada: {ref}")
    return path


def ejecutar_replay(manifest_path: str, gallery_snapshot_path: str,
                    labels_path: str, *, variants: Any = VARIANTES,
                    mode: str = "paired", seed: int = 7,
                    work_dir: str, out: str | None = None) -> dict:
    """Orquesta carga validada, replay aislado, informes y gate agregado."""
    lista_variantes = _parse_variantes(variants)
    if mode not in MODOS:
        raise ReplayError(f"modo inválido: {mode}; usar {MODOS}")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ReplayError("seed debe ser entero")

    rutas_entrada = [manifest_path, gallery_snapshot_path, labels_path]
    protegidas = rutas_protegidas_para_entradas(rutas_entrada)

    try:
        # Lectura de entradas (solo lectura) y validación del manifiesto antes
        # de crear cualquier store escribible.
        manifest = cargar_json_seguro(manifest_path, "manifest")
        fixture_path = _resolver_fixture(manifest_path, manifest)
        protegidas += rutas_protegidas_para_entradas([fixture_path])
        fixture = cargar_json_seguro(fixture_path, "fixture")
        gallery = cargar_json_seguro(gallery_snapshot_path, "gallery-snapshot")
        labels = cargar_json_seguro(labels_path, "labels")

        hashes_antes = {
            "manifest": hash_archivo(manifest_path),
            "fixture": hash_archivo(fixture_path),
            "gallery_snapshot": hash_archivo(gallery_snapshot_path),
            "labels": hash_archivo(labels_path),
        }
        # Hashes opcionales declarados en el manifiesto.
        esperados = {
            "fixture": manifest.get("fixture_sha256"),
            "gallery_snapshot": manifest.get("gallery_snapshot_sha256"),
            "labels": manifest.get("labels_sha256"),
        }
        for nombre, esperado in esperados.items():
            if esperado and str(esperado) != hashes_antes[nombre]:
                raise ManifiestoInvalido(
                    f"hash_{nombre}_no_coincide: declarado={esperado} "
                    f"real={hashes_antes[nombre]}")

        bundle = validar_entradas(manifest, fixture, gallery, labels)
        # Aislamiento validado antes de abrir/crear el workdir escribible.
        validar_workdir(work_dir, rutas_protegidas=protegidas, crear=False)
        out_real = None
        if out:
            out_real = validar_salida(out, rutas_protegidas=protegidas)
        work_real = validar_workdir(work_dir, rutas_protegidas=protegidas,
                                    crear=True)
        config = bundle["config"]
        steps = bundle["steps"]
        labels_map = bundle["labels"]
        gallery_entries = bundle["gallery_entries"]
        reloj = RelojCongelado(steps)

        # Replay de cada variante, siempre sobre copias independientes.
        replays: dict[str, dict] = {}
        for v in lista_variantes:
            replays[v] = reproducir_variante(
                v, steps, gallery_entries, modo=mode, seed=seed,
                config=config)

        # Informes: A0 es referencia si está presente.
        informes: dict[str, dict] = {}
        agregados: dict[str, dict] = {}
        for v in lista_variantes:
            casos = _casos_para_informe(replays[v]["resultados"], labels_map)
            agregados[v] = rr.agregar_casos(casos)
        for v in lista_variantes:
            casos = _casos_para_informe(replays[v]["resultados"], labels_map)
            if v == "A0":
                # A0 es baseline: no se penaliza por errores propios como
                # "nuevos"; se evalúa muestra/disponibilidad y se conservan
                # sus métricas para comparar.
                informes[v] = rr.build_report(
                    casos, variante=v, baseline=agregados[v],
                    min_casos_independientes=config["min_casos_independientes"])
            else:
                base = informes.get("A0")
                informes[v] = rr.build_report(
                    casos, variante=v, baseline=base,
                    min_casos_independientes=config["min_casos_independientes"])

        # Verificar que los originales no cambiaron.
        hashes_despues = {
            "manifest": hash_archivo(manifest_path),
            "fixture": hash_archivo(fixture_path),
            "gallery_snapshot": hash_archivo(gallery_snapshot_path),
            "labels": hash_archivo(labels_path),
        }
        if hashes_despues != hashes_antes:
            raise ReplayError("originales_modificados_durante_replay")

        # Configuración facial efectiva idéntica en todas las variantes.
        efectiva = {
            "umbral_aceptacion": config["umbral_aceptacion"],
            "max_originals": config["max_originals"],
            "embargo_s": config["embargo_s"],
            "galeria_inicial_sha256": _hash_galeria(gallery_entries),
        }
        config_facial_identica = all(
            replays[v]["galeria_inicial_sha256"]
            == replays[lista_variantes[0]]["galeria_inicial_sha256"]
            for v in lista_variantes)

        variantes_out = {}
        for v in lista_variantes:
            rep = informes[v]
            rep_replay = replays[v]
            variantes_out[v] = {
                "variante": v,
                "status": rep["status"],
                "aprobado": rep["aprobado"],
                "informe": rep,
                "metricas": rep["metricas"],
                "intervalos": rep["intervalos"],
                "denominadores": rep["denominadores"],
                "gates": rep["gates"],
                "motivos": rep["motivos"],
                "regresiones": rep["regresiones"],
                "resultados": rep_replay["resultados"],
                "galeria": {
                    "modo": mode,
                    "aislada": True,
                    "mutaciones_persistidas": rep_replay[
                        "mutaciones_persistidas"],
                    "inicial_sha256": rep_replay["galeria_inicial_sha256"],
                    "final_sha256": rep_replay["galeria_final_sha256"],
                    "entradas_final": len(rep_replay["galeria_final"]),
                    "final": rep_replay["galeria_final"],
                },
            }

        # Estado agregado con precedencia de seguridad.
        prioridad = (
            rr.STATUS_FAILED_SECURITY,
            rr.STATUS_BLOCKED_REGRESSION,
            rr.STATUS_UNAVAILABLE,
            rr.STATUS_VALIDATION_BLOCKED,
            rr.STATUS_PASSED,
        )
        statuses = {v: informes[v]["status"] for v in lista_variantes}
        status_global = rr.STATUS_PASSED
        for s in prioridad:
            if s in statuses.values():
                status_global = s
                break
        motivos_global: list[str] = []
        for v in lista_variantes:
            for m in informes[v]["motivos"]:
                motivos_global.append(f"{v}:{m}")

        config_hash = hash_canonico({
            "config": config,
            "seed": seed,
            "mode": mode,
            "hashes": hashes_antes,
            "variantes": lista_variantes,
        })
        reporte = {
            "schema": OUTPUT_SCHEMA,
            "version": VERSION,
            "modo": mode,
            "seed": seed,
            "variantes_solicitadas": lista_variantes,
            "reloj": reloj.describir(),
            "configuracion": {
                "saneada": dict(config),
                "seed": seed,
                "mode": mode,
                "hash": config_hash,
            },
            "hashes": dict(hashes_antes),
            "validacion_manifiesto": dict(bundle["validacion"]),
            "aislamiento": {
                "workdir_exclusivo": True,
                "workdir_creado": True,
                "originales_modificados": False,
                "galeria_aislada": True,
                "sin_red": True,
                "sin_bd": True,
                "sin_pickle": True,
                "sin_apply": True,
            },
            "configuracion_facial_identica": bool(config_facial_identica),
            "configuracion_facial_efectiva": efectiva,
            "variantes": variantes_out,
            "comparacion": {
                "baseline": "A0" if "A0" in lista_variantes else None,
                "status_por_variante": statuses,
                "regresiones_por_variante": {
                    v: informes[v]["regresiones"] for v in lista_variantes
                },
            },
            "status": status_global,
            "aprobado": status_global == rr.STATUS_PASSED,
            "motivos": motivos_global,
            "nota": ("replay determinista sobre fixtures sintéticas; no es "
                     "una ejecución real del motor ni acceso a producción"),
        }

        # Recibo sanitizado dentro del workdir exclusivo.
        recibo = {
            "schema": f"{OUTPUT_SCHEMA}.recibo",
            "version": VERSION,
            "hashes": hashes_antes,
            "configuracion": reporte["configuracion"],
            "validacion_manifiesto": reporte["validacion_manifiesto"],
            "status": status_global,
            "status_por_variante": statuses,
            "motivos": motivos_global,
        }
        rr.guardar_json(os.path.join(work_real, "recibo.json"), recibo)
        if out_real:
            rr.guardar_json(out_real, reporte)
        return reporte
    except OSError as exc:
        raise ReplayError(f"error de E/S en replay: {exc}") from exc


def _codigo_salida(reporte: dict) -> int:
    status = reporte.get("status")
    if status == rr.STATUS_PASSED:
        return 0
    if status == rr.STATUS_FAILED_SECURITY:
        return 3
    if status == rr.STATUS_BLOCKED_REGRESSION:
        return 4
    return 5


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Replay determinista A0-A3 sobre fixtures sintéticas "
                    "(sin BD, sin red, sin --apply).",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--gallery-snapshot", required=True)
    ap.add_argument("--labels", required=True)
    ap.add_argument("--variants", default="A0,A1,A2,A3")
    ap.add_argument("--mode", choices=MODOS, default="paired")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--out", required=True)
    # Deliberadamente NO existe --apply.
    args = ap.parse_args(argv)
    try:
        reporte = ejecutar_replay(
            args.manifest, args.gallery_snapshot, args.labels,
            variants=args.variants, mode=args.mode, seed=args.seed,
            work_dir=args.work_dir, out=args.out)
    except AislamientoInvalido as exc:
        print(f"error de aislamiento: {exc}", file=sys.stderr)
        return 2
    except ManifiestoInvalido as exc:
        print(f"manifiesto inválido: {exc}", file=sys.stderr)
        return 1
    except ReplayError as exc:
        print(f"error de replay: {exc}", file=sys.stderr)
        return 2
    resumen = {
        "status": reporte["status"],
        "aprobado": reporte["aprobado"],
        "status_por_variante": reporte["comparacion"][
            "status_por_variante"],
        "motivos": reporte["motivos"][:20],
    }
    sys.stdout.write(json.dumps(resumen, ensure_ascii=False, indent=2) + "\n")
    return _codigo_salida(reporte)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
