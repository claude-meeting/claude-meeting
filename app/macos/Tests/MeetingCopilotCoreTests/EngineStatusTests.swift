import XCTest
@testable import MeetingCopilotCore

final class EngineStatusTests: XCTestCase {
    private func decode(_ json: String) throws -> EngineStatus {
        try JSONDecoder().decode(EngineStatus.self, from: Data(json.utf8))
    }

    func testEmptyObjectGivesDefaults() throws {
        let s = try decode("{}")
        XCTAssertEqual(s, EngineStatus())
        XCTAssertFalse(s.recording)
        XCTAssertEqual(s.title, "")
        XCTAssertEqual(s.started_at, 0)
        XCTAssertFalse(s.auto)
        XCTAssertFalse(s.manual)
        XCTAssertFalse(s.paused)
        XCTAssertFalse(s.processing)
        XCTAssertEqual(s.notes, "")
        XCTAssertEqual(s.meetings_dir, "")
        XCTAssertEqual(s.language, "")
        XCTAssertTrue(s.open_viewer, "open_viewer defaults to true")
        XCTAssertEqual(s.asr_missing, "")
        XCTAssertEqual(s.problems, [])
        XCTAssertEqual(s.updated, 0)
    }

    func testAllFieldsDecode() throws {
        let s = try decode("""
        {"recording": true, "title": "Sync", "started_at": 1700000000.25, "auto": true, "manual": true,
         "paused": true, "processing": true, "notes": "/tmp/n.md", "meetings_dir": "/tmp/m", "language": "zh",
         "open_viewer": false, "asr_missing": "org/model", "problems": ["a", "b"], "updated": 1700000001.5}
        """)
        XCTAssertEqual(s.asr_missing, "org/model")
        XCTAssertTrue(s.recording)
        XCTAssertEqual(s.title, "Sync")
        XCTAssertEqual(s.started_at, 1700000000.25)
        XCTAssertTrue(s.auto && s.manual && s.paused && s.processing)
        XCTAssertEqual(s.notes, "/tmp/n.md")
        XCTAssertEqual(s.meetings_dir, "/tmp/m")
        XCTAssertEqual(s.language, "zh")
        XCTAssertFalse(s.open_viewer)
        XCTAssertEqual(s.problems, ["a", "b"])
        XCTAssertEqual(s.updated, 1700000001.5)
    }

    func testMissingFieldsKeepDefaultsNextToPresentOnes() throws {
        let s = try decode(#"{"recording": true, "language": "en"}"#)
        XCTAssertTrue(s.recording)
        XCTAssertEqual(s.language, "en")
        XCTAssertTrue(s.open_viewer)
        XCTAssertEqual(s.updated, 0)
        XCTAssertEqual(s.problems, [])
    }

    func testWrongTypesFallBackToDefaults() throws {
        let s = try decode("""
        {"recording": "yes", "title": 5, "started_at": "soon", "open_viewer": "no", "problems": "none",
         "updated": "now", "notes": ["x"], "paused": 1}
        """)
        XCTAssertEqual(s, EngineStatus())
        XCTAssertTrue(s.open_viewer)
    }

    func testNullValuesFallBackToDefaults() throws {
        let s = try decode(#"{"recording": null, "open_viewer": null, "updated": null, "problems": null}"#)
        XCTAssertEqual(s, EngineStatus())
    }

    func testExtraFieldsAreIgnored() throws {
        let s = try decode(#"{"future_field": {"a": 1}, "another": [1, 2], "recording": true}"#)
        XCTAssertTrue(s.recording)
        XCTAssertEqual(s.title, "")
    }

    func testUpdatedIsDoubleAndAcceptsIntegerJSON() throws {
        let fractional = try decode(#"{"updated": 1700000000.75}"#)
        XCTAssertEqual(fractional.updated, 1700000000.75)
        let whole = try decode(#"{"updated": 1700000000}"#)
        XCTAssertEqual(whole.updated, 1700000000.0)
        XCTAssertTrue(type(of: whole.updated) == Double.self)
    }

    func testEqualityDistinguishesChangedFields() throws {
        let a = try decode(#"{"recording": true}"#)
        let b = try decode(#"{"recording": true}"#)
        let c = try decode(#"{"recording": false}"#)
        XCTAssertEqual(a, b)
        XCTAssertNotEqual(a, c)
    }

    func testTheRecordingModeDecodes() throws {
        // claude-meeting/claude-meeting#6: "call" or "room" while recording, empty otherwise (and from older engines).
        XCTAssertEqual(try decode(#"{"recording": true, "mode": "room"}"#).mode, "room")
        XCTAssertEqual(try decode(#"{"recording": true}"#).mode, "")
        XCTAssertEqual(try decode(#"{"mode": 3}"#).mode, "")
    }

    func testTheRecordingBar() throws {
        // 2026-11-25: the user could not tell which mode it was in; the notes window now shows it.
        let room = RecordingBar.of(try decode(#"{"recording": true, "mode": "room", "started_at": 100}"#))
        XCTAssertEqual(room, RecordingBar(state: "recording", mode: "mode_short_room", switchTo: "mode_switch_call",
                                          action: "stop", switchMode: "call"))
        let call = RecordingBar.of(try decode(#"{"recording": true, "mode": "call"}"#))
        XCTAssertEqual(call.mode, "mode_short_call")
        XCTAssertEqual(call.switchMode, "room")
        let idle = RecordingBar.of(try decode(#"{"recording": false, "mode": ""}"#))
        XCTAssertEqual(idle, RecordingBar(state: "not_recording", mode: nil, switchTo: nil, action: "start", switchMode: nil))
        XCTAssertEqual(RecordingBar.elapsed(since: 100, now: 3_823), "1:02:03")
        XCTAssertEqual(RecordingBar.elapsed(since: 0, now: 50), "")
    }

    func testDoNotDisturbFieldsDecode() throws {
        // G-08: whether notifications are off now, why, the mode and the manual switch (app/lib/dnd.py status()).
        let s = try decode("""
        {"dnd": true, "dnd_why": "sharing", "dnd_mode": "auto", "dnd_manual": false,
         "dnd_detail": "Google Chrome: meet.google.com is sharing your screen."}
        """)
        XCTAssertTrue(s.dnd)
        XCTAssertEqual(s.dnd_why, "sharing")
        XCTAssertEqual(s.dnd_mode, "auto")
        XCTAssertFalse(s.dnd_manual)
        XCTAssertEqual(s.dnd_detail, "Google Chrome: meet.google.com is sharing your screen.")
        let old = try decode("{}")                                   // an engine from before G-08
        XCTAssertFalse(old.dnd)
        XCTAssertEqual(old.dnd_mode, "auto")
        XCTAssertNotEqual(try decode(#"{"dnd_manual": true}"#), old)
    }

    func testTheDoNotDisturbBar() throws {
        // Auto: a sign while a situation turned the notifications off, no switch.
        XCTAssertEqual(DoNotDisturb.bar(try decode(#"{"dnd": true, "dnd_why": "room", "dnd_mode": "auto"}"#)),
                       DoNotDisturb.Bar(label: "dnd_active", reason: "dnd_why_room", switchTitle: nil, command: nil))
        XCTAssertEqual(DoNotDisturb.bar(try decode(#"{"dnd": false, "dnd_mode": "auto"}"#)),
                       DoNotDisturb.Bar(label: nil, reason: nil, switchTitle: nil, command: nil))
        // Manual: the one-click switch, both ways.
        XCTAssertEqual(DoNotDisturb.bar(try decode(#"{"dnd_mode": "manual"}"#)),
                       DoNotDisturb.Bar(label: nil, reason: nil, switchTitle: "dnd_turn_on", command: "dnd_on"))
        XCTAssertEqual(DoNotDisturb.bar(try decode(#"{"dnd": true, "dnd_why": "manual", "dnd_mode": "manual", "dnd_manual": true}"#)),
                       DoNotDisturb.Bar(label: "dnd_active", reason: "dnd_why_manual", switchTitle: "dnd_turn_off",
                                        command: "dnd_off"))
    }

    func testEveryDoNotDisturbChoiceHasAText() {
        // Settings lists every situation and every category; each needs its words in every language.
        XCTAssertEqual(DoNotDisturb.situations, ["sharing", "room", "presenting"])
        XCTAssertEqual(DoNotDisturb.categories.count, 12)
        for lang in ["zh", "zh-hans", "en"] {
            L.language = lang
            for key in DoNotDisturb.situations.map({ "s_dnd_when_" + $0 }) + DoNotDisturb.categories.map(DoNotDisturb.label)
                + ["dnd_why_manual", "dnd_why_sharing", "dnd_why_presenting", "dnd_why_room", "dnd_active",
                   "dnd_turn_on", "dnd_turn_off", "dnd_short"] {
                XCTAssertNotEqual(L.t(key), key, "\(lang): \(key)")
            }
        }
        L.language = "en"
    }

    func testTheDetectionNoteNamesLiveTranscription() {
        // The capture that tells sharing runs with the live transcript: Settings must say so, as the docs do.
        for lang in ["zh", "zh-hans", "en"] {
            L.language = lang
            XCTAssertTrue(L.t("s_dnd_detect_note").contains("[asr] live"), lang)
        }
        L.language = "en"
    }

    func testNonObjectFails() {
        XCTAssertThrowsError(try decode("[]"))
        XCTAssertThrowsError(try decode("not json"))
    }
}
