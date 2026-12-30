"""Guardas V4.12 de parada y despliegue selectivo."""
import pathlib

RAIZ = pathlib.Path(__file__).resolve().parents[2]


def test_main_sale_sin_apagado_ordenado():
    """El cuelgue del 29-dic fue al apagar el intérprete tras `main()`."""
    txt = (RAIZ / "motor" / "stream_runner.py").read_text(encoding="utf-8")
    bloque = txt[txt.index('if __name__ == "__main__":'):]
    assert "os._exit" in bloque
    assert "sys.exit(main())" not in bloque


def test_despliegue_compara_desde_el_marcador():
    for rel in ("deploy/deploy_prod.sh", "deploy/ojos/deploy_ojos.sh"):
        txt = (RAIZ / rel).read_text(encoding="utf-8")
        assert '[ -z "$CHANGED" ]' not in txt, rel
        assert 'if [ "$DEPLOY_STALE" = "1" ] && [ "$MARKER_VALID" = "1" ]; then' in txt


def test_despliegue_sin_reinicio_refresca_monitorizacion():
    for rel in ("deploy/deploy_prod.sh", "deploy/ojos/deploy_ojos.sh"):
        txt = (RAIZ / rel).read_text(encoding="utf-8")
        assert "systemctl start rf-v45-metrics.service" in txt


def test_smoke_solo_exige_arranque_de_los_reiniciados():
    txt = (RAIZ / "deploy" / "smoke_v44.sh").read_text(encoding="utf-8")
    assert "LOCAL_MARKER_SVC" in txt and "MAIL_MARKER_SVC" in txt
