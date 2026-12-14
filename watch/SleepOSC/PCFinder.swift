import Darwin
import Network
import Foundation

struct FoundPC: Identifiable, Hashable, Codable {
    var id: String { url }
    let name: String
    let url: String

    var host: String { URL(string: url)?.host() ?? url }
}

enum PCFinder {
    static let port = 8787

    static func discover() async -> [FoundPC] {
        let announced = await verified(browse(for: 1.5))
        return announced.isEmpty ? await scan() : announced
    }

    static func check(_ typed: String) async -> FoundPC? {
        var text = typed.filter { !$0.isWhitespace }
        if !text.contains("://") { text = "http://" + text }
        guard let url = URL(string: text), let host = url.host(), !host.isEmpty else { return nil }
        let session = quickSession(timeout: 4)
        if url.scheme != "https", let pc = await probe(host, port: url.port ?? port, session: session) {
            return pc
        }
        let httpsPort = url.port == port ? nil : url.port
        return await probe(host, port: httpsPort, scheme: "https", session: session)
    }

    private static func verified(_ candidates: [FoundPC]) async -> [FoundPC] {
        let session = quickSession()
        return await withTaskGroup(of: FoundPC?.self) { group in
            for pc in Set(candidates) {
                group.addTask {
                    guard let url = URL(string: pc.url), let host = url.host() else { return nil }
                    return await probe(host, port: url.port ?? port, session: session)
                }
            }
            var alive: [String: FoundPC] = [:]
            for await pc in group { if let pc { alive[pc.url] = pc } }
            return alive.values.sorted { $0.name < $1.name }
        }
    }

    private static func quickSession(timeout: TimeInterval = 1.5) -> URLSession {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = timeout
        return URLSession(configuration: config)
    }

    static func browse(for seconds: Double) async -> [FoundPC] {
        final class Results: @unchecked Sendable { var byURL: [String: FoundPC] = [:] }
        let results = Results()
        let browser = NWBrowser(for: .bonjourWithTXTRecord(type: "_sleeposc._tcp", domain: nil), using: .tcp)
        browser.browseResultsChangedHandler = { current, _ in
            for result in current {
                guard case let .bonjour(txt) = result.metadata, let url = txt["url"] else { continue }
                var name = txt["name"] ?? url
                if case let .service(serviceName, _, _, _) = result.endpoint, txt["name"] == nil { name = serviceName }
                results.byURL[url] = FoundPC(name: name, url: url)
            }
        }
        browser.start(queue: .main)
        try? await Task.sleep(for: .seconds(seconds))
        browser.cancel()
        return await MainActor.run { results.byURL.values.sorted { $0.name < $1.name } }
    }

    static func scan() async -> [FoundPC] {
        guard let (ip, mask) = wifiIPv4() else { return [] }
        let network = ip & mask
        let hostCount = min(~mask, 1023)
        let candidates = (1..<hostCount).map { network | $0 }.filter { $0 != ip }

        let session = quickSession()
        return await withTaskGroup(of: FoundPC?.self) { group in
            var pending = candidates.makeIterator()
            for _ in 0..<32 {
                guard let address = pending.next() else { break }
                group.addTask { await probe(dotted(address), session: session) }
            }
            var found: [FoundPC] = []
            for await pc in group {
                if let pc { found.append(pc) }
                if let address = pending.next() {
                    group.addTask { await probe(dotted(address), session: session) }
                }
            }
            return found.sorted { $0.name < $1.name }
        }
    }

    private struct Identity: Decodable {
        let app: String
        let name: String
    }

    private static func probe(_ host: String, port: Int? = port, scheme: String = "http",
                              session: URLSession) async -> FoundPC? {
        let base = "\(scheme)://\(host)" + (port.map { ":\($0)" } ?? "")
        guard let url = URL(string: base + "/healthz"),
              let (data, _) = try? await session.data(from: url),
              let id = try? JSONDecoder().decode(Identity.self, from: data),
              id.app == "SleepOSC"
        else { return nil }
        return FoundPC(name: id.name, url: base)
    }

    private static func wifiIPv4() -> (UInt32, UInt32)? {
        var list: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&list) == 0, let first = list else { return nil }
        defer { freeifaddrs(list) }
        for entry in sequence(first: first, next: { $0.pointee.ifa_next }) {
            let ifa = entry.pointee
            guard String(cString: ifa.ifa_name) == "en0",
                  let addr = ifa.ifa_addr, addr.pointee.sa_family == UInt8(AF_INET),
                  let mask = ifa.ifa_netmask
            else { continue }
            let value = { (p: UnsafeMutablePointer<sockaddr>) in
                p.withMemoryRebound(to: sockaddr_in.self, capacity: 1) { UInt32(bigEndian: $0.pointee.sin_addr.s_addr) }
            }
            return (value(addr), value(mask))
        }
        return nil
    }

    private static func dotted(_ ip: UInt32) -> String {
        "\(ip >> 24 & 255).\(ip >> 16 & 255).\(ip >> 8 & 255).\(ip & 255)"
    }
}
