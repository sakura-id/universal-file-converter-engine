"""Universal file converter engine: 6 engines x 5 workers x 20 jobs per worker (600 concurrent).

Converts files of every kind except audio and video.
"""

from .converters import ConversionError, convert_file
from .engine import (
    ENGINE_COUNT,
    JOBS_PER_ENGINE,
    JOBS_PER_WORKER,
    TOTAL_CONCURRENCY,
    WORKERS_PER_ENGINE,
    EnginePool,
)

__all__ = [
    "ConversionError",
    "convert_file",
    "EnginePool",
    "ENGINE_COUNT",
    "WORKERS_PER_ENGINE",
    "JOBS_PER_ENGINE",
    "JOBS_PER_WORKER",
    "TOTAL_CONCURRENCY",
]
__version__ = "1.0.0"
