"""Recuentos con 1, 2 y 3 consumidores (JV-03). Uso: python measure_counts.py  -> JSON en stdout.
Usa la API pública de josvision y el laboratorio (fuente sintética) + el consumidor de diana del ejemplo."""
import importlib.util
import json
import os

from josvision_lab import scenarios as sc
from josvision_lab.consumers import PaddleConsumer, StillnessConsumer
from josvision_lab.runner import make_session
from josvision_lab.synthetic import SyntheticArmSource

here = os.path.dirname(os.path.abspath(__file__))
spec_ = importlib.util.spec_from_file_location("target_zone_consumer", os.path.join(here, "target_zone_consumer.py"))
T = importlib.util.module_from_spec(spec_)
spec_.loader.exec_module(T)

spec = sc.t01_right()
rows = []
for n, mk in ((1, lambda: [PaddleConsumer()]), (2, lambda: [PaddleConsumer(), StillnessConsumer()]),
              (3, lambda: [PaddleConsumer(), StillnessConsumer(), T.TargetZoneConsumer()])):
    cs = mk()
    caps = ("observations", "arm.metrics") if n >= 2 else ("observations",)
    source = SyntheticArmSource(spec)
    s = make_session("count", cs, capabilities=caps)
    for c in cs:
        assert s.add_consumer(c).available
    s.run(source)
    d = s.summary()
    rows.append({"consumers": n, "generator_calls": source.produced, "shared_stage_calls": d["stage_calls"]["arm.metrics"],
                 "samples_admitted": d["admitted"],
                 "delivered": {k: v["delivered"] for k, v in d["consumers"].items()}})
print(json.dumps(rows, sort_keys=True))
