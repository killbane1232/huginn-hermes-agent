"""Huginn messaging platform plugin for Hermes Agent."""


def register(ctx):
    # Keep discovery cheap; Hermes imports the adapter when the platform is used.
    from .adapter import register as register_platform

    register_platform(ctx)
