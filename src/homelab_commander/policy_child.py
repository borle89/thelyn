"""Private launcher entry for a server-authenticated identity."""
import os
import sys
from .policy_startup import child_context
from .server import main


if __name__ == "__main__":
    try:
        runtime, actor, job = child_context(os.environ)
    except (OSError, ValueError, TypeError, KeyError):
        print("Thelyn policy child: invalid trusted startup context",file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(main(runtime=runtime, actor=actor, resume_job=job))
