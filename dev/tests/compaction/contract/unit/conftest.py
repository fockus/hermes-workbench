"""The checkers live one level up; no __init__.py under tests/ (protocol § Test layout)."""
import sys
from pathlib import Path

_CONTRACT = str(Path(__file__).resolve().parents[1])
if _CONTRACT not in sys.path:
    sys.path.insert(0, _CONTRACT)
