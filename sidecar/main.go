// Command sidecar performs HTTP/2 requests handed to it over a framed
// stdin/stdout protocol and streams response bytes back unbuffered.
//
// Framing: uint32 big-endian length, then that many bytes.
//
//	client -> sidecar: one JSON request frame, repeated per request.
//	sidecar -> client: JSON meta frame, then raw body frames, then a
//	                   zero-length frame (end of stream). Errors replace the
//	                   meta frame with {"id":N,"type":"error","message":...}.
//
// Long-lived by design: the process keeps TLS sessions and an http.Client
// across requests and exits on stdin EOF (which also makes spawn-per-request
// work without a second code path).
package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"runtime"
	"time"
)

type request struct {
	ID        int64       `json:"id"`
	URL       string      `json:"url"`
	Method    string      `json:"method"`
	Headers   [][2]string `json:"headers"`
	BodyB64   string      `json:"body_b64"`
	TimeoutMS int         `json:"timeout_ms"`
}

type meta struct {
	ID      int64       `json:"id"`
	Type    string      `json:"type"`
	Status  int         `json:"status,omitempty"`
	Proto   string      `json:"proto,omitempty"`
	Headers [][2]string `json:"headers,omitempty"`
	Message string      `json:"message,omitempty"`
}

func writeFrame(w io.Writer, b []byte) error {
	var hdr [4]byte
	binary.BigEndian.PutUint32(hdr[:], uint32(len(b)))
	if _, err := w.Write(hdr[:]); err != nil {
		return err
	}
	if len(b) == 0 {
		return nil
	}
	_, err := w.Write(b)
	return err
}

func writeJSON(w io.Writer, v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	return writeFrame(w, b)
}

func readFrame(r io.Reader) ([]byte, error) {
	var hdr [4]byte
	if _, err := io.ReadFull(r, hdr[:]); err != nil {
		return nil, err
	}
	n := binary.BigEndian.Uint32(hdr[:])
	if n > 64<<20 {
		return nil, fmt.Errorf("frame too large: %d", n)
	}
	b := make([]byte, n)
	if _, err := io.ReadFull(r, b); err != nil {
		return nil, err
	}
	return b, nil
}

func main() {
	timeout := flag.Duration("timeout", 300*time.Second, "default per-request timeout")
	insecure := flag.Bool("insecure", false, "skip TLS verification (loopback capture probes only)")
	version := flag.Bool("version", false, "print the Go toolchain version this binary was built with and exit")
	flag.Parse()
	if *version {
		fmt.Printf("agy-sidecar %s\n", runtime.Version())
		return
	}

	// Official http1Transport: http.DefaultTransport clone, our dialer, no proxy,
	// ALPN http/1.1 only, every idle connection kept per host.
	tr := http.DefaultTransport.(*http.Transport).Clone()
	tr.Proxy = nil
	tr.DialContext = upstreamDialer().DialContext
	tr.ForceAttemptHTTP2 = false
	tr.TLSNextProto = map[string]func(string, *tls.Conn) http.RoundTripper{}
	tr.TLSClientConfig = &tls.Config{NextProtos: []string{"http/1.1"}}
	tr.MaxIdleConnsPerHost = tr.MaxIdleConns
	if *insecure {
		tr.TLSClientConfig.InsecureSkipVerify = true
	}
	client := &http.Client{Transport: tr}
	out := os.Stdout

	for {
		frame, err := readFrame(os.Stdin)
		if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) {
			return
		}
		if err != nil {
			fmt.Fprintln(os.Stderr, "read:", err)
			os.Exit(1)
		}
		var req request
		if err := json.Unmarshal(frame, &req); err != nil {
			fmt.Fprintln(os.Stderr, "bad request frame:", err)
			os.Exit(1)
		}
		if err := do(client, out, req, *timeout); err != nil {
			fmt.Fprintln(os.Stderr, "request:", err)
			// A transport failure is reported to the caller; a broken stdout
			// pipe means nobody is listening, so stop.
			if errors.Is(err, io.ErrClosedPipe) {
				return
			}
		}
	}
}

func do(client *http.Client, out io.Writer, req request, def time.Duration) error {
	body, err := base64.StdEncoding.DecodeString(req.BodyB64)
	if err != nil {
		return writeJSON(out, meta{ID: req.ID, Type: "error", Message: "bad body_b64: " + err.Error()})
	}
	d := def
	if req.TimeoutMS > 0 {
		d = time.Duration(req.TimeoutMS) * time.Millisecond
	}
	ctx, cancel := context.WithTimeout(context.Background(), d)
	defer cancel()

	var rdr io.Reader
	if body != nil {
		rdr = bytes.NewReader(body)
	}
	hreq, err := http.NewRequestWithContext(ctx, req.Method, req.URL, rdr)
	if err != nil {
		return writeJSON(out, meta{ID: req.ID, Type: "error", Message: err.Error()})
	}
	for _, kv := range req.Headers {
		hreq.Header.Add(kv[0], kv[1])
	}
	resp, err := client.Do(hreq)
	if err != nil {
		return writeJSON(out, meta{ID: req.ID, Type: "error", Message: err.Error()})
	}
	defer resp.Body.Close()

	hs := make([][2]string, 0, len(resp.Header))
	for k, vv := range resp.Header {
		for _, v := range vv {
			hs = append(hs, [2]string{k, v})
		}
	}
	if err := writeJSON(out, meta{ID: req.ID, Type: "head", Status: resp.StatusCode, Proto: resp.Proto, Headers: hs}); err != nil {
		return err
	}
	buf := make([]byte, 32<<10)
	for {
		n, rerr := resp.Body.Read(buf)
		if n > 0 {
			if werr := writeFrame(out, buf[:n]); werr != nil {
				return werr
			}
		}
		if rerr == io.EOF {
			break
		}
		if rerr != nil {
			// Mid-stream failure after headers: surface it in-band, then end.
			_ = writeJSON(out, meta{ID: req.ID, Type: "error", Message: "stream: " + rerr.Error()})
			break
		}
	}
	return writeFrame(out, nil)
}
