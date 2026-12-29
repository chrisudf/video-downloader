"""Stand-in for yt-dlp: records its arguments, then fails or succeeds
depending on whether a player client was pinned."""

import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\n")

pinned = any("player_client=" in a for a in args)
# .get: on Windows an empty variable is the same as an unset one.
error = os.environ.get("FAKE_PINNED_ERROR" if pinned else "FAKE_DEFAULT_ERROR")
calls = Path(os.environ["FAKE_LOG"]).read_text(encoding="utf-8").count("\n")
if error and calls <= int(os.environ.get("FAKE_FAIL_FIRST", "999")):
    print(error, file=sys.stderr)
    sys.exit(1)

if "--dump-single-json" in args:
    print(json.dumps({"title": "t", "formats": [{"height": 1080, "vcodec": "avc1"}]}))
else:
    out = Path(args[args.index("-o") + 1]).with_name("t.webm")
    out.write_text("media")
    print(f"[download] Destination: {out}")
    print("[download]  50.0% of   1.00MiB at    1.00MiB/s ETA 00:01")
