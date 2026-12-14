"""CLI entry point for wow-forever-quant (wq)."""

import argparse
from wow_quant import __version__


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="wq",
        description="WoW: Forever once-a-day quant + LLM AH analytics CLI",
    )
    parser.add_argument("--version", action="version", version=f"wq {__version__}")
    parser.parse_args()


if __name__ == "__main__":
    main()
