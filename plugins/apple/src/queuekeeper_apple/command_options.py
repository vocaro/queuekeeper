"""The options the Apple plugin adds to the core's commands (queuekeeper.plugins.add_options)."""
from queuekeeper import plugins, remote
from .simulators import runtimes


class Fresh(plugins.Options):
    """How each run of the mobile plugin's `qk run LANE --repeat N` starts on a simulator, and which tests it runs: arguments
    of the lane's qk apple simulator-tests."""
    command = ("run",)
    usage = "[--erase|--template] [--only TEST]"

    def add(self, parser):
        reset = parser.add_mutually_exclusive_group()
        reset.add_argument("--erase", action="store_true", help="with --repeat: erase the member before each run")
        reset.add_argument("--template", action="store_true", help="with --repeat: copy the member's kind's warmed "
            "template before each run; a run the pool could only erase is unmeasured")
        parser.add_argument("--only", action="append", default=[], metavar="TEST", help="with --repeat: run only this "
            "test, in place of the lane's own selection; repeat for each")

    def lane_arguments(self, args):
        words = [*(["--erase"] if args.erase else []), *(["--template"] if args.template else []),
                 *(word for test in args.only for word in ("--only", test))]
        if words and args.repeat is None:
            raise ValueError("--erase, --template and --only say how a series runs: give --repeat N too")
        return words


class Runtimes(plugins.Options):
    """`qk remote setup --runtimes`: the simulator runtimes made the same, in place of the setup."""
    command = ("remote", "setup")

    def add(self, parser):
        parser.add_argument("--runtimes", action="store_true", help="instead, give this Mac and the farm's other Macs the "
            "same simulator runtimes of the Xcode at this Mac's developer directory, as qk doctor does: a runtime only "
            "one Mac has is deleted there when no simulator but Xcode's defaults uses it, and otherwise its disk image "
            "is copied over SSH to the Mac that lacks it; it exits 0 only when both list the same")

    def answer(self, root, config, args):
        if not args.runtimes: return None
        if args.formulae or args.imports or args.plan or args.toolchain or args.rev or args.json:
            raise ValueError("--runtimes evens out only the simulator runtimes, and takes only --check and --host with it; "
                             "set up anything else in a command of its own")
        return runtimes.match_runtimes(remote.chosen(args.host), args.check)


def register():
    plugins.add_options(Fresh())
    plugins.add_options(Runtimes())
