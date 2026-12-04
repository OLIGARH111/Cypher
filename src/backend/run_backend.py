"""PyInstaller entry script for the jarvis-backend sidecar."""

import sys

from jarvis_backend.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
