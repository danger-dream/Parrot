//go:build !linux

package main

import "syscall"

func tcpUserTimeout(_, _ string, _ syscall.RawConn) error { return nil }
