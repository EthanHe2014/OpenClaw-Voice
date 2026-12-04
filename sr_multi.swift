// sr_multi.swift - on-device multilingual transcription for Spark.
//
// Apple's newer SpeechAnalyzer/SpeechTranscriber (macOS 26+) can run SEVERAL
// locale transcribers over the same audio at once. That is exactly what
// code-switched speech needs: English words and Chinese words in one sentence
// are each recognised by the model that knows them, and the pieces are merged by
// their time ranges.
//
// This replaces the whisper path, which had to pick ONE language per pass and
// therefore lost half of a mixed sentence (or needed several slow passes).
// On-device: no network, no 1.5GB model to load, sub-second for short clips.
//
// Usage: sr_multi <wav> [locale ...]      default: en-US zh-CN
// Prints: <text>            (empty when nothing was heard)
// Exit:   0 ok, 2 bad args, 3 transcribers unavailable

import AVFoundation
import Foundation
import Speech

struct Segment {
    let start: Double
    let end: Double
    let text: String
    let locale: String
}

func log(_ s: String) {
    FileHandle.standardError.write((s + "\n").data(using: .utf8)!)
}

// MARK: - one locale over one file

@available(macOS 26.0, *)
func transcribe(url: URL, localeID: String) async throws -> [Segment] {
    let locale = Locale(identifier: localeID)
    guard await SpeechTranscriber.isAvailable else {
        log("transcriber unavailable")
        return []
    }

    let transcriber = SpeechTranscriber(
        locale: locale,
        transcriptionOptions: [],
        reportingOptions: [],
        attributeOptions: [.audioTimeRange]
    )

    // Make sure the on-device model for this locale is installed. First run may
    // download; afterwards it is local and fast.
    if let request = try await AssetInventory.assetInstallationRequest(
        supporting: [transcriber]) {
        log("installing assets for \(localeID)")
        try await request.downloadAndInstall()
    }

    let analyzer = SpeechAnalyzer(modules: [transcriber])
    let (stream, builder) = AsyncStream<AnalyzerInput>.makeStream()

    let collector = Task { () -> [Segment] in
        var out: [Segment] = []
        do {
            for try await result in transcriber.results {
                let text = String(result.text.characters)
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                if text.isEmpty { continue }
                let r = result.range
                let start = CMTimeGetSeconds(r.start)
                let end = start + CMTimeGetSeconds(r.duration)
                out.append(Segment(start: start.isFinite ? start : 0,
                                   end: end.isFinite ? end : start,
                                   text: text, locale: localeID))
            }
        } catch {
            log("results error \(localeID): \(error.localizedDescription)")
        }
        return out
    }

    try await analyzer.start(inputSequence: stream)

    // Feed the file, converted to whatever format this analyzer wants.
    let file = try AVAudioFile(forReading: url)
    let inFormat = file.processingFormat
    let outFormat = await SpeechAnalyzer.bestAvailableAudioFormat(
        compatibleWith: [transcriber]) ?? inFormat

    guard let converter = AVAudioConverter(from: inFormat, to: outFormat) else {
        log("no converter for \(localeID)")
        builder.finish()
        _ = try? await analyzer.finalizeAndFinishThroughEndOfInput()
        return []
    }

    let chunk: AVAudioFrameCount = 4096
    while true {
        guard let inBuf = AVAudioPCMBuffer(pcmFormat: inFormat,
                                           frameCapacity: chunk) else { break }
        try file.read(into: inBuf)
        if inBuf.frameLength == 0 { break }

        let ratio = outFormat.sampleRate / inFormat.sampleRate
        let cap = AVAudioFrameCount(Double(inBuf.frameLength) * ratio) + 1024
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: outFormat,
                                            frameCapacity: cap) else { break }
        var supplied = false
        var err: NSError?
        converter.convert(to: outBuf, error: &err) { _, status in
            if supplied {
                status.pointee = .noDataNow
                return nil
            }
            supplied = true
            status.pointee = .haveData
            return inBuf
        }
        if let err { log("convert error: \(err.localizedDescription)") }
        if outBuf.frameLength > 0 {
            builder.yield(AnalyzerInput(buffer: outBuf))
        }
    }

    builder.finish()
    try await analyzer.finalizeAndFinishThroughEndOfInput()
    return await collector.value
}

// MARK: - merge overlapping results from several locales

func merge(_ segments: [Segment]) -> String {
    // Drop segments that another locale covered with more text over the same
    // span: the wrong-language model on a clip usually emits a short, odd
    // guess, while the right one emits the real words.
    let sorted = segments.sorted { a, b in
        if a.start == b.start { return a.text.count > b.text.count }
        return a.start < b.start
    }
    var kept: [Segment] = []
    for seg in sorted {
        var dominated = false
        for other in kept {
            let overlap = min(seg.end, other.end) - max(seg.start, other.start)
            if overlap <= 0 { continue }
            let shorterText = min(seg.text.count, other.text.count)
            // Same time window and clearly less content -> a stray guess.
            if overlap >= 0.5 * max(seg.end - seg.start, 0.001),
               seg.text.count * 2 < other.text.count {
                dominated = true
                break
            }
            if shorterText == 0 { continue }
        }
        if !dominated { kept.append(seg) }
    }
    return kept.sorted { $0.start < $1.start }
        .map { $0.text }
        .joined(separator: " ")
}

// MARK: - main

let args = CommandLine.arguments
guard args.count >= 2 else {
    print("")
    exit(2)
}
let url = URL(fileURLWithPath: args[1])
let locales = args.count > 2 ? Array(args[2...]) : ["en-US", "zh-CN"]

var didFinish = false
var output = ""

let sem = DispatchSemaphore(value: 0)
Task {
    defer { sem.signal() }
    if #available(macOS 26.0, *) {
        var all: [Segment] = []
        await withTaskGroup(of: [Segment].self) { group in
            for loc in locales {
                group.addTask {
                    (try? await transcribe(url: url, localeID: loc)) ?? []
                }
            }
            for await part in group {
                all.append(contentsOf: part)
            }
        }
        output = merge(all)
        didFinish = true
    } else {
        log("SpeechTranscriber needs macOS 26+")
        exit(3)
    }
}
sem.wait()

if !didFinish { exit(3) }
print(output)
log("finalLen=\(output.count)")
