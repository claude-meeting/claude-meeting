import Foundation

/// One piece of the live notes file, as the background program writes it.
public enum NoteBlock: Identifiable, Equatable {
    case title(String)
    case started(String)
    case time(String)                                  // ## 19:42
    case transcript(time: String, speaker: String, text: String)
    /// A line's live subtitle ("HH:MM:SS who｜↳ text", written a few seconds after the line): placed right under it.
    case translation(time: String, speaker: String, text: String)
    case answer(heading: String, body: String)        // ### 💡 / ❓ question, then the streamed answer
    case item(String)                                  // - 📌 決策：… (then "↳ " and the same in the second language)
    case summary(String)
    case info(String)                                  // 👤 / 🎞️ / 🔎 lines
    case text(String)

    public var id: String {
        switch self {
        case .title(let s), .started(let s), .time(let s), .item(let s), .summary(let s), .info(let s), .text(let s):
            return s
        case .transcript(let t, let sp, let x): return t + sp + x
        case .translation(let t, let sp, let x): return "translation:" + t + sp + x
        case .answer(let h, _): return "answer:" + h
        }
    }

    public var isHighlight: Bool {
        switch self {
        case .transcript, .translation, .text, .started: return false
        default: return true
        }
    }
}

/// The two languages of a block ([bilingual] in the engine's config).
public enum Bilingual {
    /// What the engine puts before a translation or the second language.
    public static let mark = "↳"

    /// An item's, explanation's or summary's text and, after a "↳" line, the same in the second language (nil
    /// without one). The second language ends at a "🔎" line (a check's note added under it), which stays with the
    /// text, so folding the translations away never hides it.
    public static func split(_ s: String) -> (main: String, second: String?) {
        guard let r = s.range(of: "\n\(mark) ") else { return (s, nil) }
        var main = String(s[..<r.lowerBound])
        var rest = String(s[r.upperBound...])
        if let note = rest.range(of: "\n🔎") {
            main += "\n" + rest[note.lowerBound...].trimmingCharacters(in: .whitespacesAndNewlines)
            rest = String(rest[..<note.lowerBound])
        }
        return (main, rest.trimmingCharacters(in: .whitespacesAndNewlines))
    }

    /// Trimmed off a line before its id: every Unicode space and line break (realtime.trim_line trims the same).
    static let lineSpace = CharacterSet.whitespacesAndNewlines

    /// Ends the heading of an answer the engine asked for in two languages (i18n.GLOSS_MARK).
    public static let glossMark = "⇄"

    /// An answer's heading without the two-languages mark, and whether it had it.
    public static func heading(_ h: String) -> (text: String, twoLanguages: Bool) {
        let suffix = " " + glossMark
        return h.hasSuffix(suffix) ? (String(h.dropLast(suffix.count)), true) : (h, false)
    }

    /// The body of an answer whose heading has the two-languages mark: the answer to read out, then its gloss in
    /// the user's language (the ">" lines at its end, "> text", ">text" or a bare ">"), then the check's note when
    /// one was added under it (from its "🔎" line to the end: the check may write several lines). Without a gloss:
    /// the body as it is.
    public static func gloss(_ body: String) -> (readOut: String, gloss: String?, note: String?) {
        var lines = body.components(separatedBy: "\n")
        func trimmed(_ s: String) -> String { s.trimmingCharacters(in: .whitespaces) }
        var note: [String] = []
        if let i = lines.lastIndex(where: { trimmed($0).hasPrefix("🔎") }) {
            note = lines[i...].map(trimmed).filter { !$0.isEmpty }
            lines.removeSubrange(i...)
        }
        while let l = lines.last.map(trimmed), l.isEmpty { lines.removeLast() }
        var gloss: [String] = []
        var found = false
        while let l = lines.last.map(trimmed), l.hasPrefix(">") || (found && l.isEmpty) {
            let text = l.hasPrefix(">") ? trimmed(String(l.dropFirst())) : ""
            if !text.isEmpty { gloss.insert(text, at: 0) }
            found = found || l.hasPrefix(">")
            lines.removeLast()
        }
        let main = lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !main.isEmpty, !gloss.isEmpty else { return (body, nil, nil) }
        return (main, gloss.joined(separator: "\n"), note.isEmpty ? nil : note.joined(separator: "\n"))
    }

    /// The id the engine puts in a subtitle for the line it translates ("↳ text <!--#1a2b3c4d-->"; realtime.line_id):
    /// FNV-1a over the line's text, trimmed of `lineSpace` (as realtime.trim_line), in UTF-8.
    public static func lineID(_ text: String) -> String {
        var h: UInt32 = 0x811c9dc5
        for b in text.trimmingCharacters(in: lineSpace).utf8 {
            h ^= UInt32(b)
            h = h &* 0x01000193
        }
        return String(format: "%08x", h)
    }

    /// "text <!--#1a2b3c4d-->": the id in an HTML comment, which Markdown viewers hide.
    static let subtitle = #/^(.*?)\s*<!--#([0-9a-f]{8})-->$/#
    static let subtitleBefore = #/^\[#([0-9a-f]{8})\] (.*)$/#

    /// [asr] language as the engine reads it (config.meeting_language): "auto", "zh", "en" or "mixed", any case.
    public static func meetingLanguage(_ raw: String) -> String {
        let value = raw.trimmingCharacters(in: .whitespaces).lowercased()
        return ["auto", "zh", "en", "mixed"].contains(value) ? value : "auto"
    }

    /// The second languages Settings offers a user of this language family ("zh", "zh-hans", "en"): Chinese and
    /// English, without the user's own (which the engine takes as auto).
    public static func secondLanguages(forFamily family: String) -> [String] {
        let own = family == "zh" ? "zh-TW" : family == "zh-hans" ? "zh-CN" : "en"
        return ["en", "zh-TW", "zh-CN"].filter { $0 != own }
    }

    /// [bilingual] second_language for the Settings picker, as the engine reads it (config.bilingual): an offered code
    /// whatever its case ("zh-tw" is "zh-TW"), anything else "auto".
    public static func secondLanguage(_ raw: String, offered: [String]) -> String {
        let value = raw.trimmingCharacters(in: .whitespaces).lowercased().replacingOccurrences(of: "_", with: "-")
        return offered.first { $0.lowercased() == value } ?? "auto"
    }
}

public enum NotesParser {
    /// An item that concerns the user (mentioned, my to-do, asked me), in any language the engine writes.
    public static func isMine(_ item: String) -> Bool {
        item.contains("★") || NotesMarks.mine.contains { item.contains($0) }
    }

    static let transcriptLine = #/^(\d{2}:\d{2}:\d{2}) (.+?)｜(.*)$/#

    static let timeHeader = #/^## \d{2}:\d{2}$/#

    /// Blocks in file order. A block's id is the number of the file line it starts on, so it stays the same while
    /// the file grows, even when a subtitle is placed above later blocks; identical lines (a question answered
    /// twice, the same transcript line in one second) are all shown.
    public static func parse(_ text: String) -> [NoteEntry] {
        var blocks: [NoteBlock] = []
        var origins: [Int] = []            // the file line each block starts on, beside it
        var lineNo = 0
        var answerHeading: String?
        var answerLine = 0
        var answerBody: [String] = []

        func add(_ block: NoteBlock, from line: Int? = nil) {
            blocks.append(block)
            origins.append(line ?? lineNo)
        }

        func closeAnswer() {
            if let h = answerHeading {
                add(.answer(heading: h, body: answerBody.joined(separator: "\n")
                    .trimmingCharacters(in: .whitespacesAndNewlines)), from: answerLine)
            }
            answerHeading = nil
            answerBody = []
        }

        func continueItem(_ s: String) -> Bool {
            if case .item(let prev)? = blocks.last {         // an indented line belongs to the item above
                blocks[blocks.count - 1] = .item(prev + "\n" + s)
                return true
            }
            return false
        }

        // Subtitles whose line is not there yet (it was held back while an answer streamed): by time, speaker and
        // the line's id.
        var early: [String: [(block: NoteBlock, line: Int)]] = [:]
        func key(_ time: String, _ speaker: String, _ id: String) -> String { time + "｜" + speaker + "｜" + id }
        // The latest transcript block for a time, speaker and line id (and for a time and speaker, id ""), and the
        // subtitles to put under each block: spliced in once at the end, so parsing a long meeting stays linear.
        var latest: [String: Int] = [:]
        var under: [Int: [(block: NoteBlock, line: Int)]] = [:]

        /// A subtitle goes right under its line (other lines may have come in between while it was translated):
        /// the line with its time and speaker whose text has its id; without an id (older notes), the latest line
        /// with its time and speaker.
        func placeTranslation(_ time: String, _ speaker: String, _ said: String) {
            var id = "", text = said
            if let m = said.wholeMatch(of: Bilingual.subtitle) {
                (id, text) = (String(m.2), String(m.1))
            } else if let m = said.wholeMatch(of: Bilingual.subtitleBefore) {    // as written at first, id in front
                (id, text) = (String(m.1), String(m.2))
            }
            let block = NoteBlock.translation(time: time, speaker: speaker, text: text)
            if let i = latest[key(time, speaker, id)] {
                under[i, default: []].append((block, lineNo))
            } else {
                early[key(time, speaker, id), default: []].append((block, lineNo))
            }
        }

        for (n, raw) in text.components(separatedBy: "\n").enumerated() {
            lineNo = n
            let line = raw.trimmingCharacters(in: .whitespaces)
            // An indented line continues the item above it (tick answers are written that way), whatever
            // it starts with: "- x" or "## x" inside an answer must not become its own block.
            if answerHeading == nil, raw.hasPrefix("  "), continueItem(line) { continue }
            if line.hasPrefix("### ") {
                closeAnswer()
                answerHeading = String(line.dropFirst(4))
                answerLine = n
                continue
            }
            if let m = line.wholeMatch(of: transcriptLine) {
                closeAnswer()
                let (time, speaker, said) = (String(m.1), String(m.2), String(m.3))
                if said.hasPrefix(Bilingual.mark + " ") {
                    placeTranslation(time, speaker, String(said.dropFirst(Bilingual.mark.count + 1)))
                    continue
                }
                let at = blocks.count
                add(.transcript(time: time, speaker: speaker, text: said))
                for id in [Bilingual.lineID(said), ""] {
                    latest[key(time, speaker, id)] = at
                    under[at, default: []] += early.removeValue(forKey: key(time, speaker, id)) ?? []
                }
                continue
            }
            if answerHeading == nil, line.hasPrefix(Bilingual.mark + " "), case .summary(let prev)? = blocks.last {
                blocks[blocks.count - 1] = .summary(prev + "\n" + line)    // the summary in the second language
                continue
            }
            if answerHeading != nil {
                // Inside a streamed answer only a time header or a speaker/video note ends it: the
                // answer's own bullets and headings stay with it.
                if line.wholeMatch(of: timeHeader) != nil || line.hasPrefix("👤") || line.hasPrefix("🎞️") {
                    closeAnswer()
                } else {
                    answerBody.append(raw)
                    continue
                }
            }
            if line.hasPrefix("## ") {
                add(.time(String(line.dropFirst(3))))
                continue
            }
            if line.hasPrefix("# ") {
                add(.title(String(line.dropFirst(2))))
                continue
            }
            if line.hasPrefix("- ") {
                add(.item(String(line.dropFirst(2))))
                continue
            }
            if line.hasPrefix("**摘要**：") || line.hasPrefix("摘要：") || line.hasPrefix("**Summary**:") {
                let body = line.replacingOccurrences(of: "**摘要**：", with: "").replacingOccurrences(of: "摘要：", with: "")
                    .replacingOccurrences(of: "**Summary**: ", with: "")
                add(.summary(body))
                continue
            }
            if line.hasPrefix("🔎") || line.hasPrefix("👤") || line.hasPrefix("🎞️") {
                add(.info(line))
                continue
            }
            if NotesMarks.started.contains(where: line.hasPrefix) {
                add(.started(line))
                continue
            }
            if line.isEmpty { continue }
            add(.text(line))
        }
        closeAnswer()
        // A subtitle whose id no line has (its line's text written otherwise): under the latest line with its time and
        // speaker, never lost.
        var orphans: [(block: NoteBlock, line: Int)] = []           // no line at all: shown where written
        for w in early.values.joined().sorted(by: { $0.line < $1.line }) {
            if case .translation(let t, let sp, _) = w.block, let i = latest[key(t, sp, "")] {
                under[i, default: []].append(w)
            } else {
                orphans.append(w)
            }
        }
        for i in under.keys { under[i]?.sort { $0.line < $1.line } }
        var entries: [NoteEntry] = []
        entries.reserveCapacity(blocks.count)
        for (i, block) in blocks.enumerated() {
            entries.append(NoteEntry(id: origins[i], block: block))
            for sub in under[i] ?? [] { entries.append(NoteEntry(id: sub.line, block: sub.block)) }
        }
        entries += orphans.map { NoteEntry(id: $0.line, block: $0.block) }
        return entries
    }
}

public struct NoteEntry: Identifiable, Equatable {
    public let id: Int
    public let block: NoteBlock

    public init(id: Int, block: NoteBlock) {
        self.id = id
        self.block = block
    }
}
