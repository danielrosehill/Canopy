"""canopy-agents serve | check"""
from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(prog="canopy-agents")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the AgentOS service")
    sub.add_parser("check", help="load every agent, print what loaded and what failed, exit 1 on a failure")
    args = parser.parse_args()
    logging.basicConfig(level=os.environ.get("AGENTS_LOG_LEVEL", "INFO"))

    if args.cmd == "serve":
        import uvicorn
        from .app import create_app
        uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("AGENTS_PORT", "8798")))
    else:
        from .loader import load_all
        from .app import make_db
        data = Path(os.environ.get("AGENTS_DATA", "/data"))
        loaded, failed = load_all(Path(os.environ.get("AGENTS_DIR", "/agents")), data / "agents", db=make_db(data))
        print(json.dumps({"loaded": [i.name for i in loaded], "failed": [f.__dict__ for f in failed]}, indent=2))
        raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
