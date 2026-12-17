"""Stop hook of a Claude meta-work turn with pursue on ($LOOP_PURSUE): asks the platform whether the turn goes on
and, when it does, blocks the stop with the platform's message, which Claude takes as its next prompt in the same
turn. It never breaks the agent: on any failure the turn ends as it would without the hook.
"""
from __future__ import annotations

import json
import sys


def main() -> None:
    try:
        sys.stdin.read()
        from .cli import call
        text = call("pursue", {})
        if text:
            print(json.dumps({"decision": "block", "reason": text}, ensure_ascii=False))
    except BaseException:  # SystemExit from `call` included: the turn ends
        return


if __name__ == "__main__":
    main()
