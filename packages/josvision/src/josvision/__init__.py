"""JosVision — API pública. Importar este módulo no abre archivos, red ni hilos."""
from .arms import ArmAnalyzer, ArmConfig, ArmMetrics, SideMetrics, summarize_gestures
from .errors import (ContractError, IncompleteRunError, JosVisionError, SessionClosedError,
                     UnsupportedVersion)
from .session import (Consumer, IngestResult, PROFILES, SampleContext, Session, SessionConfig)
from .sources import IterableSource, RunReplaySource, Source
from .store import RunReader, RunWriter, RUN_FORMAT
from .timebase import Clock, MonotonicClock, VirtualClock, comparable, ms
from .types import (CapabilityResult, Degradation, Event, JOINTS, Joint, Observation, StateView, Tick)

__version__ = "0.1.0"

__all__ = [
    "ArmAnalyzer", "ArmConfig", "ArmMetrics", "SideMetrics", "summarize_gestures", "ContractError",
    "IncompleteRunError", "JosVisionError", "SessionClosedError", "UnsupportedVersion", "Consumer",
    "IngestResult", "PROFILES", "SampleContext", "Session", "SessionConfig", "IterableSource",
    "RunReplaySource", "Source", "RunReader", "RunWriter", "RUN_FORMAT", "Clock", "MonotonicClock",
    "VirtualClock", "comparable", "ms", "CapabilityResult", "Degradation", "Event", "JOINTS", "Joint",
    "Observation", "StateView", "Tick", "__version__",
]
