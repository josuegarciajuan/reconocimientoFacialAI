"""Tests del cliente OpenAI (F5, L3) con HTTP mockeado (sin red ni key)."""
import json
import os

import pytest

from motor.core.config import Config
from motor.core.llm_openai import OpenAICompare
from motor.core.matching import LayerScore


def _reserve_worker(args):
    """Worker de proceso separado: solo reserva, sin red ni credenciales reales."""
    ruta, budget = args
    cfg = Config(openai_enabled=True, external_provider_allowed=True,
                 llm_api_key="sk-test-no-real", llm_daily_budget=budget)
    client = OpenAICompare(cfg, ruta)
    return sum(1 for _ in range(10) if client._reserve_budget())


def _make_cfg(tmp_path, **over):
    cfg = Config(openai_enabled=True, external_provider_allowed=True, llm_api_key="sk-test-no-real",
                 llm_model="gpt-4o-mini", llm_daily_budget=10,
                 openai_timeout_s=5.0, openai_retries=0)
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


def _img(tmp_path, name="a.jpg", color=(60, 120, 180)):
    import cv2
    import numpy as np
    p = tmp_path / name
    img = np.zeros((64, 64, 3), dtype=np.uint8)
    img[:, :] = color
    cv2.imwrite(str(p), img)
    return str(p)


def test_openai_parses_json(monkeypatch, tmp_path):
    cfg = _make_cfg(tmp_path)
    client = OpenAICompare(cfg, str(tmp_path))

    def fake_post(url, **kwargs):
        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": json.dumps(
                    {"probability_same": 0.95, "confidence": 0.9, "reasoning": "ok", "skip": False})}}]}
        return R()

    monkeypatch.setattr("requests.post", fake_post)
    ls = client.compare(_img(tmp_path, "a.jpg"), _img(tmp_path, "b.jpg"))
    assert isinstance(ls, LayerScore)
    assert ls.available and abs(ls.score - 0.95) < 1e-9


def test_openai_requires_explicit_external_privacy_opt_in(monkeypatch, tmp_path):
    cfg = _make_cfg(tmp_path, external_provider_allowed=False)
    client = OpenAICompare(cfg, str(tmp_path))
    def fail_network(*args, **kwargs):
        raise AssertionError("network must remain disabled")
    monkeypatch.setattr("requests.post", fail_network)
    assert not client.compare(_img(tmp_path, "a.jpg"), _img(tmp_path, "b.jpg")).available


def test_openai_budget_exhausted_degrades(monkeypatch, tmp_path):
    cfg = _make_cfg(tmp_path)
    client = OpenAICompare(cfg, str(tmp_path))
    # gastamos todo el presupuesto
    while client.budget_remaining() > 0:
        client._spend()
    called = []

    def fake_post(url, **kwargs):
        called.append(1)
        raise AssertionError("no debe llamar")
    monkeypatch.setattr("requests.post", fake_post)
    ls = client.compare(_img(tmp_path, "a.jpg"), _img(tmp_path, "b.jpg"))
    assert not called
    assert not ls.available


def test_openai_cache_avoids_spend(monkeypatch, tmp_path):
    cfg = _make_cfg(tmp_path)
    client = OpenAICompare(cfg, str(tmp_path))
    calls = {"n": 0}

    def fake_post(url, **kwargs):
        calls["n"] += 1
        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": json.dumps(
                    {"probability_same": 0.8, "confidence": 0.7, "reasoning": "ok", "skip": False})}}]}
        return R()

    monkeypatch.setattr("requests.post", fake_post)
    a, b = _img(tmp_path, "a.jpg"), _img(tmp_path, "b.jpg")
    used_before = client._read_budget()
    client.compare(a, b)
    client.compare(a, b)
    assert calls["n"] == 1
    assert client._read_budget() == used_before + 1   # solo una llamada con señal


def test_openai_retry_then_succeed(monkeypatch, tmp_path):
    cfg = _make_cfg(tmp_path, openai_retries=2)
    client = OpenAICompare(cfg, str(tmp_path))
    state = {"n": 0}

    def fake_post(url, **kwargs):
        state["n"] += 1
        if state["n"] < 2:
            raise ConnectionError("red caída")
        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": json.dumps(
                    {"probability_same": 0.7, "confidence": 0.6, "reasoning": "ok", "skip": False})}}]}
        return R()

    monkeypatch.setattr("requests.post", fake_post)
    ls = client.compare(_img(tmp_path, "a.jpg"), _img(tmp_path, "b.jpg"))
    assert state["n"] == 2
    assert ls.available


def test_openai_disabled_without_key(tmp_path):
    cfg = _make_cfg(tmp_path, openai_enabled=True, llm_api_key="")
    client = OpenAICompare(cfg, str(tmp_path))
    assert not client.compare(_img(tmp_path, "a.jpg"), _img(tmp_path, "b.jpg")).available


# --- F5: presupuesto atómico y concurrencia -------------------------------

def _success_response():
    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": json.dumps(
                {"probability_same": 0.8, "confidence": 0.7,
                 "reasoning": "ok", "skip": False})}}]}
    return R()


def test_presupuesto_concurrente_no_supera_limite(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    cfg = _make_cfg(tmp_path, llm_daily_budget=5, openai_retries=0)
    client = OpenAICompare(cfg, str(tmp_path))
    monkeypatch.setattr("requests.post", lambda url, **kw: _success_response())

    pairs = [(_img(tmp_path, f"a{i}.jpg", color=(i, 10, 20)),
              _img(tmp_path, f"b{i}.jpg", color=(20, i, 10)))
             for i in range(16)]
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda p: client.compare(*p), pairs))

    assert client._read_budget() == 5
    assert sum(1 for r in results if r.available) == 5
    assert sum(1 for r in results if r.reason == "presupuesto_agotado") == 11


def test_fallo_consume_una_sola_reserva(monkeypatch, tmp_path):
    cfg = _make_cfg(tmp_path, llm_daily_budget=10, openai_retries=3)
    client = OpenAICompare(cfg, str(tmp_path))
    calls = {"n": 0}

    def boom(url, **kwargs):
        calls["n"] += 1
        raise ConnectionError("proveedor caído")

    monkeypatch.setattr("requests.post", boom)
    ls = client.compare(_img(tmp_path, "a.jpg"), _img(tmp_path, "b.jpg"))
    assert not ls.available and ls.reason == "openai_error"
    assert calls["n"] == 4                  # intento + 3 reintentos
    assert client._read_budget() == 1        # una reserva por operación lógica


def test_reinicio_diario_del_presupuesto(tmp_path):
    cfg = _make_cfg(tmp_path, llm_daily_budget=3)
    client = OpenAICompare(cfg, str(tmp_path))
    os.makedirs(client.cache_dir, exist_ok=True)
    with open(client.budget_file, "w") as fh:
        json.dump({"date": "2000-01-01", "used": 999}, fh)
    assert client.budget_remaining() == 3
    assert client._reserve_budget() is True
    assert client._read_budget() == 1


def test_presupuesto_corrupto_se_recupera(tmp_path):
    cfg = _make_cfg(tmp_path, llm_daily_budget=3)
    client = OpenAICompare(cfg, str(tmp_path))
    os.makedirs(client.cache_dir, exist_ok=True)
    with open(client.budget_file, "w") as fh:
        fh.write("{no-es-json")
    assert client.budget_remaining() == 3
    assert client._reserve_budget() is True
    assert client._read_budget() == 1


def test_presupuesto_atomico_entre_procesos(tmp_path):
    import multiprocessing as mp
    if "fork" not in mp.get_all_start_methods():
        pytest.skip("fork no disponible")
    ctx = mp.get_context("fork")
    with ctx.Pool(4) as pool:
        reserved = pool.map(_reserve_worker, [(str(tmp_path), 5)] * 4)
    assert sum(reserved) == 5
    cfg = _make_cfg(tmp_path, llm_daily_budget=5)
    assert OpenAICompare(cfg, str(tmp_path))._read_budget() == 5


def test_fallo_escritura_cache_no_pierde_senal(monkeypatch, tmp_path):
    cfg = _make_cfg(tmp_path)
    client = OpenAICompare(cfg, str(tmp_path))
    monkeypatch.setattr("requests.post", lambda url, **kw: _success_response())

    def boom(*args, **kwargs):
        raise OSError("disco lleno")

    monkeypatch.setattr(client, "_write_cache", boom)
    ls = client.compare(_img(tmp_path, "a.jpg"), _img(tmp_path, "b.jpg"))
    assert ls.available and ls.score == pytest.approx(0.8)
    assert client._read_budget() == 1
