"""hardline-mcp — inter-agent messaging MCP server."""


def package_version() -> str:
    """The installed distribution's version; "unknown" in a source checkout
    without metadata. Diagnostic only, so it never raises."""
    try:
        from importlib.metadata import version

        return version("hardline-mcp")
    except Exception:  # noqa: BLE001
        return "unknown"


def __getattr__(name: str):
    # Read from the installed metadata, not a constant that falls behind it.
    if name == "__version__":
        return package_version()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
