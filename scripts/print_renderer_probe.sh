#!/usr/bin/env bash
# READY-1 E6/test 6: a REAL render of one formula in the BUILT image, as the service user (uid 103, HOME=/nonexistent - the very condition
# that made Chromium 156 exit with 133).  Exit 0 = Chromium drew it; 1 = it did not (the last line says why); 2 = bad usage / no docker.
# Usage: scripts/print_renderer_probe.sh IMAGE            (IMAGE: the exam image just built, or the running one's tag)
#        scripts/print_renderer_probe.sh --container NAME (a running exam container: probes inside it, as its own user)
# The deploy scripts call it after the image is built (or the container is up); nothing is written to any database.
set -u
if [ "${1:-}" = "--container" ] && [ -n "${2:-}" ]; then
  out=$(docker exec "$2" python -m src.domain.print_probe 2>&1); rc=$?
elif [ -n "${1:-}" ]; then
  out=$(docker run --rm --init --entrypoint python "$1" -m src.domain.print_probe 2>&1); rc=$?
else
  echo "usage: $0 IMAGE | --container NAME" >&2; exit 2
fi
printf '%s\n' "$out" | tail -n 3
if [ $rc -eq 0 ] && printf '%s' "$out" | grep -q '^PRINT-PROBE OK'; then exit 0; fi
exit 1
