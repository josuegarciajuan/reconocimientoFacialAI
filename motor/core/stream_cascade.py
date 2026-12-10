"""Cascada de decisión para el camino del STREAM (2026-12-04).

El stream (`RF_STREAM_MODE=authority`) decide en `AutonomousIdentityService`,
que hasta ahora solo usaba la cara. En `.env` había torso/atributos/silueta/VLM
activos pero INERTES en el stream: 0 de 210 personas tenían descriptor de torso,
y una cara de perfil (cuyo embedding ArcFace no discrimina) se publicaba en la
persona equivocada o creaba un fantasma.

Este módulo construye los proveedores de capas (L1b/L1c/L2/L3) con CROPS EN
MEMORIA (el worker no tiene rutas de fichero) y delega la decisión en
`fusion.decide_situational`, que ya implementa autoridad/acuerdo/veto y la banda
baja con acuerdos independientes.

Reglas:
  - La cara sigue siendo la AUTORIDAD. Torso/atributos/VLM/OpenAI solo
    corroboran o confirman en la zona gris; jamás deciden solos.
  - Todas las capas son best-effort: un proveedor roto devuelve `available=False`
    y la decisión continúa con las demás (nunca bloquea el stream).
  - OpenAI es el ÚLTIMO escalón: solo si la decisión es irreversible (crear
    identidad) y todas las capas locales han sido insuficientes.
"""
from __future__ import annotations

import dataclasses
import os
import shutil
import tempfile
import time

import numpy as np

from . import matching
from .appearance import appearance_similarity, freshness, torso_descriptor
from .config import Config
from .fusion import CascadeContext, decide_situational
from .matching import LayerScore
from .router import Situation
from .zones import silhouette_quality, silhouette_sim


@dataclasses.dataclass
class CascadeResolution:
    """Resultado de la escalera para una observación concreta."""

    person: str | None
    verdict: str
    score: float
    confident: bool = False
    layers: dict = dataclasses.field(default_factory=dict)


class StreamCascade:
    """Proveedores de capas para el worker del stream (sin ficheros externos)."""

    def __init__(self, store, cfg: Config, ruta: str, *, local_id: int = 1,
                 vlm=None, openai=None, clock=time.time):
        self.store = store
        self.cfg = cfg
        self.ruta = ruta
        self.local_id = int(local_id)
        self.clock = clock
        self._vlm = vlm
        self._openai = openai
        self._openai_used = 0
        self._openai_day = ""
        self.openai_calls = 0
        self.openai_denied = 0
        self.openai_decided = 0
        self.cascade_confirmations = 0

    # -- proveedores ----------------------------------------------------

    def _torso_provider(self, query_desc):
        cfg = self.cfg

        def _f(cod: str) -> LayerScore:
            if not cfg.stream_torso_enabled or query_desc is None:
                return LayerScore(available=False, reason="sin_torso")
            gal = self.store.person_appearance(cod)
            if not gal or not gal.get("desc"):
                return LayerScore(available=False, reason="sin_galeria_cuerpo")
            best_s = best_f = 0.0
            best_c = 0.0
            max_sim = max_fresh = 0.0
            now = self.clock()
            for d, ts in zip(gal["desc"], gal.get("ts") or [0.0] * len(gal["desc"])):
                s = appearance_similarity(query_desc, np.asarray(d, dtype=np.float32))
                fr = freshness(float(ts or 0.0), now, cfg.torso_ttl_days)
                max_sim = max(max_sim, s)
                max_fresh = max(max_fresh, fr)
                if s * fr > best_c:
                    best_c, best_s, best_f = s * fr, s, fr
            if best_c <= 0.0:
                # Distinguir POR QUÉ no hay señal. Antes todo caía en
                # "ropa_caducada", pero tras arreglar la similitud (antes casi
                # siempre 0) ese motivo engañoso también cubría el caso de una
                # galería fresca que simplemente no se parece al query.
                if max_fresh <= 0.0:
                    return LayerScore(available=False, reason="ropa_caducada")
                if max_sim <= 0.0:
                    return LayerScore(available=False, reason="sin_similitud")
                return LayerScore(available=False, reason="torso_sin_senal")
            conf = float(np.clip(best_f, 0.0, 1.0))
            return LayerScore(score=float(best_s), confidence=conf, available=True)
        return _f

    def _silueta_provider(self, query_sil):
        def _f(cod: str) -> LayerScore:
            if query_sil is None:
                return LayerScore(available=False)
            p = self.store.person(cod) or {}
            sils = p.get("sil") or []
            best = 0.0
            for s in sils:
                if s is None:
                    continue
                best = max(best, silhouette_sim(query_sil, np.asarray(s)))
            if best <= 0.0:
                return LayerScore(available=False)
            ok, conf = silhouette_quality(query_sil)
            return LayerScore(score=float(best), confidence=float(conf),
                              available=bool(ok))
        return _f

    def _vlm_provider(self, query_crop_path, tmpdir):
        cfg = self.cfg

        def _f(cod: str) -> LayerScore:
            if not cfg.vlm_enabled:
                return LayerScore(available=False, reason="vlm_off")
            if not bool(getattr(cfg, "stream_vlm_inline", False)):
                return LayerScore(available=False, reason="vlm_offline_only")
            if self._vlm is None or not query_crop_path:
                return LayerScore(available=False)
            cand = self._candidate_photo(cod)
            if not cand:
                return LayerScore(available=False, reason="sin_foto_candidato")
            try:
                return self._vlm.compare(query_crop_path, cand)
            except Exception:  # noqa: BLE001 — una capa rota degrada
                return LayerScore(available=False)
        return _f

    def _openai_provider(self, query_crop_path):
        cfg = self.cfg

        def _f(cod: str) -> LayerScore:
            if not (cfg.openai_enabled and cfg.external_provider_allowed):
                return LayerScore(available=False, reason="openai_off")
            if not query_crop_path or not self._openai_allowed():
                return LayerScore(available=False, reason="openai_no_extremo")
            cand = self._candidate_photo(cod)
            if not cand:
                return LayerScore(available=False)
            try:
                self._count_openai()
                return self._openai.compare(query_crop_path, cand)
            except Exception:  # noqa: BLE001
                return LayerScore(available=False)
        return _f

    # -- utilidades -----------------------------------------------------

    def _candidate_photo(self, cod: str) -> str | None:
        """Ruta de una foto real del candidato (para VLM/OpenAI).

        Prioridad: registro de retratos; si está vacío (hoy en producción),
        `photos.find_person_photos` (caras_procesadas / motor/caras).
        """
        d = os.path.join(self.ruta, "motor/portraits", str(self.local_id), str(cod))
        if os.path.isdir(d):
            files = sorted((f for f in os.listdir(d)
                            if f.lower().endswith((".jpg", ".jpeg", ".png"))))
            if files:
                return os.path.join(d, files[-1])
        try:
            from .photos import find_person_photos
            # 2026-12-04: el parámetro se llama `max_n`; con `limit=` lanzaba
            # TypeError y una excepción silenciosa dejaba SIEMPRE sin foto de
            # candidato (VLM/OpenAI nunca podían comparar).
            photos = find_person_photos(self.ruta, str(self.local_id), cod, max_n=1)
            if photos:
                return photos[0]
        except Exception:  # noqa: BLE001
            pass
        return None

    def _openai_allowed(self) -> bool:
        """Presupuesto diario del escalón extremo (contador en memoria)."""
        cfg = self.cfg
        today = time.strftime("%Y-%m-%d", time.localtime(self.clock()))
        if today != self._openai_day:
            self._openai_day = today
            self._openai_used = 0
        return self._openai_used < max(0, int(getattr(
            cfg, "openai_extreme_daily", cfg.openai_daily_budget)))

    def _count_openai(self) -> None:
        self._openai_used += 1
        self.openai_calls += 1

    # -- resolución -----------------------------------------------------

    def resolve(self, *, face_scores: dict[str, float], pose_label: str | None,
                sharpness: float, torso_desc=None, silueta=None,
                face_crop=None, session_size: int = 1,
                irreversible: bool = False) -> CascadeResolution:
        """Ejecuta la escalera para una observación y devuelve a quién asignarla.

        `irreversible`: la decisión crearía una identidad nueva (o fusionaría)
        → habilita el último escalón (OpenAI), siempre con presupuesto.
        """
        cfg = self.cfg
        if not cfg.stream_cascade or not face_scores:
            return CascadeResolution(None, "unavailable", 0.0)
        tmpdir = None
        query_path = None
        try:
            if face_crop is not None and (cfg.vlm_enabled or cfg.openai_enabled):
                tmpdir = tempfile.mkdtemp(prefix="rfstream_")
                query_path = os.path.join(tmpdir, "query.jpg")
                try:
                    import cv2
                    cv2.imwrite(query_path, face_crop)
                except Exception:  # noqa: BLE001
                    query_path = None
            ctx = CascadeContext(
                torso=self._torso_provider(torso_desc),
                silueta=self._silueta_provider(silueta),
                vlm=self._vlm_provider(query_path, tmpdir),
                openai=self._openai_provider(query_path)
                if (irreversible and session_size >= int(getattr(
                    cfg, "openai_extreme_min_obs", 2))) else None,
            )
            eff = dataclasses.replace(
                cfg,
                torso_enabled=bool(cfg.stream_torso_enabled),
                # El escalón extremo se controla aquí, no por el flag global.
                openai_enabled=bool(cfg.openai_enabled and irreversible
                                    and cfg.external_provider_allowed),
            )
            s1 = max(face_scores.values())
            s2 = sorted(face_scores.values(), reverse=True)[1] if len(face_scores) > 1 else 0.0
            face_layer = LayerScore(
                score=float(s1),
                confidence=float(matching.face_confidence(s1, s2, sharpness, eff)),
                available=True,
            )
            situation = Situation(pose=pose_label, sharpness=float(sharpness),
                                  has_face=True, has_torso=torso_desc is not None)
            result = decide_situational(face_scores, ctx, eff, face_layer, situation)
            confident = result.verdict == "match" and bool(result.person)
            if confident:
                self.cascade_confirmations += 1
                if any(name in (result.layer_scores or {}) for name in ("openai",)):
                    self.openai_decided += 1
            return CascadeResolution(
                person=result.person if confident else None,
                verdict=result.verdict,
                score=float(result.best_score),
                confident=confident,
                layers=dict(result.layer_scores or {}),
            )
        except Exception:  # noqa: BLE001 — la escalera nunca rompe el stream
            return CascadeResolution(None, "error", 0.0)
        finally:
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)

    # -- escalera previa al nacimiento (spec 34) --------------------------

    def birth_check(self, *, scores: dict[str, float], pose_label: str | None,
                    sharpness: float, torso_desc=None, silueta=None,
                    session_size: int = 1,
                    recent_passes=None, current=None) -> dict:
        """Antes de crear una persona: ¿alguno de los mejores candidatos es ella?

        Evalúa los `stream_cascade_topk` mejores candidatos con la escala del
        servicio de identidad (centroide) y las capas LOCALES (torso, silueta;
        VLM solo si `stream_vlm_inline`; OpenAI NUNCA aquí). Cada candidato pasa
        por `decide_situational` (banda baja: >= `low_band_min_agreements`
        acuerdos independientes; atributos no deciden). Se asigna solo si
        exactamente UN candidato es "match"; con dos o más es ambiguo y se
        deja nacer (preferible un duplicado recuperable a una mezcla).

        Regla de CORTE DE PISTA (spec 36): si la escalera no da ningún `match`
        pero el top del ranking está en continuidad FÍSICA (misma cámara, poco
        tiempo, misma posición) con un pase reciente de una identidad ya
        existente en la MISMA cámara (normalmente la propia candidata: el mismo
        cuerpo que vuelve), y su coseno llega a `continuity_min_cos`, se asigna
        a esa persona con `assigned_by="continuity"`. Solo si es el único
        candidato plausible (margen >= 0,05 frente al 2º o 2º por debajo del
        suelo de nacimiento).

        `current` describe el pase que va a nacer: {ts, camera_id, bbox,
        face_side}. `recent_passes` son los ya publicados (deque en memoria).

        Devuelve {"person", "score", "ambiguous", "assigned_by", "detail",
        "candidates": [...]}.
        """
        cfg = self.cfg
        out = {"person": None, "score": 0.0, "ambiguous": False,
               "assigned_by": None, "detail": None, "candidates": []}
        if not cfg.stream_cascade or not scores:
            return out
        floor = float(cfg.centroid_new_low_floor)
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        top = [(c, float(s)) for c, s in ranked[:max(1, int(cfg.stream_cascade_topk))]
               if float(s) >= floor]
        if not top:
            return out
        eff = dataclasses.replace(
            cfg,
            torso_enabled=bool(cfg.stream_torso_enabled),
            openai_enabled=False,                 # jamás en el nacimiento
            vlm_enabled=bool(cfg.vlm_enabled and cfg.stream_vlm_inline),
            match_threshold=cfg.centroid_match_threshold,
            secure_threshold=max(cfg.centroid_secure_threshold,
                                 cfg.centroid_match_threshold + 0.03),
            margin=cfg.centroid_margin,
            new_low_floor=cfg.centroid_new_low_floor,
            # 2026-12-10: la silueta NUNCA confirma un nacimiento.
            silueta_confirm_enabled=False,
        )
        ctx = CascadeContext(
            torso=self._torso_provider(torso_desc),
            silueta=self._silueta_provider(silueta),
        )
        matched = []
        for cod, s in top:
            fs = {cod: s}
            face_layer = LayerScore(
                score=s,
                confidence=float(matching.face_confidence(s, 0.0, sharpness, eff)),
                available=True)
            situation = Situation(pose=pose_label, sharpness=float(sharpness),
                                  has_face=True, has_torso=torso_desc is not None)
            try:
                res = decide_situational(fs, ctx, eff, face_layer, situation)
            except Exception:  # noqa: BLE001 — la escalera nunca rompe el stream
                continue
            votes = {n: {"score": round(float(l.score), 3),
                         "conf": round(float(l.confidence), 3),
                         "ok": bool(l.available), "why": l.reason}
                     for n, l in (res.layer_scores or {}).items() if n != "cara"}
            out["candidates"].append(
                {"person": cod, "face": round(s, 3), "verdict": res.verdict,
                 "layers": votes})
            if res.verdict == "match":
                matched.append((cod, s))
        if len(matched) == 1:
            out["person"], out["score"] = matched[0]
            out["assigned_by"] = "cascade_match"
        elif len(matched) > 1:
            out["ambiguous"] = True
        else:
            # Spec 36: ni un match biométrico, pero puede ser el MISMO cuerpo
            # que hace 10 s en el mismo punto (corte de pista). Solo el top y
            # solo con margen claro (el 2º no debe ser igual de plausible).
            cont = self._continuity_birth(top, cfg, recent_passes, current)
            if cont is not None:
                out["person"] = cont["person"]
                out["score"] = cont["score"]
                out["assigned_by"] = "continuity"
                out["detail"] = cont["detail"]
        return out

    def _continuity_birth(self, top, cfg: Config, recent_passes, current):
        """Asigna por continuidad física si el top es el único plausible.

        Medido (spec 36): el duplicado 3↔5 estaba a Δt 9,9 s, 0,02 lados de
        distancia e IoU 0,64; las personas distintas a 2,97-9,62 lados e IoU 0.
        El coseno del top contra la persona anterior (0,20-0,25 en poses
        extremas) es bajo, pero >= 0,18 deja fuera al impostor (p99 0,15).

        `top` ya viene filtrado por `centroid_new_low_floor` (0,20) y ordenado.
        """
        if not top or not recent_passes or not current:
            return None
        cod, score = top[0]
        try:
            min_cos = float(getattr(cfg, "continuity_min_cos", 0.18))
        except (TypeError, ValueError):
            min_cos = 0.18
        if float(score) < min_cos:
            return None
        # "único candidato plausible": margen >= 0,05 frente al 2º, o el 2º por
        # debajo del suelo (que es lo mismo que len(top) == 1, porque `top` ya
        # está filtrado por el suelo).
        if len(top) > 1:
            second = float(top[1][1])
            floor = float(getattr(cfg, "centroid_new_low_floor", 0.20))
            if second >= floor and (float(score) - second) < 0.05:
                return None
        try:
            from . import continuity
        except Exception:  # noqa: BLE001 — sin módulo se mantiene el nacimiento
            return None
        best = None
        cur = dict(current)
        cur["person"] = cod
        for rp in recent_passes:
            if not isinstance(rp, dict):
                continue
            other = str(rp.get("person") or "")
            if not other:
                continue
            # Solo vale la continuidad con el PROPIO candidato del top: es el
            # único del que tenemos su coseno (`top[0]`). Asignar a `cod` por
            # estar cerca del sitio donde hace 20 s estaba OTRA persona sería
            # una fusión sin biometría; las filas del deque no traen score
            # contra `cod`. El caso medido (ficha 3 → vuelve el mismo cuerpo y
            # el top es la 3) cumple esta condición; el pase de nacimiento del
            # provisional nuevo aún no está en el deque (se añade tras aplicar
            # la decisión), así que no hay que excluir a nadie más.
            if other != cod:
                continue
            if not continuity.is_continuation(cur, rp, cfg):
                continue
            try:
                dt = abs(float(cur.get("ts")) - float(rp.get("ts")))
            except (TypeError, ValueError):
                dt = 0.0
            if best is None or dt < best[0]:
                dist, iou, side = continuity.bbox_geometry(
                    cur.get("bbox"), rp.get("bbox"))
                if side <= 0:
                    side = max(float(cur.get("face_side") or 0.0),
                               float(rp.get("face_side") or 0.0))
                dist_side = (dist / side) if side > 0 else None
                best = (dt, {"dt": round(dt, 3),
                             "dist_side": (round(float(dist_side), 3)
                                           if dist_side is not None else None),
                             "iou": round(float(iou), 3),
                             "score": round(float(score), 4),
                             "other": other})
        if best is None:
            return None
        return {"person": cod, "score": float(score), "detail": best[1]}

    def stats(self) -> dict:
        return {
            "cascade_confirmations": self.cascade_confirmations,
            "openai_calls": self.openai_calls,
            "openai_decided": self.openai_decided,
        }

    # -- descriptor de torso del query ----------------------------------

    @staticmethod
    def query_torso(img, face, cfg: Config):
        """Descriptor de ropa del query desde el frame completo (o None)."""
        try:
            from motor.procesa_video import torso_bbox
            h, w = img.shape[:2]
            tb = torso_bbox(face, w, h, cfg)
            if tb is None:
                return None
            desc = torso_descriptor(img, tb)
            if desc.size == 0 or float(np.abs(desc).sum()) <= 0.0:
                return None
            return desc
        except Exception:  # noqa: BLE001
            return None
