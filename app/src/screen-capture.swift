// Full-resolution screen capture for the meeting copilot.
//
// Captures every display (or only the main one, or one app's largest window) once per
// interval with ScreenCaptureKit, compares a perceptual hash (dHash) and a 160x90 grayscale
// thumbnail with the last saved frame of the same display, and writes only changed frames as JPEG:
//   <out>/display-<n>/frame-<unix-ms>.jpg     n = 1 for the main display, then the others
//   <out>/app/frame-<unix-ms>.jpg             with --app
// Runs until it receives SIGTERM/SIGINT or the stop file appears.
// Every few seconds it also writes <out>/sharing.json, {"sharing", "presenting", "why", "at"}: whether the user
// shares the screen in a call app or a browser, or plays a full-screen slide show, from the on-screen windows'
// owners and titles (titles need the Screen Recording permission this app has). The engine turns notifications off
// meanwhile (do not disturb, app/lib/dnd.py).
//
// Usage: screen-capture <out-dir> [--interval 1.0] [--displays all|main] [--app <bundle-id>] [--stop-file <path>]
//                       [--sharing-title <part of a title>]...
//        screen-capture --request-access   ask macOS for Screen Recording permission and exit
//        screen-capture --access-status <file> [--request]   write granted/denied to <file> (and ask)
//        screen-capture --compare <a.jpg> <b.jpg>   print "same", "small change" or "changed" (for tests)
//        screen-capture --sharing-check <windows.json>   print what sharing.json would say about the windows in
//                       {"windows": [{"owner", "title", "bounds": [x, y, w, h], "layer"}], "displays": [[x, y, w, h]],
//                        "titles": [extra sharing titles]} (for tests)
//        screen-capture --sharing-watch <out-dir> [--every s] [--stop-file <path>] [--max-secs s]
//                       [--sharing-title <part>]...   only write sharing.json, on its timer, until the stop file
//                       appears or max-secs pass (a screen still shared after a recording ended; tests)
//
// Built into MeetingCopilotScreen.app (see install.sh) so that macOS lists it by name under
// Screen & System Audio Recording; a bare command-line binary often can't be added there.
import AppKit
import CoreGraphics
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

struct Options {
    var outDir = URL(fileURLWithPath: ".")
    var interval = 1.0
    var app: String? = nil
    var allDisplays = true
    var stopFile: String? = nil
    var hashDistanceSame = 4
    var smallChangeGap = 3.0      // seconds between frames saved for a small change only
    var sharingTitles: [String] = []   // [notify] sharing_titles, besides sharingTitleParts
    var sharingEvery = 3.0        // seconds between two sharing.json
}

func parseArgs() -> Options {
    var o = Options()
    var args = Array(CommandLine.arguments.dropFirst())
    guard !args.isEmpty else {
        FileHandle.standardError.write("usage: screen-capture <out-dir> [--interval s] [--displays all|main] [--app bundle-id] [--stop-file path]\n".data(using: .utf8)!)
        exit(2)
    }
    o.outDir = URL(fileURLWithPath: args.removeFirst())
    while !args.isEmpty {
        let flag = args.removeFirst()
        guard !args.isEmpty else { break }
        let value = args.removeFirst()
        switch flag {
        case "--interval": o.interval = max(0.2, Double(value) ?? 1.0)
        case "--app": o.app = value
        case "--displays": o.allDisplays = value != "main"
        case "--stop-file": o.stopFile = value
        case "--sharing-title": o.sharingTitles.append(value)
        default: break
        }
    }
    return o
}

func log(_ msg: String) {
    let ts = ISO8601DateFormatter().string(from: Date())
    FileHandle.standardError.write("\(ts) \(msg)\n".data(using: .utf8)!)
}

/// 64-bit difference hash of a 9x8 grayscale thumbnail.
func dhash(_ image: CGImage) -> UInt64 {
    let w = 9, h = 8
    var px = [UInt8](repeating: 0, count: w * h)
    px.withUnsafeMutableBytes { buf in            // the context must only write while the pointer is valid
        let ctx = CGContext(data: buf.baseAddress, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w,
                            space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue)!
        ctx.interpolationQuality = .medium
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
    }
    var bits: UInt64 = 0
    for row in 0..<h {
        for col in 0..<(w - 1) {
            bits = (bits << 1) | (px[row * w + col] > px[row * w + col + 1] ? 1 : 0)
        }
    }
    return bits
}

/// Grayscale thumbnail for changes too small for the dHash. In Meet the border that moves to whoever
/// is talking changes no dHash bit, so a frame could go unsaved for minutes while others spoke, and
/// their lines were named after the tile lit before. At 160x90 that border move changes
/// 100-200 pixels by 25-40 levels.
let thumbW = 160, thumbH = 90
let thumbLevels = 20              // a pixel changed when it moved by more than this
let thumbPixels = 40              // a small change when at least this many pixels changed

func thumbnail(_ image: CGImage) -> [UInt8] {
    var px = [UInt8](repeating: 0, count: thumbW * thumbH)
    px.withUnsafeMutableBytes { buf in
        let ctx = CGContext(data: buf.baseAddress, width: thumbW, height: thumbH, bitsPerComponent: 8, bytesPerRow: thumbW,
                            space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue)!
        ctx.interpolationQuality = .medium
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: thumbW, height: thumbH))
    }
    return px
}

func smallChange(_ a: [UInt8], _ b: [UInt8]) -> Bool {
    var n = 0
    for i in 0..<min(a.count, b.count) where abs(Int(a[i]) - Int(b[i])) > thumbLevels {
        n += 1
        if n >= thumbPixels { return true }
    }
    return false
}

enum Change { case same, small, big }

func change(_ hash: UInt64, _ thumb: [UInt8], since lastHash: UInt64?, _ lastThumb: [UInt8]?, sameBits: Int) -> Change {
    guard let lastHash, let lastThumb else { return .big }
    if (hash ^ lastHash).nonzeroBitCount > sameBits { return .big }
    return smallChange(thumb, lastThumb) ? .small : .same
}

func writeJPEG(_ image: CGImage, to url: URL) -> Bool {
    guard let dest = CGImageDestinationCreateWithURL(url as CFURL, UTType.jpeg.identifier as CFString, 1, nil) else { return false }
    CGImageDestinationAddImage(dest, image, [kCGImageDestinationLossyCompressionQuality: 0.8] as CFDictionary)
    return CGImageDestinationFinalize(dest)
}

struct Target {
    let name: String          // output subfolder
    let filter: SCContentFilter
    let width: Int
    let height: Int
}

func makeTargets(_ o: Options) async throws -> [Target] {
    let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: o.app == nil)
    if let bundle = o.app {
        let windows = content.windows.filter { $0.owningApplication?.bundleIdentifier == bundle && $0.frame.width > 300 }
        if let win = windows.max(by: { $0.frame.width * $0.frame.height < $1.frame.width * $1.frame.height }) {
            let filter = SCContentFilter(desktopIndependentWindow: win)
            let scale = max(1, Int(filter.pointPixelScale.rounded()))      // the window's own display scale
            return [Target(name: "app", filter: filter,
                           width: Int(win.frame.width) * scale, height: Int(win.frame.height) * scale)]
        }
        log("no window for \(bundle); capturing the displays instead")
    }
    let mainID = CGMainDisplayID()
    // Main display first, so display-1 is always the main one.
    var displays = content.displays.sorted { ($0.displayID == mainID ? 0 : 1, $0.displayID) < ($1.displayID == mainID ? 0 : 1, $1.displayID) }
    if !o.allDisplays { displays = Array(displays.prefix(1)) }
    guard !displays.isEmpty else {
        throw NSError(domain: "screen-capture", code: 1, userInfo: [NSLocalizedDescriptionKey: "no display"])
    }
    return displays.enumerated().map { i, d in
        let mode = CGDisplayCopyDisplayMode(d.displayID)
        return Target(name: "display-\(i + 1)", filter: SCContentFilter(display: d, excludingWindows: []),
                      width: mode?.pixelWidth ?? d.width, height: mode?.pixelHeight ?? d.height)
    }
}

// MARK: screen sharing and slide shows (do not disturb)

struct ShownWindow {
    let owner: String
    let title: String
    let bounds: CGRect
    let layer: Int
}

/// Window titles that mean the user's own screen, a window or a tab is shared right now, each only for the windows of
/// its own app (a browser tab titled "What you are sharing with third parties" is no sharing bar).
/// NONE of these was seen on this Mac: they come from the apps' published strings and from what users report, and
/// apps change them. [notify] sharing_titles adds more without a new build (those match any app's window, anywhere in
/// the title). Only the user's own sharing: titles like "Alex is sharing their screen" (someone else shares;
/// notifications would not be seen by others) are left out.
struct SharingRule {
    enum Match { case suffix, prefix, contains, site }   // site: anywhere, on a browser's sharing bar only
    let owners: [String]      // lower case: a window's owner equals one, or begins with one followed by a space
    let match: Match          // where in the lower-case title (a final "." dropped) the part must be
    let parts: [String]
}

let browserOwners = ["google chrome", "chromium", "microsoft edge", "arc", "brave browser", "vivaldi", "opera", "dia",
                     "comet", "yandex"]
let sharingRules = [
    // Chromium browsers: the floating bar while a site captures the screen or a window, "meet.google.com is sharing
    // your screen." (Chrome's IDS_MEDIA_SCREEN_CAPTURE_NOTIFICATION_TEXT family; guessed): the site or extension
    // capturing, the part, maybe more ("…和音訊"). Only on the bar itself (sharingBar): a browser window's title is its
    // tab's, which any page sets.
    SharingRule(owners: browserOwners, match: .site,
                parts: ["is sharing your screen", "is sharing a window", "is sharing this tab", "is sharing a tab"]),
    // ... and its translations (guessed).
    SharingRule(owners: browserOwners, match: .site,
                parts: ["正在分享你的螢幕", "正在分享您的螢幕", "正在共用你的螢幕", "正在共享你的屏幕", "正在共享您的屏幕",
                        "正在分享你的視窗", "正在共享你的窗口", "画面を共有しています", "ウィンドウを共有しています",
                        "が画面を共有しています", "がウィンドウを共有しています"]),
    // Zoom: its toolbar windows while the user shares, "zoom share toolbar window" (guessed, from screen-recording
    // users' reports).
    SharingRule(owners: ["zoom.us"], match: .prefix, parts: ["zoom share toolbar", "zoom share statusbar"]),
    // Microsoft Teams: the bar at the top of a shared screen (guessed).
    SharingRule(owners: ["microsoft teams"], match: .prefix, parts: ["sharing control bar", "sharing toolbar"]),
    // Webex (guessed).
    SharingRule(owners: ["webex", "cisco webex"], match: .prefix, parts: ["you're sharing", "you are sharing"]),
    // Slack huddles and Discord (guessed).
    SharingRule(owners: ["slack"], match: .contains, parts: ["slack | screen share"]),
    SharingRule(owners: ["discord"], match: .contains, parts: ["screen share | discord"]),
]

func ownerIs(_ owner: String, _ names: [String]) -> Bool {
    let o = owner.lowercased()
    return names.contains { o == $0 || o.hasPrefix($0 + " ") }
}

/// A browser's sharing bar, not one of its tab windows: small, or raised above normal windows.
func sharingBar(_ w: ShownWindow) -> Bool {
    w.layer != 0 || (w.bounds.height <= 120 && w.bounds.width <= 1000)
}

/// Does this window say the user shares the screen (the built-in rules, or a [notify] sharing_titles part anywhere)?
func sharesScreen(_ w: ShownWindow, extraTitles: [String]) -> Bool {
    var title = w.title.lowercased().trimmingCharacters(in: .whitespaces)
    if title.hasSuffix(".") || title.hasSuffix("。") { title.removeLast() }
    guard !title.isEmpty else { return false }
    if extraTitles.map({ $0.lowercased() }).contains(where: { !$0.isEmpty && title.contains($0) }) { return true }
    return sharingRules.contains { rule in
        ownerIs(w.owner, rule.owners) && rule.parts.contains { part in
            switch rule.match {
            case .suffix: return title.hasSuffix(part)
            case .prefix: return title.hasPrefix(part)
            case .contains: return title.contains(part)
            case .site: return sharingBar(w) && title.contains(part)   // what captures, the part, maybe more
            }
        }
    }
}

/// How the title of PowerPoint's slide-show window begins (guessed: the Windows title "PowerPoint Slide Show - <file>"
/// and its translations). A beginning, not any part: a deck named "Slide Show ideas.pptx" is no slide show.
let slideShowTitlePrefixes = ["powerpoint slide show", "powerpoint 幻灯片放映", "powerpoint 投影片放映",
                              "powerpoint スライド ショー"]
let keynoteOwners = ["Keynote"]
let powerPointOwners = ["Microsoft PowerPoint"]

func coversDisplay(_ w: ShownWindow, _ displays: [CGRect]) -> Bool {
    displays.contains { d in
        abs(w.bounds.minX - d.minX) <= 2 && abs(w.bounds.minY - d.minY) <= 2
            && abs(w.bounds.width - d.width) <= 2 && abs(w.bounds.height - d.height) <= 2
    }
}

/// What sharing.json says about these on-screen windows.
/// Presenting (guessed, not seen here): Keynote with an untitled or raised window covering a whole display (its slide
/// show; a document window in macOS full screen keeps its file name), or PowerPoint with a window covering a whole
/// display that is its slide show: titled "PowerPoint Slide Show - ...", untitled, or raised. A slide show played in
/// a window, or in a browser (Google Slides), is not seen. Without the Screen Recording permission (`titlesReadable`
/// false) every title is empty: nothing can be told, and an ordinary full-screen window would look like a slide show.
func sharingState(_ windows: [ShownWindow], displays: [CGRect], extraTitles: [String],
                  titlesReadable: Bool = true) -> (sharing: Bool, presenting: Bool, why: String) {
    guard titlesReadable else { return (false, false, "") }
    var sharing = false, presenting = false, why = ""
    for w in windows {
        let title = w.title.lowercased()
        if !sharing, sharesScreen(w, extraTitles: extraTitles) {
            sharing = true
            why = "\(w.owner): \(w.title)"
        }
        if !presenting {
            let full = coversDisplay(w, displays)
            if keynoteOwners.contains(w.owner), full, w.title.isEmpty || w.layer > 0 {
                presenting = true
            } else if powerPointOwners.contains(w.owner), full,
                      slideShowTitlePrefixes.contains(where: { title.hasPrefix($0) }) || title.isEmpty || w.layer > 0 {
                presenting = true
            }
            if presenting && !sharing { why = "\(w.owner): \(w.title)" }
        }
    }
    return (sharing, presenting, String(why.prefix(160)))
}

/// The windows on screen now, front to back (titles are empty without the Screen Recording permission).
func shownWindows() -> [ShownWindow] {
    guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
            as? [[String: Any]] else { return [] }
    return list.compactMap { info in
        guard let owner = info[kCGWindowOwnerName as String] as? String,
              let b = info[kCGWindowBounds as String] as? NSDictionary,
              let rect = CGRect(dictionaryRepresentation: b as CFDictionary) else { return nil }
        return ShownWindow(owner: owner, title: info[kCGWindowName as String] as? String ?? "", bounds: rect,
                           layer: info[kCGWindowLayer as String] as? Int ?? 0)
    }
}

func displayBounds() -> [CGRect] {
    var count: UInt32 = 0
    guard CGGetActiveDisplayList(0, nil, &count) == .success, count > 0 else { return [] }
    var ids = [CGDirectDisplayID](repeating: 0, count: Int(count))
    guard CGGetActiveDisplayList(count, &ids, &count) == .success else { return [] }
    return ids.prefix(Int(count)).map { CGDisplayBounds($0) }
}

func sharingJSON(_ s: (sharing: Bool, presenting: Bool, why: String), at: Double) -> Data {
    let body: [String: Any] = ["sharing": s.sharing, "presenting": s.presenting, "why": s.why, "at": at]
    return (try? JSONSerialization.data(withJSONObject: body, options: [.sortedKeys])) ?? Data("{}".utf8)
}

/// <out>/sharing.json, written whole (the engine never reads half a file).
func writeSharing(_ o: Options) {
    let state = sharingState(shownWindows(), displays: displayBounds(), extraTitles: o.sharingTitles,
                             titlesReadable: CGPreflightScreenCaptureAccess())
    try? sharingJSON(state, at: Date().timeIntervalSince1970)
        .write(to: o.outDir.appendingPathComponent("sharing.json"), options: .atomic)
}

/// Do not disturb: sharing.json on a timer of its own, whatever the capture does (a failing capture backs off for up to
/// a minute, and [screen] interval_secs can be long): the engine takes a file older than 10 s as "not known".
func startSharingTimer(_ o: Options) -> DispatchSourceTimer {
    let timer = DispatchSource.makeTimerSource(queue: DispatchQueue(label: "sharing"))
    timer.schedule(deadline: .now(), repeating: o.sharingEvery)
    timer.setEventHandler { writeSharing(o) }
    timer.resume()
    return timer
}

var running = true
signal(SIGTERM) { _ in running = false }
signal(SIGINT) { _ in running = false }

if CommandLine.arguments.dropFirst().first == "--access-status", CommandLine.arguments.count > 2 {
    // For the app's setup guide: launched with `open` so macOS checks this app's own permission;
    // writes "granted" or "denied" to the given file and, when denied, asks for it.
    let granted = CGPreflightScreenCaptureAccess()
    try? (granted ? "granted" : "denied").write(toFile: CommandLine.arguments[2], atomically: true, encoding: .utf8)
    if !granted && CommandLine.arguments.contains("--request") { _ = CGRequestScreenCaptureAccess() }
    exit(0)
}
if CommandLine.arguments.dropFirst().first == "--compare", CommandLine.arguments.count > 3 {
    func load(_ path: String) -> CGImage? {
        guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path).absoluteURL as CFURL, nil) else { return nil }
        return CGImageSourceCreateImageAtIndex(src, 0, nil)
    }
    guard let a = load(CommandLine.arguments[2]), let b = load(CommandLine.arguments[3]) else {
        FileHandle.standardError.write("cannot read the images\n".data(using: .utf8)!)
        exit(2)
    }
    switch change(dhash(b), thumbnail(b), since: dhash(a), thumbnail(a), sameBits: Options().hashDistanceSame) {
    case .same: print("same")
    case .small: print("small change")
    case .big: print("changed")
    }
    exit(0)
}
if CommandLine.arguments.dropFirst().first == "--sharing-check", CommandLine.arguments.count > 2 {
    guard let data = FileManager.default.contents(atPath: CommandLine.arguments[2]),
          let root = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
        FileHandle.standardError.write("cannot read the windows\n".data(using: .utf8)!)
        exit(2)
    }
    func rect(_ v: Any?) -> CGRect? {
        guard let a = v as? [Double], a.count == 4 else { return nil }
        return CGRect(x: a[0], y: a[1], width: a[2], height: a[3])
    }
    let windows = (root["windows"] as? [[String: Any]] ?? []).compactMap { w -> ShownWindow? in
        guard let b = rect(w["bounds"]) else { return nil }
        return ShownWindow(owner: w["owner"] as? String ?? "", title: w["title"] as? String ?? "", bounds: b,
                           layer: w["layer"] as? Int ?? 0)
    }
    let displays = (root["displays"] as? [Any] ?? []).compactMap(rect)
    let state = sharingState(windows, displays: displays, extraTitles: root["titles"] as? [String] ?? [],
                             titlesReadable: root["readable"] as? Bool ?? true)
    print(String(decoding: sharingJSON(state, at: 0), as: UTF8.self))
    exit(0)
}
if CommandLine.arguments.dropFirst().first == "--sharing-watch", CommandLine.arguments.count > 2 {
    // sharing.json only, on the same timer as during a capture, until the stop file appears or --max-secs pass: the
    // engine's watch of a screen still shared after a recording ended (do not disturb), and the tests (no capture, no
    // permission prompt; without the permission the titles are empty, so it says "not shared").
    var o = Options()
    o.outDir = URL(fileURLWithPath: CommandLine.arguments[2])
    var maxSecs = Double.infinity
    let rest = Array(CommandLine.arguments.dropFirst(3))
    for (i, flag) in rest.enumerated() where i + 1 < rest.count {
        if flag == "--every" { o.sharingEvery = max(0.2, Double(rest[i + 1]) ?? 3) }
        if flag == "--stop-file" { o.stopFile = rest[i + 1] }
        if flag == "--max-secs" { maxSecs = Double(rest[i + 1]) ?? maxSecs }
        if flag == "--sharing-title" { o.sharingTitles.append(rest[i + 1]) }
    }
    try? FileManager.default.createDirectory(at: o.outDir, withIntermediateDirectories: true)
    let timer = startSharingTimer(o)
    let began = Date()
    while running, !(o.stopFile.map { FileManager.default.fileExists(atPath: $0) } ?? false),
          Date().timeIntervalSince(began) < maxSecs {
        Thread.sleep(forTimeInterval: 0.1)
    }
    timer.cancel()
    exit(0)
}
if CommandLine.arguments.dropFirst().first == "--request-access" {
    // Adds this app to the Screen Recording list (switched off) and shows the system prompt.
    if CGPreflightScreenCaptureAccess() { print("granted"); exit(0) }
    print(CGRequestScreenCaptureAccess() ? "granted" : "not granted yet: switch it on in System Settings")
    exit(0)
}

let opts = parseArgs()
if !CGPreflightScreenCaptureAccess() {
    _ = CGRequestScreenCaptureAccess()
    log("no Screen Recording permission yet (TCC); capture will fail until it is granted")
}
try? FileManager.default.createDirectory(at: opts.outDir, withIntermediateDirectories: true)

let sharingTimer = startSharingTimer(opts)

let done = DispatchSemaphore(value: 0)
Task {
    var lastHash: [String: UInt64] = [:]
    var lastThumb: [String: [UInt8]] = [:]
    var lastSaved: [String: Date] = [:]
    var saved = 0, skipped = 0
    var targetsAge = Date.distantPast
    var targets: [Target] = []
    var failures = 0
    while running {
        if let stop = opts.stopFile, FileManager.default.fileExists(atPath: stop) { break }
        let t0 = Date()
        do {
            if targets.isEmpty || Date().timeIntervalSince(targetsAge) > 10 {   // follow window moves, displays plugged in
                targets = try await makeTargets(opts)
                targetsAge = Date()
            }
            for target in targets {
                let config = SCStreamConfiguration()
                config.width = target.width
                config.height = target.height
                config.showsCursor = false
                let image = try await SCScreenshotManager.captureImage(contentFilter: target.filter, configuration: config)
                let h = dhash(image), thumb = thumbnail(image)
                let seen = change(h, thumb, since: lastHash[target.name], lastThumb[target.name], sameBits: opts.hashDistanceSame)
                // A small change waits a few seconds: a speaking avatar's ring moves every second.
                if seen == .same || (seen == .small && Date().timeIntervalSince(lastSaved[target.name] ?? .distantPast) < opts.smallChangeGap) {
                    skipped += 1
                    continue
                }
                let dir = opts.outDir.appendingPathComponent(target.name)
                try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
                let ms = Int(Date().timeIntervalSince1970 * 1000)
                let url = dir.appendingPathComponent("frame-\(ms).jpg")
                if writeJPEG(image, to: url) {
                    saved += 1
                    lastHash[target.name] = h
                    lastThumb[target.name] = thumb
                    lastSaved[target.name] = Date()
                    print(url.path)       // one line per saved frame, for anyone following stdout
                    fflush(stdout)
                }
            }
            failures = 0                                             // a clean pass: the back-off starts over
        } catch {
            failures += 1
            if failures <= 3 || failures % 20 == 0 {             // not a log line every few seconds all meeting
                log("capture failed (\(failures)x): \(error.localizedDescription)")
            }
            targets = []
            try? await Task.sleep(nanoseconds: UInt64(min(60, 3 * failures)) * 1_000_000_000)
        }
        let elapsed = Date().timeIntervalSince(t0)
        if elapsed < opts.interval {
            try? await Task.sleep(nanoseconds: UInt64((opts.interval - elapsed) * 1_000_000_000))
        }
    }
    log("stopped: saved \(saved) changed frames, skipped \(skipped) unchanged")
    done.signal()
}
done.wait()
