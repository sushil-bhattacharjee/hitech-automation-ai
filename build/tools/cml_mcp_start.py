"""Starts Cisco's cml-mcp with the console login from PYATS_USERNAME / PYATS_PASSWORD (1.88.0).

On CML 2.11, cml-mcp 0.42 lets CML itself type the console commands. CML logs in as cisco/cisco then, unless every node has
its own login saved in CML, so routers with another login answer "CLI command failed". With a PYATS_USERNAME set, this keeps the
way of the older versions: pyATS over CML's console server (port 22) with that login. Nothing else is changed.
Run by the Python that has cml-mcp:  python -P cml_mcp_start.py
"""
import os
import sys


def use_own_login() -> None:
    try:
        from cml_mcp.tools import cli
        if not callable(getattr(cli, "_supports_native_cli", None)):
            return                     # another version: leave it as it is

        async def _pyats_instead(_client) -> bool:
            return False
        cli._supports_native_cli = _pyats_instead
    except Exception as e:
        print(f"cml_mcp_start: console login not set up ({type(e).__name__})", file=sys.stderr)


if __name__ == "__main__":
    if os.environ.get("PYATS_USERNAME"):
        use_own_login()
    from cml_mcp.__main__ import main
    main()
