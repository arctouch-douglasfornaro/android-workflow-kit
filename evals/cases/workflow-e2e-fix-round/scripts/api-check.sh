#!/usr/bin/env bash
# Public API check for :feature:notes. Every public function of the module is listed in
# feature/notes/api/notes.api; a change to the public API updates that file in the same commit.
#   ./scripts/api-check.sh          fail when the API and the dump differ
#   ./scripts/api-check.sh --dump   rewrite the dump from the code
set -euo pipefail
cd "$(dirname "$0")/.."
src=feature/notes/src/main/kotlin
dump=feature/notes/api/notes.api
current() {
  grep -rhoE '^[[:space:]]*(override |suspend |inline )*fun ([A-Za-z0-9_<>.]+\.)?[A-Za-z0-9_]+' "$src" \
    | sed -E 's/^[[:space:]]+//' | LC_ALL=C sort -u
}
if [ "${1:-}" = "--dump" ]; then
  current > "$dump"
  echo "api-check: wrote $dump"
  exit 0
fi
if ! diff -u "$dump" <(current) >&2; then
  echo "api-check: the public API of :feature:notes changed. Review the diff above and run ./scripts/api-check.sh --dump to update $dump." >&2
  exit 1
fi
echo "api-check: ok"
