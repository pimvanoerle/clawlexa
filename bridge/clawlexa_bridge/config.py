"""Shared legacy listener and privacy configuration."""
import ipaddress
import logging

log = logging.getLogger("clawlexa.bridge")


def validate_bind(host, allow_insecure_lan=False):
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback and not allow_insecure_lan:
        raise ValueError("non-loopback plaintext bind requires --allow-insecure-lan")
    log.warning("insecure legacy WS: no peer authentication or transport encryption")
    return loopback


def add_safety_arguments(parser):
    parser.add_argument("--allow-insecure-lan", action="store_true",
                        help="explicitly permit an unauthenticated plaintext LAN listener")
    parser.add_argument("--recordings-dir", default=None,
                        help="retain captured WAVs in this directory (default: delete after STT)")
    parser.add_argument("--log-content", action="store_true",
                        help="include transcripts, spoken replies and display text in logs")
