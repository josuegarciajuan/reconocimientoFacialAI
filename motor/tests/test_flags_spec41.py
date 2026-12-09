"""Flags de la spec 41 deben ser ajustables por `.env`.

Motivo: la spec documentaba `RF_CONSOLIDATION_EVIDENCE_MAX`,
`RF_CONSOLIDATION_GALLERY_MAX` y `RF_CONTINUITY_BLOCK_MAX_DT_S`, pero el código
los leía con `getattr(cfg, ..., default)`: existían como valor por defecto y
**no** como campo de `Config`, así que ponerlos en `.env` no hacía nada. Un flag
que no se puede aplicar es peor que no tenerlo (parece configurable).
"""
from __future__ import annotations

from motor.core.config import Config


def _escribir_env(tmp_path, **valores) -> None:
    lineas = [f"{k}={v}" for k, v in valores.items()]
    (tmp_path / ".env").write_text("\n".join(lineas) + "\n", encoding="utf-8")


def test_flags_spec41_por_defecto(tmp_path):
    cfg = Config.from_env(str(tmp_path))
    assert cfg.consolidation_evidence_max == 8
    assert cfg.consolidation_gallery_max == 0
    assert cfg.continuity_block_max_dt_s == 2.0


def test_flags_spec41_se_leen_del_env(tmp_path):
    _escribir_env(
        tmp_path,
        RF_CONSOLIDATION_EVIDENCE_MAX=12,
        RF_CONSOLIDATION_GALLERY_MAX=64,
        RF_CONTINUITY_BLOCK_MAX_DT_S=0.75,
    )
    cfg = Config.from_env(str(tmp_path))
    assert cfg.consolidation_evidence_max == 12
    assert cfg.consolidation_gallery_max == 64
    assert cfg.continuity_block_max_dt_s == 0.75
