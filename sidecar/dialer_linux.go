package main

import (
	"net"
	"syscall"
)

// TCP_USER_TIMEOUT is 18 on Linux; the syscall package does not export it.
const tcpUserTimeout = 45 * 1000 // ms: idle 30s + interval 5s * count 3

func setDialerOS(d *net.Dialer) {
	d.Control = func(network, address string, c syscall.RawConn) error {
		var serr error
		if err := c.Control(func(fd uintptr) {
			serr = syscall.SetsockoptInt(int(fd), syscall.IPPROTO_TCP, 18, tcpUserTimeout)
		}); err != nil {
			return err
		}
		return serr
	}
}
