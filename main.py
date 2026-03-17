#!/usr/bin/env python3
"""
Universal Excel Translator  v3.0
Powered by Gemini · Groq · Cerebras

Requires : Python 3.10+, openpyxl, requests
Install  : pip install openpyxl requests
Run      : python main.py
"""

import signal
import sys
import os

# Ensure the directory containing main.py is on sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main() -> None:
    def _sigint(sig, frame):
        print("\n\n  \033[93mInterrupted. Goodbye.\033[0m\n")
        sys.exit(0)

    signal.signal(signal.SIGINT, _sigint)

    # Dependency check
    try:
        import requests  # noqa: F401
    except ImportError:
        sys.exit("ERROR: 'requests' not installed.  Run: pip install requests")
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        sys.exit("ERROR: 'openpyxl' not installed.  Run: pip install openpyxl")

    from translator.cli import WorkflowManager
    WorkflowManager().run()


if __name__ == "__main__":
    main()