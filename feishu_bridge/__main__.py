import sys

from .cli import main

if __name__ == "__main__":
    # No-arg `python -m feishu_bridge` defaults to `run` (used by the daemon
    # supervisor and backward compatible with earlier versions). The
    # `feishu-cursor` console script shows help when called with no args.
    raise SystemExit(main(sys.argv[1:] or ["run"]))
