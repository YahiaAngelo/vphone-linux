import Combine
import Foundation
import OSLog
import SwiftUI

private let logger = Logger(subsystem: "com.vphone.windows.swiftui", category: "field-guide")

private struct Trail: Identifiable, Hashable {
    let name: String
    let symbol: String
    let summary: String

    var id: String { name }

    static let all = [
        Trail(name: "Northern Ridge", symbol: "mountain.2.fill", summary: "A steep climb to an open ridge with long views."),
        Trail(name: "Fern Hollow", symbol: "leaf.fill", summary: "A shaded path between ferns and moss-covered stones."),
        Trail(name: "Mirror Lake", symbol: "water.waves", summary: "A quiet loop along the edge of the lake."),
    ]
}

// SDK 27's @State uses an Apple host macro. These property wrappers need no macro plugin.
@MainActor
private final class Visits: ObservableObject {
    @Published var trails: Set<Trail> = []
}

@main
struct FieldGuide: App {
    var body: some Scene {
        WindowGroup {
            TrailList()
        }
    }
}

private struct TrailList: View {
    @StateObject private var visits = Visits()

    private let welcome = Bundle.module.url(forResource: "Welcome", withExtension: "txt")
        .flatMap { try? String(contentsOf: $0, encoding: .utf8) }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    ForEach(Trail.all) { trail in
                        NavigationLink(value: trail) {
                            HStack {
                                Label(trail.name, systemImage: trail.symbol)
                                if visits.trails.contains(trail) {
                                    Spacer()
                                    Image(systemName: "checkmark.circle.fill")
                                        .foregroundStyle(.green)
                                        .accessibilityLabel("Visited")
                                }
                            }
                        }
                    }
                } header: {
                    Text("Trails")
                } footer: {
                    if let welcome {
                        Text(welcome)
                    }
                }
                Section("Progress") {
                    Text("\(visits.trails.count) of \(Trail.all.count) visited")
                }
            }
            .navigationTitle("Field Guide")
            .navigationDestination(for: Trail.self) { trail in
                TrailDetail(trail: trail, visits: visits)
            }
        }
    }
}

private struct TrailDetail: View {
    let trail: Trail
    @ObservedObject var visits: Visits

    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            Image(systemName: trail.symbol)
                .font(.largeTitle)
                .foregroundStyle(.green)
                .accessibilityHidden(true)
            Text(trail.summary)
            Button(visits.trails.contains(trail) ? "Clear visit" : "Mark visited") {
                if visits.trails.contains(trail) {
                    visits.trails.remove(trail)
                } else {
                    visits.trails.insert(trail)
                }
                logger.notice("VPhoneSwiftUI: \(trail.name, privacy: .public), visited=\(visits.trails.contains(trail))")
            }
            .buttonStyle(.borderedProminent)
            Spacer()
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding()
        .navigationTitle(trail.name)
    }
}
