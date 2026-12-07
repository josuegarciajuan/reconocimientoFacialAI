#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Procesador de vídeo — motor/procesa_video.py

Sustituye a `procesa_videosV6.py` (4c):
  1. CRUCES DE LÍNEA: usa `motor/cruces.py` (MOG2 + tracking) en lugar de `cv2.bgsegm`
     (no disponible en el venv headless). Foto en `motor/fotos_lineas/<linea>/<uid>.jpg`
     y registro en `cruces_lineas` vía `ws.php guarda_cruce` (ya seguro).
  2. CARAS: usa RetinaFace/ArcFace (`analyze()`) en lugar del SSD legacy. Crop guardado
     en `motor/caras/sinclasificar/<local>/<cam>/<FICHERO>_<segs>.jpg` con el MISMO
     contrato de nombres que espera `clasificador.py`.

Uso:
    motor/venv/bin/python motor/procesa_video.py <local> <cam> <fichero> \
        [--ruta .] [--face-every 3] [--min-sharpness 60] [--dedup-cosine 0.97]

Modo pool (M3 de SuperServer): `process_video(..., efectos=False, lineas=[...],
eventos=[], resumen={})` calcula lo mismo pero NO borra el vídeo, NO quita el marker,
NO registra cruces en `ws.php` ni escribe el embudo. Los cruces detectados y las
métricas se devuelven en `eventos`/`resumen` para que la casa aplique los mismos
efectos. El wrapper `motor/procesa_video_pool.py` expone ese modo por línea de comandos.
"""
from __future__ import annotations

import argparse
import os
import random
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta

import cv2

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.core.config import Config                       # noqa: E402
from motor.core.embudo import log_evento, log_latencia      # noqa: E402
from motor.core.model import analyze                       # noqa: E402
from motor.core.quality import face_sharpness              # noqa: E402
from motor.cruces import (CANVAS_HEIGHT, CANVAS_WIDTH, CrossingConfig,  # noqa: E402
                          CrossingEngine, Line, PersonDetector, bbox_iou,
                          bbox_overlap, point_to_canvas)

ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

# Raíz del proyecto = padre de motor/ (ws.php y config/rutas.php viven aquí)
PROYECTO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def random_code(n: int = 25) -> str:
    return "".join(random.choice(ALPHABET) for _ in range(n))


def php_ws(*args) -> str:
    try:
        r = subprocess.run(["php", os.path.join(PROYECTO, "ws.php"), *[str(a) for a in args]],
                           capture_output=True, text=True, timeout=30, cwd=PROYECTO)
        return r.stdout.strip()
    except Exception:
        return ""


def cargar_lineas(camara_id: str) -> list[Line]:
    lineas = []
    ids = php_ws("listado_lineas", camara_id)
    for lid in [x.strip() for x in ids.split(",") if x.strip()]:
        coords = php_ws("coordenadas_linea", lid).split(",")
        if len(coords) == 4:
            try:
                lineas.append(Line(float(coords[0]), float(coords[1]), float(coords[2]), float(coords[3]), line_id=lid))
            except ValueError:
                pass
    return lineas


def fecha_base_video(fichero: str) -> datetime | None:
    """Del nombre `{cam}_{fecha}_{hora}.{micro}.avi` extrae datetime base."""
    stem = fichero.rsplit(".", 1)[0] if fichero.lower().endswith(".avi") else fichero
    parts = stem.split("_")
    if len(parts) < 3:
        return None
    hora = parts[2].split(".")[0]
    try:
        return datetime.strptime(f"{parts[1]} {hora}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def guardar_cruce(ruta: str, ev, linea: Line, fecha_base: datetime | None,
                  efectos: bool = True, eventos: list | None = None) -> None:
    out_dir = os.path.join(ruta, "motor/fotos_lineas", linea.line_id)
    os.makedirs(out_dir, exist_ok=True)
    uid = random_code()
    cv2.imwrite(os.path.join(out_dir, uid + ".jpg"), ev.frame)

    if fecha_base:
        fecha_str = (fecha_base + timedelta(seconds=ev.timestamp)).strftime("%Y-%m-%d %H:%M:%S")
    else:
        fecha_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if efectos:
        php_ws("guarda_cruce", linea.line_id, fecha_str, str(ev.direction), str(int(ev.x)), str(int(ev.y)), uid)
    elif eventos is not None:
        # Modo pool: la casa registrará el cruce con estos mismos datos.
        eventos.append({
            "linea_id": str(linea.line_id), "fecha": fecha_str,
            "direccion": int(ev.direction), "x": int(ev.x), "y": int(ev.y), "uid": uid,
        })


def torso_bbox(face, frame_w: int, frame_h: int, cfg: Config):
    """Caja de torso (F1, L1b): bajo la barbilla, ancho/alto proporcionales a la cara.

    Devuelve (x1, y1, x2, y2) o None si el crop no es viable (persona muy cerca,
    caja fuera del frame). NO altera el bbox ni el embedding de la cara: es un
    artefacto aparte con el mismo stem (mismo timestamp) para poder emparejarlo.
    """
    x1, y1, x2, y2 = face.bbox
    fw, fh = x2 - x1, y2 - y1
    if fw <= 0 or fh <= 0:
        return None
    cx = (x1 + x2) / 2.0
    w = fw * cfg.torso_w_face
    h = fh * cfg.torso_h_face
    tx1, tx2 = cx - w / 2.0, cx + w / 2.0
    ty1 = y2 + int(0.15 * fh)          # barbilla + pequeño offset
    ty2 = ty1 + h
    tx1, ty1 = max(0, int(tx1)), max(0, int(ty1))
    tx2, ty2 = min(frame_w, int(tx2)), min(frame_h, int(ty2))
    if (tx2 - tx1) < 0.5 * fw or (ty2 - ty1) < 0.5 * fh:
        return None
    return (tx1, ty1, tx2, ty2)


def busto_bbox(face, frame_w: int, frame_h: int, cfg: Config):
    """Caja de BUSTO (cabeza + hombros) para la foto final de display.

    A diferencia del crop de cara (tight, para embeddings) y del torso (solo
    ropa, L1b), este incluye la cabeza (arriba) y algo de pecho: es la imagen
    "de persona" que se muestra en el panel, con píxeles reales en el torso y
    solo la cara restaurada. Devuelve (x1, y1, x2, y2) o None si no es viable.
    """
    x1, y1, x2, y2 = face.bbox
    fw, fh = x2 - x1, y2 - y1
    if fw <= 0 or fh <= 0:
        return None
    cx = (x1 + x2) / 2.0
    w = fw * cfg.busto_w_face
    h = fh * cfg.busto_h_face
    top = y1 - fh * cfg.busto_head_pad
    # Cara pegada al borde superior (top < 0): la cabeza quedaría recortada y el
    # crop degeneraba en una tira estrecha. Se ancla arriba y se compensa la
    # altura hacia abajo (head_pad + h_face) para conservar el busto completo.
    if top < 0:
        top = 0
        h = fh * (cfg.busto_h_face + cfg.busto_head_pad)
    bx1 = max(0, int(cx - w / 2.0))
    bx2 = min(frame_w, int(cx + w / 2.0))
    by1 = max(0, int(top))
    by2 = min(frame_h, int(top + h))
    if (bx2 - bx1) < fw or (by2 - by1) < fh:
        return None
    return (bx1, by1, bx2, by2)


def guardar_cara(ruta: str, local_id: str, camara_id: str, fichero: str, frame,
                 face, segs: float, cfg: Config, buffer: list, face_idx: int = 0) -> str:
    """Guarda el crop de una cara. Devuelve el motivo para el embudo (Fase 0):
    'dedup' | 'blur' | 'empty' | 'saved'."""
    # dedup: si ya guardamos una cara casi idéntica hace poco, la saltamos
    for b in buffer:
        if float(face.embedding @ b) > cfg.dedup_cosine:
            return "dedup"
    # Fase 2: en captura solo se filtra puro ruido (capture_min_sharpness). El
    # umbral de admisión (min_sharpness) se aplica al decidir identidad, NO aquí:
    # descartar aquí a una persona solo porque su único frame salió borroso la
    # hacía desaparecer para siempre (fuga de recall).
    _min_sharp = cfg.capture_min_sharpness if cfg.capture_keep_all else cfg.min_sharpness
    if face_sharpness(frame, face) < _min_sharp:
        return "blur"
    buffer.append(face.embedding)
    if len(buffer) > 8:
        buffer.pop(0)

    h, w = frame.shape[:2]
    x1, y1, x2, y2 = face.bbox
    # pad proporcional al tamaño de la cara (más contexto en caras pequeñas;
    # antes era un pad fijo de 50 px que recortaba caras lejanas).
    pad = int(0.35 * max(y2 - y1, x2 - x1)) + 10
    x1, y1 = max(0, x1 - pad), max(0, y1 - pad)
    x2, y2 = min(w, x2 + pad), min(h, y2 + pad)
    crop = frame[y1:y2, x1:x2]
    if crop.size == 0:
        return "empty"

    out_dir = os.path.join(ruta, "motor/caras/sinclasificar", local_id, camara_id)
    os.makedirs(out_dir, exist_ok=True)
    # A (2 caras en el mismo frame): el nombre incluye el índice de la cara en el
    # frame. Sin él, dos caras del mismo frame muestreado escribían el MISMO
    # nombre y la segunda sobrescribía la primera (crop tight y busto), perdiendo
    # una identidad y dejando bustos con la cara equivocada. El índice se aplica
    # por igual a tight/busto/torso para que los stems sigan casando.
    nombre = f"{fichero}_{segs:.6f}_{face_idx}"
    # PNG sin pérdidas: el crop es el input del SR/GFPGAN; guardarlo como JPEG
    # añadía una generación de compresión sobre caras ya muy pequeñas (~45 px).
    cv2.imwrite(os.path.join(out_dir, nombre + ".png"), crop)

    # Foto de busto (display): contexto cabeza+hombros, mismo stem en <cam>_busto/.
    # Se usa para la foto final que se muestra en el panel (torso real nítido).
    if cfg.busto_enabled:
        bb = busto_bbox(face, w, h, cfg)
        if bb is not None:
            busto = frame[bb[1]:bb[3], bb[0]:bb[2]]
            if busto.size > 0:
                busto_dir = os.path.join(ruta, "motor/caras/sinclasificar", local_id, f"{camara_id}_busto")
                os.makedirs(busto_dir, exist_ok=True)
                cv2.imwrite(os.path.join(busto_dir, nombre + ".png"), busto)

    # C (evidencia nativa): el frame completo, no el recorte, para el "Frame
    # original" del panel. Rediseño 2026-10-02: UNA VEZ POR FOTOGRAMA (base sin
    # índice de cara) y acotado (lado mayor RF_EVIDENCE_MAX_SIDE, JPEG
    # RF_EVIDENCE_JPEG_QUALITY). Antes se guardaba por cara a 1080p q90: con el
    # clasificador retrasado, 35k frames llenaron 17 GB de disco.
    # getattr: un worker con config antiguo asume True en vez de romper la captura.
    if getattr(cfg, "save_original_frame", True):
        try:
            base = f"{fichero}_{segs:.6f}"
            frame_dir = os.path.join(ruta, "motor/caras/sinclasificar", local_id, f"{camara_id}_frame")
            os.makedirs(frame_dir, exist_ok=True)
            frame_path = os.path.join(frame_dir, base + ".jpg")
            if not os.path.exists(frame_path):
                ev = frame
                max_side = int(getattr(cfg, "evidence_max_side", 1280) or 0)
                eh, ew = ev.shape[:2]
                if max_side > 0 and max(eh, ew) > max_side:
                    s = max_side / float(max(eh, ew))
                    ev = cv2.resize(ev, (max(1, int(round(ew * s))), max(1, int(round(eh * s)))),
                                    interpolation=cv2.INTER_AREA)
                cv2.imwrite(frame_path, ev,
                            [cv2.IMWRITE_JPEG_QUALITY,
                             int(getattr(cfg, "evidence_jpeg_quality", 80) or 80)])
        except Exception as e:  # noqa: BLE001
            print(f"[frame] fallo guardando frame nativo {nombre}: {e}", flush=True)

    # F1: crop de torso separado (mismo stem) para la capa L1b.
    # Si no hay torso visible (persona muy cerca / caja fuera), NO se guarda:
    # la capa quedará sin señal (c_torso=0) y el peso se redistribuye.
    tb = torso_bbox(face, w, h, cfg)
    if tb is not None:
        torso = frame[tb[1]:tb[3], tb[0]:tb[2]]
        if torso.size > 0:
            torso_dir = os.path.join(ruta, "motor/caras/sinclasificar", local_id, f"{camara_id}_cuerpo")
            os.makedirs(torso_dir, exist_ok=True)
            cv2.imwrite(os.path.join(torso_dir, nombre + ".jpg"), torso)
    return "saved"


def guardar_cuerpo_sin_cara(ruta: str, local_id: str, camara_id: str, fichero: str,
                            frame, bbox, segs: float, cfg: Config, body_buffer: list) -> bool:
    """F7: guarda el crop de CUERPO de una persona SIN cara visible (de espaldas).

    Contrato de nombres: `<cam>_cuerpo/<fichero>_<segs>_nocara.jpg` — el sufijo
    `_nocara` distingue estos crops de los de torso compañero (mismo stem que la
    cara). El clasificador los procesa SOLO con torso+VLM; NUNCA crea persona
    nueva por un crop de espaldas no identificable.
    """
    h, w = frame.shape[:2]
    x, y, bw, bh = bbox
    # margen para no cortar cabeza/piés
    x1, y1 = max(0, int(x - 0.1 * bw)), max(0, int(y - 0.05 * bh))
    x2, y2 = min(w, int(x + bw * 1.1)), min(h, int(y + bh * 1.05))
    crop = frame[y1:y2, x1:x2]
    if crop.size == 0:
        return False
    # dedup por IoU con crops recientes de la misma persona
    for b in body_buffer:
        if bbox_iou((x, y, bw, bh), b) > 0.85:
            return False
    body_buffer.append((x, y, bw, bh))
    if len(body_buffer) > 12:
        body_buffer.pop(0)

    out_dir = os.path.join(ruta, "motor/caras/sinclasificar", local_id, f"{camara_id}_cuerpo")
    os.makedirs(out_dir, exist_ok=True)
    nombre = f"{fichero}_{segs:.6f}_nocara"
    cv2.imwrite(os.path.join(out_dir, nombre + ".jpg"), crop)
    return True


def _detect_faces(frame, cfg: Config) -> list:
    """Detección de caras del frame; en DOS NIVELES (P3) hace una pasada barata.

    Con `two_stage_det` (default OFF): se ejecuta primero `analyze` a
    `two_stage_det_size` (barato); solo si esa pasada encuentra alguna cara se
    ejecuta la pasada completa a `det_size`. Ahorra el coste dominante de
    RetinaFace@1280 en los frames sin cara. Puede bajar recall (gate motor/eval).
    """
    full = (cfg.det_size, cfg.det_size)
    if not getattr(cfg, "two_stage_det", False):
        return analyze(frame, det_size=full, min_score=cfg.capture_min_det_score)
    cheap_sz = int(getattr(cfg, "two_stage_det_size", 640) or 640)
    pre = analyze(frame, det_size=(cheap_sz, cheap_sz), min_score=cfg.capture_min_det_score)
    if not pre:
        return []
    return analyze(frame, det_size=full, min_score=cfg.capture_min_det_score)


def _gate_hay_cara(cap, cfg: Config, frame_ini: int, frame_fin: int | None) -> bool:
    """Filtro previo: ¿hay alguna cara en una muestra de frames del clip?

    Mira `cfg.face_gate_samples` frames repartidos (20/50/80 % del rango) con el detector
    a `cfg.face_gate_det_size` (640). Coste medido ~0,8 s por clip frente a ~100 s de una
    pasada completa a 1280 con `face_every=2`. Si devuelve False, el clip sigue procesándose
    para CRUCES de línea (baratos) pero se salta la inferencia de caras.
    """
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    ini = int(frame_ini or 0)
    fin = int(frame_fin) if frame_fin is not None else total
    n = max(1, int(cfg.face_gate_samples))
    posiciones = [ini + int((fin - ini) * (k + 1) / (n + 1)) for k in range(n)]
    posiciones = [p for p in posiciones if p >= 0 and (not total or p < total)]
    if not posiciones:
        return True          # sin información: no se descarta nada
    ahorro_pos = cap.get(cv2.CAP_PROP_POS_FRAMES)
    try:
        for pos in posiciones:
            cap.set(cv2.CAP_PROP_POS_FRAMES, pos)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            if analyze(frame, det_size=(int(cfg.face_gate_det_size),
                                        int(cfg.face_gate_det_size)),
                       min_score=cfg.capture_min_det_score):
                return True
        return False
    finally:
        try:
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(ahorro_pos or ini))
        except Exception:  # noqa: BLE001
            pass


def process_video(local_id: str, camara_id: str, fichero: str, ruta: str,
                  cfg: Config, face_every: int, lineas: list | None = None,
                  efectos: bool = True, eventos: list | None = None,
                  resumen: dict | None = None,
                  frame_ini: int = 0, frame_fin: int | None = None,
                  collector=None, video_path_override: str | None = None) -> int:
    video_path = video_path_override or os.path.join(
        ruta, "motor/videos", local_id, camara_id, fichero
    )
    if not os.path.exists(video_path):
        return 0
    t_ini = time.time()
    try:
        t_cierre = os.path.getmtime(video_path)
    except OSError:
        t_cierre = None

    # En modo pool las líneas llegan del exterior (la casa las consulta en la BD):
    # el worker no habla con `ws.php`.
    if lineas is None:
        lineas = cargar_lineas(camara_id)

    fecha_base = fecha_base_video(fichero)

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return 0

    # Resolución real del vídeo: las líneas viven en el lienzo del panel
    # (CANVAS_WIDTH×CANVAS_HEIGHT) y hay que llevarlas al fotograma.
    frame_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    frame_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    if frame_w <= 0 or frame_h <= 0:
        probe_ok, probe = cap.read()
        if probe_ok and probe is not None:
            frame_h, frame_w = probe.shape[:2]
        else:
            frame_w, frame_h = CANVAS_WIDTH, CANVAS_HEIGHT
        try:
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(frame_ini or 0))
        except Exception:  # noqa: BLE001
            pass
    sx_linea = (frame_w / CANVAS_WIDTH) if CANVAS_WIDTH else 1.0
    sy_linea = (frame_h / CANVAS_HEIGHT) if CANVAS_HEIGHT else 1.0
    cruce_cfg = CrossingConfig.from_env(ruta)
    # El margen del segmento se define en px del lienzo: se escala al vídeo.
    cruce_cfg = replace(
        cruce_cfg,
        segment_margin_px=cruce_cfg.segment_margin_px * ((sx_linea + sy_linea) / 2.0),
    )
    lineas_frame = [
        Line(l.x1 * sx_linea, l.y1 * sy_linea, l.x2 * sx_linea, l.y2 * sy_linea,
             line_id=l.line_id)
        for l in lineas
    ]
    lineas_por_id = {str(l.line_id): l for l in lineas}
    cruce_engine = CrossingEngine(lineas_frame, cruce_cfg) if lineas_frame else None
    persona_det = PersonDetector(cruce_cfg)

    # Gate de caras (opt-in): si el clip no tiene ninguna cara, se evita la inferencia.
    gate_sin_cara = False
    if getattr(cfg, "face_gate", False):
        gate_sin_cara = not _gate_hay_cara(cap, cfg, frame_ini, frame_fin)

    fps = cap.get(cv2.CAP_PROP_FPS) or 10.0
    # Rango de frames opcional (troceado distribuido): el índice es ABSOLUTO en el
    # vídeo, de modo que `ts=frame_idx/fps` y el muestreo `frame_idx % face_every`
    # coinciden con los de una pasada completa (los segmentos son consistentes).
    frame_idx = int(frame_ini or 0)
    frames_leidos = 0
    if frame_ini:
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
    buffer = []
    body_buffer = []
    cruces = 0
    # Fase 0 (embudo): desglose de lo que ocurre con las caras detectadas.
    caras_detect = 0
    caras_guard = 0
    caras_borroso = 0
    caras_dedup = 0
    cuerpos = 0

    while True:
        if frame_fin is not None and frame_idx >= frame_fin:
            break
        ret, frame = cap.read()
        if not ret:
            break
        ts = frame_idx / fps

        # cruces de línea (un motor común para todas las líneas de la cámara)
        if cruce_engine is not None:
            for ev in cruce_engine.process(frame, ts):
                # El evento sale en px del vídeo; BD y panel usan el lienzo.
                ev.x, ev.y = point_to_canvas(ev.x, ev.y, frame_w, frame_h)
                linea = lineas_por_id.get(str(ev.line_id),
                                          Line(0, 0, 0, 0, line_id=ev.line_id))
                guardar_cruce(ruta, ev, linea, fecha_base, efectos=efectos, eventos=eventos)
                if collector is not None:
                    try:
                        collector.on_crossing(ev, linea)
                    except Exception:  # noqa: BLE001 — la captura nunca se rompe por un colector
                        pass
                cruces += 1

        # caras (muestreo para no saturar CPU). El gate puede saltarse toda esta parte.
        if not gate_sin_cara and frame_idx % face_every == 0:
            faces = _detect_faces(frame, cfg)
            caras_detect += len(faces)
            for fi, f in enumerate(faces):
                estado = guardar_cara(ruta, local_id, camara_id, fichero, frame, f, ts,
                                      cfg, buffer, face_idx=fi)
                if estado == "saved":
                    caras_guard += 1
                elif estado == "blur":
                    caras_borroso += 1
                elif estado == "dedup":
                    caras_dedup += 1
                if collector is not None:
                    try:
                        collector.on_face(f, frame_idx, ts, estado)
                    except Exception:  # noqa: BLE001
                        pass

            # F7: personas SIN cara (de espaldas) -> crop de cuerpo
            for bb in persona_det.process(frame):
                tiene_cara = any(bbox_overlap(bb, tuple(f.bbox)) for f in faces)
                if collector is not None:
                    try:
                        collector.on_body(bb, frame_idx, ts, tiene_cara)
                    except Exception:  # noqa: BLE001
                        pass
                if not tiene_cara:
                    if guardar_cuerpo_sin_cara(ruta, local_id, camara_id, fichero,
                                               frame, bb, ts, cfg, body_buffer):
                        cuerpos += 1

        frame_idx += 1
        frames_leidos += 1

    cap.release()

    if efectos:
        # P0/WS1: latencia end-to-end (cierre del clip -> análisis terminado).
        t_fin = time.time()
        log_latencia(
            ruta, local_id, "extract", cam=camara_id, fichero=fichero,
            frames=frames_leidos,
            t_clip=(fecha_base.timestamp() if fecha_base else None),
            t_cierre=t_cierre, t_ini=t_ini, t_fin=t_fin,
            dur_s=(t_fin - t_ini),
            espera_s=((t_ini - t_cierre) if t_cierre else None),
        )
        # Comportamiento clásico (local): borra origen + marker y registra el embudo.
        os.remove(video_path)
        # marker file de detector.php
        marker = os.path.join(ruta, "aux", fichero + ".txt")
        if os.path.exists(marker):
            os.remove(marker)

        # Fase 0: registrar el resultado del vídeo para el embudo de recall.
        log_evento(ruta, local_id, "video", cam=camara_id, fichero=fichero,
                   frames=frames_leidos, caras_detect=caras_detect, caras_guard=caras_guard,
                   caras_borroso=caras_borroso, caras_dedup=caras_dedup,
                   cuerpos=cuerpos, cruces=cruces,
                   gate=("sin_cara" if gate_sin_cara else "con_cara"))
    elif resumen is not None:
        # Modo pool: la casa aplicará borrado, marker, cruces y embudo con estos datos.
        resumen.update({
            "local": local_id, "cam": camara_id, "fichero": fichero,
            "frames": frames_leidos,
            "frame_ini": frame_idx - frames_leidos, "frame_fin": frame_idx,
            "cruces": len(eventos or []),
            "gate": "sin_cara" if gate_sin_cara else "con_cara",
            "caras_detect": caras_detect, "caras_guard": caras_guard,
            "caras_borroso": caras_borroso, "caras_dedup": caras_dedup,
            "cuerpos": cuerpos,
        })

    print(f"procesa_video {local_id}/{camara_id} {fichero}: {frames_leidos} frames, {cruces} cruces, "
          f"gate={'sin_cara' if gate_sin_cara else 'con_cara'}, "
          f"{caras_detect} caras detectadas, {caras_guard} guardadas "
          f"({caras_borroso} borrosas, {caras_dedup} dedup), {cuerpos} cuerpos-sin-cara", flush=True)
    return frames_leidos


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("local_id")
    ap.add_argument("camara_id")
    ap.add_argument("fichero")
    ap.add_argument("--ruta", default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
    ap.add_argument("--face-every", type=int, default=None)
    ap.add_argument("--min-sharpness", type=float, default=None)
    ap.add_argument("--dedup-cosine", type=float, default=0.97)
    ap.add_argument("--from", dest="frame_ini", type=int, default=0)
    ap.add_argument("--to", dest="frame_fin", type=int, default=None)
    args = ap.parse_args()

    # F1: topes de hilos OpenCV/torch (anti-sobresuscripción con el resto del
    # motor y con los clasificadores). No cambia los resultados del análisis.
    from motor.core.threads import limit_threads
    limit_threads()

    # Config.from_env (no Config()): aplica los overrides de .env (RF_MIN_SHARPNESS,
    # RF_DET_SIZE, etc.) igual que clasificador.py y reprocesar.py.
    cfg = Config.from_env(args.ruta)
    if args.min_sharpness is not None:
        cfg.min_sharpness = args.min_sharpness
    cfg.dedup_cosine = args.dedup_cosine
    face_every = args.face_every if args.face_every is not None else cfg.face_every

    process_video(args.local_id, args.camara_id, args.fichero, args.ruta, cfg, face_every,
                  frame_ini=args.frame_ini, frame_fin=args.frame_fin)
    return 0


if __name__ == "__main__":
    sys.exit(main())
