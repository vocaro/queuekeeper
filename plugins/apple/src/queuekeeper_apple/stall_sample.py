"""What to save before a lane's stall stops it: a `sample` of each xcodebuild, which says what it was waiting for
(plugins.STALL_EVIDENCE, vocaro/queuekeeper#654). The shim of the same name (_shims/xcodebuild) is a Python
process, so it is not sampled."""

SAMPLE = "/usr/bin/sample"
# Seconds of stacks each sample takes. Reading symbols takes more: with 3 s of stacks, a sample of xcodebuild took
# 3.5 s to 11.3 s in all.
SECONDS = 2
# Sampled side by side within one bound, so a lane with more parallel builds than this has the rest left out.
MOST = 4


def commands(processes, folder, name):
    """[(argv, file)] that samples the xcodebuild processes among these {PID: program name} into folder, the files
    named by the log name and the PID."""
    found = []
    for pid in sorted(pid for pid, program in processes.items() if program == "xcodebuild")[:MOST]:
        path = folder / f"{name}.xcodebuild-{pid}.sample.txt"
        # -mayDie reads the symbols before sampling, in case the process ends meanwhile.
        found.append(([SAMPLE, str(pid), str(SECONDS), "-mayDie", "-file", str(path)], path))
    return found
