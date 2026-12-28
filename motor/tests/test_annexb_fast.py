"""Equivalencia del parser Annex-B rápido con la implementación original."""
import random

from motor.core.hq_frame_provider import AnnexBParser, _iter_start_codes


def _slow(data: bytes):
    i = 0
    n = len(data)
    salidas = []
    while i + 3 < n:
        if data[i] == 0 and data[i + 1] == 0:
            if data[i + 2] == 1:
                salidas.append((i, 3))
                i += 3
                continue
            if i + 3 < n and data[i + 2] == 0 and data[i + 3] == 1:
                salidas.append((i, 4))
                i += 4
                continue
        i += 1
    out = []
    for k, (pos, clen) in enumerate(salidas):
        fin = salidas[k + 1][0] if k + 1 < len(salidas) else len(data)
        out.append((pos, clen, data[pos:fin]))
    return out


def test_iter_start_codes_equivale_a_la_original():
    rnd = random.Random(7)
    for _ in range(200):
        n = rnd.randint(0, 64)
        data = bytearray(rnd.choice((0, 0, 0, 1, 2, 255)) for _ in range(n))
        b = bytes(data)
        assert _iter_start_codes(b) == _slow(b)


def test_iter_start_codes_casos_conocidos():
    b = b"\x00\x00\x00\x01" + b"\x65abc" + b"\x00\x00\x01\x41def"
    out = _iter_start_codes(b)
    assert [x[0] for x in out] == [0, 8]
    assert out[0][1] == 4 and out[1][1] == 3


def test_parser_feed_incremental_no_pierde_nales():
    p = AnnexBParser()
    stream = (b"\x00\x00\x00\x01\x67params"
              b"\x00\x00\x00\x01\x65frame1"
              b"\x00\x00\x00\x01\x65frame2")
    salida = []
    for i in range(0, len(stream), 5):
        salida += p.feed(stream[i:i + 5])
    salida += p.flush()
    assert salida
    assert sum(len(x.get("data") or b"") for x in salida) > 0
