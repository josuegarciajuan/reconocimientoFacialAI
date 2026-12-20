import importlib.util
import os

from josvision import RunReader

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE = os.path.join(HERE, "..", "examples", "target_zone_consumer.py")


def load_target_module():
    spec = importlib.util.spec_from_file_location("target_zone_consumer", EXAMPLE)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def episodes(run_dir):
    """Lista de episodios en ms a partir de events.jsonl (un dict por event_id)."""
    eps = {}
    for e in RunReader(run_dir).iter_events():
        d = eps.setdefault(e.event_id, {"type": e.type, "side": e.attrs["side"]})
        if e.phase == "confirmed":
            d.update(start=e.start_us / 1000, confirmed=e.at_us / 1000, start_obs=e.start_observed)
        else:
            d.update(end=None if e.end_us is None else e.end_us / 1000, closed=e.at_us / 1000,
                     end_obs=e.end_observed, reason=e.closure_reason,
                     last=None if e.last_observed_us is None else e.last_observed_us / 1000)
    return sorted(eps.values(), key=lambda d: (d["start"], d["type"], d["side"]))


def arm_eps(run_dir):
    return [e for e in episodes(run_dir) if e["type"] == "arm.raised"]
