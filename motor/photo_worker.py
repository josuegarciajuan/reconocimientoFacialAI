#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Worker único de foto — motor/photo_worker.py

Genera la foto final HQ de las personas (RealESRGAN x4plus + GFPGAN) para el
panel. Es UN solo proceso (daemon `rf-photo.service`) para que los modelos
pesados (GFPGANv1.4 ~348 MB, RealESRGAN_x4plus ~67 MB + runtime torch) vivan
en UNA sola copia en RAM, en vez de duplicarse en cada clasificador de cámara.

Protocolo de cola (disco, contrato con motor/clasificador.py::_queue_hq):
    motor/photo_queue/<local>/<cam>/<foto_id>_f<i>.png  frames fuente (lossless)
    motor/photo_queue/<local>/<cam>/<foto_id>.json      {frames:[{src,bbox}...], out, ts}
Retrocompatible con el formato antiguo de un solo frame ({src, out, bbox, ts}).
El JSON con >=2 frames activa el MF-SR real (photo_busto_fused).

Salida: escribe `<out>.hq` (la foto rápida ya publicada se "autonitida").
clasificadorV2.php ingesta `*.hq` y sobreescribe la foto (generada_hq=1),
exactamente igual que antes de este refactor.

RAM/CPU-gate: si la memoria disponible baja de cfg.ram_min_free_gb, o la carga
media de 1 min supera cfg.hq_load_max (si >0), el worker duerme (no compite con
autotube). El cgroup del servicio (MemoryMax) limita el pico absoluto. Inferencia
con UN hilo (torch.set_num_threads(1) en motor/core/superres.py +
OMP_NUM_THREADS=1 en el unit). La cola se acota a cfg.hq_max_queue jobs en disco.

Uso (daemon):
    motor/venv/bin/python motor/photo_worker.py --ruta /root/reconocimientoFacial
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import cv2
import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.core.config import Config            # noqa: E402
from motor.core.superres import photo_busto, photo_busto_fused  # noqa: E402

JOB_EXTS = (".json",)
# TTL de la cola: si el worker estuvo apagado mucho tiempo (p.ej. motor OFF),
# al volver NO procesa jobs obsoletos (fotos viejas que el panel ya mostró
# como "rápidas"): los descarta y libera disco.
JOB_TTL_S = 24 * 3600


def _discard_job(job_path: str) -> None:
    """Elimina un job (y TODAS sus fuentes PNG) sin procesarlo."""
    try:
        with open(job_path, encoding="utf-8") as fh:
            job = json.load(fh)
        srcs = set()
        for fr in (job.get("frames") or []):
            if isinstance(fr, dict) and fr.get("src"):
                srcs.add(fr["src"])
        if job.get("src"):                     # retrocompat: job de 1 frame
            srcs.add(job["src"])
        for src in srcs:
            if src and os.path.exists(src):
                os.remove(src)
    except Exception:  # noqa: BLE001
        pass
    try:
        os.remove(job_path)
    except OSError:
        pass


def _ram_available_gb() -> float:
    """GB disponibles (MemAvailable de /proc/meminfo); 99.0 si no se puede leer."""
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024 / 1024
    except Exception:  # noqa: BLE001
        pass
    return 99.0


def _loadavg() -> float:
    """Carga media de 1 min (/proc/loadavg); 99.0 si no se puede leer."""
    try:
        with open("/proc/loadavg", encoding="ascii") as fh:
            return float(fh.read().split()[0])
    except Exception:  # noqa: BLE001
        return 99.0


def load_pairs(job_path: str):
    """Lee un job HQ y devuelve `(out, pairs, srcs)`.

    `pairs` = [(img_bgr, bbox)] de los frames legibles; `srcs` = TODAS las rutas
    declaradas (aunque falten), para poder limpiarlas. Formato de job
    (clasificador.py::_queue_hq): `{"frames":[{"src","bbox"}...],"out","ts"}`;
    retrocompatible con el antiguo `{src, out, bbox}`.
    """
    with open(job_path, encoding="utf-8") as fh:
        job = json.load(fh)
    out = job.get("out")
    raw_frames = job.get("frames")
    if not raw_frames:
        raw_frames = [{"src": job.get("src"), "bbox": job.get("bbox")}]
    pairs = []
    srcs = []
    for fr in raw_frames:
        if not isinstance(fr, dict):
            continue
        src = fr.get("src")
        bbox = fr.get("bbox")
        if not src or not bbox or len(bbox) != 4:
            continue
        srcs.append(src)
        if not os.path.exists(src):
            continue
        img = cv2.imread(src)
        if img is None:
            continue
        pairs.append((img, tuple(int(v) for v in bbox)))
    return out, pairs, srcs


def select_best_pair_index(pairs, cfg: Config | None = None) -> int:
    """V3/F9: índice de la mejor fotografía original entre los frames del job.

    Con `RF_BEST_PHOTO_V3` OFF devuelve 0 (comportamiento previo). Con el flag
    ON puntúa cada frame con la puntuación combinada F9 (resolución nativa,
    nitidez normalizada, frontalidad, detección, luz, visibilidad, compresión)
    y elige el mejor; frames inválidos nunca desplazan al mejor anterior.
    Best-effort: cualquier fallo cae al índice 0.
    """
    try:
        from motor.core.quality import best_photo_enabled, score_face_photo
        if not best_photo_enabled() or not pairs:
            return 0
        import types
        best_i, best_s = 0, -1.0
        for i, (img, bbox) in enumerate(pairs):
            if img is None or bbox is None or len(bbox) != 4:
                continue
            face = types.SimpleNamespace(
                bbox=tuple(int(v) for v in bbox),
                det_score=1.0, pose=(0.0, 0.0, 0.0), kps=None)
            side = max(abs(float(bbox[2]) - float(bbox[0])),
                       abs(float(bbox[3]) - float(bbox[1])))
            ps = score_face_photo(
                img, face, native_side_px=side, upscale_factor=1.0,
                visibility=1.0)
            if ps.score > best_s:
                best_s, best_i = ps.score, i
        return best_i
    except Exception:  # noqa: BLE001 — F9 nunca rompe el worker
        return 0


def apply_adaptive_enhancement(pairs, cfg: Config | None = None, *,
                               shadow: bool | None = None,
                               embedding_fn=None, scorer=None,
                               saturated: bool = False, best_index=None):
    """V3/F10: evalúa F10L sobre el recorte de la mejor pareja del job.

    Devuelve ``(pairs_out, meta)``. Con el flag OFF devuelve ``(pairs, None)``
    sin invocar la librería. En modo sombra (default seguro) solo evalúa y
    registra; con `RF_AE_SHADOW=0` un derivado recomendado (compatible por
    embedding inyectado + mejora del scorer) sustituye solo la región facial
    del frame para la foto HQ derivada; el original y el JPEG publicado no se
    tocan. Nunca lanza (F10 nunca rompe el worker).
    """
    try:
        from motor.core import adaptive_enhancement as ae
        from motor.core import prefilter as _pf
        from motor.core import quality as _q
        if not _pf.adaptive_enhancement_enabled():
            return pairs, None
        sh = _pf.adaptive_enhancement_shadow() if shadow is None else bool(shadow)
        if not pairs:
            return pairs, None
        idx = (int(best_index) if best_index is not None
               else select_best_pair_index(pairs, cfg))
        img, bbox = pairs[idx]
        if img is None or bbox is None or len(bbox) != 4:
            return pairs, None
        arr = np.asarray(img)
        h, w = arr.shape[:2]
        x1 = max(0, min(w, int(round(float(bbox[0])))))
        y1 = max(0, min(h, int(round(float(bbox[1])))))
        x2 = max(x1, min(w, int(round(float(bbox[2])))))
        y2 = max(y1, min(h, int(round(float(bbox[3])))))
        if (x2 - x1) < 8 or (y2 - y1) < 8:
            crop = arr
            x1 = y1 = 0
        else:
            crop = arr[y1:y2, x1:x2]
        crop = np.ascontiguousarray(crop)
        side = max(1.0, float(max(x2 - x1, y2 - y1)))
        cfg_ae = _pf.adaptive_enhancement_config()
        if embedding_fn is None:
            # Verificación de identidad clásica inyectada: modelo de
            # reconocimiento sobre el recorte original/derivado. Nunca usa
            # restauración generativa y si el modelo no está no se recomienda.
            def _emb(im):
                try:
                    from motor.core.model import analyze
                    faces = analyze(np.ascontiguousarray(im),
                                    det_size=(640, 640), min_score=0.2)
                    if not faces:
                        return None
                    f = max(faces, key=lambda x: float(
                        getattr(x, "det_score", 0.0) or 0.0))
                    return getattr(f, "embedding", None)
                except Exception:  # noqa: BLE001
                    return None
            embedding_fn = _emb
        if scorer is None:
            import types

            def _sc(im):
                try:
                    hh, ww = np.asarray(im).shape[:2]
                    fake = types.SimpleNamespace(
                        bbox=(0, 0, int(ww), int(hh)), det_score=1.0,
                        pose=(0.0, 0.0, 0.0), kps=None)
                    return float(_q.score_face_photo(
                        im, fake, native_side_px=side,
                        upscale_factor=1.0).score)
                except Exception:  # noqa: BLE001
                    return 0.0
            scorer = _sc
        original_id = f"hq:frame{int(idx)}"
        res = ae.enhance(
            crop, config=cfg_ae, embedding_fn=embedding_fn, scorer=scorer,
            saturated=bool(saturated), temporal_frames=None,
            aligned_frames=False, original_id=original_id)
        labels = [d.label for d in res.derivatives]
        applied = []
        pairs_out = list(pairs)
        if (not sh) and res.chosen and res.chosen in labels:
            d = next(x for x in res.derivatives
                     if x.label == res.chosen and x.recommended)
            if d.image is not None:
                out_img = np.asarray(d.image)
                if out_img.shape[:2] != crop.shape[:2]:
                    out_img = cv2.resize(
                        out_img, (crop.shape[1], crop.shape[0]),
                        interpolation=cv2.INTER_LINEAR)
                new_img = arr.copy()
                if crop.shape == arr.shape:
                    new_img = out_img.copy()
                else:
                    new_img[y1:y2, x1:x2] = out_img
                pairs_out[idx] = (new_img, bbox)
                applied = [res.chosen]
        meta = {
            "method": "adaptive_enhancement_v1",
            "frames_considered": int(len(pairs)),
            "original_id": res.original_id,
            "derivative_id": res.derivative_id,
            "shadow": bool(sh),
            "saturated": bool(res.plan.saturated),
            "good_enough": bool(res.plan.good_enough),
            "planned": [s.name for s in res.plan.steps],
            "treatments_derived": labels,
            "treatments_applied": applied,
            "chosen": res.chosen,
            "reason": "; ".join(res.plan.reasons or ()),
            "skipped": dict(res.plan.skipped or {}),
            "artifacts": list(res.plan.artifacts or ()),
            "diagnostics": res.diagnostics.as_dict(),
            "derivatives": [{
                "label": d.label, "steps": list(d.steps or ()),
                "derivative_id": d.derivative_id,
                "original_id": d.original_id,
                "params": dict(d.params or {}),
                "artifacts": list(d.artifacts or ()),
                "identity_cos": (round(float(d.identity_cos), 4)
                                 if d.identity_cos is not None else None),
                "identity_compatible": d.identity_compatible,
                "score_original": d.score_original,
                "score_derivative": d.score_derivative,
                "recommended": bool(d.recommended),
                "evaluation_only": bool(d.evaluation_only),
                "reason": str(d.reason or ""),
            } for d in res.derivatives],
            "original_preserved": True,
        }
        return pairs_out, meta
    except Exception:  # noqa: BLE001 — F10 nunca rompe el worker
        return pairs, None


def compute_hq(pairs, cfg: Config, *, restore: bool = True,
               best_index=None):
    """Calcula la imagen HQ: MF-SR si hay >=2 frames y está activo, si no SR simple.

    `restore=False` produce la versión SOLO SR (sin GFPGAN): se usa como
    fallback si la restauración generativa cambia la identidad.
    """
    img_hq = None
    if len(pairs) >= 2 and cfg.sr_mf_enabled:
        img_hq = photo_busto_fused(
            pairs, cfg, model=cfg.sr_model_photo, restore=restore)
        if img_hq is None:
            print("[photo-worker] MF-SR sin material, un solo frame", flush=True)
    if img_hq is None:
        i = (int(best_index) if best_index is not None
             else select_best_pair_index(pairs, cfg))
        img_hq = photo_busto(
            pairs[i][0], pairs[i][1], cfg, model=cfg.sr_model_photo,
            restore=restore)
    return img_hq


def _identity_consistent(original, restored, cfg: Config) -> bool:
    """¿La restauración conserva la identidad de la cara original?

    GFPGAN puede inventar rasgos. Si el embedding de la cara restaurada se
    aleja del original más de `photo_identity_min_cos`, se prefiere SR-only.
    Best-effort: sin modelo/rostro detectable devuelve True (no bloquea la foto).
    """
    try:
        if not getattr(cfg, "photo_identity_check", True):
            return True
        if original is None or restored is None:
            return True
        if min(original.shape[:2]) < 32 or min(restored.shape[:2]) < 32:
            return True
        if float(original.std()) < 1.0 or float(restored.std()) < 1.0:
            return True
        from motor.core.model import analyze
        a = analyze(original, det_size=(640, 640), min_score=0.2)
        b = analyze(restored, det_size=(640, 640), min_score=0.2)
        if not a or not b:
            return True
        fa = max(a, key=lambda f: float(f.det_score))
        fb = max(b, key=lambda f: float(f.det_score))
        ca = float(np.dot(fa.embedding, fb.embedding))
        return ca >= float(getattr(cfg, "photo_identity_min_cos", 0.35))
    except Exception:  # noqa: BLE001 — sin modelo no se tumba el worker
        return True


def write_hq(hq_path: str, img_hq) -> None:
    """Escribe `.hq` de forma atómica (cv2 no conoce la extensión `.hq`)."""
    tmp_jpg = hq_path + ".tmp.jpg"
    if not cv2.imwrite(tmp_jpg, img_hq, [cv2.IMWRITE_JPEG_QUALITY, 95]):
        raise RuntimeError(f"no se pudo escribir el temporal HQ: {tmp_jpg}")
    os.replace(tmp_jpg, hq_path)


def _process_job(job_path: str, cfg: Config) -> None:
    """Ejecuta un trabajo HQ: genera `<out>.hq` y limpia el job + todas las fuentes.

    Si hay >=2 frames y `sr_mf_enabled`, usa el MF-SR real (`photo_busto_fused`);
    si no, o si la fusión no da material, cae a `photo_busto` con el frame 0.
    """
    # descartar jobs obsoletos (cola vieja de un motor apagado mucho tiempo)
    try:
        if time.time() - os.path.getmtime(job_path) > JOB_TTL_S:
            _discard_job(job_path)
            return
    except OSError:
        os.remove(job_path)
        return
    out, pairs, srcs = load_pairs(job_path)
    if not out or not pairs:
        _discard_job(job_path)
        return
    t0 = time.time()
    # V3/F10: restauración adaptativa clásica antes de SR (flag OFF -> igual).
    # V4/S10: la mejor pareja se calcula UNA vez y se reutiliza en todas las
    # etapas (restauración adaptativa, SR y control de identidad).
    i_ref = select_best_pair_index(pairs, cfg)
    pairs_ae, _ae_meta = apply_adaptive_enhancement(
        pairs, cfg, best_index=i_ref)
    img_hq = compute_hq(pairs_ae, cfg, best_index=i_ref)
    # Control de identidad: si GFPGAN desvía la cara, se guarda solo SR.
    if getattr(cfg, "photo_identity_check", True) and not _identity_consistent(
            pairs[i_ref][0], img_hq, cfg):
        print("[photo-worker] restauración no fiel a la identidad; usando SR-only",
              flush=True)
        img_hq = compute_hq(pairs_ae, cfg, restore=False, best_index=i_ref)
    hq_path = out + ".hq"
    # Se escribe a un .jpg temporal y se renombra de forma atómica: el contrato
    # con clasificadorV2.php es solo el NOMBRE del fichero (*.jpg.hq).
    write_hq(hq_path, img_hq)
    print(f"[photo-worker] {os.path.basename(out)}.hq generado "
          f"({img_hq.shape[1]}x{img_hq.shape[0]}) en {time.time() - t0:.1f}s "
          f"[{len(pairs)} frame(s)]", flush=True)
    # limpiar el trabajo consumido (JSON + TODAS las fuentes PNG)
    os.remove(job_path)
    for src in set(srcs):
        try:
            os.remove(src)
        except OSError:
            pass


def _modo() -> str:
    """Modo del proyecto (`local`|`superserver`) leído por el puente."""
    from motor.photo_pool import modo
    return modo()


def _frames_of(job_path: str) -> list[dict]:
    """Frames declarados válidos del job: [{src, bbox}] (para la petición al pool)."""
    try:
        with open(job_path, encoding="utf-8") as fh:
            job = json.load(fh)
    except (OSError, ValueError):
        return []
    raw = job.get("frames") or [{"src": job.get("src"), "bbox": job.get("bbox")}]
    out = []
    for fr in raw:
        if not isinstance(fr, dict):
            continue
        src, bbox = fr.get("src"), fr.get("bbox")
        if src and bbox and len(bbox) == 4:
            out.append({"src": src, "bbox": [int(v) for v in bbox]})
    return out


def _process_job_via_pool(job_path: str, cfg: Config) -> bool:
    """Modo superserver: pide la HQ al pool y aplica los efectos en la casa."""
    try:
        if time.time() - os.path.getmtime(job_path) > JOB_TTL_S:
            _discard_job(job_path)
            return True
    except OSError:
        try:
            os.remove(job_path)
        except OSError:
            pass
        return True
    out, pairs, srcs = load_pairs(job_path)
    if not out or not pairs:
        _discard_job(job_path)
        return True
    frames = _frames_of(job_path)
    from motor.photo_pool import submit_and_apply
    return submit_and_apply(out, frames, srcs, job_path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ruta", default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
    args = ap.parse_args()

    # F1: topes de hilos (OpenCV 1; torch queda en RF_TORCH_THREADS, default 1,
    # que el unit rf-photo sube). No cambia la salida de SR/GFPGAN.
    from motor.core.threads import limit_threads
    limit_threads()

    cfg = Config.from_env(args.ruta)
    # V4.7 B06: publicar los flags efectivos del proceso real (ojos).
    try:
        from motor.core.runtime_flags import write_runtime_flags
        write_runtime_flags(args.ruta, role="photo", config=cfg)
    except Exception:  # noqa: BLE001
        pass
    queue_root = os.path.join(args.ruta, "motor/photo_queue")
    print(f"[photo-worker] cola: {queue_root} | modelo HQ: {cfg.sr_model_photo} | "
          f"GFPGAN: {cfg.sr_face_enabled}", flush=True)

    while True:
        try:
            # RAM-gate: con la memoria disponible escasa (p.ej. autotube
            # renderizando) se duerme en vez de cargar GFPGAN/x4plus.
            if _ram_available_gb() < cfg.ram_min_free_gb:
                time.sleep(5)
                continue
            # CPU-gate (C): con la carga media por encima de hq_load_max el
            # worker duerme; la foto HQ es diferible y no debe ahogar a autotube.
            if cfg.hq_load_max > 0 and _loadavg() > cfg.hq_load_max:
                time.sleep(5)
                continue
            # recoger el trabajo más antiguo (los primeros encolados primero)
            jobs: list[str] = []
            for root, _dirs, files in os.walk(queue_root):
                for f in files:
                    if f.endswith(JOB_EXTS):
                        jobs.append(os.path.join(root, f))
            if not jobs:
                time.sleep(1)
                continue
            jobs.sort(key=lambda p: os.path.getmtime(p))
            # Tope de cola (C): si se supera, descarta los MÁS ANTIGUOS (fotos
            # que el panel ya mostró en versión rápida) para no acumular trabajo
            # obsoleto y liberar disco.
            if cfg.hq_max_queue > 0 and len(jobs) > cfg.hq_max_queue:
                n_drop = len(jobs) - cfg.hq_max_queue
                for old in jobs[:n_drop]:
                    _discard_job(old)
                print(f"[photo-worker] cola supera {cfg.hq_max_queue}: "
                      f"descartados {n_drop} job(s) antiguo(s)", flush=True)
                jobs = jobs[n_drop:]
                if not jobs:
                    time.sleep(1)
                    continue
            if _modo() == "superserver":
                ok = _process_job_via_pool(jobs[0], cfg)
                if not ok:
                    time.sleep(5)  # se reintentará en la siguiente vuelta
                continue
            _process_job(jobs[0], cfg)
            time.sleep(0.2)  # pequeño respiro entre trabajos (CPU compartida)
        except KeyboardInterrupt:
            return 0
        except Exception as e:  # noqa: BLE001 — un job corrupto no tumba el daemon
            print(f"[photo-worker] error: {e}", flush=True)
            time.sleep(2)


if __name__ == "__main__":
    sys.exit(main())
