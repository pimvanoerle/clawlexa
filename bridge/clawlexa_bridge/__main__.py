"""Entry point: `python -m clawlexa_bridge [--host H] [--port P] [--mcp]`."""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from .config import add_safety_arguments, validate_bind


def main() -> None:
    parser = argparse.ArgumentParser(prog="clawlexa-bridge")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: loopback)")
    parser.add_argument("--port", type=int, default=8765, help="listen port (default: 8765)")
    parser.add_argument("--mcp", action="store_true",
                        help="run as an MCP server (stdio) so an agent drives the "
                             "device, instead of the standalone 'You said: X' echo")
    parser.add_argument("--vad-threshold", type=float, default=None,
                        help="VAD energy (RMS) threshold; higher = less sensitive "
                             "(default: Endpointer's 400)")
    parser.add_argument("--vad-end-silence-ms", type=int, default=None,
                        help="trailing silence that ends an utterance, ms "
                             "(default: Endpointer's 800)")
    parser.add_argument("--no-mdns", dest="mdns", action="store_false",
                        help="don't advertise over mDNS (e.g. when a router in front "
                             "of several bridges does the advertising)")
    add_safety_arguments(parser)
    args = parser.parse_args()

    # Logs go to stderr — in --mcp mode stdout is the MCP protocol stream.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        validate_bind(args.host, args.allow_insecure_lan)
        safety = dict(allow_insecure_lan=args.allow_insecure_lan,
                      recordings_dir=args.recordings_dir, log_content=args.log_content)
        if args.mcp:
            from .mcp_server import run_mcp
            asyncio.run(run_mcp(args.host, args.port, mdns=args.mdns, **safety))
        else:
            from .server import serve
            asyncio.run(serve(args.host, args.port, vad_threshold=args.vad_threshold,
                              vad_end_silence_ms=args.vad_end_silence_ms,
                              mdns=args.mdns, **safety))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
