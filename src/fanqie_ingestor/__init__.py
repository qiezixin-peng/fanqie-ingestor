from __future__ import annotations

from .config import AndroidConfig, IngestorConfig
from .engine import FanqieIngestor
from .models import (
    AlignResult,
    AlignStatus,
    Candidate,
    EvaluatedCandidate,
    IngestorError,
    SongQuery,
    VerifiedTrack,
    VerifiedTrackEvidence,
)

__version__ = "0.4.0"

__all__ = [
    "AlignResult",
    "AlignStatus",
    "AndroidConfig",
    "Candidate",
    "EvaluatedCandidate",
    "FanqieIngestor",
    "IngestorConfig",
    "IngestorError",
    "SongQuery",
    "VerifiedTrack",
    "VerifiedTrackEvidence",
    "__version__",
]
