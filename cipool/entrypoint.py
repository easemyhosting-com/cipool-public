"""Lightweight console entry point; remote mode stays usable on workstations."""
import sys


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "remote":
        from .remote import main as remote_main
        return remote_main(args[1:])
    from .cli import main as controller_main
    return controller_main(args)
