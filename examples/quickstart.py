"""Run the Engineering Memory example against a fresh PostgreSQL database."""

from pathlib import Path
from runpy import run_path

run_path(str(Path(__file__).parent / "engineering-workflow" / "run.py"), run_name="__main__")
