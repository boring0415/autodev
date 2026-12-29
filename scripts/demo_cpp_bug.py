"""Run cpp_bug_001 with deterministic model replies and real Docker verification."""

import argparse
import sys
from datetime import datetime
from pathlib import Path

from autodev.config import DEFAULT_IMAGE
from autodev.demo import prepare, repair
from autodev.diagnostics import check_image
from autodev.logging import terminal_text

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path,
                        default=Path(".autodev/local-demo") / datetime.now().strftime("run-%Y%m%d-%H%M%S-%f"))
    stages = parser.add_mutually_exclusive_group()
    stages.add_argument("--prepare-only", action="store_true")
    stages.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    destination = args.directory
    try:
        if destination.is_symlink() or destination.is_junction():
            raise ValueError("Choose a demo directory without a link.")
        destination = destination.resolve()
        image_id = check_image(DEFAULT_IMAGE)
        if not args.resume:
            prepare(destination, image_id)
        if not args.prepare_only:
            repair(destination, image_id)
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(terminal_text(f"Demo failed: {exc}\nEvidence: {destination}"))
