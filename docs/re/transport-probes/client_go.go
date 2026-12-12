// Minimal Go TLS client: dials the loopback capture listener and aborts.
// Offers the same ALPN a Go net/http client does (h2, http/1.1).
package main

import (
	"crypto/tls"
	"os"
)

func main() {
	port := "443"
	if len(os.Args) > 1 {
		port = os.Args[1]
	}
	conf := &tls.Config{
		InsecureSkipVerify: true,
		ServerName:         "localhost",
		NextProtos:         []string{"h2", "http/1.1"},
	}
	conn, err := tls.Dial("tcp", "127.0.0.1:"+port, conf)
	if err != nil {
		return // expected: listener captures CH then closes
	}
	conn.Close()
}
