import XCTest

/// Exercises the system controls that disappeared with a template saved with VoiceOver on (#55).
@MainActor
final class SettingsTests: XCTestCase {
    func testDisplayAndTextSizeSwitches() throws {
        continueAfterFailure = false
        let settings = XCUIApplication(bundleIdentifier: "com.apple.Preferences")
        settings.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        settings.launch()
        defer { settings.terminate() }
        let accessibility = settings.staticTexts["Accessibility"].firstMatch
        XCTAssertTrue(accessibility.waitForExistence(timeout: 30), settings.debugDescription)
        accessibility.tap()
        let display = settings.staticTexts["Display & Text Size"].firstMatch
        XCTAssertTrue(display.waitForExistence(timeout: 30), settings.debugDescription)
        display.tap()
        XCTAssertTrue(settings.navigationBars["Display & Text Size"].waitForExistence(timeout: 30))

        let tree = XCTAttachment(string: settings.debugDescription)
        tree.name = "Display and Text Size accessibility tree"
        tree.lifetime = .keepAlways
        add(tree)
        print("SETTINGS_TEMPLATE_PROBE switches=\(settings.switches.count)")
        for (identifier, label) in [("ENHANCE_TEXT_LEGIBILITY", "Bold Text"),
                                    ("TEXT_COLORS_DARKEN", "Increase Contrast")] {
            let control = settings.switches.matching(NSPredicate(
                format: "identifier == %@ OR label == %@", identifier, label)).firstMatch
            XCTAssertTrue(control.waitForExistence(timeout: 15), "Missing \(label): \(settings.debugDescription)")
            XCTAssertFalse(control.label.isEmpty, "\(label) must have an accessible label")
            XCTAssertTrue(control.isHittable, "\(label) must be visible and usable")
            let original = try XCTUnwrap(control.value as? String)
            XCTAssertTrue(["0", "1"].contains(original), "Unexpected switch value: \(original)")
            // Settings exposes an outer accessible row switch and its native control.
            let native = control.switches.firstMatch
            let target = native.exists ? native : control
            defer {
                if control.exists && control.value as? String != original {
                    target.tap()
                }
            }
            print("SETTINGS_TEMPLATE_PROBE identifier=\(identifier) label=\(control.label) value=\(original)")
            target.tap()
            let changed = XCTNSPredicateExpectation(predicate: NSPredicate(format: "value == %@", original == "0" ? "1" : "0"), object: control)
            XCTAssertEqual(XCTWaiter.wait(for: [changed], timeout: 15), .completed)
            target.tap()
            let restored = XCTNSPredicateExpectation(predicate: NSPredicate(format: "value == %@", original), object: control)
            XCTAssertEqual(XCTWaiter.wait(for: [restored], timeout: 15), .completed)
        }
    }
}
