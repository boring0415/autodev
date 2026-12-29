"""Support python -m autodev in environments without the console script on PATH."""

from .cli import app

if __name__ == "__main__":
    raise SystemExit(app())
