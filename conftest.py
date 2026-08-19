"""Put the repository root on sys.path so `merlin`, `benchmarks` and
`evaluation` are importable regardless of where pytest is invoked."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
