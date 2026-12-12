// Go HTTP/2 client: sends a POST with fixed headers so the server can record
// the on-wire header order Go's h2 transport produces.
package main

import (
	"crypto/tls"
	"io"
	"net/http"
	"os"
	"strings"
)

func main() {
	port := os.Args[1]
	tr := &http.Transport{
		TLSClientConfig:   &tls.Config{InsecureSkipVerify: true},
		ForceAttemptHTTP2: true,
	}
	c := &http.Client{Transport: tr}
	req, _ := http.NewRequest("POST", "https://127.0.0.1:"+port+"/v1internal:streamGenerateContent?alt=sse",
		strings.NewReader(`{"probe":true}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	req.Header.Set("User-Agent", "antigravity/hub/2.40.0 (aidev_client; os_type=darwin; arch=arm64)")
	req.Header.Set("X-Goog-Api-Client", "gl-go/1.27.1")
	resp, err := c.Do(req)
	if err != nil {
		return
	}
	io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
}
