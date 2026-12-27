//go:build !linux

package main

import "net"

func setDialerOS(d *net.Dialer) {}
