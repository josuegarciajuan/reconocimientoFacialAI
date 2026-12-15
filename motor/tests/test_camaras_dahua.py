"""Tests de la herramienta de cámaras Dahua — motor/tests/test_camaras_dahua.py.

Sin red: el transporte HTTP es un falso que emula getConfig/setConfig con textos
con el mismo formato que devuelven las cámaras Dahua. Se cubren las funciones
puras (parse/diff/patch/OSD) y el flujo backup -> apply -> restore -> show, sin
escribir nunca en motor/backups (todo va a tmp_path).
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

_TOOL = pathlib.Path(__file__).resolve().parents[2] / "tools" / "camaras_dahua.py"
_spec = importlib.util.spec_from_file_location("camaras_dahua_tool", _TOOL)
cam = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cam)

FPS_KEY = "table.Encode[0].MainFormat[0].Video.FPS"
BITRATE_KEY = "table.Encode[0].MainFormat[0].Video.BitRate"
GOP_KEY = "table.Encode[0].MainFormat[0].Video.GOP"
WIDTH_KEY = "table.Encode[0].MainFormat[0].Video.Width"
HEIGHT_KEY = "table.Encode[0].MainFormat[0].Video.Height"

# Textos de getConfig con la forma real de las Dahua OEM de la casa (4MP main).
ENCODE_TEXT = """\
table.Encode[0].MainFormat[0].Video.Width=2688
table.Encode[0].MainFormat[0].Video.Height=1520
table.Encode[0].MainFormat[0].Video.FPS=25
table.Encode[0].MainFormat[0].Video.BitRate=1536
table.Encode[0].MainFormat[0].Video.BitRateControl=CBR
table.Encode[0].MainFormat[0].Video.Compression=H.265
table.Encode[0].MainFormat[0].Video.GOP=50
table.Encode[0].ExtraFormat[0].Video.Width=704
table.Encode[0].ExtraFormat[0].Video.FPS=15
"""

WIDGET_TEXT = """\
table.VideoWidget[0].OSD[0].Enable=true
table.VideoWidget[0].OSD[0].Position[0]=10
table.VideoWidget[0].OSD[0].Position[1]=10
table.VideoWidget[0].OSD[0].Text=2026-12-07 10:00:00
table.VideoWidget[0].OSD[1].Enable=true
table.VideoWidget[0].OSD[1].Position[0]=10
table.VideoWidget[0].OSD[1].Position[1]=40
table.VideoWidget[0].OSD[1].Text=CAM01
"""

CAPS_TEXT = "caps.MaxResolution=2688x1520\ncaps.ResolutionList=1920x1080,1280x720"

URL = "rtsp://user:secret@cam-host/stream"


class FakeTransport:
    """Transporte HTTP falso: emula getConfig/setConfig sobre dicts en memoria."""

    def __init__(self, encode_text: str = ENCODE_TEXT,
                 widget_text: str = WIDGET_TEXT, device: str = "IPC-HDW",
                 caps: str = CAPS_TEXT):
        self.enc = cam.parse_config(encode_text)
        self.wid = cam.parse_config(widget_text)
        self.device = device
        self.caps = caps
        self.raw_set_keys: list[list[str]] = []

    @staticmethod
    def _text(d: dict) -> str:
        return "\n".join(f"{k}={v}" for k, v in d.items())

    def __call__(self, url: str) -> str:
        q = urlsplit(url).query
        params = parse_qs(q, keep_blank_values=True)
        action = params.get("action", [""])[0]

        if action == "setConfig":
            claves = [k for k in params if k != "action"]
            self.raw_set_keys.append(claves)
            for k in claves:
                valor = unquote(params[k][0])
                destino = "table." + k
                if destino.startswith("table.Encode"):
                    self.enc[destino] = valor
                elif destino.startswith("table.VideoWidget"):
                    self.wid[destino] = valor
            return "OK"

        if action == "getConfig":
            name = params.get("name", [""])[0]
            if name == "Encode":
                return self._text(self.enc)
            if name == "VideoWidget":
                return self._text(self.wid)
        if action == "getDeviceType":
            return self.device
        if action == "getCameraCaps":
            return self.caps
        return ""


def _cams():
    return [{"cam": "17", "url": URL, "nombre": "Entrada"}]


# --------------------------------------------------------- funciones puras

def test_parse_config_lee_pares_clave_valor():
    conf = cam.parse_config(ENCODE_TEXT)
    assert conf[FPS_KEY] == "25"
    assert conf[WIDTH_KEY] == "2688"
    assert conf["table.Encode[0].MainFormat[0].Video.Compression"] == "H.265"
    # Las líneas con '=' en el valor se conservan enteras.
    conf2 = cam.parse_config("a.b=x=y")
    assert conf2["a.b"] == "x=y"


def test_diff_conf_marca_cambios_y_altas():
    a = {"x": "1", "y": "2"}
    b = {"x": "2", "y": "2", "z": "3"}
    d = cam.diff_conf(a, b)
    assert "x: 1 -> 2" in d
    assert "z:  -> 3" in d
    assert not any(line.startswith("y:") for line in d)


def test_build_encode_patch_lineas_exactas():
    patch = cam.build_encode_patch({}, 10, 4096, 1920, 1080, 20)
    assert patch == [
        "table.Encode[0].MainFormat[0].Video.Width=1920",
        "table.Encode[0].MainFormat[0].Video.Height=1080",
        "table.Encode[0].MainFormat[0].Video.FPS=10",
        "table.Encode[0].MainFormat[0].Video.BitRate=4096",
        "table.Encode[0].MainFormat[0].Video.GOP=20",
    ]


def test_build_encode_patch_omite_none():
    patch = cam.build_encode_patch({}, 10, None, None, None, 20)
    assert patch == [
        "table.Encode[0].MainFormat[0].Video.FPS=10",
        "table.Encode[0].MainFormat[0].Video.GOP=20",
    ]


def test_build_encode_patch_codec_se_normaliza():
    assert cam.normalize_codec("h264") == "H.264"
    assert cam.normalize_codec("HEVC") == "H.265"
    assert cam.normalize_codec(None) is None
    with pytest.raises(cam.CamaraError):
        cam.normalize_codec("VP9")
    patch = cam.build_encode_patch({}, 10, 4096, 1920, 1080, 20, "H.264")
    assert "table.Encode[0].MainFormat[0].Video.Compression=H.264" in patch


def test_apply_cambia_codec_y_verifica(tmp_path):
    t = FakeTransport()
    cam.do_backup("17", URL, str(tmp_path), t, 80, 1700000000.0)
    res = cam.do_apply("17", URL, t, str(tmp_path), 80,
                       10, 4096, None, 20, False, "H.264")
    assert res["verificado"] is True
    assert t.enc["table.Encode[0].MainFormat[0].Video.Compression"] == "H.264"
    assert any("Compression" in line for line in res["diff"])


def test_select_osd_move_a_esquina_superior_derecha():
    conf = {**cam.parse_config(ENCODE_TEXT), **cam.parse_config(WIDGET_TEXT)}
    patch = cam.select_osd_move(conf)
    # Ancho 2688 -> x = 2688 - 320 = 2368, para OSD[0] (fecha) y OSD[1] (título).
    assert "table.VideoWidget[0].OSD[0].Position[0]=2368" in patch
    assert "table.VideoWidget[0].OSD[1].Position[0]=2368" in patch
    assert "table.VideoWidget[0].OSD[0].Position[1]=10" in patch
    assert "table.VideoWidget[0].OSD[1].Position[1]=42" in patch


def test_select_osd_move_sin_osd_devuelve_vacio():
    assert cam.select_osd_move({WIDTH_KEY: "1920"}) == []


def test_apply_patch_to_no_muta_y_aplica():
    base = {"a": "1"}
    nuevo = cam.apply_patch_to(base, ["a=2", "b=3"])
    assert base == {"a": "1"}
    assert nuevo == {"a": "2", "b": "3"}


def test_parse_res_valida_y_rechaza():
    assert cam.parse_res("1920x1080") == (1920, 1080)
    with pytest.raises(cam.CamaraError):
        cam.parse_res("fullhd")


def test_extract_resolutions_unicas():
    res = cam.extract_resolutions(CAPS_TEXT)
    assert res == ["2688x1520", "1920x1080", "1280x720"]


# ---------------------------------------------------------------- backup

def test_backup_escribe_json_atomico_sin_credenciales(tmp_path):
    t = FakeTransport()
    path = cam.do_backup("17", URL, str(tmp_path), t, 80, 1700000000.0)
    assert os.path.basename(path).startswith("17_") and path.endswith(".json")
    data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    assert data["encode"][FPS_KEY] == "25"
    assert data["host"] == "cam-host"
    raw = pathlib.Path(path).read_text(encoding="utf-8")
    assert "secret" not in raw and "user:" not in raw
    # No queda ningún .tmp suelto (escritura atómica).
    assert not any(n.endswith(".tmp") for n in os.listdir(tmp_path))


# ----------------------------------------------------------------- apply

def test_apply_exige_backup_previo(tmp_path):
    with pytest.raises(cam.CamaraError):
        cam.do_apply("17", URL, FakeTransport(), str(tmp_path), 80,
                     10, 4096, None, 20, False)


def test_apply_modifica_main_stream_y_verifica(tmp_path):
    t = FakeTransport()
    cam.do_backup("17", URL, str(tmp_path), t, 80, 1700000000.0)
    res = cam.do_apply("17", URL, t, str(tmp_path), 80,
                       10, 4096, None, 20, False)

    assert res["verificado"] is True
    assert t.enc[FPS_KEY] == "10"
    assert t.enc[BITRATE_KEY] == "4096"
    assert t.enc[GOP_KEY] == "20"
    # setConfig se envía SIN el prefijo "table." (formato real de Dahua).
    for claves in t.raw_set_keys:
        assert all(not k.startswith("table.") for k in claves)
    # diff del cambio visible
    assert any("FPS" in line for line in res["diff"])


def test_apply_cambia_resolucion(tmp_path):
    t = FakeTransport()
    cam.do_backup("17", URL, str(tmp_path), t, 80, 1700000000.0)
    res = cam.do_apply("17", URL, t, str(tmp_path), 80,
                       10, 2048, "1920x1080", 20, False)
    assert t.enc[WIDTH_KEY] == "1920"
    assert t.enc[HEIGHT_KEY] == "1080"
    assert res["verificado"] is True


def test_apply_mueve_osd(tmp_path):
    t = FakeTransport()
    cam.do_backup("17", URL, str(tmp_path), t, 80, 1700000000.0)
    res = cam.do_apply("17", URL, t, str(tmp_path), 80,
                       10, 4096, None, 20, True)
    assert res["osd_patch"]
    assert "table.VideoWidget[0].OSD[0].Position[0]=2368" in res["osd_patch"]
    assert t.wid["table.VideoWidget[0].OSD[0].Position[0]"] == "2368"
    assert res["verificado"] is True


# --------------------------------------------------------------- restore

def test_restore_reaplica_el_backup(tmp_path):
    t = FakeTransport()
    path = cam.do_backup("17", URL, str(tmp_path), t, 80, 1700000000.0)
    stamp = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))["timestamp"]

    cam.do_apply("17", URL, t, str(tmp_path), 80, 10, 4096, None, 20, False)
    assert t.enc[FPS_KEY] == "10"

    res = cam.do_restore("17", URL, t, str(tmp_path), 80, stamp)
    assert res["verificado"] is True
    assert t.enc[FPS_KEY] == "25"
    assert t.enc[BITRATE_KEY] == "1536"


# ------------------------------------------------------------------ show

def test_show_resume_main_stream_y_capacidades():
    info = cam.do_show("17", URL, FakeTransport(), 80)
    assert info["resolucion"] == "2688x1520"
    assert info["fps"] == "25"
    assert info["bitrate"] == "1536"
    assert info["codec"] == "H.265"
    assert "1920x1080" in info["resoluciones_soportadas"]
    assert info["host"] == "cam-host"


# ---------------------------------------------------------------- CLI run

def test_run_backup_no_imprime_credenciales(tmp_path, capsys):
    t = FakeTransport()
    rc = cam.run(["backup", "--cam", "17", "--out", str(tmp_path)],
                 transport=t, cameras=_cams, clock=lambda: 1700000000.0)
    salida = capsys.readouterr()
    assert rc == 0
    assert "secret" not in (salida.out + salida.err)
    assert "backup ok" in salida.out


def test_run_error_saneado_sin_url(tmp_path, capsys):
    def transport(url):
        raise cam.CamaraError(f"fallo en {url}")

    rc = cam.run(["backup", "--cam", "17", "--out", str(tmp_path)],
                 transport=transport, cameras=_cams, clock=lambda: 1700000000.0)
    salida = capsys.readouterr()
    assert rc == 2
    assert "secret" not in (salida.out + salida.err)
    assert "<url>" in salida.err


def test_sanitize_elimina_urls():
    assert cam._sanitize("x rtsp://u:p@h/s y") == "x <url> y"


def test_cgi_url_incluye_cgi_bin_y_no_expone_host_en_errores():
    # Regresión: sin el prefijo /cgi-bin/ la cámara responde 404.
    url = cam._cgi_url("rtsp://u:p@10.0.0.5:554/cam/realmonitor?channel=1", cam.CGI_ENCODE)
    assert "/cgi-bin/configManager.cgi?action=getConfig&name=Encode" in url
    assert url.startswith("http://u:p@10.0.0.5/")


class FakeCascade(FakeTransport):
    """Emula el firmware que propaga Width/Height del MAIN a substreams y snap."""

    def __init__(self):
        texto = ENCODE_TEXT + (
            "table.Encode[0].MainFormat[1].Video.Width=704\n"
            "table.Encode[0].MainFormat[1].Video.Height=480\n"
            "table.Encode[0].MainFormat[1].Video.FPS=15\n"
            "table.Encode[0].SnapFormat[0].Video.Width=1920\n"
            "table.Encode[0].SnapFormat[0].Video.Height=1080\n"
        )
        super().__init__(encode_text=texto)

    def __call__(self, url: str) -> str:
        q = urlsplit(url).query
        params = parse_qs(q, keep_blank_values=True)
        if params.get("action", [""])[0] == "setConfig":
            ancho = params.get("Encode[0].MainFormat[0].Video.Width")
            alto = params.get("Encode[0].MainFormat[0].Video.Height")
            if ancho or alto:
                for prefijo in ("table.Encode[0].MainFormat[1].Video",
                                "table.Encode[0].SnapFormat[0].Video"):
                    if ancho:
                        self.enc[prefijo + ".Width"] = ancho[0]
                    if alto:
                        self.enc[prefijo + ".Height"] = alto[0]
        return super().__call__(url)


def test_apply_revierte_propagacion_de_resolucion(tmp_path):
    t = FakeCascade()
    cam.do_backup("17", URL, str(tmp_path), t, 80, 1700000000.0)
    res = cam.do_apply("17", URL, t, str(tmp_path), 80,
                       10, 4096, "2688x1520", 20, False)
    # El main sí cambia…
    assert t.enc[WIDTH_KEY] == "2688"
    assert t.enc[FPS_KEY] == "10"
    # …la resolución se propaga a las demás corrientes (el firmware la comparte
    # y revertirla devolvería el main a 1080p): se ACEPTA y se informa…
    assert t.enc["table.Encode[0].MainFormat[1].Video.Width"] == "2688"
    assert t.enc["table.Encode[0].SnapFormat[0].Video.Width"] == "2688"
    assert any("SnapFormat" in x for x in res["resolucion_propagada"])
    # …y los campos independientes (fps/bitrate) de las otras corrientes vuelven.
    assert t.enc["table.Encode[0].MainFormat[1].Video.FPS"] == "15"
    assert res["verificado"] is True
    assert res["colaterales"] == []
