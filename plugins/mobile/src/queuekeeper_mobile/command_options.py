"""The options the mobile plugin adds to the core's commands (queuekeeper.plugins.add_options): a series of a platform's
tests."""
from queuekeeper import plugins


class Series(plugins.Options):
    """`qk run LANE --repeat N`: a series of a lane whose command is a platform's test runner, which takes the same words."""
    command = ("run",)

    def add(self, parser):
        parser.add_argument("--repeat", type=int, metavar="N", help="run a lane of a platform's test runner, such as qk "
            "apple simulator-tests, N times on one build, each run on a simulator or emulator taken afresh, and report each run's "
            "outcome, test counts and one-minute load. Its receipt is not a pass of the whole lane")

    def lane_arguments(self, args):
        if args.repeat is None: return []
        if args.repeat < 1: raise ValueError("--repeat needs at least 1 run: a series of none shows nothing")
        return ["--repeat", str(args.repeat)]


def register():
    plugins.add_options(Series())
