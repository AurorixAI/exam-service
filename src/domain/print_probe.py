"""``python -m src.domain.print_probe``: a real render of one formula as the service user (``scripts/print_renderer_probe.sh`` runs it in the built image).

Exit code 0 = Chromium started and drew the formula; 1 = it did not (the last line says why).  Does not touch the service's ``/health`` state."""
from __future__ import annotations

import sys

from . import print_pdf


def main() -> int:
    ok, detail = print_pdf.probe_print_renderer(wait_seconds=10.0, record=False)
    print(("PRINT-PROBE OK " if ok else "PRINT-PROBE FAILED ") + detail)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
