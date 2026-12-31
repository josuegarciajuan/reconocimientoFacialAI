"""V4.12 — el parser Annex-B debe dar el MISMO resultado con lecturas de 64 KB.

Antes `feed` copiaba todo el búfer y hacía `del` por cada NAL (cuadrático) y la
lectura era de 4 KB (≈125 syscalls/s por cámara en un main 2560x1440).
"""
import time

from motor.core.hq_frame_provider import AnnexBParser


def _stream(n_aus: int = 200, size: int = 700) -> bytes:
    partes = [b"\x00\x00\x00\x01\x67" + b"S" * 20,
              b"\x00\x00\x00\x01\x68" + b"P" * 8]
    for i in range(n_aus):
        partes.append(b"\x00\x00\x00\x01\x65" + bytes([i % 251]) * size)
    return b"".join(partes)


def _parse(chunks):
    p = AnnexBParser()
    out = []
    for c in chunks:
        out += p.feed(c)
    out += p.flush()
    return [x["data"] for x in out]


def test_mismo_resultado_con_trozos_de_1_5_4k_y_64k():
    data = _stream(12)
    ref = _parse([data])
    assert ref
    for size in (1, 5, 4096, 65536):
        got = _parse([data[i:i + size] for i in range(0, len(data), size)])
        assert got == ref, f"trozos de {size} bytes difieren"


def test_chunk_grande_no_es_cuadratico():
    # 300 AUs de ~2 KB en un solo chunk: con el `del` por NAL el coste crecía
    # con el cuadrado (varios segundos); ahora debe ser lineal y rápido.
    data = _stream(300, size=2000)
    t0 = time.perf_counter()
    got = _parse([data])
    dt = time.perf_counter() - t0
    assert len(got) == 300
    assert dt < 1.0, f"feed de {len(data)} bytes tardó {dt:.2f}s"
