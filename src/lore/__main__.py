"""`python -m lore`: the CLI without relying on the console script being on PATH."""

from lore.cli import app

if __name__ == "__main__":
    app()
