import SwiftUI

@main
struct SleepOSCApp: App {
    init() {
        WatchLink.shared.activate()
    }

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environmentObject(WatchLink.shared)
        }
    }
}

struct ContentView: View {
    @EnvironmentObject private var link: WatchLink
    @Environment(\.scenePhase) private var scenePhase
    @State private var found: [FoundPC] = []
    @State private var scanning = false
    @State private var addingManually = false
    @State private var manualAddress = ""
    @State private var checkingAddress: String?
    @State private var manualError: String?

    var body: some View {
        NavigationStack {
            List {
                Section {
                    LiveCard(status: link.live)
                }

                Section {
                    if let pc = link.current {
                        LabeledContent("Watch sends to") {
                            VStack(alignment: .trailing) {
                                Text(pc.name)
                                Text(pc.host).font(.caption.monospaced()).foregroundStyle(.secondary)
                            }
                        }
                    } else {
                        Text("Pick a server below.")
                            .foregroundStyle(.secondary)
                    }
                    Picker("Send data", selection: $link.mode) {
                        ForEach(SendMode.allCases) { Text($0.label).tag($0) }
                    }
                    if !link.watchAppInstalled {
                        Label("Watch app not installed", systemImage: "applewatch")
                            .foregroundStyle(.orange)
                    }
                    if let error = link.lastError {
                        Text(error).font(.footnote).foregroundStyle(.red)
                    }
                }

                Section {
                    ForEach(found) { pc in
                        Button {
                            link.send(pc)
                        } label: {
                            HStack {
                                VStack(alignment: .leading) {
                                    Text(pc.name).foregroundStyle(.primary)
                                    Text(pc.host).font(.caption.monospaced()).foregroundStyle(.secondary)
                                }
                                Spacer()
                                if link.current == pc {
                                    Image(systemName: "checkmark").foregroundStyle(.tint)
                                }
                            }
                        }
                    }
                    if scanning {
                        HStack {
                            ProgressView()
                            Text("Searching…").foregroundStyle(.secondary)
                        }
                    } else if found.isEmpty {
                        Text("No server found")
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                    }
                    if let address = checkingAddress {
                        HStack {
                            ProgressView()
                            Text("Checking \(address)…").foregroundStyle(.secondary)
                        }
                    }
                    Button("Add manually") {
                        manualError = nil
                        addingManually = true
                    }
                    .foregroundStyle(.tint.secondary)
                    .disabled(checkingAddress != nil)
                    if let manualError {
                        Text(manualError).font(.footnote).foregroundStyle(.red)
                    }
                } header: {
                    Text("Servers")
                }
            }
            .contentMargins(.top, 12, for: .scrollContent)
            .listSectionSpacing(16)
            .navigationTitle("SleepOSC")
            .alert("Add server", isPresented: $addingManually) {
                TextField("192.168.0.2", text: $manualAddress)
                    .keyboardType(.numbersAndPunctuation)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                Button("Add") { Task { await addManually() } }
                Button("Cancel", role: .cancel) {}
            } message: {
                Text("The server's IP address")
            }
            .task { await scan() }
            .refreshable { await scan() }
            .onChange(of: scenePhase, initial: true) { _, phase in
                link.setForeground(phase == .active)
            }
        }
    }

    private func addManually() async {
        let address = manualAddress.trimmingCharacters(in: .whitespaces)
        guard !address.isEmpty, checkingAddress == nil else { return }
        checkingAddress = address
        defer { checkingAddress = nil }
        if let pc = await PCFinder.check(address) {
            if !found.contains(pc) { found.append(pc) }
            link.send(pc)
            manualAddress = ""
        } else {
            manualError = "No answer from \(address)"
        }
    }

    private func scan() async {
        guard !scanning else { return }
        scanning = true
        found = await PCFinder.discover()
        scanning = false
        if found.count == 1, link.current == nil, let only = found.first {
            link.send(only)
        }
    }
}

private struct LiveCard: View {
    let status: LiveStatus?

    var body: some View {
        TimelineView(.periodic(from: .now, by: 5)) { context in
            if let status, context.date.timeIntervalSince(status.received) < 60 {
                VStack(alignment: .leading, spacing: 4) {
                    HStack(alignment: .firstTextBaseline) {
                        Text(status.running ? status.label ?? "Waiting for server" : "Not tracking")
                            .font(.title3.weight(.semibold))
                        Spacer()
                        HStack(alignment: .firstTextBaseline, spacing: 4) {
                            Image(systemName: "heart.fill")
                                .font(.title3)
                                .foregroundStyle(.red)
                            Text(status.hr.map(String.init) ?? "--")
                                .font(.system(.largeTitle, design: .rounded, weight: .semibold))
                                .monospacedDigit()
                            Text("BPM")
                                .font(.footnote.weight(.semibold))
                                .foregroundStyle(.secondary)
                        }
                    }
                    HStack {
                        if let uploaded = status.uploaded {
                            Text("Sent \(uploaded, style: .relative) ago")
                        }
                        Spacer()
                        if let battery = status.battery {
                            HStack(spacing: 2) {
                                Image(systemName: "applewatch")
                                Text("\(Int(battery * 100))%")
                            }
                        }
                    }
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    if let error = status.error {
                        Text(error).font(.footnote).foregroundStyle(.orange)
                    }
                }
            } else {
                Text("Not tracking")
                    .foregroundStyle(.secondary)
            }
        }
    }
}
