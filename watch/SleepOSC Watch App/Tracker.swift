import CoreMotion
import Foundation
import HealthKit
import WatchConnectivity
import WatchKit

@MainActor
final class Tracker: NSObject, ObservableObject {
    static let shared = Tracker()
    static let uploadSecondsRange = 1...60
    static let maxBufferedSeconds = 30 * 60
    static let clearMovement = 0.05
    static let phoneChunkSeconds = 300

    @Published private(set) var isRunning = false
    @Published private(set) var isBusy = false
    @Published private(set) var heartRate: Double?
    @Published private(set) var lastUpload: Date?
    @Published private(set) var lastError: String?
    @Published var serverURL: String = UserDefaults.standard.string(forKey: "serverURL") ?? "" {
        didSet { UserDefaults.standard.set(serverURL, forKey: "serverURL") }
    }
    @Published private(set) var pcName: String? = UserDefaults.standard.string(forKey: "pcName") {
        didSet { UserDefaults.standard.set(pcName, forKey: "pcName") }
    }
    @Published private(set) var pcLabel: String?
    @Published private(set) var viaPhone = UserDefaults.standard.bool(forKey: "viaPhone") {
        didSet { UserDefaults.standard.set(viaPhone, forKey: "viaPhone") }
    }
    @Published var uploadSeconds: Int = UserDefaults.standard.object(forKey: "uploadInterval") as? Int ?? 0 {
        didSet { UserDefaults.standard.set(uploadSeconds, forKey: "uploadInterval") }
    }
    @Published private(set) var serverInterval = 5

    var effectiveUploadSeconds: Int {
        (uploadSeconds == 0 ? serverInterval : uploadSeconds).clamped(to: Self.uploadSecondsRange)
    }

    private let store = HKHealthStore()
    private var session: HKWorkoutSession?
    private var builder: HKLiveWorkoutBuilder?
    private let motion = CMMotionManager()
    private let motionQueue: OperationQueue = {
        let q = OperationQueue()
        q.maxConcurrentOperationCount = 1
        return q
    }()
    private var uploadLoop: Task<Void, Never>?

    private var sessionID = UUID().uuidString
    private var seq = 0
    private var events: [Batch.Event] = []
    private var hrRows: [[Double]] = []
    private var motionRows: [[Double]] = []
    private var lastHRTime = 0.0
    private var movedSinceUpload = false

    func start() async {
        guard !isRunning, !isBusy else { return }
        isBusy = true
        defer { isBusy = false }
        do {
            try await store.requestAuthorization(
                toShare: [HKObjectType.workoutType()],
                read: [HKQuantityType(.heartRate)]
            )
            let config = HKWorkoutConfiguration()
            config.activityType = .mindAndBody
            config.locationType = .indoor
            let session = try HKWorkoutSession(healthStore: store, configuration: config)

            sessionID = UUID().uuidString
            seq = 0
            hrRows.removeAll()
            motionRows.removeAll()
            events = [.init(t: Date().timeIntervalSince1970, type: "start")]

            let builder = attach(session)
            let now = Date()
            session.startActivity(with: now)
            try await builder.beginCollection(at: now)
            lastError = nil
        } catch {
            lastError = error.localizedDescription
            detach()
        }
    }

    func stop() async {
        guard let session, let builder, !isBusy else { return }
        isBusy = true
        defer { isBusy = false }
        events.append(.init(t: Date().timeIntervalSince1970, type: "stop"))
        session.end()
        try? await builder.endCollection(at: Date())
        builder.discardWorkout()
        detach()
        await upload()
    }

    func recover() {
        store.recoverActiveWorkoutSession { session, _ in
            guard let session else { return }
            Task { @MainActor in self.attach(session) }
        }
    }

    @discardableResult
    private func attach(_ session: HKWorkoutSession) -> HKLiveWorkoutBuilder {
        let builder = session.associatedWorkoutBuilder()
        if builder.dataSource == nil {
            let source = HKLiveWorkoutDataSource(healthStore: store, workoutConfiguration: session.workoutConfiguration)
            source.disableCollection(for: HKQuantityType(.activeEnergyBurned))
            source.disableCollection(for: HKQuantityType(.basalEnergyBurned))
            builder.dataSource = source
        }
        session.delegate = self
        builder.delegate = self
        self.session = session
        self.builder = builder

        WKInterfaceDevice.current().isBatteryMonitoringEnabled = true
        startMotion()
        uploadLoop?.cancel()
        uploadLoop = Task { [weak self] in
            var last = Date()
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(1))
                guard let self else { return }
                let elapsed = Date().timeIntervalSince(last)
                if elapsed >= Double(self.effectiveUploadSeconds) || (self.movedSinceUpload && elapsed >= 3) {
                    last = Date()
                    await self.upload()
                }
            }
        }
        isRunning = true
        return builder
    }

    private func detach() {
        motion.stopAccelerometerUpdates()
        uploadLoop?.cancel()
        uploadLoop = nil
        session = nil
        builder = nil
        isRunning = false
    }

    private func startMotion() {
        guard motion.isAccelerometerAvailable, !motion.isAccelerometerActive else { return }
        let bucket = SecondBucket()
        motion.accelerometerUpdateInterval = 1.0 / 25
        motion.startAccelerometerUpdates(to: motionQueue) { [weak self] data, _ in
            guard let a = data?.acceleration, let row = bucket.add(a, at: Date().timeIntervalSince1970) else { return }
            Task { @MainActor in
                guard let self else { return }
                self.motionRows.append(row)
                Self.trim(&self.motionRows)
                if row[1] > Self.clearMovement { self.movedSinceUpload = true }
            }
        }
    }

    private static func trim(_ rows: inout [[Double]]) {
        if rows.count > maxBufferedSeconds { rows.removeFirst(rows.count - maxBufferedSeconds) }
    }

    private var failedUploads = 0
    private var lastResolve = Date.distantPast
    private var liveUntil = Date.distantPast
    private var lastLiveSent = Date.distantPast

    func activateLink() {
        guard WCSession.isSupported() else { return }
        WCSession.default.delegate = self
        WCSession.default.activate()
    }

    fileprivate func apply(_ context: [String: Any]) {
        guard let url = context["serverURL"] as? String, !url.isEmpty else { return }
        serverURL = url
        pcName = context["pcName"] as? String
        if let mode = context["mode"] as? String { viaPhone = mode == "iphone" }
        failedUploads = 0
    }

    fileprivate func sendLive(force: Bool = false) {
        let link = WCSession.default
        guard Date() < liveUntil, link.activationState == .activated, link.isReachable,
              force || Date().timeIntervalSince(lastLiveSent) >= 2 else { return }
        lastLiveSent = Date()
        var update: [String: Any] = ["running": isRunning, "viaPhone": viaPhone]
        if let heartRate { update["hr"] = Int(heartRate) }
        if let pcLabel { update["label"] = pcLabel }
        if let lastUpload { update["uploaded"] = lastUpload.timeIntervalSince1970 }
        let level = WKInterfaceDevice.current().batteryLevel
        if level >= 0 { update["battery"] = Double(level) }
        if let lastError { update["error"] = lastError }
        link.sendMessage(["live": update], replyHandler: nil, errorHandler: nil)
    }

    fileprivate func setLive(_ on: Bool) {
        liveUntil = on ? Date().addingTimeInterval(60) : .distantPast
        if on { sendLive(force: true) }
    }

    private func askPhoneToResolve() {
        let link = WCSession.default
        guard link.activationState == .activated, link.isReachable,
              Date().timeIntervalSince(lastResolve) > 60 else { return }
        lastResolve = Date()
        link.sendMessage(["resolve": true], replyHandler: { reply in
            Task { @MainActor in self.apply(reply) }
        }, errorHandler: nil)
    }

    private var ingestURL: URL? {
        var text = serverURL.filter { !$0.isWhitespace }
        guard !text.isEmpty else { return nil }
        if !text.contains("://") { text = "http://" + text }
        guard let url = URL(string: text), url.host() != nil else { return nil }
        return url.appending(path: "v1/ingest")
    }

    private func upload() async {
        guard !events.isEmpty || !hrRows.isEmpty || !motionRows.isEmpty else { return }
        let url = ingestURL
        guard viaPhone || url != nil else {
            lastError = "Set the server in the iPhone app"
            return
        }
        let motionCount = viaPhone ? min(motionRows.count, Self.phoneChunkSeconds) : motionRows.count
        let cutoff = motionCount < motionRows.count ? motionRows[motionCount][0] : .infinity
        let hrCount = hrRows.prefix { $0[0] < cutoff }.count
        let level = WKInterfaceDevice.current().batteryLevel
        let batch = Batch(
            session: sessionID, seq: seq, sentAt: Date().timeIntervalSince1970,
            battery: level >= 0 ? Double(level) : nil, events: events,
            hr: Array(hrRows.prefix(hrCount)), motion: Array(motionRows.prefix(motionCount))
        )
        let eventCount = events.count
        seq += 1
        movedSinceUpload = false

        do {
            let body = try JSONEncoder().encode(batch)
            let data: Data
            if viaPhone {
                data = try await sendThroughPhone(body)
            } else {
                var req = URLRequest(url: url!)
                req.httpMethod = "POST"
                req.timeoutInterval = 20
                req.setValue("application/json", forHTTPHeaderField: "Content-Type")
                req.httpBody = body
                let (reply, response) = try await URLSession.shared.data(for: req)
                let status = (response as? HTTPURLResponse)?.statusCode ?? 0
                guard (200..<300).contains(status) else {
                    lastError = "Server returned HTTP \(status)"
                    return
                }
                data = reply
            }
            if let reply = try? JSONDecoder().decode(Reply.self, from: data) {
                serverInterval = reply.interval.clamped(to: Self.uploadSecondsRange)
                pcLabel = reply.label
            }
            failedUploads = 0
            events.removeFirst(min(eventCount, events.count))
            hrRows.removeFirst(min(hrCount, hrRows.count))
            motionRows.removeFirst(min(motionCount, motionRows.count))
            lastUpload = Date()
            lastError = nil
            sendLive(force: true)
        } catch {
            lastError = error.localizedDescription
            failedUploads += 1
            if failedUploads >= 3, !viaPhone { askPhoneToResolve() }
        }
    }

    private func sendThroughPhone(_ body: Data) async throws -> Data {
        let link = WCSession.default
        guard link.activationState == .activated, link.isReachable else { throw UploadError.phoneUnreachable }
        let reply: Data = try await withCheckedThrowingContinuation { done in
            link.sendMessageData(body, replyHandler: { done.resume(returning: $0) },
                                 errorHandler: { done.resume(throwing: $0) })
        }
        guard !reply.isEmpty else { throw UploadError.pcUnreachableFromPhone }
        return reply
    }
}

private enum UploadError: LocalizedError {
    case phoneUnreachable, pcUnreachableFromPhone

    var errorDescription: String? {
        switch self {
        case .phoneUnreachable: "iPhone not reachable"
        case .pcUnreachableFromPhone: "iPhone can't reach the server"
        }
    }
}

extension Tracker: WCSessionDelegate {
    nonisolated func session(_ session: WCSession, activationDidCompleteWith state: WCSessionActivationState, error: Error?) {
        let context = session.receivedApplicationContext
        Task { @MainActor in self.apply(context) }
    }

    nonisolated func session(_ session: WCSession, didReceiveApplicationContext context: [String: Any]) {
        Task { @MainActor in self.apply(context) }
    }

    nonisolated func session(_ session: WCSession, didReceiveMessage message: [String: Any]) {
        guard let on = message["liveRequest"] as? Bool else { return }
        Task { @MainActor in self.setLive(on) }
    }
}

extension Tracker: HKWorkoutSessionDelegate {
    nonisolated func workoutSession(
        _ workoutSession: HKWorkoutSession,
        didChangeTo toState: HKWorkoutSessionState,
        from fromState: HKWorkoutSessionState,
        date: Date
    ) {
        guard toState == .ended || toState == .stopped else { return }
        Task { @MainActor in
            if self.session === workoutSession { self.detach() }
        }
    }

    nonisolated func workoutSession(_ workoutSession: HKWorkoutSession, didFailWithError error: Error) {
        Task { @MainActor in self.lastError = error.localizedDescription }
    }
}

extension Tracker: HKLiveWorkoutBuilderDelegate {
    nonisolated func workoutBuilderDidCollectEvent(_ workoutBuilder: HKLiveWorkoutBuilder) {}

    nonisolated func workoutBuilder(_ workoutBuilder: HKLiveWorkoutBuilder, didCollectDataOf collectedTypes: Set<HKSampleType>) {
        let type = HKQuantityType(.heartRate)
        guard collectedTypes.contains(type),
              let stats = workoutBuilder.statistics(for: type),
              let quantity = stats.mostRecentQuantity(),
              let interval = stats.mostRecentQuantityDateInterval()
        else { return }
        let bpm = quantity.doubleValue(for: .count().unitDivided(by: .minute()))
        let t = interval.start.timeIntervalSince1970
        Task { @MainActor in
            self.heartRate = bpm
            self.sendLive()
            guard t > self.lastHRTime else { return }
            self.lastHRTime = t
            self.hrRows.append([t, bpm.rounded()])
            Self.trim(&self.hrRows)
        }
    }
}

private final class SecondBucket {
    private var second = 0
    private var n = 0
    private var sum = 0.0, peak = 0.0, x = 0.0, y = 0.0, z = 0.0

    func add(_ a: CMAcceleration, at t: Double) -> [Double]? {
        var finished: [Double]?
        if Int(t) != second {
            if n > 0 {
                let c = Double(n)
                finished = [Double(second)] + [sum / c, peak, x / c, y / c, z / c].map { ($0 * 10_000).rounded() / 10_000 }
            }
            second = Int(t)
            n = 0
            sum = 0; peak = 0; x = 0; y = 0; z = 0
        }
        let dev = abs((a.x * a.x + a.y * a.y + a.z * a.z).squareRoot() - 1)
        n += 1
        sum += dev
        peak = max(peak, dev)
        x += a.x; y += a.y; z += a.z
        return finished
    }
}

extension Comparable {
    func clamped(to range: ClosedRange<Self>) -> Self { min(max(self, range.lowerBound), range.upperBound) }
}

private struct Reply: Decodable {
    let interval: Int
    let label: String?
}

struct Batch: Encodable {
    let v = 1
    let client = Client.current
    let session: String
    let seq: Int
    let sentAt: Double
    let battery: Double?
    let events: [Event]
    let hr: [[Double]]
    let motion: [[Double]]

    struct Event: Encodable {
        let t: Double
        let type: String
    }

    struct Client: Encodable {
        let version: String
        let build: String
        let os: String
        let model: String

        static let current: Client = {
            let info = Bundle.main.infoDictionary
            let v = ProcessInfo.processInfo.operatingSystemVersion
            var sys = utsname()
            uname(&sys)
            let model = withUnsafeBytes(of: &sys.machine) { String(decoding: $0.prefix { $0 != 0 }, as: UTF8.self) }
            return Client(
                version: info?["CFBundleShortVersionString"] as? String ?? "?",
                build: info?["CFBundleVersion"] as? String ?? "?",
                os: "\(v.majorVersion).\(v.minorVersion).\(v.patchVersion)",
                model: model
            )
        }()
    }
}
