"""Allow execution via `python -m mediasalvage`."""

from mediasalvage.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
