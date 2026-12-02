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
)

__version__ = "0.3.3"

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
    "__version__",
]
