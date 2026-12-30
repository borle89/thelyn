"""Compatibility entry point for previously documented offline recovery commands."""
from thelyn_recovery import *  # noqa: F401,F403
from thelyn_recovery import main

if __name__ == "__main__":
    raise SystemExit(main())
