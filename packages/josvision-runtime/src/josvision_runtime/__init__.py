"""JosVision Runtime — motor de percepcion visual en tiempo real.

Paquete opcional e independiente del nucleo ``josvision``. Su nucleo usa SOLO
biblioteca estandar; los codecs, modelos y sensores son extras opcionales que
se importan de forma perezosa.

Ver ``docs/josvision/realtime/README.md`` y ``docs/josvision/realtime/arquitectura.md``.
"""
from .buffers import (
    BoundedMailbox, EventChannel, FrameHistory, LatestSlot, ObservationHistory, StoredFrame,
)
from .calibration import (
    CalibrationAnalyzer, FlashSchedule, ReferenceEvent, calibration_procedure, detect_flashes,
)
from .camera_runtime import (
    CameraRuntime, CameraRuntimePool, canonical_provider_name, make_runtime_key,
)
from .cameras import CameraResolver, CameraSourceError
from .capture import CaptureLoop
from .diagnostics import (
    COUNTER_NAMES, DIAGNOSTIC_CODES, Diagnostic, FrameCounters, TimeSeries, diagnose,
    percentile, slope_per_s, summarize, summarize_diagnostics,
)
from .engine import EngineConfig, RealtimeEngine
from .leases import Lease, LeaseManager
from .inference import (
    JOINTS, InferenceOutcome, MediaPipePoseProvider, OnnxPoseProvider, PoseOutput,
    ProviderError, ProviderInfo, ProviderUnavailableError, SimulatedPoseProvider,
    build_provider, classify_scene, provider_catalog,
)
from .profiles import (
    DEFAULT_PROFILES, PROFILE_IDS, ProfileError, ProfileVerdict, evaluate_profile, get_profile,
    load_profile, load_profile_dir, load_profile_file, profile_summary, validate_profile,
)
from .revision import (
    RuntimeMarker, combined_fingerprint, compare_loaded_vs_disk, file_fingerprint,
    fingerprint_paths, git_revision, read_marker, verify_marker, write_marker,
)
from .scheduler import CameraPolicy, PerceptionScheduler
from .sources import (
    FileVideoSource, JpegScanner, JpegSnapshotSource, LocalClock, MjpegHttpSource, RawFrame,
    RtspFfmpegSource, SourceError, SourceInfo, SourceUnavailable, SyntheticSource,
    UsbCameraSource, VideoSource, build_ffmpeg_args, jpeg_dimensions, open_source,
    sanitize_error, sanitize_url, source_registry,
)
from .sync import FrameResultAssociator, PublishedPerception, SubmitResult
from .timing import (
    COVERAGE_STATES, ClockDomain, ClockDomainError, ClockEstimate, CoverageContract,
    CoverageEvaluation, FrameIdentity, OffsetTrack, comparable, elapsed_us,
    evaluate_coverage,
)
from .transport import (
    Connection, Subscriber, TransportError, TransportServer, decode_message, encode_message,
    make_token, token_valid,
)

__version__ = "0.1.0"

__all__ = [
    "__version__", "EngineConfig", "RealtimeEngine", "FrameIdentity", "CoverageContract",
    "evaluate_coverage", "FrameCounters", "summarize", "TimeSeries", "diagnose",
    "LatestSlot", "FrameHistory", "ObservationHistory", "EventChannel", "BoundedMailbox",
    "StoredFrame", "CaptureLoop", "VideoSource", "open_source", "SyntheticSource",
    "MjpegHttpSource", "JpegSnapshotSource", "FileVideoSource", "RtspFfmpegSource",
    "UsbCameraSource", "LocalClock", "PerceptionScheduler", "SimulatedPoseProvider",
    "MediaPipePoseProvider", "OnnxPoseProvider", "build_provider", "provider_catalog",
    "FrameResultAssociator", "PublishedPerception", "TransportServer", "encode_message",
    "decode_message", "make_token", "token_valid", "DEFAULT_PROFILES", "get_profile",
    "evaluate_profile", "validate_profile", "load_profile", "CalibrationAnalyzer",
    "detect_flashes", "RuntimeMarker", "compare_loaded_vs_disk", "git_revision",
    "CameraRuntime", "CameraRuntimePool", "make_runtime_key", "canonical_provider_name",
    "Lease", "LeaseManager",
]
