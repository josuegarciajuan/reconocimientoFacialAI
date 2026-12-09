"""Continuidad espaciotemporal entre pases (spec 36, 2026-12-07).

Por qué existe este módulo
--------------------------
El estudio de producción (`mail`, 8-9 identidades, 2026-12-07 13:05-13:41)
mostró que el duplicado dominante NO era un problema biométrico: era un **corte
de pista** en la misma cámara. La persona se iba por un borde del encuadre
durante unos segundos, el tracker de caras caduca (`identity_track_max_age_s`)
y al volver nace una ficha nueva. Medido en el ledger
`motor/stream_published/1.jsonl` y en la galería:

- par duplicado 3↔5: hasta 3 pases en la MISMA posición (0,02 / 0,23 / 0,30
  lados de distancia, IoU 0,36-0,64) a Δt 26-44 s;
- pares de personas DISTINTAS (1↔2, 1↔4, 1↔8, 3↔4): su distancia MÍNIMA es
  2,97-9,62 lados de cara, IoU = 0,0 (nunca están en el mismo punto).

De ahí las dos decisiones de diseño que no son obvias:

1. La ventana temporal es de 60 s, no de 10 s: el corte de pista real no deja
   pases a 9,9 s (el tracker guarda 8 s entre pases de una misma pista); lo que
   hay son pases a 26-44 s en el mismo sitio.
2. El bloqueo ("son dos personas") exige que el par NUNCA haya estado en el
   mismo punto de la imagen dentro de la ventana. Bloquear por "algún pase
   lejos" (la versión anterior de esta guarda) bloqueaba justamente el corte de
   pista: la misma persona, andando, tiene pases próximos en el tiempo y
   separados en la imagen.

La guarda anterior (`feedback.cooccurring_pairs`) bloqueaba CUALQUIER par de
personas en la misma cámara a <= 6 s sin mirar la posición. Eso es un martillo
que confunde "dos cuerpos a la vez" (posición distinta) con "un mismo cuerpo en
dos pases" (misma posición). Este módulo separa ambos conceptos usando
**evidencia física**: un cuerpo no puede estar en dos sitios a la vez, pero SÍ
puede volver al mismo sitio.

Reglas de diseño
----------------
- Son funciones PURAS (sin I/O, sin estado): fáciles de testear y de versionar.
- La evidencia física NUNCA sustituye a la biométrica: un enlace de continuidad
  exige además un coseno de par mínimo (`continuity_min_cos` = 0,18; el impostor
  p99 medido es 0,15). La silueta NO se usa (entre personas distintas llega a
  0,98) y el torso tampoco (la mayoría de nacimientos devolvía 0,0).
- Tolerantes a datos sucios: bbox vacío/None, timestamps raros o cámaras
  ausentes degradan a "sin continuidad", nunca lanzan excepción.

Complejidad
-----------
- `bbox_geometry`: O(1).
- `is_continuation`: O(1).
- `continuity_links`/`blocking_pairs`: se ordenan las filas por tiempo y solo se
  comparan pares dentro de la ventana física (dos punteros). En el peor caso
  (todas las filas dentro de la ventana) es O(n²); con el ledger real (<=200
  filas por local y ventana de 20 s) el número de pares por fila es pequeño.
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Sequence


# ---------------------------------------------------------------------------
# utilidades internas (tolerantes)
# ---------------------------------------------------------------------------

def _cfg_float(cfg: Any, name: str, default: float) -> float:
    """Lee un flag numérico de Config tolerando objetos parciales (tests)."""
    try:
        value = getattr(cfg, name, default)
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return float(default)
    return out if math.isfinite(out) else float(default)


def _box(value: Any) -> tuple[float, float, float, float] | None:
    """Normaliza un bbox [x1,y1,x2,y2] (o (x,y,w,h) ya convertido por el caller).

    Devuelve None si el valor no es una caja usable: None, lista vacía, menos de
    4 números, coordenadas no finitas o área nula/negativa. Es la única puerta de
    entrada de geometría, así que una fila corrupta del ledger no rompe el barrido.
    """
    if value is None:
        return None
    try:
        vals = list(value)
    except TypeError:
        return None
    if len(vals) < 4:
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in vals[:4])
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
        return None
    # Acepta cajas "desordenadas" (algunos detectores devuelven x2<x1): se
    # normalizan a esquinas para que el centro y el área tengan sentido.
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    if (x2 - x1) <= 0 or (y2 - y1) <= 0:
        return None
    return (x1, y1, x2, y2)


def _center(box: tuple[float, float, float, float]) -> tuple[float, float]:
    return ((box[0] + box[2]) * 0.5, (box[1] + box[3]) * 0.5)


def _side(box: tuple[float, float, float, float]) -> float:
    """Lado de referencia de una caja: el mayor de ancho/alto (en px)."""
    return max(box[2] - box[0], box[3] - box[1])


def bbox_geometry(a: Any, b: Any) -> tuple[float, float, float]:
    """Geometría relativa entre dos cajas: (dist_centros, IoU, lado_medio).

    `dist_centros` se mide en píxeles; el llamador la normaliza por el lado de
    cara para que sea comparable entre cámaras/zooms. Si UNA caja falta o es
    inválida:
      - `dist_centros` = inf (no se puede afirmar proximidad),
      - `iou` = 0,0,
      - `lado_medio` = lado de la caja válida (o 0,0 si ninguna lo es).
    """
    ba = _box(a)
    bb = _box(b)
    sides = [_side(x) for x in (ba, bb) if x is not None]
    side = sum(sides) / len(sides) if sides else 0.0
    if ba is None or bb is None:
        return (float("inf"), 0.0, side)
    ca, cb = _center(ba), _center(bb)
    dist = math.hypot(ca[0] - cb[0], ca[1] - cb[1])
    area_a = (ba[2] - ba[0]) * (ba[3] - ba[1])
    area_b = (bb[2] - bb[0]) * (bb[3] - bb[1])
    ix1, iy1 = max(ba[0], bb[0]), max(ba[1], bb[1])
    ix2, iy2 = min(ba[2], bb[2]), min(ba[3], bb[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    union = area_a + area_b - inter
    iou = float(inter / union) if union > 1e-9 else 0.0
    return (float(dist), float(max(0.0, min(1.0, iou))), float(side))


def _side_of(row: dict, fallback: float = 0.0) -> float:
    """Lado de cara de una fila: geometría del bbox, luego `face_side`."""
    side = _as_float(row.get("face_side"), 0.0)
    box = _box(row.get("bbox"))
    if box is not None:
        side = max(side, _side(box))
    return side if side > 0 else float(fallback)


def _same_camera(a: dict, b: dict) -> bool:
    ca = str(a.get("camera_id") or "")
    cb = str(b.get("camera_id") or "")
    return bool(ca) and ca == cb


def same_place(a: dict, b: dict, cfg: Any) -> bool:
    """¿Las dos cajas están en el MISMO punto de la imagen (misma escala)?

    Es la parte geométrica de `is_continuation`, sin la ventana temporal. Se
    usa tal cual en `blocking_pairs` (para decidir si un par PUDO ser el mismo
    cuerpo) y en `is_continuation` (que añade cámara y tiempo).

    Criterio (medido): distancia entre centros <= `continuity_max_dist_side`
    (0,5) × lado de cara **o** IoU >= `continuity_min_iou` (0,30). El corte de
    pista real estaba a 0,02-0,30 lados con IoU 0,36-0,64; las personas
    distintas, a 2,97+ lados con IoU 0.
    """
    dist, iou, side = bbox_geometry(a.get("bbox"), b.get("bbox"))
    if side <= 0:
        side = max(_side_of(a), _side_of(b))
    if side <= 0:
        return False
    if iou >= _cfg_float(cfg, "continuity_min_iou", 0.30):
        return True
    if not math.isfinite(dist):
        return False
    return bool(dist <= _cfg_float(cfg, "continuity_max_dist_side", 0.5) * side)


# ---------------------------------------------------------------------------
# continuidad física
# ---------------------------------------------------------------------------

def is_continuation(a: dict, b: dict, cfg: Any) -> bool:
    """¿`a` y `b` pueden ser el MISMO cuerpo en dos pases?

    Condiciones (todas obligatorias):
      1. misma cámara (comparación de textos; cámara ausente => False);
      2. |ts_a - ts_b| <= `continuity_window_s` (default 60 s: el corte medido
         deja pases a 26-44 s en el mismo sitio; 60 s da margen sin unir dos
         visitas distintas);
      3. posición compatible (`same_place`): distancia entre centros <=
         `continuity_max_dist_side` (0,5) × lado de cara **o** IoU >=
         `continuity_min_iou` (0,30). El duplicado medido estaba a 0,02-0,30
         lados con IoU 0,36-0,64; las personas distintas, a 2,97-9,62 lados.

    No mira la identidad ni el coseno: eso lo añade `continuity_links`. Aquí solo
    se responde a la pregunta FÍSICA ("¿pudo ser el mismo cuerpo?").
    """
    try:
        if not isinstance(a, dict) or not isinstance(b, dict):
            return False
        if not _same_camera(a, b):
            return False
        dt = abs(_as_float(a.get("ts")) - _as_float(b.get("ts")))
        window = _cfg_float(cfg, "continuity_window_s", 60.0)
        if window <= 0 or dt > window:
            return False
        return same_place(a, b, cfg)
    except Exception:  # noqa: BLE001 — una fila corrupta nunca rompe el barrido
        return False


def _positions_distinct(a: dict, b: dict, cfg: Any) -> bool:
    """True solo si se PUEDE afirmar que ambos pases están en sitios distintos.

    Es el complemento físico de `same_place`: para bloquear una fusión queremos
    certeza de que eran dos cuerpos a la vez (lejos en la imagen). Si la
    geometría no es concluyente, devolvemos False (no se bloquea).
    """
    dist, iou, side = bbox_geometry(a.get("bbox"), b.get("bbox"))
    if side <= 0:
        side = max(_side_of(a), _side_of(b))
    if side <= 0 or not math.isfinite(dist):
        return False
    max_dist = _cfg_float(cfg, "continuity_max_dist_side", 0.5)
    min_iou = _cfg_float(cfg, "continuity_min_iou", 0.30)
    return bool(dist > max_dist * side and iou < min_iou)


def _window_pairs(rows: Sequence[dict], cfg: Any) -> Iterable[tuple[dict, dict]]:
    """Pares (a, b) de la misma cámara con |Δt| <= ventana, en una sola pasada.

    Ordena por `ts` y avanza un puntero; así el coste es O(n·k) con k = filas
    dentro de la ventana (en vez de O(n²) sobre todo el ledger).
    """
    valid = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        ts = r.get("ts")
        try:
            ts_f = float(ts)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(ts_f):
            continue
        valid.append((ts_f, r))
    valid.sort(key=lambda t: t[0])
    window = _cfg_float(cfg, "continuity_window_s", 20.0)
    n = len(valid)
    for i in range(n):
        ts_i, a = valid[i]
        for j in range(i + 1, n):
            ts_j, b = valid[j]
            if ts_j - ts_i > window:
                break
            if not _same_camera(a, b):
                continue
            yield a, b


def _person(row: dict) -> str:
    return str(row.get("person") or "")


def _pair_cosine(a: dict, b: dict) -> float:
    """Coseno disponible del par (a, b) según el "segundo" de cada pase.

    Solo se usa el `second` cuando `second_person` apunta EXPLÍCITAMENTE al otro
    miembro del par: `second` sin identidad puede ser una tercera persona y
    inflaría el enlace. El worker publica `second_person` desde 2026-12-07; las
    filas antiguas sin ese campo no generan enlaces (se miden en sombra antes de
    activar la fusión).
    """
    pa, pb = _person(a), _person(b)
    best = -1.0
    if pa and str(a.get("second_person") or "") == pb:
        best = max(best, _as_float(a.get("second"), 0.0))
    if pb and str(b.get("second_person") or "") == pa:
        best = max(best, _as_float(b.get("second"), 0.0))
    return best if best >= 0.0 else 0.0


def continuity_links(rows: Sequence[dict], cfg: Any, score_fn=None) -> list[dict]:
    """Enlaces de continuidad entre personas DISTINTAS con coseno suficiente.

    Es evidencia FÍSICA y no biométrica: dos pases del MISMO cuerpo en la misma
    cámara, a <= `continuity_window_s`, en la misma posición (`same_place`) y
    con un coseno de par >= `continuity_min_cos` (0,20; ver abajo).

    El coseno se obtiene, por orden:
      1. `score_fn(person_a, person_b)`: el barrido le pasa el coseno de
         CENTROIDES de las galerías (es el más estable: la ficha 1↔6, impostor
         limpio, da 0,16; el duplicado 3↔5, 0,33). Es la vía buena en el
         servicio, donde las galerías están en memoria.
      2. Los propios pases (`second_person`/`second`), solo si el `second`
         apunta EXPLÍCITAMENTE al otro miembro del par. El ledger histórico
         (antes de spec 36) no trae `second_person`, así que sin `score_fn` un
         par antiguo no genera enlace: se prefiere no fusionar a fusionar sin
         biometría.

    Devuelve UN enlace por par de personas (el más fuerte por coseno; desempate
    por menor Δt y mayor IoU):

        {"a", "b", "dt", "dist_side", "iou", "score"}

    `dist_side` = distancia entre centros / lado de cara (None si no hay bbox).
    """
    best: dict[frozenset, dict] = {}
    min_cos = _cfg_float(cfg, "continuity_min_cos", 0.20)
    for a, b in _window_pairs(rows, cfg):
        pa, pb = _person(a), _person(b)
        if not pa or not pb or pa == pb:
            continue
        if not is_continuation(a, b, cfg):
            continue
        cos = 0.0
        if score_fn is not None:
            try:
                cos = float(score_fn(pa, pb))
            except Exception:  # noqa: BLE001 — sin score se cae al ledger
                cos = 0.0
        if cos <= 0.0:
            cos = _pair_cosine(a, b)
        if cos < min_cos:
            continue
        key = frozenset((pa, pb))
        dist, iou, side = bbox_geometry(a.get("bbox"), b.get("bbox"))
        if side <= 0:
            side = max(_side_of(a), _side_of(b))
        dist_side = (dist / side) if (side > 0 and math.isfinite(dist)) else float("inf")
        dt = abs(_as_float(a.get("ts")) - _as_float(b.get("ts")))
        link = {"a": pa, "b": pb, "dt": round(float(dt), 3),
                "dist_side": (round(float(dist_side), 3)
                              if math.isfinite(dist_side) else None),
                "iou": round(float(iou), 3), "score": round(float(cos), 4)}
        prev = best.get(key)
        if prev is None or _link_strength(link) > _link_strength(prev):
            best[key] = link
    out = list(best.values())
    out.sort(key=_link_strength, reverse=True)
    return out


def _link_strength(link: dict) -> tuple:
    """Orden de fuerza: coseno, luego menor Δt y mayor IoU."""
    return (float(link.get("score") or 0.0),
            -float(link.get("dt") or 0.0),
            float(link.get("iou") or 0.0))


def _same_frame(a: dict, b: dict) -> bool:
    """¿Los dos pases salen del MISMO fotograma (mismo event_id y frame_idx)?

    Es la prueba más fuerte de simultaneidad: dos caras distintas en una sola
    imagen son, sin ambigüedad, dos cuerpos. No depende de la distancia ni del
    tiempo de publicación.
    """
    ea = str(a.get("event_id") or "")
    eb = str(b.get("event_id") or "")
    if not ea or ea != eb:
        return False
    fa, fb = a.get("frame_idx"), b.get("frame_idx")
    if fa is None or fb is None:
        return False
    try:
        return int(fa) == int(fb)
    except (TypeError, ValueError):
        return False


def blocking_pairs(rows: Sequence[dict], cfg: Any) -> set[frozenset]:
    """Pares de personas que COEXISTEN de verdad (nunca fusionar).

    Spec 41 (2026-12-09): la versión anterior bloqueaba cualquier par de la
    misma cámara visto en posiciones distintas dentro de 60 s. Eso convertía un
    simple desplazamiento en "dos personas" (Davi 12↔13: 16 s y ~1,5 lados de
    separación) y bloqueaba duplicados reales.

    Ahora solo se bloquea cuando la simultaneidad es DEMOSTRABLE:

      1. Mismo fotograma (`event_id` + `frame_idx`) con cajas distintas: dos
         caras en la misma imagen -> dos cuerpos (bloqueo duro).
      2. Casi simultáneo: misma cámara, |Δt| <= `continuity_block_max_dt_s`
         (default 2 s) y posiciones claramente distintas (lejos y sin IoU).

    Caminar, publicar con retraso o aparecer en otro punto segundos después ya
    no bloquea: es información desconocida, no una contradicción.
    """
    hard, soft = _blocking_sets(rows, cfg)
    return hard | soft


def hard_blocking_pairs(rows: Sequence[dict], cfg: Any) -> set[frozenset]:
    """Bloqueos que NINGUNA evidencia posterior puede levantar (mismo fotograma)."""
    return _blocking_sets(rows, cfg)[0]


def _blocking_sets(rows: Sequence[dict],
                   cfg: Any) -> tuple[set[frozenset], set[frozenset]]:
    """(duros, blandos). Los blandos los puede levantar una continuidad."""
    hard: set[frozenset] = set()
    best: dict[frozenset, bool] = {}
    max_dt = _cfg_float(cfg, "continuity_block_max_dt_s", 2.0)
    for a, b in _window_pairs(rows, cfg):
        pa, pb = _person(a), _person(b)
        if not pa or not pb or pa == pb:
            continue
        key = frozenset((pa, pb))
        if _same_frame(a, b) and _positions_distinct(a, b, cfg):
            hard.add(key)
            continue
        dt = abs(_as_float(a.get("ts")) - _as_float(b.get("ts")))
        if dt <= max_dt and _positions_distinct(a, b, cfg):
            best[key] = True
            continue
        # Cualquier otro caso (mismo sitio, o lejos pero tardío) NO bloquea.
        best.setdefault(key, False)
    soft = {k for k, blocked in best.items() if blocked} - hard
    return hard, soft
