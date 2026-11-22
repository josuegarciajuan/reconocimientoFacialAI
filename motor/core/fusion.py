"""Motor de decisión SITUACIONAL (reenfoque A+B) — motor/core/fusion.py

Sustituye la fusión ponderada por un motor de EVIDENCIA con enrutado:

  - AUTORIDAD: la capa de cara/perfil decide la identidad. Sin cara (F7),
    torso+LLM mandan y NUNCA crean persona.
  - ACUERDO: en perfil/ángulos, la silueta es co-autoridad: debe superar
    `silueta_min_score` para confirmar "match"; si está y NO supera, el
    veredicto es "uncertain" (la silueta débil no desmiente, solo no confirma).
  - GATE DE IDENTIDAD: "new" <=> s1 < match_threshold. Las capas superiores
    jamás crean personas.
  - BANDA BAJA (2026-08-21): s1 en [new_low_floor, match_threshold) no crea
    "new" en silencio: si >= `low_band_min_agreements` capas de apoyo (torso/
    vlm/openai) coinciden FUERTE (>= gray_high con su confianza mínima), se
    asocia a top1 (anti-fragmentación de perfiles/espaldas: ArcFace cae a
    ~0.15-0.25 en poses extremas de personas conocidas). Un ÚNICO acuerdo LLM
    con c >= veto_conf también basta (p.ej. si un LLM está caído).
  - SUELO POR CARA: s1 >= secure_threshold NUNCA es "new" (mínimo "uncertain"),
    independientemente de la confianza de instancia c_cara (fix del bug de la
    media ponderada: una cara con coseno alto ya no se descarta por capas
    débiles con confianza no calibrada).
  - VETO: >=2 capas independientes (torso/vlm/openai) con c >= veto_conf y
    s < gray_low degradan un match seguro a "uncertain" (nunca a "new").
  - EARLY-EXIT: frontal nítida decide sola con la cara SOLO si el margen
    top1-top2 >= `early_exit_min_margin` (si el 2º candidato está cerca, la
    cara sola no es concluyente y se corrobora, pudiendo las capas vetar).
  - ZONA GRIS [match, secure): corroboración barato->caro; la primera capa
    de apoyo que confirma (>= umbral) da "match"; si ninguna, "uncertain".

`fuse()` se conserva SOLO como helper de desempate/reporte (p. ej. reagrupar).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import Config
from .matching import LayerScore, MatchResult, select_candidates
from .router import Situation, route


@dataclass
class CascadeContext:
    """Proveedores de capas per-candidato. Cada callable(cod) -> LayerScore.

    Los proveedores de capas caras (VLM/OpenAI) pueden devolver available=False
    si no hay presupuesto/caché/RAM (degradación, nunca bloqueo).
    """
    torso: object = None        # callable(cod) -> LayerScore (apariencia ropa)
    attributes: object = None   # callable(cod) -> LayerScore (visible attrs; report-only)
    zonas: object = None        # callable(cod) -> LayerScore (pose-conf, legacy)
    silueta: object = None      # callable(cod) -> LayerScore (geometría facial)
    perfil: object = None       # callable(cod) -> LayerScore (reservado: re-embedding perfil)
    vlm: object = None          # callable(cod) -> LayerScore (VLM local, L2)
    openai: object = None       # callable(cod) -> LayerScore (OpenAI, L3)

    def layer(self, name: str, cod: str) -> LayerScore | None:
        prov = getattr(self, name, None)
        if prov is None:
            return None
        try:
            ls = prov(cod)
        except Exception:  # noqa: BLE001 — una capa rota degrada, no rompe la cascada
            return LayerScore(available=False)
        if ls is None:
            return None
        return ls


def fuse(layers: dict[str, LayerScore], weights: dict[str, float]) -> tuple[float, float]:
    """Fusión ponderada (contrato Spec 08): (S, confianza agregada).

    w_i = c_i * p_i  ;  S = Σ(w_i*s_i) / Σ(w_i)
    Pesos-prior del contrato: cara=0.60, torso=0.15, LLM=0.25 (VLM + OpenAI).

    Una capa SIN señal (available=False, c=0 o sin peso-prior) queda fuera del
    numerador y del denominador: su peso se redistribuye automáticamente. Si
    no queda ninguna señal válida se devuelve (0.0, 0.0) de forma explícita,
    nunca una identidad por defecto ni una división por cero.
    """
    num = 0.0
    den = 0.0
    conf_avg = 0.0
    n = 0
    for name, ls in layers.items():
        if not ls.available or ls.confidence <= 0.0:
            continue
        w = ls.confidence * weights.get(name, 0.0)
        num += w * ls.score
        den += w
        conf_avg += ls.confidence
        n += 1
    if den <= 0.0:
        return 0.0, 0.0
    S = num / den
    conf = conf_avg / n if n else 0.0
    return float(S), float(conf)


def _result(verdict, person, s1, s2, face_scores, layers, cands) -> MatchResult:
    confs = [ls.confidence for ls in layers.values()
             if ls.available and ls.confidence > 0.0]
    conf = float(sum(confs) / len(confs)) if confs else 0.0
    return MatchResult(
        verdict=verdict, person=person,
        best_score=float(s1), second_score=float(s2),
        scores=dict(face_scores), confidence=conf,
        layer_scores=dict(layers), candidates=list(cands),
    )


def _weights(cfg: Config) -> dict[str, float]:
    """Pesos-prior para el helper `fuse` (reporte/desempate, no decisión)."""
    return {"cara": cfg.w_cara, "perfil": cfg.perfil_w, "silueta": cfg.silueta_w,
            "torso": cfg.w_torso, "zonas": cfg.w_torso, "vlm": cfg.w_llm,
            "openai": cfg.w_llm, "attributes": cfg.attributes_weight}


def _escalation(plan, cfg: Config, ctx: CascadeContext) -> list[str]:
    """Orden barato->caro de las capas de apoyo para la zona gris.

    SOLO capas con EVIDENCIA INDEPENDIENTE: silueta geométrica, torso/ropa y
    LLMs. Se excluye `zonas` (legacy): su score re-reporta s_face (la misma
    capa de cara), así que no puede corroborar ni vetar sin ser circular.
    """
    order = list(plan.support)
    # Fase 2: nunca reintroducir silueta como evidencia si su confirmación está
    # desactivada (defensa: el router ya no la pone en support/co_authority).
    if not cfg.silueta_confirm_enabled:
        order = [n for n in order if n != "silueta"]
    for name in ("torso", "vlm", "openai"):
        if name in order:
            continue
        enabled = {"torso": cfg.torso_enabled, "vlm": cfg.vlm_enabled,
                   "openai": cfg.openai_enabled}[name]
        if enabled:
            order.append(name)
    if cfg.attributes_enabled and "attributes" not in order:
        order.append("attributes")
    return order


def _agree_threshold(name: str, cfg: Config) -> float:
    """Score mínimo de una capa de apoyo para corroborar "match" en gris."""
    if name == "silueta":
        return cfg.silueta_min_score
    return cfg.gray_high


def _decide_body(face_scores, ctx: CascadeContext, cfg: Config, top: str,
                 face_layer: LayerScore, layers: dict, cands) -> MatchResult:
    """F7 — sin cara (espaldas): torso/VLM corroboran; NUNCA "new"."""
    for name in ("torso", "vlm", "openai"):
        ls = ctx.layer(name, top)
        if ls is None or not ls.available:
            continue
        layers[name] = ls
    S, conf = fuse(layers, _weights(cfg))
    if S >= cfg.gray_high and conf >= 0.35:
        return _result("match", top, face_layer.score, 0.0, face_scores, layers, cands)
    return _result("uncertain", None, face_layer.score, 0.0, face_scores, layers, cands)


def decide_situational(face_scores: dict[str, float],
                       ctx: CascadeContext,
                       cfg: Config,
                       face_layer: LayerScore,
                       situation: Situation | None = None,
                       robust_scores: dict[str, float] | None = None) -> MatchResult:
    """Motor de decisión situacional.

    face_scores : similitudes por persona de la capa cara (ya pose-consciente
                  si cfg.zones_enabled).
    ctx         : proveedores de las capas superiores (por candidato).
    face_layer  : LayerScore de la capa cara (score=s1, confidence=c_cara).
    situation   : pose/nitidez/presencia de cara y torso (None => default).
    robust_scores : scores top-k por persona (Fase 4, M2). Usados para exigir
                  margen robusto top1-top2 antes de asociar en zona ambigua
                  (M4): evita false-merges de dos personas "parecidas".
    """
    situation = situation or Situation()
    plan = route(situation, cfg)

    def _robust_margin_ok() -> bool:
        if not robust_scores:
            return True                       # sin robusto: no aplica margen
        rr = sorted(robust_scores.items(), key=lambda kv: kv[1], reverse=True)
        r1 = rr[0][1] if rr else 0.0
        r2 = rr[1][1] if len(rr) > 1 else 0.0
        return (r1 - r2) >= cfg.consolidate_min_margin

    cands = select_candidates(face_scores, cfg)
    if not cands:
        return MatchResult(verdict="new", scores=dict(face_scores),
                           confidence=face_layer.confidence,
                           layer_scores={"cara": face_layer}, candidates=[])

    top = cands[0]
    s1 = float(face_scores[top])
    s2 = float(max((v for k, v in face_scores.items() if k != top), default=0.0))
    layers: dict[str, LayerScore] = {"cara": face_layer}

    if not situation.has_face:
        return _decide_body(face_scores, ctx, cfg, top, face_layer, layers, cands)

    # --- Política B (2026-09-02): la cara es la AUTORIDAD real. ---
    # La silueta (y el resto de capas) ya NO puede bloquear por sí sola una
    # decisión de cara SEGURA (coseno >= secure). Orden de evidencia:
    #   1) s1 >= secure        -> match; solo 2 evidencias independientes
    #      BARATAS (silueta geométrica + torso/ropa, locales y sin coste LLM)
    #      en contradicción FUERTE degradan a uncertain (nunca new). LLM/VLM no
    #      se consultan aquí (coste/presupuesto); su veto sigue vivo en la zona
    #      gris ([match, secure)) donde de verdad se necesitan.
    #   2) [match, secure)     -> silueta co-autoridad en perfil/ángulos puede
    #      degradar a uncertain (nunca new); corroboración barato->caro; sin
    #      confirmación => uncertain (persona nueva + revisión en el llamador).
    #   3) s1 < match          -> gate de identidad + banda baja (>=2 acuerdos
    #      independientes; un ÚNICO LLM nunca decide) o review o new.

    # --- 1) SUELO SEGURO (política B, inapelable salvo 2 vetos baratos) ---
    if s1 >= cfg.secure_threshold:
        vetoes = 0
        for name in ("silueta", "torso"):
            # Fase 2: la silueta NO veta si su confirmación está desactivada
            # (se registra sin voto, nunca decide).
            enabled = {"silueta": cfg.silueta_enabled and cfg.silueta_confirm_enabled,
                       "torso": cfg.torso_enabled}[name]
            if not enabled:
                continue
            ls = ctx.layer(name, top)
            if ls is None or not ls.available:
                continue
            layers[name] = ls
            # evidencia contraria FUERTE: score bajo con confianza REAL alta
            if ls.score < cfg.gray_low and ls.confidence >= cfg.veto_conf:
                vetoes += 1
        if vetoes >= 2:
            return _result("uncertain", top, s1, s2, face_scores, layers, cands)
        return _result("match", top, s1, s2, face_scores, layers, cands)

    # --- 2) BANDA [match_threshold, secure_threshold) ---
    if s1 >= cfg.match_threshold:
        # co-autoridad (silueta en perfil/ángulos): con confianza suficiente,
        # bloquea a uncertain o confirma; sin señal fiable, se sigue escalando.
        for name in plan.co_authority:
            ls = ctx.layer(name, top)
            if ls is None:
                continue
            layers[name] = ls                      # registrar también si no available
            if not ls.available:
                continue
            if ls.confidence < cfg.min_layer_conf:
                continue                     # silueta de baja fiabilidad: neutra
            if ls.score < cfg.silueta_min_score:
                return _result("uncertain", top, s1, s2, face_scores, layers, cands)
            return _result("match", top, s1, s2, face_scores, layers, cands)

        # CORROBORACIÓN barato->caro: cada capa veta/confirma/es neutra.
        # La IA (vlm+openai) se consulta en grupo: cualquiera con acuerdo fuerte
        # confirma; ambas consultadas se registran con su motivo aunque no estén.
        # Atributos (M7): corroboran SOLO si una capa no-atributos da apoyo
        # no-negativo (nunca deciden por sí solos).
        vetoes = 0
        confirmado = False
        attrs_ok = False
        apoyo_no_atributos = False
        for name in _escalation(plan, cfg, ctx):
            ls = ctx.layer(name, top)
            if ls is None:
                continue
            layers[name] = ls                      # registrar incluso no disponible
            if not ls.available:
                continue
            if name in ("vlm", "openai"):
                if ls.confidence < cfg.llm_min_conf:
                    continue
            elif name in ("torso", "zonas", "silueta") and ls.confidence < cfg.min_layer_conf:
                continue
            if ls.score < cfg.gray_low and ls.confidence >= cfg.veto_conf:
                vetoes += 1
                continue
            if ls.score >= _agree_threshold(name, cfg):
                if name == "attributes":
                    attrs_ok = True
                else:
                    confirmado = True
            elif name != "attributes" and ls.score >= cfg.gray_low:
                apoyo_no_atributos = True
        if attrs_ok and apoyo_no_atributos:
            confirmado = True
        if vetoes >= 2:
            return _result("uncertain", top, s1, s2, face_scores, layers, cands)
        if confirmado:
            if not _robust_margin_ok():
                # M4: sin margen robusto top1-top2 no se asocia en zona gris
                return _result("uncertain", top, s1, s2, face_scores, layers, cands)
            return _result("match", top, s1, s2, face_scores, layers, cands)
        return _result("uncertain", top, s1, s2, face_scores, layers, cands)

    # --- 3) GATE DE IDENTIDAD: s1 < match_threshold ---
    # BANDA BAJA (anti-fragmentación). Se exigen acuerdos INDEPENDIENTES:
    #   - cada capa local (silueta/torso) cuenta 1;
    #   - la IA (vlm + openai) cuenta como UN SOLO acuerdo de grupo (evita que
    #     dos LLMs con el mismo sesgo false-mergeen en bloque);
    #   - un único LLM nunca decide (2026-09-02).
    # Capas consultadas se registran (available o no, con su motivo).
    if s1 >= cfg.new_low_floor:
        acuerdos_locales = 0
        ia_acuerdo = False
        ia_consultado = False
        apoyo_positivo = False
        # co-autoridad (silueta en perfil/ángulos) + capas de apoyo escaladas
        apoyo: list[str] = list(plan.co_authority)
        for _name in _escalation(plan, cfg, ctx):
            if _name not in apoyo:
                apoyo.append(_name)
        for name in apoyo:
            ls = ctx.layer(name, top)
            if ls is None:
                continue
            layers[name] = ls                      # registrar también si no available
            if not ls.available:
                if name in ("vlm", "openai"):
                    ia_consultado = True
                continue
            if name in ("vlm", "openai"):
                ia_consultado = True
                umbral = cfg.llm_min_conf
            else:
                umbral = cfg.min_layer_conf
            # señal positiva (aunque no alcance confianza mínima para decidir)
            if ls.score >= cfg.gray_high:
                apoyo_positivo = True
            if ls.confidence < umbral:
                continue
            if ls.score >= cfg.gray_high:
                if name in ("vlm", "openai"):
                    ia_acuerdo = True              # IA = 1 solo acuerdo de grupo
                elif name == "attributes":
                    pass                           # atributos no deciden
                else:
                    acuerdos_locales += 1
        acuerdos_independientes = acuerdos_locales + (1 if ia_acuerdo else 0)
        if acuerdos_independientes >= cfg.low_band_min_agreements:
            if not _robust_margin_ok():
                # M4: dos candidatos "parecidos" sin margen robusto -> uncertain
                return _result("uncertain", top, s1, s2, face_scores, layers, cands)
            return _result("match", top, s1, s2, face_scores, layers, cands)
        silueta_valida = any(
            name == "silueta" and ls.available and ls.score >= cfg.silueta_min_score
            and ls.confidence >= cfg.min_layer_conf
            for name, ls in layers.items()
        )
        if silueta_valida and apoyo_positivo:
            return _result("review", top, s1, s2, face_scores, layers, cands)
    return _result("new", None, s1, s2, face_scores, layers, cands)


def run_cascade(face_scores: dict[str, float],
                ctx: CascadeContext,
                cfg: Config,
                face_layer: LayerScore,
                situation: Situation | None = None,
                robust_scores: dict[str, float] | None = None) -> MatchResult:
    """Wrapper retro-compatible: delega en el motor situacional.

    Si no se pasa `situation` (p. ej. reagrupar.py), se usa el default
    (pose None, frontal genérica) con autoridad "cara" + apoyo general.
    """
    return decide_situational(face_scores, ctx, cfg, face_layer, situation,
                              robust_scores=robust_scores)
