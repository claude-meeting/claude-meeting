import XCTest
@testable import MeetingCopilotCore

final class NotesParserTests: XCTestCase {

    // MARK: fixtures, block by block

    func testParsesChineseFixtureInOrder() throws {
        let entries = NotesParser.parse(try Fixtures.text("notes-zh.md"))
        let expected: [NoteBlock] = [
            .title("每週同步會議"),
            .started("開始：2026-01-15 10:00"),
            .time("10:00"),
            .transcript(time: "10:00:03", speaker: "其他人 A", text: "大家好"),
            .transcript(time: "10:00:07", speaker: "我", text: "好"),
            .transcript(time: "10:00:15", speaker: "其他人 A", text: "今天先過一下上週的進度"),
            .info("🔎 偵測到通話（會議軟體）"),
            .item("📌 決策：下週開始改用新的排程"),
            .item("💡 **問題**\n- 這是答案的第一點\n## 這行是答案裡的標題"),
            .transcript(time: "10:01:02", speaker: "其他人 B", text: "我們需要在月底前完成第一版"),
            .transcript(time: "10:01:02", speaker: "其他人 B", text: "我們需要在月底前完成第一版"),
            .answer(heading: "💡 什麼是第一版", body: "- 第一版指的是最小可用版本\n\n- 包含基本功能即可"),
            .time("10:05"),
            .info("👤 其他人 B 改名為 其他人 C"),
            .answer(heading: "❓ 月底前能完成嗎", body: "目前進度大約七成，應該可以。"),
            .info("👤 新講者加入：其他人 D"),
            .summary("討論上週進度，確認月底前完成第一版。"),
            .info("🎞️ 畫面：投影片第 3 頁"),
            .transcript(time: "10:05:40", speaker: "我", text: "那就這樣，下週見"),
        ]
        XCTAssertEqual(entries.map(\.block), expected)
    }

    func testParsesEnglishFixtureInOrder() throws {
        let entries = NotesParser.parse(try Fixtures.text("notes-en.md"))
        let expected: [NoteBlock] = [
            .title("Weekly sync"),
            .started("Started: 2026-01-15 10:00"),
            .time("10:00"),
            .transcript(time: "10:00:03", speaker: "Other A", text: "Hello everyone"),
            .transcript(time: "10:00:07", speaker: "Me", text: "Hi"),
            .transcript(time: "10:00:15", speaker: "Other A", text: "Let us go over last week first"),
            .info("🔎 Call detected (meeting app)"),
            .item("📌 Decision: switch to the new schedule next week"),
            .item("💡 **Question**\n- First point of the answer\n## A heading inside the answer"),
            .transcript(time: "10:01:02", speaker: "Other B", text: "We need the first version before the end of the month"),
            .transcript(time: "10:01:02", speaker: "Other B", text: "We need the first version before the end of the month"),
            .answer(heading: "💡 What is the first version",
                    body: "- The first version is the minimum usable build\n\n- Basic features are enough"),
            .time("10:05"),
            .info("👤 Other B renamed to Other C"),
            .answer(heading: "❓ Can it be done by month end", body: "About seventy percent is done, so it should be."),
            .info("👤 New speaker: Other D"),
            .summary("Reviewed last week's progress and confirmed the first version by month end."),
            .info("🎞️ Screen: slide 3"),
            .transcript(time: "10:05:40", speaker: "Me", text: "That is all, see you next week"),
        ]
        XCTAssertEqual(entries.map(\.block), expected)
    }

    // MARK: indented continuation

    func testIndentedLinesStayWithTheItemAbove() throws {
        for name in ["notes-zh.md", "notes-en.md"] {
            let blocks = NotesParser.parse(try Fixtures.text(name)).map(\.block)
            let items = blocks.compactMap { b -> String? in if case .item(let s) = b { return s } else { return nil } }
            XCTAssertEqual(items.count, 2, name)
            let question = items[1]
            XCTAssertEqual(question.components(separatedBy: "\n").count, 3, name)
            XCTAssertTrue(question.components(separatedBy: "\n")[1].hasPrefix("- "), name)
            XCTAssertTrue(question.components(separatedBy: "\n")[2].hasPrefix("## "), name)
            // Neither indented line became its own block.
            XCTAssertEqual(blocks.filter { if case .time = $0 { return true } else { return false } }.count, 2, name)
        }
    }

    func testIndentedLineWithoutItemAboveIsOrdinaryText() {
        let blocks = NotesParser.parse("# T\n  - not a continuation\n").map(\.block)
        XCTAssertEqual(blocks, [.title("T"), .item("not a continuation")])
    }

    // MARK: streamed answers

    func testAnswerKeepsBulletsHeadingsAndBlankLinesUntilTimeHeader() {
        let text = """
        ### 💡 q
        - one
        ## not a time header
        - two

        - three
        ## 11:00
        """
        let blocks = NotesParser.parse(text).map(\.block)
        XCTAssertEqual(blocks, [
            .answer(heading: "💡 q", body: "- one\n## not a time header\n- two\n\n- three"),
            .time("11:00"),
        ])
    }

    func testAnswerEndsAtSpeakerLine() {
        let blocks = NotesParser.parse("### ❓ q\nbody\n👤 someone\n- after").map(\.block)
        XCTAssertEqual(blocks, [.answer(heading: "❓ q", body: "body"), .info("👤 someone"), .item("after")])
    }

    func testAnswerEndsAtVideoLine() {
        let blocks = NotesParser.parse("### ❓ q\nbody\n🎞️ frame\n").map(\.block)
        XCTAssertEqual(blocks, [.answer(heading: "❓ q", body: "body"), .info("🎞️ frame")])
    }

    func testAnswerEndsAtTranscriptLine() {
        let blocks = NotesParser.parse("### 💡 q\nbody\n10:00:00 我｜hi\n").map(\.block)
        XCTAssertEqual(blocks, [.answer(heading: "💡 q", body: "body"), .transcript(time: "10:00:00", speaker: "我", text: "hi")])
    }

    func testAnswerDoesNotEndAtItemSummaryOrSearchLine() {
        let text = "### 💡 q\n- bullet\n**摘要**：s\n🔎 looked up\n# heading\nplain\n"
        let blocks = NotesParser.parse(text).map(\.block)
        XCTAssertEqual(blocks, [.answer(heading: "💡 q", body: "- bullet\n**摘要**：s\n🔎 looked up\n# heading\nplain")])
    }

    func testSecondAnswerHeadingClosesTheFirst() {
        let blocks = NotesParser.parse("### a\nx\n### b\ny\n").map(\.block)
        XCTAssertEqual(blocks, [.answer(heading: "a", body: "x"), .answer(heading: "b", body: "y")])
    }

    func testUnterminatedAnswerIsClosedAtEndOfFile() {
        let blocks = NotesParser.parse("### a\nline one\nline two").map(\.block)
        XCTAssertEqual(blocks, [.answer(heading: "a", body: "line one\nline two")])
    }

    // MARK: repeats and identity

    func testRepeatedSentencesAreAllKept() throws {
        for name in ["notes-zh.md", "notes-en.md"] {
            let entries = NotesParser.parse(try Fixtures.text(name))
            let repeated = entries.filter {
                if case .transcript(let t, _, _) = $0.block { return t == "10:01:02" } else { return false }
            }
            XCTAssertEqual(repeated.count, 2, name)
            XCTAssertEqual(repeated[0].block, repeated[1].block, name)
            XCTAssertNotEqual(repeated[0].id, repeated[1].id, name)
        }
        let twice = NotesParser.parse("- same\n- same\n- same\n")
        XCTAssertEqual(twice.map(\.id), [0, 1, 2])
        XCTAssertEqual(twice.map(\.block), [.item("same"), .item("same"), .item("same")])
    }

    func testIdsAreFileLinesAndStableWhenALineIsAppended() throws {
        for name in ["notes-zh.md", "notes-en.md"] {
            let text = try Fixtures.text(name)
            let before = NotesParser.parse(text)
            XCTAssertEqual(Set(before.map(\.id)).count, before.count, name)             // unique
            XCTAssertEqual(before.map(\.id), before.map(\.id).sorted(), name)           // in file order
            XCTAssertEqual(before.first?.id, 0, name)                                    // the title's line
            let after = NotesParser.parse(text + "10:06:00 Me｜one more line\n")
            XCTAssertEqual(after.count, before.count + 1, name)
            XCTAssertEqual(Array(after.prefix(before.count)), before, name)
            XCTAssertEqual(after.last?.id, text.components(separatedBy: "\n").count - 1, name)   // its file line
            XCTAssertEqual(after.last?.block, .transcript(time: "10:06:00", speaker: "Me", text: "one more line"), name)
        }
    }

    func testALongMeetingsSubtitlesAllLandUnderTheirLines() {
        // 2000 lines; 1500 of them get a subtitle a few lines later (some before their line, as when an answer
        // held the line back). Every subtitle ends up right under its own line.
        func time(_ i: Int) -> String { String(format: "%02d:%02d:%02d", 10 + i / 3600, i / 60 % 60, i % 60) }
        var lines: [String] = []
        var pending: [(at: Int, text: String)] = []
        for i in 0..<2000 {
            let said = "line \(i) said in English"
            let sub = "\(time(i)) Other A｜↳ 第 \(i) 句 <!--#\(Bilingual.lineID(said))-->"
            if i % 4 == 3 {
                lines.append("\(time(i)) Other A｜\(said)")
                continue                                                // not translated
            }
            if i % 50 == 0 { lines.append(sub) }                       // written before its line
            lines.append("\(time(i)) Other A｜\(said)")
            if i % 50 != 0 { pending.append((i + 3, sub)) }
            while let p = pending.first, p.at <= i { lines.append(p.text); pending.removeFirst() }
        }
        lines += pending.map(\.text)
        let entries = NotesParser.parse(lines.joined(separator: "\n"))
        XCTAssertEqual(entries.count, 3500)
        XCTAssertEqual(Set(entries.map(\.id)).count, 3500)
        for (n, e) in entries.enumerated() {
            guard case .translation(let t, _, let text) = e.block else { continue }
            guard case .transcript(let t2, _, let said) = entries[n - 1].block else { return XCTFail("\(n): \(text)") }
            XCTAssertEqual(t, t2)
            XCTAssertEqual(said, "line \(text.split(separator: " ")[1]) said in English")
        }
    }

    func testASubtitleForAnEarlierLineLeavesTheOtherIdsAlone() {
        // SwiftUI keeps rows (and a selection, and the scroll position) by id: a subtitle placed above later rows
        // must not renumber them.
        let id = Bilingual.lineID("Can we ship it on Tuesday?")
        let text = "10:00:03 Other A｜Can we ship it on Tuesday?\n10:00:05 Me｜我看一下\n10:00:06 Other B｜OK\n"
        let before = NotesParser.parse(text)
        let after = NotesParser.parse(text + "10:00:03 Other A｜↳ 我們可以週二出貨嗎？ <!--#\(id)-->\n")
        XCTAssertEqual(after.map(\.block)[1], .translation(time: "10:00:03", speaker: "Other A", text: "我們可以週二出貨嗎？"))
        XCTAssertEqual(after.filter { if case .translation = $0.block { return false } else { return true } }, before)
        XCTAssertEqual(after[1].id, 3)                                                   // its own file line
    }

    // MARK: small cases

    func testSummaryVariants() {
        XCTAssertEqual(NotesParser.parse("**摘要**：甲").map(\.block), [.summary("甲")])
        XCTAssertEqual(NotesParser.parse("摘要：乙").map(\.block), [.summary("乙")])
        XCTAssertEqual(NotesParser.parse("**Summary**: s").map(\.block), [.summary("s")])
    }

    func testBlankLinesAndWhitespaceAreIgnored() {
        XCTAssertEqual(NotesParser.parse("\n\n   \n").map(\.block), [])
        XCTAssertEqual(NotesParser.parse(" # padded \n").map(\.block), [.title("padded")])
    }

    func testTranscriptNeedsFullWidthBar() {
        XCTAssertEqual(NotesParser.parse("10:00:00 A|x").map(\.block), [.text("10:00:00 A|x")])
        XCTAssertEqual(NotesParser.parse("10:00:00 A｜").map(\.block), [.transcript(time: "10:00:00", speaker: "A", text: "")])
    }

    func testHighlightFlag() {
        XCTAssertFalse(NoteBlock.transcript(time: "", speaker: "", text: "").isHighlight)
        XCTAssertFalse(NoteBlock.text("").isHighlight)
        XCTAssertFalse(NoteBlock.started("").isHighlight)
        for b: NoteBlock in [.title(""), .time(""), .answer(heading: "", body: ""), .item(""), .summary(""), .info("")] {
            XCTAssertTrue(b.isHighlight, "\(b)")
        }
    }

    // MARK: two languages ([bilingual])

    func testASubtitleGoesUnderItsLineWhateverCameInBetween() {
        let notes = """
        10:00:03 其他人 A｜Can we ship it on Tuesday?
        10:00:05 我｜我看一下
        10:00:06 其他人 A｜The tests are green.
        10:00:03 其他人 A｜↳ 我們可以週二出貨嗎？
        10:00:06 其他人 A｜↳ 測試都通過了。
        """
        XCTAssertEqual(NotesParser.parse(notes).map(\.block), [
            .transcript(time: "10:00:03", speaker: "其他人 A", text: "Can we ship it on Tuesday?"),
            .translation(time: "10:00:03", speaker: "其他人 A", text: "我們可以週二出貨嗎？"),
            .transcript(time: "10:00:05", speaker: "我", text: "我看一下"),
            .transcript(time: "10:00:06", speaker: "其他人 A", text: "The tests are green."),
            .translation(time: "10:00:06", speaker: "其他人 A", text: "測試都通過了。"),
        ])
    }

    func testASubtitleWrittenBeforeItsLineWaitsForIt() {
        // The line was held back while an answer streamed; its subtitle was written first.
        let notes = "10:00:03 Other A｜↳ 先到的翻譯\n10:00:02 Me｜ok then\n10:00:03 Other A｜It came late"
        XCTAssertEqual(NotesParser.parse(notes).map(\.block), [
            .transcript(time: "10:00:02", speaker: "Me", text: "ok then"),
            .transcript(time: "10:00:03", speaker: "Other A", text: "It came late"),
            .translation(time: "10:00:03", speaker: "Other A", text: "先到的翻譯"),
        ])
        XCTAssertFalse(NoteBlock.translation(time: "", speaker: "", text: "").isHighlight)
    }

    func testItemsExplanationsAndTheSummaryInTwoLanguages() {
        let notes = """
        ## 10:05

        **摘要**：確認週二上線。
        ↳ Confirmed the Tuesday launch.
        - 📌 決策：週二上線
          ↳ Launch on Tuesday
        - 💡 **SLA**
          服務水準協議。
          ↳ Service level agreement.
        """
        let blocks = NotesParser.parse(notes).map(\.block)
        XCTAssertEqual(blocks, [
            .time("10:05"),
            .summary("確認週二上線。\n↳ Confirmed the Tuesday launch."),
            .item("📌 決策：週二上線\n↳ Launch on Tuesday"),
            .item("💡 **SLA**\n服務水準協議。\n↳ Service level agreement."),
        ])
        XCTAssertEqual(Bilingual.split("📌 決策：週二上線\n↳ Launch on Tuesday").main, "📌 決策：週二上線")
        XCTAssertEqual(Bilingual.split("📌 決策：週二上線\n↳ Launch on Tuesday").second, "Launch on Tuesday")
        XCTAssertEqual(Bilingual.split("💡 **SLA**\n服務水準協議。\n↳ Service level agreement.").main, "💡 **SLA**\n服務水準協議。")
        XCTAssertNil(Bilingual.split("📌 決策：週二上線").second)
        // A check's note added under the second-language line stays with the text: folding translations keeps it.
        let checked = Bilingual.split("💡 **SLA**\n服務水準協議。\n↳ Service level agreement.\n🔎 查證補充：合約寫的是 99.95%")
        XCTAssertEqual(checked.second, "Service level agreement.")
        XCTAssertEqual(checked.main, "💡 **SLA**\n服務水準協議。\n🔎 查證補充：合約寫的是 99.95%")
    }

    func testAnAnswerToReadOutAndItsGloss() {
        let blocks = NotesParser.parse("### 💡 週二能上線嗎 ⇄\nYes, we can ship on Tuesday.\nThe tests are green.\n> 可以，週二能上線。\n> 測試都通過了。\n")
            .map(\.block)
        guard case .answer(let heading, let body)? = blocks.first else { return XCTFail("\(blocks)") }
        XCTAssertEqual(Bilingual.heading(heading).text, "💡 週二能上線嗎")
        XCTAssertTrue(Bilingual.heading(heading).twoLanguages)
        let parts = Bilingual.gloss(body)
        XCTAssertEqual(parts.readOut, "Yes, we can ship on Tuesday.\nThe tests are green.")
        XCTAssertEqual(parts.gloss, "可以，週二能上線。\n測試都通過了。")
        XCTAssertNil(parts.note)
        XCTAssertNil(Bilingual.gloss("Yes.\n> 可以。\nAnd one more thing.").gloss)     // not at the end
        // Spanish read out, French gloss: Latin under Latin is split by the mark, not by the writing.
        XCTAssertEqual(Bilingual.gloss("Sí, podemos lanzarlo el martes.\n> Oui, on peut le livrer mardi.").gloss,
                       "Oui, on peut le livrer mardi.")
        // A one-language answer has no mark: a line it quotes stays where it is.
        XCTAssertFalse(Bilingual.heading("💡 回應時間要多少").twoLanguages)
        XCTAssertEqual(Bilingual.heading("💡 回應時間要多少").text, "💡 回應時間要多少")
    }

    func testTheLanguageSettingsAreReadAsTheEngineReadsThem() {
        XCTAssertEqual(Bilingual.meetingLanguage(" EN "), "en")
        XCTAssertEqual(Bilingual.meetingLanguage("Mixed"), "mixed")
        XCTAssertEqual(Bilingual.meetingLanguage("klingon"), "auto")
        XCTAssertEqual(Bilingual.meetingLanguage(""), "auto")
        let offered = ["en", "zh-TW", "zh-CN"]
        XCTAssertEqual(Bilingual.secondLanguage("zh-tw", offered: offered), "zh-TW")
        XCTAssertEqual(Bilingual.secondLanguage(" zh_CN ", offered: offered), "zh-CN")
        XCTAssertEqual(Bilingual.secondLanguage("AUTO", offered: offered), "auto")
        XCTAssertEqual(Bilingual.secondLanguage("", offered: offered), "auto")
        XCTAssertEqual(Bilingual.secondLanguage("pt-BR", offered: offered), "auto")      // Chinese and English only
        XCTAssertEqual(Bilingual.secondLanguage("ja", offered: offered), "auto")
        // The user's own language is not offered (the engine takes it as auto), and reads as auto.
        XCTAssertEqual(Bilingual.secondLanguages(forFamily: "zh"), ["en", "zh-CN"])
        XCTAssertEqual(Bilingual.secondLanguages(forFamily: "zh-hans"), ["en", "zh-TW"])
        XCTAssertEqual(Bilingual.secondLanguages(forFamily: "en"), ["zh-TW", "zh-CN"])
        XCTAssertEqual(Bilingual.secondLanguage("zh-TW", offered: Bilingual.secondLanguages(forFamily: "zh")), "auto")
    }

    func testTheChecksNoteUnderAnAnswerKeepsItsGloss() {
        // No transcript line came in between, so the web check's note was written into the answer.
        let notes = "### 💡 SLA 是多少 ⇄\nIt is 99.9 percent.\n> 是 99.9%。\n  🔎 查證補充（SLA 是多少）：合約寫的是 99.95%\n"
        guard case .answer(_, let body)? = NotesParser.parse(notes).map(\.block).first else { return XCTFail() }
        let parts = Bilingual.gloss(body)
        XCTAssertEqual(parts.readOut, "It is 99.9 percent.")
        XCTAssertEqual(parts.gloss, "是 99.9%。")
        XCTAssertEqual(parts.note, "🔎 查證補充（SLA 是多少）：合約寫的是 99.95%")
        // A check that wrote several lines, and a gloss written ">text" with a bare ">" between its lines.
        let more = Bilingual.gloss("It is 99.9 percent.\n>是 99.9%。\n>\n> 每月計。\n  🔎 查證補充（SLA）：合約寫的是 99.95%\n另見附錄 B。\n")
        XCTAssertEqual(more.readOut, "It is 99.9 percent.")
        XCTAssertEqual(more.gloss, "是 99.9%。\n每月計。")
        XCTAssertEqual(more.note, "🔎 查證補充（SLA）：合約寫的是 99.95%\n另見附錄 B。")
    }

    func testASubtitleGoesUnderTheLineItWasWrittenFor() {
        // One speaker, one second, three lines; only two were translated (the middle one is already Chinese).
        // The engine's id names the line: the lines in between never take a subtitle meant for another.
        let can = Bilingual.lineID("Can we"), ship = Bilingual.lineID("ship it Tuesday")
        let notes = """
        10:00:03 Other A｜Can we
        10:00:03 Other A｜對
        10:00:03 Other A｜ship it Tuesday
        10:00:03 Other A｜↳ 週二出貨嗎 <!--#\(ship)-->
        10:00:04 Other A｜↳ 晚到的行的翻譯 <!--#\(Bilingual.lineID("late line"))-->
        10:00:03 Other A｜↳ [#\(can)] 我們可以
        10:00:04 Other A｜earlier line
        10:00:04 Other A｜late line
        """
        XCTAssertEqual(NotesParser.parse(notes).map(\.block), [
            .transcript(time: "10:00:03", speaker: "Other A", text: "Can we"),
            .translation(time: "10:00:03", speaker: "Other A", text: "我們可以"),
            .transcript(time: "10:00:03", speaker: "Other A", text: "對"),
            .transcript(time: "10:00:03", speaker: "Other A", text: "ship it Tuesday"),
            .translation(time: "10:00:03", speaker: "Other A", text: "週二出貨嗎"),
            .transcript(time: "10:00:04", speaker: "Other A", text: "earlier line"),
            .transcript(time: "10:00:04", speaker: "Other A", text: "late line"),
            .translation(time: "10:00:04", speaker: "Other A", text: "晚到的行的翻譯"),
        ])
        // The same id as the engine's realtime.line_id (FNV-1a 32 of the trimmed text).
        XCTAssertEqual(Bilingual.lineID(""), "811c9dc5")
        XCTAssertEqual(Bilingual.lineID(" a "), "e40c292c")
        XCTAssertEqual(Bilingual.lineID("\u{3000}a\t\u{00A0}"), "e40c292c")       // as realtime.LINE_SPACE
        XCTAssertEqual(Bilingual.lineID("\u{1C}a"), "68a8bd8e")                  // the same in test_realtime
        XCTAssertEqual(Bilingual.lineID("\u{2000}\u{2009}\u{200A}\u{202F}\u{205F}\u{1680}a\u{3000}\u{00A0}\u{2028}"),
                       "e40c292c")                                               // every Unicode space, as there
        // A line ending in such a space: the whole-line trim and the id agree with the engine's.
        let said = "Can we ship it\u{2009}"
        let spaced = "10:00:03 Other A｜\(said)\n10:00:03 Other A｜↳ 可以出貨嗎 <!--#\(Bilingual.lineID(said))-->"
        XCTAssertEqual(NotesParser.parse(spaced).map(\.block)[1],
                       .translation(time: "10:00:03", speaker: "Other A", text: "可以出貨嗎"))
    }

    func testASubtitleWhoseIdNoLineHasGoesUnderTheLatestLineOfItsTimeAndSpeaker() {
        // The line's text was written otherwise than the engine hashed it: the subtitle is never lost.
        let notes = "10:00:03 Other A｜Can we ship it\n10:00:03 Other A｜↳ 我們可以出貨嗎 <!--#00000000-->\n" +
            "10:00:09 Other B｜↳ 沒有這一行 <!--#11111111-->\n10:00:04 Me｜ok"
        XCTAssertEqual(NotesParser.parse(notes).map(\.block), [
            .transcript(time: "10:00:03", speaker: "Other A", text: "Can we ship it"),
            .translation(time: "10:00:03", speaker: "Other A", text: "我們可以出貨嗎"),
            .transcript(time: "10:00:04", speaker: "Me", text: "ok"),
            .translation(time: "10:00:09", speaker: "Other B", text: "沒有這一行"),     // no line at all: at the end
        ])
    }

    func testSimplifiedNotesAreReadToo() {
        // The engine's Simplified notes: their "started" line and the labels of what concerns the user.
        let blocks = NotesParser.parse("# Chrome 通话 1010（即时笔记）\n\n开始：10:10\n\n- ✅ 我的待办：寄规格\n").map(\.block)
        XCTAssertEqual(blocks.first { if case .started = $0 { return true } else { return false } }, .started("开始：10:10"))
        for item in ["✅ 我的待办：寄规格", "❓ 问我：进度呢", "🙋 点名：Alex", "✅ 我的待辦：寄規格", "❓ Asked me: status?"] {
            XCTAssertTrue(NotesParser.isMine(item), item)
        }
        XCTAssertFalse(NotesParser.isMine("📌 决策：下周上线"))
        XCTAssertFalse(NotesParser.isMine("✅ 待办：别人的事"))
    }
}
