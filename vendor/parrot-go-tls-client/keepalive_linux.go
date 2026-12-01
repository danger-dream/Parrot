package main

import (
	"syscall"

	"golang.org/x/sys/unix"
)

func tcpUserTimeout(_, _ string, raw syscall.RawConn) error {
	// Keepalive is configured by net.Dialer; Linux can additionally bound
	// unacknowledged data. An unsupported option must not prevent dialing.
	_ = raw.Control(func(fd uintptr) {
		_ = unix.SetsockoptInt(int(fd), unix.IPPROTO_TCP, unix.TCP_USER_TIMEOUT, 30_000)
	})
	return nil
}
