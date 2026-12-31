"""V4.12 — capa LLM/VLM retirada por decisión del propietario.

Aunque el `.env` (o la unit) active el VLM local / OpenAI / proveedor externo,
`Config.from_env` los deja definitivamente OFF: la decisión se toma solo con la
cara y las capas locales.
"""
from motor.core.config import Config


def test_from_env_fuerza_llm_vlm_off(tmp_path):
    (tmp_path / ".env").write_text(
        "RF_VLM_ENABLED=1\n"
        "RF_OPENAI_ENABLED=1\n"
        "RF_EXTERNAL_PROVIDER_ALLOWED=1\n"
        "RF_STREAM_VLM_INLINE=1\n"
        "RF_LLM_API_KEY=sk-test-no-real\n",
        encoding="utf-8")
    cfg = Config.from_env(str(tmp_path))
    assert cfg.vlm_enabled is False
    assert cfg.openai_enabled is False
    assert cfg.external_provider_allowed is False
    assert cfg.stream_vlm_inline is False


def test_config_directa_conserva_los_flags_para_pruebas():
    # Los bancos/pruebas de las capas construyen Config(...) con flags a True:
    # el cierre se aplica solo al leer la configuración de entorno.
    cfg = Config(vlm_enabled=True, openai_enabled=True)
    assert cfg.vlm_enabled is True and cfg.openai_enabled is True
