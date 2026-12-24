// A reporter for Node's own test runner (`node --test`) that writes what it ran as a lane-result record
// (lane_record.py; the developer guide's "The lane-result record"). It prints nothing: use it beside one that does.
// `qk run` gives a lane's command this file's URL in QUEUEKEEPER_NODE_REPORTER (parallel.results_environment).
import { mkdirSync, renameSync, writeFileSync } from 'node:fs';
import { join, relative } from 'node:path';

const { QUEUEKEEPER_RESULTS_DIR: results, QUEUEKEEPER_RUN_TOKEN: run } = process.env;
// A part of its own, so that a lane that runs `node --test` more than once counts every run.
const part = `node --test, process ${process.pid}`;
const folder = join(results ?? '', 'lane-results'), file = join(folder, `node-test-${process.pid}.json`);

function write(fields) {
  if (!results) return;
  mkdirSync(folder, { recursive: true });
  // Whole or absent: a reader never finds half a record.
  writeFileSync(`${file}.tmp`, JSON.stringify({
    schema: 'queuekeeper.lane-result', schemaVersion: 1, producer: 'node-test', part, run: run || null,
    wholeLane: true, counts: null, ...fields }, null, 1) + '\n');
  renameSync(`${file}.tmp`, file);
}

export default async function* report(events) {
  // A run that is stopped leaves this one, which does not pass.
  write({ complete: false, incompleteBecause: 'node --test did not finish' });
  const failures = [], names = [];
  let whole;
  for await (const { type, data } of events) {
    // Tests start in the order they are written, each after the suite or test that holds it.
    if (type === 'test:start') names.splice(data.nesting, Infinity, data.name);
    // Node counts no suite, and a failed todo test as todo.
    if (type === 'test:fail' && data.details.type !== 'suite' && data.todo === undefined) {
      failures.push({ name: [...names.slice(0, data.nesting), data.name].join(' > '),
        ...data.file && { location: `${relative(process.cwd(), data.file)}:${data.line}` } });
    }
    // Each test file has a summary too, which names the file.
    if (type === 'test:summary' && data.file === undefined) whole = data.counts;
  }
  if (!whole) return write({ complete: false, incompleteBecause: 'node --test gave no summary of the whole run' });
  const { passed, failed, cancelled, skipped, todo } = whole;
  write({ complete: true, failures,
    counts: { passed, failed: failed + cancelled, skipped: skipped + todo, unmeasured: 0 } });
}
