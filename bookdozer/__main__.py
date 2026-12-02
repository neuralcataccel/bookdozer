"""Bookdozer command line: `python -m bookdozer [serve]`."""
import sys

from bookdozer.cli import main

if __name__ == '__main__':
    sys.exit(main())
