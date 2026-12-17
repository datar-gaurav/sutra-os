// Turns texts into vectors with the language models that macOS brings along, so that Sutra can
// find memories by meaning. Nothing is downloaded, stored, logged or sent anywhere.
//
//   meaning-server 8083
//   POST /v1/embeddings  {"input": ["..."]}   as OpenAI's, so that Sutra's client needs nothing new
//   GET  /health
//
// A vector is made of two: the contextual model's (what the words mean together) and the sentence
// model's. Together they found more than either alone. Their averages over a few plain sentences are
// taken off first; without that all texts look alike. Changing any of this needs a new `recipe`,
// because vectors can only be compared with others made in the same way.
import Foundation
import NaturalLanguage
import Network

let recipe = 1
let sentenceWeight = 0.7
let plain = ["The meeting was moved to Friday.", "She likes to cook at home.", "How long does the drive take?", "Our team ships on Mondays.",
             "What did they decide?", "The shop closes early in winter.", "He keeps his notes on paper.", "Which one is cheaper?",
             "The garden needs a new fence.", "Where did you put the keys?", "Her brother works in a bank.", "They changed the password again."]
let longestPiece = 700, mostTexts = 64, mostBytes = 4 << 20

func fail(_ why: String) -> Never { FileHandle.standardError.write(Data((why + "\n").utf8)); exit(1) }

guard let contextual = NLContextualEmbedding(language: .english), contextual.hasAvailableAssets, (try? contextual.load()) != nil,
      let sentences = NLEmbedding.sentenceEmbedding(for: .english) else { fail("macOS has no language model for this on this Mac") }
let name = "macos-\(contextual.modelIdentifier.prefix(8))-\(contextual.revision)-\(sentences.revision)-\(recipe)"

func unit(_ v: [Double]) -> [Double] {
    let length = v.reduce(0) { $0 + $1 * $1 }.squareRoot()
    return length > 0 ? v.map { $0 / length } : v
}
func mean(_ all: [[Double]], _ count: Int) -> [Double] {
    var sum = [Double](repeating: 0, count: count)
    for v in all { for i in 0..<count { sum[i] += v[i] } }
    return all.isEmpty ? sum : sum.map { $0 / Double(all.count) }
}
func inContext(_ text: String) -> [Double]? {
    guard let found = try? contextual.embeddingResult(for: text, language: nil) else { return nil }
    var tokens = [[Double]]()
    found.enumerateTokenVectors(in: text.startIndex..<text.endIndex) { v, _ in tokens.append(v); return true }
    return tokens.isEmpty ? nil : mean(tokens, contextual.dimension)
}
/// The contextual model reads 256 tokens at most, so longer texts are read in pieces.
func pieces(_ text: String) -> [String] {
    var out = [""]
    for word in text.split(whereSeparator: \.isWhitespace) {
        if out[out.count - 1].count + word.count > longestPiece { out.append("") }
        out[out.count - 1] += (out[out.count - 1].isEmpty ? "" : " ") + word.prefix(longestPiece)
    }
    return out
}
let usualContext = mean(plain.compactMap(inContext), contextual.dimension)
let usualSentence = mean(plain.compactMap { sentences.vector(for: $0.lowercased()) }, sentences.dimension)

func vector(_ text: String) -> [Double] {
    var parts = [[Double]]()
    for piece in pieces(text) {
        let a = inContext(piece).map { unit(zip($0, usualContext).map { $0 - $1 }) } ?? [Double](repeating: 0, count: contextual.dimension)
        let b = sentences.vector(for: piece.lowercased()).map { unit(zip($0, usualSentence).map { $0 - $1 }) }
            ?? [Double](repeating: 0, count: sentences.dimension)
        parts.append(a + b.map { $0 * sentenceWeight })
    }
    return unit(mean(parts, contextual.dimension + sentences.dimension))
}

struct Question: Decodable {
    let input: [String]
    enum Keys: String, CodingKey { case input }
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: Keys.self)
        input = try (try? c.decode([String].self, forKey: .input)) ?? [c.decode(String.self, forKey: .input)]
    }
}

func answer(_ head: String, _ body: Data) -> (Int, String) {
    let lines = head.components(separatedBy: "\r\n")
    if lines.contains(where: { $0.lowercased().hasPrefix("origin:") }) { return (403, #"{"error":"not for web pages"}"#) }
    if lines[0].hasPrefix("GET /health ") { return (200, #"{"status":"ok","model":"\#(name)"}"#) }
    guard lines[0].hasPrefix("POST /v1/embeddings ") else { return (404, #"{"error":"not found"}"#) }
    guard let q = try? JSONDecoder().decode(Question.self, from: body), q.input.count <= mostTexts else { return (400, #"{"error":"bad request"}"#) }
    let rows = q.input.enumerated().map { i, text in
        autoreleasepool { #"{"object":"embedding","index":\#(i),"embedding":["# + vector(text).map { String(format: "%.5f", $0) }.joined(separator: ",") + "]}" }
    }
    return (200, #"{"object":"list","model":"\#(name)","data":["# + rows.joined(separator: ",") + "]}")
}

let work = DispatchQueue(label: "work")  // one at a time: the models aren't made for more
func serve(_ c: NWConnection, _ got: Data = Data()) {
    c.receive(minimumIncompleteLength: 1, maximumLength: 1 << 16) { data, _, ended, error in
        var all = got
        if let data { all.append(data) }
        func say(_ status: Int, _ text: String) {
            let out = "HTTP/1.1 \(status) \(status == 200 ? "OK" : "Error")\r\nContent-Type: application/json\r\nContent-Length: \(text.utf8.count)\r\nConnection: close\r\n\r\n" + text
            c.send(content: Data(out.utf8), completion: .contentProcessed { _ in c.cancel() })
        }
        if all.count > mostBytes { return say(413, #"{"error":"too long"}"#) }
        if let end = all.range(of: Data("\r\n\r\n".utf8)) {
            let head = String(decoding: all[..<end.lowerBound], as: UTF8.self)
            let length = head.components(separatedBy: "\r\n").first { $0.lowercased().hasPrefix("content-length:") }
                .flatMap { Int($0.dropFirst(15).trimmingCharacters(in: .whitespaces)) } ?? 0
            if length < 0 || length > mostBytes { return say(413, #"{"error":"too long"}"#) }
            if all.count - end.upperBound >= length {
                let (status, text) = answer(head, all.subdata(in: end.upperBound..<(end.upperBound + length)))
                return say(status, text)
            }
        }
        if ended || error != nil { return c.cancel() }
        serve(c, all)
    }
}

guard let port = CommandLine.arguments.dropFirst().first.flatMap(UInt16.init).flatMap(NWEndpoint.Port.init) else { fail("usage: meaning-server <port>") }
let only = NWParameters.tcp
only.requiredLocalEndpoint = .hostPort(host: "127.0.0.1", port: port)  // this Mac only
only.allowLocalEndpointReuse = true
guard let listener = try? NWListener(using: only) else { fail("can't listen on \(port)") }
listener.newConnectionHandler = { $0.start(queue: work); serve($0) }
listener.stateUpdateHandler = { if case .failed(let e) = $0 { fail("can't listen on \(port): \(e)") } }
listener.start(queue: work)
dispatchMain()
