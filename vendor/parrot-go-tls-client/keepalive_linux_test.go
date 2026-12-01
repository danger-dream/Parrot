package main

import (
	"context"
	"net"
	"testing"

	"golang.org/x/sys/unix"
)

func TestResolvedDialerTCPKeepalive(t *testing.T) {
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	conn, err := (&resolvedDialer{}).DialContext(context.Background(), "tcp", ln.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	raw, err := conn.(*net.TCPConn).SyscallConn()
	if err != nil {
		t.Fatal(err)
	}
	err = raw.Control(func(fd uintptr) {
		for _, opt := range []struct{ level, name, want int }{
			{unix.SOL_SOCKET, unix.SO_KEEPALIVE, 1},
			{unix.IPPROTO_TCP, unix.TCP_KEEPIDLE, 15},
			{unix.IPPROTO_TCP, unix.TCP_KEEPINTVL, 5},
			{unix.IPPROTO_TCP, unix.TCP_KEEPCNT, 3},
			{unix.IPPROTO_TCP, unix.TCP_USER_TIMEOUT, 30_000},
		} {
			got, err := unix.GetsockoptInt(int(fd), opt.level, opt.name)
			if err != nil || got != opt.want {
				t.Errorf("socket option (%d, %d) = %d, %v; want %d", opt.level, opt.name, got, err, opt.want)
			}
		}
	})
	if err != nil {
		t.Fatal(err)
	}
}
