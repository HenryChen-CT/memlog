// 图片文字识别（Apple Vision，本机识别，不联网）。qqdb 插件用它把聊天图片里的文字写进事件。
// 协议：stdin 每张图一帧 = 4 字节大端长度 + 图片字节；stdout 每帧回一行 JSON：
//   {"lines": [...], "ms": 123} 或 {"error": "..."}。stdin 关闭即退出。
// 图片字节由调用方读好再传进来：本进程不碰 QQ 的数据目录，也不写任何文件。
import Foundation
import ImageIO
import Vision

func readExactly(_ count: Int) -> Data? {
    var data = Data()
    while data.count < count {
        let chunk = FileHandle.standardInput.readData(ofLength: count - data.count)
        if chunk.isEmpty { return nil }
        data.append(chunk)
    }
    return data
}

func reply(_ obj: [String: Any]) {
    let data = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data("{\"error\":\"json\"}".utf8)
    FileHandle.standardOutput.write(data + Data("\n".utf8))
}

func recognize(_ bytes: Data) -> [String: Any] {
    let started = Date()
    guard let src = CGImageSourceCreateWithData(bytes as CFData, nil),
          let image = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
        return ["error": "decode"]
    }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["zh-Hans", "en-US"]
    request.usesLanguageCorrection = true
    do {
        try VNImageRequestHandler(cgImage: image).perform([request])
    } catch {
        return ["error": "vision: \(error.localizedDescription)"]
    }
    let lines = (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }
    return ["lines": lines, "ms": Int(Date().timeIntervalSince(started) * 1000)]
}

while let header = readExactly(4) {
    let size = header.reduce(0) { ($0 << 8) | Int($1) }
    guard let bytes = readExactly(size) else { break }
    autoreleasepool { reply(recognize(bytes)) }
}
