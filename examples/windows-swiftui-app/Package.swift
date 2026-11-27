// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "VPhoneSwiftUI",
    platforms: [.iOS(.v17)],
    targets: [
        .executableTarget(name: "VPhoneSwiftUI", resources: [.copy("Resources/Welcome.txt")]),
    ]
)
