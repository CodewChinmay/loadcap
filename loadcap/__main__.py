"""The `loadcap` command and `python -m loadcap`."""
import sys


def main():
    if sys.argv[1:] == ["status", "--line"]:        # in a shell prompt: without loading the rest
        from loadcap import status_line
        sys.exit(status_line.main())
    from loadcap import cli, system
    try:
        cli.main()
    finally:
        system.reader_gone()


if __name__ == "__main__":
    main()
