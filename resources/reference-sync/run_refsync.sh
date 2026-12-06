#!/bin/bash
# Reference-scope sync entry point. See resources/reference-sync/README.md.
# Uses the local-brain-search venv when it exists (same Python the agent runs),
# else the system python3. Stdlib only, so either works.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$DIR/../local-brain-search/venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
exec "$PY" -I "$DIR/refsync/cli.py" "$@"
