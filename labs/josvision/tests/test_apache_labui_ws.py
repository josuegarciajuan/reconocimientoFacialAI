"""El proxy Apache del laboratorio debe reenviar Upgrade: websocket (evita 426/1006)."""
import importlib.util
from pathlib import Path

import pytest


def _mod():
    path = Path(__file__).resolve().parents[3] / "deploy" / "ojos" / "patch_apache.py"
    spec = importlib.util.spec_from_file_location("patch_apache", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ensure_ws_proxy_inserts_before_generic_and_is_idempotent(tmp_path):
    mod = _mod()
    conf = tmp_path / "panels-internal.conf"
    conf.write_text(
        "<VirtualHost>\n"
        "    ProxyPass /rf/lab http://127.0.0.1:8790/rf/lab\n"
        "    ProxyPassReverse /rf/lab http://127.0.0.1:8790/rf/lab\n"
        "</VirtualHost>\n",
        encoding="utf-8",
    )
    mod.ensure_ws_proxy(conf, "    ProxyPass /rf/lab http://127.0.0.1:8790/rf/lab",
                        "http://127.0.0.1:8790/rf/lab/ws")
    text = conf.read_text(encoding="utf-8")
    assert "ProxyPass /rf/lab/ws http://127.0.0.1:8790/rf/lab/ws upgrade=websocket" in text
    assert "ProxyPassReverse /rf/lab/ws http://127.0.0.1:8790/rf/lab/ws" in text
    assert text.index("/rf/lab/ws") < text.index("ProxyPass /rf/lab http://")
    # Segunda pasada no duplica ni falla.
    mod.ensure_ws_proxy(conf, "    ProxyPass /rf/lab http://127.0.0.1:8790/rf/lab",
                        "http://127.0.0.1:8790/rf/lab/ws")
    assert conf.read_text(encoding="utf-8").count("ProxyPass /rf/lab/ws") == 1


def test_ensure_ws_proxy_vhost_outer_and_missing_anchor(tmp_path):
    mod = _mod()
    conf = tmp_path / "josue.ink-le-ssl.conf"
    conf.write_text("    ProxyPass /rf http://127.0.0.1:8099/rf\n", encoding="utf-8")
    mod.ensure_ws_proxy(conf, "    ProxyPass /rf http://127.0.0.1:8099/rf",
                        "http://127.0.0.1:8099/rf/lab/ws")
    text = conf.read_text(encoding="utf-8")
    assert "upgrade=websocket" in text
    assert text.index("/rf/lab/ws") < text.index("ProxyPass /rf http://")
    with pytest.raises(SystemExit):
        mod.ensure_ws_proxy(conf, "    ProxyPass /no-existe", "http://127.0.0.1:1/ws")
