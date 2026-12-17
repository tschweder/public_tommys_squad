import argparse

from .dienst import starte


def main():
    p = argparse.ArgumentParser(prog="termine")
    p.add_argument("--port", type=int, required=True)
    a = p.parse_args()
    starte(a.port)


if __name__ == "__main__":
    main()
