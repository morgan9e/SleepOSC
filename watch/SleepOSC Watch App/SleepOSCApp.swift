import SwiftUI
import WatchKit

@main
struct SleepOSCApp: App {
    @WKApplicationDelegateAdaptor private var appDelegate: AppDelegate

    init() {
        Tracker.shared.activateLink()
    }

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environmentObject(Tracker.shared)
        }
    }
}

final class AppDelegate: NSObject, WKApplicationDelegate {
    func handleActiveWorkoutRecovery() {
        Task { @MainActor in Tracker.shared.recover() }
    }
}

struct ContentView: View {
    @EnvironmentObject private var tracker: Tracker

    var body: some View {
        NavigationStack {
            VStack {
                Spacer(minLength: 0)
                if tracker.isRunning {
                    HStack(alignment: .firstTextBaseline, spacing: 4) {
                        Image(systemName: "heart.fill")
                            .font(.title3)
                            .foregroundStyle(.red)
                            .symbolEffect(.pulse)
                        Text(tracker.heartRate.map { "\(Int($0))" } ?? "--")
                            .font(.system(size: 48, weight: .semibold, design: .rounded))
                            .monospacedDigit()
                            .contentTransition(.numericText())
                    }
                    UploadStatus()
                } else {
                    Image(systemName: "moon.stars.fill")
                        .font(.system(size: 44))
                        .foregroundStyle(Color(red: 1, green: 0.91, blue: 0.66))
                }
                Spacer(minLength: 0)
                Button(tracker.isRunning ? "Stop" : "Start") {
                    Task { tracker.isRunning ? await tracker.stop() : await tracker.start() }
                }
                .buttonStyle(.borderedProminent)
                .tint(tracker.isRunning ? .red : .indigo)
                .disabled(tracker.isBusy)
            }
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    NavigationLink {
                        SettingsView()
                    } label: {
                        Image(systemName: "gearshape.fill")
                    }
                }
            }
        }
    }
}

private struct UploadStatus: View {
    @EnvironmentObject private var tracker: Tracker
    @Environment(\.isLuminanceReduced) private var dimmed

    var body: some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            let age = tracker.lastUpload.map { context.date.timeIntervalSince($0) }
            HStack(spacing: 5) {
                Circle()
                    .fill(color(age))
                    .frame(width: 6, height: 6)
                if !dimmed {
                    Text(text(age))
                }
            }
            .font(.footnote.monospacedDigit())
            .foregroundStyle(.secondary)
        }
    }

    private func text(_ age: TimeInterval?) -> String {
        guard let age else { return "--" }
        return age < 60 ? "\(Int(age)) s" : "\(Int(age / 60)) min"
    }

    private func color(_ age: TimeInterval?) -> Color {
        guard let age else { return tracker.lastError == nil ? .gray : .orange }
        let overdue = age > max(20, 3 * Double(tracker.effectiveUploadSeconds))
        return tracker.lastError != nil || overdue ? .orange : .green
    }
}

struct SettingsView: View {
    @EnvironmentObject private var tracker: Tracker

    var body: some View {
        Form {
            Section {
                if let name = tracker.pcName, !tracker.serverURL.isEmpty {
                    NavigationLink { AddressView() } label: { LabeledContent("Server", value: name) }
                    LabeledContent("Sends", value: tracker.viaPhone ? "Through iPhone" : "Directly")
                } else {
                    Text("Set the server in the iPhone app")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                    NavigationLink("Enter address") { AddressView() }
                }
            }
            Picker("Interval", selection: $tracker.uploadSeconds) {
                ForEach([0, 1, 2, 5, 10, 15, 30, 60], id: \.self) { Text($0 == 0 ? "Auto" : "\($0) s").tag($0) }
            }
            if let error = tracker.lastError {
                Text(error)
                    .font(.footnote)
                    .foregroundStyle(.orange)
            }
        }
        .navigationTitle("Settings")
    }
}

private struct AddressView: View {
    @EnvironmentObject private var tracker: Tracker

    var body: some View {
        Form {
            TextField("Address", text: $tracker.serverURL)
                .textContentType(.URL)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .disabled(tracker.isRunning)
            Text(tracker.isRunning ? "Stop tracking to change it." : "Set by the iPhone app.")
                .font(.footnote)
                .foregroundStyle(.secondary)
        }
        .navigationTitle(tracker.pcName ?? "Server")
    }
}
