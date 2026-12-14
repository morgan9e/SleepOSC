import Foundation
import WatchConnectivity

enum SendMode: String, CaseIterable, Identifiable {
    case direct
    case iphone

    var id: String { rawValue }
    var label: String { self == .direct ? "Direct" : "Through iPhone" }
}

struct LiveStatus {
    let hr: Int?
    let label: String?
    let uploaded: Date?
    let battery: Double?
    let running: Bool
    let error: String?
    let received: Date
}

@MainActor
final class WatchLink: NSObject, ObservableObject {
    static let shared = WatchLink()

    @Published private(set) var current: FoundPC? = {
        UserDefaults.standard.data(forKey: "currentPC").flatMap { try? JSONDecoder().decode(FoundPC.self, from: $0) }
    }()
    @Published var mode = SendMode(rawValue: UserDefaults.standard.string(forKey: "sendMode") ?? "") ?? .direct {
        didSet {
            UserDefaults.standard.set(mode.rawValue, forKey: "sendMode")
            pushToWatch()
        }
    }
    @Published private(set) var live: LiveStatus?
    private var livePings: Task<Void, Never>?
    @Published private(set) var watchAppInstalled = false
    @Published private(set) var lastError: String?

    func activate() {
        #if DEBUG
        if ProcessInfo.processInfo.environment["SLEEPOSC_SAMPLE"] == "1" {
            live = LiveStatus(hr: 58, label: "Sleeping", uploaded: Date().addingTimeInterval(-3),
                              battery: 0.81, running: true, error: nil, received: .distantFuture)
        }
        #endif
        guard WCSession.isSupported() else { return }
        WCSession.default.delegate = self
        WCSession.default.activate()
    }

    func send(_ pc: FoundPC) {
        current = pc
        UserDefaults.standard.set(try? JSONEncoder().encode(pc), forKey: "currentPC")
        pushToWatch()
    }

    private func pushToWatch() {
        guard let pc = current else { return }
        do {
            try WCSession.default.updateApplicationContext(["serverURL": pc.url, "pcName": pc.name, "mode": mode.rawValue])
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    func setForeground(_ active: Bool) {
        livePings?.cancel()
        guard active else { return requestLive(false) }
        livePings = Task { [weak self] in
            while !Task.isCancelled {
                self?.requestLive(true)
                try? await Task.sleep(for: .seconds(20))
            }
        }
    }

    private func requestLive(_ on: Bool) {
        let session = WCSession.default
        guard session.activationState == .activated, session.isReachable else { return }
        session.sendMessage(["liveRequest": on], replyHandler: nil, errorHandler: nil)
    }

    private func resolveAgain() async -> FoundPC? {
        let found = await PCFinder.discover()
        let pick = found.first { $0.name == current?.name } ?? (found.count == 1 ? found.first : nil)
        if let pick { send(pick) }
        return pick
    }

    fileprivate func forward(_ batch: Data) async -> Data? {
        if let reply = await post(batch) { return reply }
        guard await resolveAgain() != nil else { return nil }
        return await post(batch)
    }

    private func post(_ batch: Data) async -> Data? {
        guard let pc = current, let url = URL(string: pc.url)?.appending(path: "v1/ingest") else { return nil }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 10
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = batch
        guard let (data, response) = try? await URLSession.shared.data(for: req),
              (200..<300).contains((response as? HTTPURLResponse)?.statusCode ?? 0)
        else { return nil }
        return data
    }
}

extension WatchLink: WCSessionDelegate {
    nonisolated func session(_ session: WCSession, activationDidCompleteWith state: WCSessionActivationState, error: Error?) {
        let installed = session.isWatchAppInstalled
        Task { @MainActor in self.watchAppInstalled = installed }
    }

    nonisolated func sessionWatchStateDidChange(_ session: WCSession) {
        let installed = session.isWatchAppInstalled
        Task { @MainActor in self.watchAppInstalled = installed }
    }

    nonisolated func sessionDidBecomeInactive(_ session: WCSession) {}

    nonisolated func sessionDidDeactivate(_ session: WCSession) {
        session.activate()
    }

    nonisolated func session(_ session: WCSession, didReceiveMessage message: [String: Any],
                             replyHandler: @escaping ([String: Any]) -> Void) {
        guard message["resolve"] != nil else { return replyHandler([:]) }
        Task { @MainActor in
            if let pc = await self.resolveAgain() {
                replyHandler(["serverURL": pc.url, "pcName": pc.name])
            } else {
                replyHandler([:])
            }
        }
    }

    nonisolated func session(_ session: WCSession, didReceiveMessage message: [String: Any]) {
        guard let update = message["live"] as? [String: Any] else { return }
        let status = LiveStatus(
            hr: update["hr"] as? Int,
            label: update["label"] as? String,
            uploaded: (update["uploaded"] as? Double).map { Date(timeIntervalSince1970: $0) },
            battery: update["battery"] as? Double,
            running: update["running"] as? Bool ?? false,
            error: update["error"] as? String,
            received: Date()
        )
        Task { @MainActor in self.live = status }
    }

    nonisolated func session(_ session: WCSession, didReceiveMessageData messageData: Data,
                             replyHandler: @escaping (Data) -> Void) {
        Task { @MainActor in
            replyHandler(await self.forward(messageData) ?? Data())
        }
    }
}
