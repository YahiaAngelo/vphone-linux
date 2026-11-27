// vphone-linux overlay of vphone-cli's main.swift: no boot hand-off (QEMU boots the VM).
import ArgumentParser
import Foundation

// Windows has no SIGPIPE: a write to a closed pipe fails with an error instead.
#if !os(Windows)
signal(SIGPIPE, SIG_IGN)
#endif
VPhoneCommand.main()
