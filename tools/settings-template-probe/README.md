# Settings template probe

This headless XCUITest checks the system Settings controls that disappeared on
members copied from a template saved with VoiceOver on
([issue #55](https://github.com/vocaro/queuekeeper/issues/55)). It opens
Accessibility > Display & Text Size, checks that Bold Text and Increase Contrast
have visible, labeled switches, changes each value and restores it. The result
bundle retains the accessibility tree.

Run through admission, from a Queuekeeper checkout with Xcode and XcodeGen:

```sh
python3 scripts/qk admit -- python3 tools/settings-template-probe/run.py
```

For qualification of the originally affected consumer pool on another Mac:

```sh
python3 scripts/qk remote admit -- python3 tools/settings-template-probe/run.py --pool ExampleApp
```

The defaults are iPad Pro 11-inch (M5), iOS 27.0, three fresh takes. Override
`--device`, `--runtime` or `--repeat` as needed. `qk apple simulator-tests --template`
requires every repeat to use a warmed template: an erase fallback is unmeasured.
The runner reserves and releases each simulator through the pool. It does not
open a Simulator window or enable VoiceOver.

Generated projects and builds stay under `.build/`. Results go to
`QUEUEKEEPER_RESULTS_DIR`, or `.build/settings-template-probe` outside a lane,
in a separate folder for each invocation.
`qualification.json` records the host, toolkit revision, options, exit status,
and pool inventories before and after, including the template's speech warm-up,
saved VoiceOver setting and each member's reset origin. With `remote admit`,
copy the reported results folder back from the receiving Mac before reusing its
checkout. Keep the dispatch log too: it names the
Mac, Xcode, runtime, reset path and each repeat's outcome.

This qualifies Queuekeeper's template-copy path and system Settings. A consumer
that opts into `--erase` still needs its own rendering tests run on copies before
removing that workaround; this probe does not test the consumer's rendered output.
