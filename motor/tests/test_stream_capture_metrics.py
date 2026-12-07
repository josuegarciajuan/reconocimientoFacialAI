"""Tests de las métricas de captura (sin cámara, sin procesos)."""
from __future__ import annotations

from motor.stream_capture_metrics import (
    CaptureMetrics,
    classify_error,
    decode_efectivo,
    sanitize_message,
)


class Reloj:
    def __init__(self, t: float = 100.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def avanza(self, d: float) -> None:
        self.t += float(d)


# ------------------------------------------------------------ saneamiento

def test_sanitize_message_quita_url_y_credenciales():
    texto = "error abriendo rtsp://user:secret@10.0.0.1/cam?channel=1 falló"
    limpio = sanitize_message(texto)
    assert "10.0.0.1" not in limpio
    assert "secret" not in limpio
    assert "<url>" in limpio


def test_classify_error_familias_conocidas():
    assert classify_error("[hevc] Error splitting the input into NAL units") == \
        "hevc_split_nal"
    assert classify_error("Could not find ref with POC 12") == "hevc_missing_ref"
    assert classify_error("cu_qp_delta out of range") == "hevc_cu_qp"
    assert classify_error("RTP: missed 3 packets") == "rtp_sequence"
    assert classify_error("Connection refused") == "connection_refused"
    assert classify_error("Connection reset by peer") == "connection_reset"
    assert classify_error("timed out") == "read_timeout"
    assert classify_error("error while decoding MB") == "decode_error"
    assert classify_error("algo raro") == "unknown"
    assert classify_error("") == "unknown"


def test_decode_efectivo_normaliza():
    assert decode_efectivo(None, "hvc1") == "H.265"
    assert decode_efectivo(None, "avc1") == "H.264"
    assert decode_efectivo("H265", None) == "H.265"
    assert decode_efectivo(None, None) == ""


# ------------------------------------------------------------------ tasas

def test_tasa_decodificada_por_ventana():
    reloj = Reloj()
    m = CaptureMetrics(clock=reloj)
    # 6 fps durante 12 s: total creciente una vez por frame.
    total = 0
    for _ in range(12 * 6):
        total += 1
        m.frame_decoded(total=total)
        reloj.avanza(1.0 / 6.0)
    snap = m.snapshot()
    assert snap["decoded_fps_15s"] is not None
    assert 5.0 <= snap["decoded_fps_15s"] <= 7.0
    assert snap["decoded_total"] == 72


def test_tasa_vacia_es_none():
    m = CaptureMetrics(clock=Reloj())
    assert m.snapshot()["decoded_fps_15s"] is None
    assert m.snapshot()["delivered_fps_15s"] is None


def test_rebase_si_el_hijo_reinicia_contadores():
    reloj = Reloj()
    m = CaptureMetrics(clock=reloj)
    for total in range(1, 11):
        m.frame_decoded(total=total)
        reloj.avanza(0.5)
    assert m.snapshot()["decoded_total"] == 10
    # El hijo muere y empieza de cero: el acumulado no retrocede.
    m.frame_decoded(total=1)
    m.frame_decoded(total=2)
    assert m.snapshot()["decoded_total"] == 12


def test_edad_del_frame_y_lag_percentiles():
    reloj = Reloj()
    muro = Reloj(1000.0)
    m = CaptureMetrics(clock=reloj, wall_clock=muro)
    m.frame_decoded(total=1, ts_capture=1000.0)
    reloj.avanza(0.5)
    muro.avanza(0.5)
    snap = m.snapshot()
    assert snap["frame_age_s"] == 0.5
    m.frame_delivered(lag_s=0.25)
    m.frame_delivered(lag_s=0.5)
    snap = m.snapshot()
    assert snap["capture_lag_s"] == 0.5
    assert snap["lag_p50_s"] in (0.25, 0.5)
    assert snap["lag_p95_s"] == 0.5


# --------------------------------------------------------------- eventos

def test_reconexiones_y_motivos():
    m = CaptureMetrics(clock=Reloj())
    m.disconnect("lectura RTSP vacía", "empty_read")
    m.disconnect("lectura RTSP vacía", "empty_read")
    m.disconnect("timed out", "read_timeout")
    snap = m.snapshot()
    assert snap["reconnect_count"] == 3
    # Los motivos se agrupan por categoría estable (no por texto literal).
    assert snap["reconnect_reasons"]["empty_read"] == 2
    assert snap["errors_by_category"]["empty_read"] == 2
    assert snap["errors_by_category"]["read_timeout"] == 1


def test_merge_child_stats_sin_dobles_conteos():
    m = CaptureMetrics(clock=Reloj())
    hijo = {
        "frames_read": 100, "reconnects": 2, "read_failures": 1,
        "decode_errors": 3, "open_attempts": 2,
        "errors_by_category": {"hevc_missing_ref": 3, "empty_read": 1},
        "reconnect_reasons": {"empty_read": 2},
        "state": "streaming", "width": 1920, "height": 1080,
        "source_fps": 6.0, "codec": "H.265",
    }
    m.merge_child_stats(dict(hijo))
    snap = m.snapshot()
    assert snap["decoded_total"] == 100
    assert snap["reconnect_count"] == 2
    assert snap["decode_errors"] == 3
    assert snap["errors_by_category"]["hevc_missing_ref"] == 3
    assert snap["width"] == 1920 and snap["codec"] == "H.265"
    # El mismo snapshot no duplica nada.
    m.merge_child_stats(dict(hijo))
    snap = m.snapshot()
    assert snap["decoded_total"] == 100
    assert snap["reconnect_count"] == 2
    assert snap["errors_by_category"]["hevc_missing_ref"] == 3
    # Un hijo nuevo con contadores menores rebasa sin perder el acumulado.
    m.merge_child_stats({**hijo, "frames_read": 10, "reconnects": 1})
    snap = m.snapshot()
    assert snap["decoded_total"] == 110
    assert snap["reconnect_count"] == 3


def test_errores_saneados_en_el_estado():
    m = CaptureMetrics(clock=Reloj())
    m.error("fallo rtsp://user:pass@host/stream")
    snap = m.snapshot()
    assert "rtsp://" not in snap["last_error"]
    assert "pass" not in snap["last_error"]


def test_snapshot_no_expone_url():
    m = CaptureMetrics(clock=Reloj())
    texto = str(m.snapshot())
    assert "rtsp://" not in texto
    for clave in ("decoded_fps_15s", "frame_age_p95_s", "reconnect_reasons",
                  "time_to_first_frame_s", "connected_total_s"):
        assert clave in m.snapshot()


def test_tiempo_hasta_primer_frame():
    reloj = Reloj()
    m = CaptureMetrics(clock=reloj)
    m.launched()
    reloj.avanza(2.5)
    m.frame_decoded(total=1)
    assert m.snapshot()["time_to_first_frame_s"] == 2.5


def test_apertura_fallida_no_es_error_de_decoder():
    m = CaptureMetrics(clock=Reloj())
    m.open_attempt()
    m.open_failure("no se pudo abrir la fuente RTSP")
    m.disconnect("no se pudo abrir la fuente RTSP", "open_failed",
                 count_category=False)
    snap = m.snapshot()
    assert snap["open_failures"] == 1
    assert snap["decode_errors"] == 0
    assert snap["errors_by_category"]["open_failed"] == 1
    assert snap["reconnect_count"] == 1
    assert snap["state"] == "backoff"


def test_disconnect_puede_no_recontar_categoria():
    m = CaptureMetrics(clock=Reloj())
    m.read_failure("lectura RTSP vacía", "empty_read")
    m.disconnect("lectura RTSP vacía", "empty_read", count_category=False)
    snap = m.snapshot()
    assert snap["read_failures"] == 1
    assert snap["errors_by_category"]["empty_read"] == 1
    assert snap["reconnect_count"] == 1


def test_classify_anomalias_hevc_y_rtp_de_camara():
    # Mensajes reales observados (2026-12-07) en las cámaras 17 y 19.
    assert classify_error("[hevc @ 0x1] First slice in a frame missing.") == \
        "hevc_slice_missing"
    assert classify_error("[hevc @ 0x1] Duplicate POC in a sequence: 15.") == \
        "hevc_poc_duplicate"
    assert classify_error("[rtsp @ 0x1] RTP: PT=62: bad cseq 2a03 expected=1ad9") == \
        "rtp_sequence"
    assert classify_error(
        "Stream timeout triggered after 5039.5 ms") == "read_timeout"
