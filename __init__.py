"""Huginn messaging platform plugin for Hermes Agent."""

import logging

__version__ = "0.1.1"
logger = logging.getLogger("gateway.platforms.huginn")


def register(ctx):
    # Keep discovery cheap; Hermes imports the adapter when the platform is used.
    logger.info("Huginn plugin loading (version %s)", __version__)
    try:
        from .adapter import register as register_platform

        register_platform(ctx)
    except Exception:
        logger.exception("Huginn plugin registration failed; check Hermes API compatibility and httpx installation")
        raise
    logger.info("Huginn platform registered; waiting for gateway configuration")
