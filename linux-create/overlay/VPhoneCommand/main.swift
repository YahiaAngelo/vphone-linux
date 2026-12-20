// vphone-linux overlay of vphone-cli's main.swift: no boot hand-off (QEMU boots the VM).
import ArgumentParser
import Foundation

signal(SIGPIPE, SIG_IGN)
// One line at a time through a pipe too (`| tee`, Launchpad), so an error on
// stderr follows the steps that led to it instead of coming before them.
setvbuf(stdout, nil, _IOLBF, 0)
VPhoneCommand.main()
