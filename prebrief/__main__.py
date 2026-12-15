"""Run the same CLI as the installed console script via python -m prebrief."""
from .cli import main


if __name__ == "__main__":
    raise SystemExit(main())
