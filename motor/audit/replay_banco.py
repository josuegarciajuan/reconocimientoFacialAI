#!/usr/bin/env python3
"""Reproducción controlada del banco V4/S03 (solo lectura, sin producción).

Reproduce los pasos de un manifiesto autorizado con:
  - reloj controlado (los instantes salen del manifiesto, no del reloj del
    sistema);
  - semilla fija y selección determinista de fotogramas;
  - versiones y hashes registrados (manifiesto, configuración/reglas, módulo);
  - sin escribir en producción, galería ni BD: solo lee el material local
    autorizado y, si se pide, escribe el informe en una ruta fuera de Git.

No usa etiquetas del detector como verdad: guarda únicamente resultados
observables (el detector respondió o no, cuántas detecciones devolvió) y una
eventual ``captura_valida`` calculada por reglas congeladas inyectadas por el
llamador. La cobertura/identidad con etiquetas humanas se evalúa aparte.

Uso:
    python3 -m motor.audit.replay_banco --ruta . \\
        --banco /ruta/fuera_de_git/banco_s03.jsonl \\
        --video-map /ruta/fuera_de_git/video_map.json \\
        --semilla 7 --fps 2 --max-frames 2 \\
        --out /ruta/fuera_de_git/replay_s03.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys

from motor.audit import capture_benchmark as bench

VERSION = 1


# ---------------------------------------------------------------------------
# Utilidades deterministas
# ---------------------------------------------------------------------------


def hash_texto(texto: str) -> str:
    return hashlib.sha256(str(texto).encode("utf-8")).hexdigest()


def hash_banco(pasos) -> str:
    return hash_texto(json.dumps(pasos, sort_keys=True, ensure_ascii=False,
                                 default=str))


def hash_fichero(path: str) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for bloque in iter(lambda: fh.read(1 << 20), b""):
                h.update(bloque)
        return h.hexdigest()
    except OSError:
        return None


def versiones_por_defecto(ruta: str | None = None) -> dict:
    out = {"modulo_replay_banco": VERSION, "modulo_banco": bench.VERSION}
    if ruta:
        try:
            sha = subprocess.run(
                ["git", "-C", ruta, "rev-parse", "HEAD"],
                capture_output=True, text=True, timeout=5, check=False)
            if sha.returncode == 0 and sha.stdout.strip():
                out["git_head"] = sha.stdout.strip()
            rama = subprocess.run(
                ["git", "-C", ruta, "branch", "--show-current"],
                capture_output=True, text=True, timeout=5, check=False)
            if rama.returncode == 0 and rama.stdout.strip():
                out["git_rama"] = rama.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    propio = hash_fichero(os.path.abspath(__file__))
    if propio:
        out["replay_banco_sha256"] = propio
    return out


class RelojControlado:
    """Reloj fijo derivado del manifiesto (sin time.time()).

    ``ts(paso, frame_idx, fps)`` devuelve el instante del fotograma i dentro
    del intervalo del paso. El origen del reloj es inyectable para pruebas.
    """

    def __init__(self, inicio: float = 0.0):
        self.inicio = float(inicio)

    def ts(self, paso: dict, frame_idx: int, fps: float) -> float:
        base = bench._instante(paso.get("inicio"))
        if base is None:
            base = self.inicio
        return base + (float(frame_idx) / float(fps or 1.0))

    def describir(self) -> dict:
        return {"tipo": "controlado", "origen": self.inicio,
                "usa_reloj_sistema": False}


def seleccionar_indices(inicio, fin, *, fps: float, semilla, paso_id: str,
                        max_frames: int) -> list[int]:
    """Índices de fotograma deterministas dentro de [inicio, fin]."""
    if inicio is None or fin is None or fin <= inicio or max_frames <= 0:
        return []
    fps = float(fps or 1.0)
    n = max(1, int(round((float(fin) - float(inicio)) * fps)))
    if n <= max_frames:
        return list(range(n))
    orden = sorted(
        range(n),
        key=lambda i: (hash_texto(f"{semilla}|{paso_id}|{i}"), i))
    return sorted(orden[:int(max_frames)])


# ---------------------------------------------------------------------------
# Lectores / analizador por defecto (import perezoso)
# ---------------------------------------------------------------------------


def _lector_cv2(path: str, indices: list[int], fps: float | None = None):
    """Lee los índices pedidos de un vídeo local (solo lectura)."""
    import cv2  # import perezoso

    cap = cv2.VideoCapture(path)
    frames = {}
    try:
        if not cap.isOpened():
            return frames
        max_idx = max(indices) if indices else -1
        i = 0
        quiero = set(int(x) for x in indices)
        while i <= max_idx:
            ok, frame = cap.read()
            if not ok:
                break
            if i in quiero:
                frames[i] = frame
            i += 1
    finally:
        cap.release()
    return frames


def _analizador_auto(frame, paso):
    from motor.core.model import analyze  # import perezoso
    return analyze(frame, det_size=(1280, 1280), min_score=0.3)


def _analizador_dummy_vacio(frame, paso):
    return []


def _normalizar_entrada_video(entrada):
    """Acepta ruta o dict {ruta, inicio, fps}; nunca se imprime."""
    if isinstance(entrada, str):
        return {"ruta": entrada, "inicio": None, "fps": None}
    if isinstance(entrada, dict):
        return {
            "ruta": entrada.get("ruta") or entrada.get("path"),
            "inicio": bench._instante(entrada.get("inicio")),
            "fps": entrada.get("fps"),
        }
    return {"ruta": None, "inicio": None, "fps": None}


# ---------------------------------------------------------------------------
# Reproducción
# ---------------------------------------------------------------------------


def reproducir(banco, video_map, *, lector=None, analizar=None, semilla=0,
               fps: float = 2.0, max_frames: int = 2,
               inicio_reloj: float = 0.0, versiones: dict | None = None,
               hashes: dict | None = None, reglas_captura=None,
               salida: str | None = None,
               ruta_protegida: str | None = None) -> dict:
    """Ejecuta el banco de forma determinista y devuelve observables.

    ``video_map`` mapea ``video_id`` -> ruta o ``{ruta, inicio, fps}``. Las
    rutas no aparecen nunca en la salida. ``lector(path, indices, fps)`` y
    ``analizar(frame, paso)`` son inyectables (tests sin cv2/modelo).
    """
    pasos = [p for p in (banco or []) if isinstance(p, dict)]
    lector = lector or _lector_cv2
    analizar = analizar or _analizador_auto
    reloj = RelojControlado(inicio_reloj)
    vmap = video_map or {}
    resultados = []
    agregados: dict[str, dict] = {}

    def _agg(part):
        d = agregados.setdefault(part, {
            "pasos": 0, "ejecutados": 0, "sin_video": 0,
            "inferencia_real": 0, "deteccion_no_vacia": 0,
            "captura_valida": 0, "captura_evaluada": 0, "errores": 0,
        })
        return d

    for paso in pasos:
        pid = str(paso.get("id"))
        part = str(paso.get("particion") or "sin_particion")
        ag = _agg(part)
        ag["pasos"] += 1
        res = {
            "id": pid,
            "particion": part,
            "camera_id": str(paso.get("camera_id") or ""),
            "local_id": str(paso.get("local_id") or ""),
            "video_id": str(paso.get("video_id") or ""),
            "frames_solicitados": 0,
            "frames_analizados": 0,
            "inferencias_reales": 0,
            "inferencia_real": False,
            "detecciones_max": 0,
            "deteccion_no_vacia": False,
            "captura_valida": None,
            "error": None,
        }
        entrada = vmap.get(str(paso.get("video_id") or ""))
        info = _normalizar_entrada_video(entrada) if entrada else None
        if not info or not info.get("ruta"):
            res["error"] = "sin_video"
            ag["sin_video"] += 1
            resultados.append(res)
            continue
        inicio = bench._instante(paso.get("inicio"))
        fin = bench._instante(paso.get("fin"))
        indices_rel = seleccionar_indices(
            inicio, fin, fps=fps, semilla=semilla, paso_id=pid,
            max_frames=max_frames)
        res["frames_solicitados"] = len(indices_rel)
        if not indices_rel:
            res["error"] = "sin_fotogramas"
            ag["errores"] += 1
            resultados.append(res)
            continue
        video_fps = float(info.get("fps") or fps or 1.0)
        base_inicio = info.get("inicio")
        if base_inicio is None:
            base_inicio = inicio
        if inicio is None:
            res["error"] = "sin_intervalo"
            ag["errores"] += 1
            resultados.append(res)
            continue
        indices_video = sorted({
            int(round((float(base_inicio) * 0.0) +
                      (float(inicio) - float(base_inicio)) * video_fps +
                      (i / float(fps or 1.0)) * video_fps))
            for i in indices_rel
        })
        try:
            leidos = lector(info["ruta"], indices_video, video_fps)
        except Exception:  # noqa: BLE001
            res["error"] = "lector_error"
            ag["errores"] += 1
            resultados.append(res)
            continue
        if isinstance(leidos, dict):
            mapa_frames = leidos
        else:
            mapa_frames = {idx: fr for idx, fr in zip(indices_video, leidos)}
        inferencias = 0
        det_max = 0
        errores = 0
        for idx in indices_video:
            frame = mapa_frames.get(idx)
            if frame is None:
                continue
            try:
                salida_det = analizar(frame, paso)
            except Exception:  # noqa: BLE001
                errores += 1
                continue
            if salida_det is None:
                continue
            inferencias += 1
            try:
                n = len(salida_det)
            except TypeError:
                n = 0
            det_max = max(det_max, n)
            res["frames_analizados"] += 1
        res["inferencias_reales"] = inferencias
        res["inferencia_real"] = inferencias > 0
        res["detecciones_max"] = det_max
        res["deteccion_no_vacia"] = det_max > 0
        if reglas_captura is not None:
            try:
                res["captura_valida"] = bool(reglas_captura(res, paso))
            except Exception:  # noqa: BLE001
                res["captura_valida"] = None
        if errores:
            res["error"] = "analizador_error"
            ag["errores"] += 1
        ag["ejecutados"] += 1
        if res["inferencia_real"]:
            ag["inferencia_real"] += 1
        if res["deteccion_no_vacia"]:
            ag["deteccion_no_vacia"] += 1
        if res["captura_valida"] is not None:
            ag["captura_evaluada"] += 1
            if res["captura_valida"]:
                ag["captura_valida"] += 1
        resultados.append(res)

    for part, ag in agregados.items():
        ag["tasa_inferencia_real"] = (
            round(ag["inferencia_real"] / ag["ejecutados"], 6)
            if ag["ejecutados"] else None)
        ag["tasa_deteccion_no_vacia"] = (
            round(ag["deteccion_no_vacia"] / ag["ejecutados"], 6)
            if ag["ejecutados"] else None)

    salida_rep = {
        "version": VERSION,
        "reloj": {"controlado": reloj.describir(), "fps": float(fps),
                  "semilla": semilla, "max_frames": int(max_frames)},
        "versiones": dict(versiones or {}),
        "hashes": dict(hashes or {}, banco_sha256=hash_banco(pasos)),
        "resumen": {
            "pasos": len(pasos),
            "ejecutados": sum(a["ejecutados"] for a in agregados.values()),
            "sin_video": sum(a["sin_video"] for a in agregados.values()),
            "por_particion": agregados,
        },
        "resultados": resultados,
        "nota": ("solo observables de reproducción; no es verdad de referencia "
                 "ni produce escritura en producción/galería/BD"),
    }
    if salida:
        if ruta_protegida and _esta_dentro(salida, ruta_protegida):
            raise ValueError("la salida no puede estar dentro del repo/producción")
        os.makedirs(os.path.dirname(os.path.abspath(salida)), exist_ok=True)
        tmp = salida + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(salida_rep, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, salida)
    return salida_rep


def comparar_observables(a: dict, b: dict) -> dict:
    """Compara dos reproducciones emparejadas por paso (mismos insumos).

    Comprueba que la semilla, el reloj y el hash del banco coinciden; si no,
    no son comparables. Compara observables (inferencia_real,
    deteccion_no_vacia), no contadores internos incompatibles.
    """
    motivos = []
    if (a.get("hashes") or {}).get("banco_sha256") != \
            (b.get("hashes") or {}).get("banco_sha256"):
        motivos.append("hash del banco distinto")
    if (a.get("reloj") or {}).get("semilla") != \
            (b.get("reloj") or {}).get("semilla"):
        motivos.append("semilla distinta")
    if (a.get("reloj") or {}).get("fps") != (b.get("reloj") or {}).get("fps"):
        motivos.append("fps distinto")
    if (a.get("reloj") or {}).get("max_frames") != \
            (b.get("reloj") or {}).get("max_frames"):
        motivos.append("max_frames distinto")
    if motivos:
        return {"compatible": False, "motivos": motivos}
    ba = {str(r.get("id")): r for r in a.get("resultados") or []}
    bb = {str(r.get("id")): r for r in b.get("resultados") or []}
    comunes = sorted(set(ba) & set(bb))
    filas = []
    cambios = []
    for pid in comunes:
        ra, rb = ba[pid], bb[pid]
        fila = {"id": pid, "particion": ra.get("particion")}
        for campo in ("inferencia_real", "deteccion_no_vacia"):
            va, vb = bool(ra.get(campo)), bool(rb.get(campo))
            fila[campo] = {"a": va, "b": vb,
                           "ganado": (not va) and vb,
                           "perdido": va and (not vb)}
            if va != vb:
                cambios.append({"id": pid, "campo": campo, "a": va, "b": vb})
        filas.append(fila)
    resumen = {
        "pasos_comunes": len(comunes),
        "solo_a": sorted(set(ba) - set(bb)),
        "solo_b": sorted(set(bb) - set(ba)),
        "inferencia_real": {
            "ganados": sum(1 for f in filas
                           if f["inferencia_real"]["ganado"]),
            "perdidos": sum(1 for f in filas
                            if f["inferencia_real"]["perdido"]),
        },
        "deteccion_no_vacia": {
            "ganados": sum(1 for f in filas
                           if f["deteccion_no_vacia"]["ganado"]),
            "perdidos": sum(1 for f in filas
                            if f["deteccion_no_vacia"]["perdido"]),
        },
        "cambios": cambios[:200],
    }
    return {"compatible": True, "resumen": resumen, "por_paso": filas}


def _esta_dentro(path: str, raiz: str) -> bool:
    p = os.path.realpath(os.path.abspath(path))
    r = os.path.realpath(os.path.abspath(raiz))
    return p == r or p.startswith(r + os.sep)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".",
                    help="raíz del proyecto (controla salida fuera de Git)")
    ap.add_argument("--banco", required=True,
                    help="manifiesto JSON/JSONL fuera de Git")
    ap.add_argument("--video-map", default=None,
                    help="JSON {video_id: ruta|{ruta,inicio,fps}} local autorizado")
    ap.add_argument("--semilla", default=0)
    ap.add_argument("--fps", type=float, default=2.0)
    ap.add_argument("--max-frames", type=int, default=2)
    ap.add_argument("--reloj-inicio", type=float, default=0.0)
    ap.add_argument("--analizador", choices=("auto", "dummy_vacio"),
                    default="auto")
    ap.add_argument("--out", default=None,
                    help="JSON de salida (debe quedar fuera de Git)")
    ap.add_argument("--comparar-con", default=None,
                    help="otro informe de replay para comparar emparejado")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    try:
        pasos = bench.cargar_banco(args.banco)
    except (OSError, ValueError) as exc:
        print(f"error cargando banco: {exc}", file=sys.stderr)
        return 1
    vmap = {}
    if args.video_map:
        try:
            with open(args.video_map, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                vmap = data.get("videos") or data
        except (OSError, json.JSONDecodeError) as exc:
            print(f"error cargando video-map: {exc}", file=sys.stderr)
            return 1
    if args.out and _esta_dentro(args.out, args.ruta):
        print("error: el informe de replay debe quedar fuera de Git",
              file=sys.stderr)
        return 2
    analizar = (_analizador_dummy_vacio if args.analizador == "dummy_vacio"
                else _analizador_auto)
    try:
        rep = reproducir(
            pasos, vmap, analizar=analizar, semilla=args.semilla,
            fps=args.fps, max_frames=args.max_frames,
            inicio_reloj=args.reloj_inicio,
            versiones=versiones_por_defecto(args.ruta),
            hashes={"banco_fuente_sha256": hash_fichero(args.banco)},
            salida=args.out, ruta_protegida=args.ruta)
        if args.comparar_con:
            with open(args.comparar_con, encoding="utf-8") as fh:
                otro = json.load(fh)
            rep["comparacion"] = comparar_observables(otro, rep)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        r = rep["resumen"]
        print(f"pasos={r['pasos']} ejecutados={r['ejecutados']} "
              f"sin_video={r['sin_video']}")
        for part, ag in sorted(r["por_particion"].items()):
            print(f"  {part}: ejecutados={ag['ejecutados']} "
                  f"inferencia_real={ag['inferencia_real']} "
                  f"deteccion_no_vacia={ag['deteccion_no_vacia']}")
        if args.out:
            print(f"informe en {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
