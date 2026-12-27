package main

import (
	"net"
	"time"
)

// Official upstream dial: 30s connect timeout, keepalive probes after 30s idle,
// then every 5s, 3 unanswered probes dead.
const (
	upstreamDialTimeout       = 30 * time.Second
	upstreamKeepAliveIdle     = 30 * time.Second
	upstreamKeepAliveInterval = 5 * time.Second
	upstreamKeepAliveCount    = 3
)

func upstreamDialer() *net.Dialer {
	d := &net.Dialer{
		Timeout: upstreamDialTimeout,
		KeepAliveConfig: net.KeepAliveConfig{
			Enable:   true,
			Idle:     upstreamKeepAliveIdle,
			Interval: upstreamKeepAliveInterval,
			Count:    upstreamKeepAliveCount,
		},
	}
	setDialerOS(d)
	return d
}
