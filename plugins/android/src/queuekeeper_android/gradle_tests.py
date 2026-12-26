"""Run a Gradle JVM Test task, optionally recording its classes with JaCoCo."""
import argparse
import json
import os
from pathlib import Path
import re
import tempfile

from queuekeeper import processes
from queuekeeper.parallel import RESULTS_VARIABLE
from . import coverage, sdk, settings

# Each invocation executes the selected task even if Gradle has a cached result. The first invocation is
# the ordinary whole suite; subsequent invocations record one discovered class using a fresh JVM.
SCRIPT = """
import groovy.json.JsonOutput
import groovy.json.JsonSlurper
import org.gradle.api.tasks.testing.Test
import org.gradle.testing.jacoco.plugins.JacocoTaskExtension

def options = new JsonSlurper().parse(new File(System.getenv('QUEUEKEEPER_GRADLE_TESTS_OPTIONS')))
gradle.beforeProject { project ->
    def taskProject = options.task.substring(0, options.task.lastIndexOf(":")) ?: ":"
    if (options.execution && project.path == taskProject) {
        project.pluginManager.apply("jacoco")
    }
    project.tasks.withType(Test).configureEach { test ->
        if (test.path != options.task) return
        if (options.execution) {
            test.maxParallelForks = 1
            test.forkEvery = 1
            test.filter.includeTestsMatching(options.only)
        }
        options.skip.each { test.filter.excludeTestsMatching(it) }
        test.outputs.upToDateWhen { false }
        def counts = [:]
        def totals = [ran: 0, skipped: 0, failed: 0]
        test.afterTest { descriptor, result ->
            totals.ran++
            if (result.resultType.toString() == "SKIPPED") totals.skipped++
            if (result.resultType.toString() == "FAILURE") totals.failed++
            def name = descriptor.className
            if (name) counts[name] = (counts[name] ?: 0) + 1
        }
        test.afterSuite { descriptor, result ->
            if (descriptor.parent != null) return
            def root = new File(options.root).canonicalFile.toPath()
            def local = (test.classpath.files + test.testClassesDirs.files).findAll {
                it.canonicalFile.toPath().startsWith(root) && it.exists()
            }
            new File(options.receipt).text = JsonOutput.toJson([
                classes: counts, totals: totals,
                classfiles: local.findAll { it.isDirectory() || it.name.endsWith(".jar") }.collect { it.canonicalPath }.unique()
            ])
        }
    }
}
gradle.taskGraph.whenReady { graph ->
    if (options.execution) {
        def test = graph.allTasks.find { it.path == options.task && it instanceof Test }
        if (test) {
            def agent = test.extensions.getByType(JacocoTaskExtension)
            agent.enabled = true
            agent.destinationFile = new File(options.execution)
            // Robolectric defines the app's classes in a class loader of its own, with no code source, and the agent
            // leaves such classes out by default: nothing, or only what ran outside that loader, would be recorded.
            // The JDK's own classes without one must stay out.
            agent.includeNoLocationClasses = true
            agent.excludes = (agent.excludes ?: []) + ["jdk.internal.*"]
        }
    }
}
"""

CLASS = re.compile(r"[\w$]+(?:\.[\w$]+)*")
TASK = re.compile(r":(?:[\w.-]+:)*[\w.-]+")


def invoke(command, directory, options, folder, name):
    """Run the exact configured Test task and return its freshly written receipt."""
    receipt = folder / (name + ".json")
    receipt.unlink(missing_ok=True)
    options_file = folder / (name + "-options.json")
    options_file.write_text(json.dumps({**options, "receipt": str(receipt)}))
    env = {**sdk.environment(), "QUEUEKEEPER_GRADLE_TESTS_OPTIONS": str(options_file)}
    log = folder / (name + ".log")
    print(f"GRADLE {name}: log: {log}", flush=True)
    status = processes.run(command, cwd=directory, log_path=log, env=env)
    if status:
        print(log.read_text(errors="replace")[-8000:], flush=True)
    try:
        return status, json.loads(receipt.read_text())
    except (OSError, ValueError):
        return status, None


def run(args, root, android, folder):
    directory = root / android["directory"]
    wrapper = directory / "gradlew"
    if not wrapper.is_file():
        print(f"gradle-tests: no Gradle wrapper at {wrapper}")
        return 2
    script = folder / "tests.init.gradle"
    script.write_text(SCRIPT)
    task = args.task or f":{android['module']}:test{android['variant'][0].upper() + android['variant'][1:]}UnitTest"
    command = [str(wrapper), "-p", str(directory), "--no-daemon", "--no-configuration-cache",
               "--no-build-cache", task, *android["gradleArguments"], "--init-script", str(script)]
    options = {"task": task, "root": str(root), "skip": args.skip_class}
    status, baseline = invoke(command, directory, options, folder, "whole")
    if not baseline or not baseline.get("classes"):
        print("gradle-tests: no test class receipt; the task must be a Gradle JVM Test task")
        return status or 3
    totals = baseline["totals"]
    print(f"Executed {totals['ran']} tests, with {totals['skipped']} tests skipped and "
          f"{totals['failed']} failures ({totals['failed']} unexpected)", flush=True)
    if status or totals["failed"]:
        return status or 1
    if totals["ran"] == totals["skipped"]:
        return 3
    if not args.record_coverage:
        return 0
    try:
        coverage.jacoco_cli()
    except ValueError as error:
        print(f"gradle-tests: recording unavailable: {error}", flush=True)
        return 0
    classes = {}
    for index, (name, count) in enumerate(baseline["classes"].items()):
        classes[name] = None
        if not CLASS.fullmatch(name):
            continue
        execution = folder / f"{index:04d}.exec"
        execution.unlink(missing_ok=True)
        status, recorded = invoke(command, directory, {**options, "only": name, "execution": str(execution)},
                                  folder, f"class-{index:04d}")
        if (not status and recorded and recorded["classes"] == {name: count} and execution.is_file()
                and set(recorded["classfiles"]) == set(baseline["classfiles"])):
            classes[name] = execution.name
    (folder / coverage.MANIFEST).write_text(json.dumps({
        "version": 1, "root": str(root), "classes": classes, "classfiles": baseline["classfiles"]
    }))
    return 0


def main(argv, project=None):
    parser = argparse.ArgumentParser(prog="qk android gradle-tests", description=__doc__)
    parser.add_argument("--task", help="absolute Gradle Test task path (default: the Android module's variant unit tests)")
    parser.add_argument("--skip-class", action="append", default=[], metavar="CLASS")
    parser.add_argument("--record-coverage", type=Path, metavar="FOLDER")
    args = parser.parse_args(argv)
    if args.task and not TASK.fullmatch(args.task):
        parser.error("--task takes an absolute Gradle task path, such as :app:testDebugUnitTest")
    if any(not CLASS.fullmatch(name) for name in args.skip_class):
        parser.error("--skip-class takes a class name without wildcards")
    if args.skip_class and args.record_coverage:
        parser.error("--record-coverage takes no --skip-class")
    root = Path(project or Path.cwd()).resolve()
    try:
        config = json.loads((root / "queuekeeper.json").read_text())
    except (OSError, ValueError):
        config = {}
    android = settings.configured(config)
    if args.record_coverage:
        folder = args.record_coverage.resolve()
        folder.mkdir(parents=True, exist_ok=True)
        (folder / coverage.MANIFEST).unlink(missing_ok=True)
        return run(args, root, android, folder)
    logs = Path(os.environ.get(RESULTS_VARIABLE, root / ".build/queuekeeper")) / "gradle-tests"
    logs.mkdir(parents=True, exist_ok=True)
    return run(args, root, android, Path(tempfile.mkdtemp(prefix="run-", dir=logs)))
