"""Run the OCR pipeline on a local file (calls the real Claude API).

    PYTHONPATH=src python -m entrypoints.cli path/to/file.pdf [--model sonnet] [--fallback none] [--json]

Show the routing plan only (which pages would go to Claude, and why; no API call):

    PYTHONPATH=src python -m entrypoints.cli path/to/file.pdf --plan [--json]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from domain.errors import OcrError
from domain.models import SourceFile
from infrastructure.config import Settings
from entrypoints.bootstrap import Container
from entrypoints.presenter import plan_to_dict, plan_to_text, result_to_dict


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", type=Path)
    parser.add_argument("--model", choices=["opus", "sonnet"], help="overrides the OCR_MODEL flag")
    parser.add_argument(
        "--fallback", choices=["textract", "none"], help="overrides OCR_FALLBACK (textract needs AWS credentials)"
    )
    parser.add_argument("--json", action="store_true", help="print the full JSON result")
    parser.add_argument("--plan", action="store_true", help="only show how each page would be routed (no API call)")
    parser.add_argument("--routing", choices=["auto", "off"], help="overrides CONTENT_ROUTING")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    env = dict(os.environ)
    if args.model:
        env["OCR_MODEL"] = args.model
    if args.fallback:
        env["OCR_FALLBACK"] = args.fallback
    if args.routing:
        env["CONTENT_ROUTING"] = args.routing
    container = Container(Settings.from_env(env))
    source = SourceFile(args.file.name, args.file.read_bytes())
    sys.stdout.reconfigure(encoding="utf-8")

    try:
        if args.plan:
            plan = container.plan_file.execute(source)
            print(json.dumps(plan_to_dict(plan), ensure_ascii=False, indent=2) if args.json else plan_to_text(plan))
            return 0
        result = container.process_file.execute(source)
    except OcrError as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    output = json.dumps(result_to_dict(result), ensure_ascii=False, indent=2) if args.json else result.markdown
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
