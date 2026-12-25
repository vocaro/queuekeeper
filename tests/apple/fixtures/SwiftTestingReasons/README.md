# Skip and cancellation reasons of several lines

What `swift test --disable-xctest --no-parallel --event-stream-output-path events.jsonl --event-stream-version 0`
(Swift 6.4.4, testing library 2503) wrote on 2026-12-24 for a package whose tests were these, for
`queuekeeper.lane_results` and `queuekeeper_apple.xctest_shards` (vocaro/queuekeeper#674):

```swift
@Suite struct Canceled {
    @Test func cancels() throws { try Test.cancel("Unmeasured: the host was busy\nload 40") }
    @Test func passes() { #expect(doubled(1) == 2) }
}
@Suite struct Skipped {
    @Test(.enabled(if: doubled(1) == 3, "planned\nsecond line")) func skips() {}
    @Test(.disabled("says \"no\"\nand \"again\"\n\n✔ Test other() passed after 0.001 seconds.")) func quotes() {}
    @Test("a \"shown\" name", .disabled("Unmeasured: skipped by a trait\nsecond line")) func named() {}
    @Test func passes() { #expect(doubled(2) == 4) }
}
@Suite struct Cases {
    @Test(arguments: [1, 2]) func cases(n: Int) throws {
        if n == 2 { try Test.cancel("Unmeasured: one case\nsecond line") }
        #expect(doubled(n) == n * 2)
    }
    @Test func passes() { #expect(doubled(3) == 6) }
}
```

- `console.log`: Swift Testing's lines, from `Test run started` on. Each reason is printed as written, quotation
  marks and line breaks among it, and nothing marks its end. `--verbose` prints reasons alike.
- `events.jsonl`: the event stream. The package's path is replaced by `/Users/someone/Reasons`, and its module's
  name by `Reasons`.

Replace them only with output recorded the same way.
