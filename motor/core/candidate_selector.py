"""Selector de candidatos por cobertura temporal.

La prueba sobre banco real demostró que elegir solo el fotograma "más nítido" de
una ventana puede perder pasos cortos. Este selector garantiza **cobertura**:

- emite un candidato inmediato al abrir el evento;
- emite al menos uno por cubo temporal (`bucket_ms`);
- admite alternativas por cubo solo si mejoran la calidad de forma apreciable;
- tras encontrar una cara, reduce la frecuencia del mismo track pero mantiene
  la búsqueda de personas nuevas;
- expone un informe de cobertura por cubos.

Módulo puro (sin OpenCV ni modelos) y determinista: testeable en aislamiento.
"""
from __future__ import annotations

import dataclasses

from motor.core.pipeline_contracts import CandidatePriority, FrameCandidate


@dataclasses.dataclass(frozen=True, slots=True)
class SelectorConfig:
    """Parámetros del selector (valores iniciales; se calibran con replay)."""

    bucket_ms: int = 500
    max_alt_per_bucket: int = 2
    quality_step: float = 0.10
    post_face_stride: int = 2
    quality_jump: float = 0.15
    min_quality: float = 0.0
    # Ritmo máximo por cámara (independiente del cubo): con movimiento continuo
    # (calle, árboles, luz) un evento puede durar horas y emitir 2 cand/s por
    # cámara, saturando la inferencia. El runner lo activa a 2000 ms (cobertura
    # de sobra para reconocer a quien pasa); 0 = sin tope (comportamiento puro).
    min_gap_ms: int = 0
    # Ráfaga inicial por evento (spec 34, cero pérdidas): tiempos mínimos en ms
    # desde el inicio del evento para los primeros N candidatos. Solo levanta el
    # tope `min_gap_ms`; las reglas de cubo/calidad siguen aplicándose. Sin esto
    # un pase corto podía depender de un único fotograma: si salía borroso o de
    # espaldas, los siguientes no se inferían hasta 8 s después. Vacío = apagado.
    burst_ms: tuple[int, ...] = ()
    # V3/F3: nuevas prioridades 0-5 del broker (flag RF_BROKER_PRIORITY_V2).
    #  0 primera evidencia del evento, 1 persona sin rostro recuperado,
    #  2 original de mayor calidad, 3 segundo candidato del seguimiento,
    #  4 mejora estética, 5 reprocesamiento histórico.
    priority_v2: bool = False


@dataclasses.dataclass(slots=True)
class _Bucket:
    idx: int
    best_quality: float
    emitted: int = 0


class CandidateSelector:
    """Decide qué fotogramas de un evento pasan a inferencia."""

    def __init__(self, config: SelectorConfig | None = None):
        self.config = config or SelectorConfig()
        self._reset()

    # -- ciclo de evento ------------------------------------------------

    def begin_event(
        self,
        event_id: str,
        local_id: int,
        camera_id: str,
        started_at: float,
    ) -> None:
        self._reset()
        self._event_id = str(event_id)
        self._local_id = int(local_id)
        self._camera_id = str(camera_id)
        self._started_at = float(started_at)

    @property
    def active(self) -> bool:
        return self._event_id is not None

    def _reset(self) -> None:
        self._event_id: str | None = None
        self._local_id = 0
        self._camera_id = ""
        self._started_at = 0.0
        self._last_ts = 0.0
        self._seq = 0
        self._face_found = False
        self._last_emitted_bucket: int | None = None
        self._emitted = 0
        self._buckets: dict[int, _Bucket] = {}
        self._candidates: list[FrameCandidate] = []

    # -- decisión -------------------------------------------------------

    def _bucket(self, frame_ts: float) -> int:
        delta_ms = (float(frame_ts) - self._started_at) * 1000.0
        return max(0, int(delta_ms // max(1, int(self.config.bucket_ms))))

    def mark_face_found(self) -> None:
        """Indica que el evento ya tiene una cara válida (baja la cadencia)."""
        self._face_found = True

    @property
    def face_found(self) -> bool:
        """¿El evento activo ya tiene una cara válida? (F6: FPS adaptativos)."""
        return bool(self._face_found)

    def would_need_quality(self, frame_ts: float) -> bool:
        """¿Puede ``offer()`` emitir este fotograma tal que la calidad importe?

        V4/S06: el worker no debe medir la calidad (resize + Laplaciano por
        fotograma) cuando el tope de ritmo o el cupo del cubo garantizan que
        ``offer()`` devolverá ``None`` pase lo que pase con la calidad. Es una
        precondición conservadora: si devuelve ``False``, ``offer()`` con
        cualquier calidad devuelve ``None``; si devuelve ``True`` se calcula la
        calidad exactamente como antes (cero cambios en los candidatos emitidos).
        """
        if self._event_id is None:
            return True
        ts = float(frame_ts)
        # Tope de ritmo por cámara (con ráfaga inicial): si bloquea, no importa
        # la calidad (offer() devolvería None antes de crear el cubo).
        if self.config.min_gap_ms > 0 and self._buckets:
            gap_ms = (ts - self._last_ts) * 1000.0
            if gap_ms < float(self.config.min_gap_ms):
                burst = tuple(int(v) for v in (self.config.burst_ms or ()))
                elapsed_ms = (ts - self._started_at) * 1000.0
                if not (self._emitted < len(burst)
                        and elapsed_ms >= float(burst[self._emitted])):
                    return False
        b = self._buckets.get(self._bucket(ts))
        if b is not None and b.emitted >= max(1, int(self.config.max_alt_per_bucket)):
            return False
        return True

    def offer(
        self,
        frame_idx: int,
        frame_ts: float,
        *,
        quality: float = 0.0,
        motion_ratio: float = 0.0,
        keep_evidence: bool = False,
        reasons: tuple[str, ...] = (),
    ) -> FrameCandidate | None:
        """Propone un fotograma; devuelve el candidato si debe ir a inferencia."""
        if self._event_id is None:
            raise RuntimeError("offer() sin evento activo: llama begin_event() antes")

        ts = float(frame_ts)
        bucket = self._bucket(ts)
        b = self._buckets.get(bucket)
        quality = float(quality)

        if b is None:
            emit = True
        elif b.emitted >= max(1, int(self.config.max_alt_per_bucket)):
            emit = False
        elif quality < self.config.min_quality:
            emit = False
        else:
            emit = quality >= b.best_quality + float(self.config.quality_step)

        # Tope de ritmo por cámara: nunca más de un candidato cada min_gap_ms
        # (salvo el primero del evento, que abre la cobertura).
        if emit and self._buckets and self.config.min_gap_ms > 0:
            gap_ms = (ts - self._last_ts) * 1000.0
            if gap_ms < float(self.config.min_gap_ms):
                # Ráfaga inicial (spec 34): los primeros N candidatos del evento
                # pueden salir antes si ya se cumplió su tiempo de ráfaga. Solo
                # se levanta el tope de ritmo; el cubo y la calidad ya han
                # decidido que este fotograma merece inferencia.
                burst = tuple(int(v) for v in (self.config.burst_ms or ()))
                elapsed_ms = (ts - self._started_at) * 1000.0
                if not (self._emitted < len(burst)
                        and elapsed_ms >= float(burst[self._emitted])):
                    emit = False

        if emit and self._face_found and self._last_emitted_bucket is not None:
            stride = max(1, int(self.config.post_face_stride))
            too_soon = (bucket - self._last_emitted_bucket) < stride
            big_jump = quality >= self._best_quality() + float(self.config.quality_jump)
            if too_soon and not big_jump:
                emit = False

        if not emit:
            return None

        if b is None:
            first = not self._buckets
            best_previo = self._best_quality()
            b = _Bucket(idx=bucket, best_quality=quality)
            self._buckets[bucket] = b
            if self.config.priority_v2:
                # 0 = primera evidencia; 2 = original de mayor calidad si la
                # calidad sube de forma clara; 3 = segundo candidato del
                # seguimiento; 1 = recuperación de persona sin rostro.
                low_reasons = any("sin_rostro" in str(r).lower()
                                  or "recuper" in str(r).lower()
                                  or "seguridad" in str(r).lower()
                                  for r in (reasons or ()))
                jump = quality >= best_previo + float(
                    self.config.quality_jump)
                if first:
                    priority = 0
                elif low_reasons:
                    priority = 1
                elif jump:
                    priority = 2
                else:
                    priority = 3
            else:
                priority = int(CandidatePriority.NEW_EVENT if first
                               else CandidatePriority.POSSIBLE_NEW_PERSON)
        else:
            priority = (4 if self.config.priority_v2 else
                        int(CandidatePriority.QUALITY_IMPROVEMENT))

        b.best_quality = max(b.best_quality, quality)
        b.emitted += 1
        self._emitted += 1
        self._last_emitted_bucket = bucket
        self._last_ts = max(self._last_ts, ts)

        candidate = FrameCandidate(
            candidate_id=f"{self._event_id}:c{self._seq}",
            event_id=self._event_id,
            local_id=self._local_id,
            camera_id=self._camera_id,
            frame_idx=int(frame_idx),
            frame_ts=ts,
            bucket_idx=bucket,
            quality=quality,
            motion_ratio=float(motion_ratio),
            priority=priority,
            keep_evidence=bool(keep_evidence),
            reasons=tuple(reasons),
        )
        self._seq += 1
        self._candidates.append(candidate)
        return candidate

    def _best_quality(self) -> float:
        return max((b.best_quality for b in self._buckets.values()), default=0.0)

    # -- cierre e informes ---------------------------------------------

    @property
    def candidates(self) -> list[FrameCandidate]:
        return list(self._candidates)

    def coverage(self) -> dict[str, float | int]:
        """Cobertura de cubos temporales entre el inicio y el último fotograma."""
        if self._event_id is None or not self._buckets:
            return {"buckets": 0, "expected": 0, "covered": 0, "coverage_pct": 0.0}
        expected = self._bucket(self._last_ts) + 1
        covered = len(self._buckets)
        pct = 100.0 * covered / expected if expected else 0.0
        return {
            "buckets": len(self._buckets),
            "expected": expected,
            "covered": covered,
            "coverage_pct": round(pct, 2),
        }

    def end_event(self, ended_at: float | None = None) -> list[FrameCandidate]:
        """Cierra el evento y devuelve todos los candidatos emitidos."""
        out = list(self._candidates)
        if ended_at is not None:
            self._last_ts = max(self._last_ts, float(ended_at))
        self._reset()
        return out
