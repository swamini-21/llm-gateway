"""Starts the gateway.

    python -m gateway.serve                       # one worker
    WEB_CONCURRENCY=4 python -m gateway.serve     # four workers on this machine

Use this instead of `uvicorn gateway.main:app --workers 4`. It tells every worker how many
there are (each takes its share of the rate limits when Redis is down) and gives them a fresh
folder for the shared metric counts.
"""
import argparse
import os
import tempfile

import uvicorn
from dotenv import load_dotenv


def main(argv=None):
    load_dotenv()
    parser = argparse.ArgumentParser(prog="python -m gateway.serve")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)
    workers = int(os.getenv("WEB_CONCURRENCY") or 1)
    with tempfile.TemporaryDirectory(prefix="gateway-metrics-", ignore_cleanup_errors=True) as folder:
        os.environ["PROMETHEUS_MULTIPROC_DIR"] = folder
        uvicorn.run("gateway.main:app", host=args.host, port=args.port, workers=workers, log_level=args.log_level)


if __name__ == "__main__":
    main()
