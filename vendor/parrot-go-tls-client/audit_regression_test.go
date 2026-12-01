// Local-only regression fixtures adapted from the independent native audit.
package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func auditDrain(t *testing.T, s *requestState) ([]event, event) {
	t.Helper()
	var es []event
	until := time.Now().Add(5 * time.Second)
	for time.Now().Before(until) {
		e := s.poll(10 * time.Millisecond)
		if e.Kind == "error" || e.Kind == "eof" {
			return es, e
		}
		if e.Kind != "pending" {
			es = append(es, e)
		}
	}
	t.Fatal("drain stalled")
	return nil, event{}
}
func auditRawH1(t *testing.T, nextProtos []string, handler func(net.Conn)) (string, clientConfig, *atomic.Int64) {
	t.Helper()
	base := httptest.NewUnstartedServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	base.StartTLS()
	cert := base.TLS.Certificates[0]
	cfg := clientConfig{CAPEM: string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: base.Certificate().Raw}))}
	base.Close()
	ln, err := tls.Listen("tcp", "127.0.0.1:0", &tls.Config{Certificates: []tls.Certificate{cert}, NextProtos: nextProtos})
	if err != nil {
		t.Fatal(err)
	}
	var active sync.Map
	count := new(atomic.Int64)
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			c, e := ln.Accept()
			if e != nil {
				return
			}
			count.Add(1)
			active.Store(c, true)
			go func() {
				defer active.Delete(c)
				defer c.Close()
				c.SetDeadline(time.Now().Add(5 * time.Second))
				handler(c)
			}()
		}
	}()
	t.Cleanup(func() { ln.Close(); active.Range(func(k, v any) bool { k.(net.Conn).Close(); return true }); <-done })
	return "https://" + ln.Addr().String(), cfg, count
}
func TestAuditLargeResponseAndRawHeaders(t *testing.T) {
	block := bytes.Repeat([]byte("abcdefgh12345678"), 1<<16)
	const blocks = 12
	url, cfg := localServer(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Accept-Encoding") != "" {
			t.Error("automatic compression")
		}
		w.Header().Add("X-Dupe", "one")
		w.Header().Add("X-Dupe", "two")
		for i := 0; i < blocks; i++ {
			if _, e := w.Write(block); e != nil {
				return
			}
		}
	})
	s := requestFor(t, cfg, requestIn{Method: "GET", URL: url, Timeout: 4, ReadTimeout: 1})
	es, end := auditDrain(t, s)
	if end.Kind != "eof" {
		t.Fatal(end)
	}
	var all []byte
	dupes := 0
	for _, e := range es {
		all = append(all, e.Data...)
		for _, h := range e.Headers {
			if h[0] == "X-Dupe" {
				dupes++
			}
		}
	}
	if len(all) != len(block)*blocks || !bytes.Equal(all, bytes.Repeat(block, blocks)) || dupes != 2 {
		t.Fatalf("bytes=%d dupes=%d", len(all), dupes)
	}
}
func TestH1ProvisionalResponsesBeforeFinal(t *testing.T) {
	url, cfg, _ := auditRawH1(t, []string{"http/1.1"}, func(c net.Conn) {
		if _, err := http.ReadRequest(bufio.NewReader(c)); err != nil {
			return
		}
		_, _ = io.WriteString(c, "HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 103 Early Hints\r\nLink: </style.css>; rel=preload\r\n\r\n"+
			"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nfinal")
	})
	s := requestFor(t, cfg, requestIn{Method: "GET", URL: url, Timeout: 2, ReadTimeout: 1})
	es, end := auditDrain(t, s)
	var body []byte
	headers := 0
	for _, e := range es {
		if e.Kind == "headers" {
			headers++
			if e.Status != 200 || e.Proto != "HTTP/1.1" || len(e.Headers) != 1 || e.Headers[0][0] != "Content-Length" {
				t.Fatalf("not the final header block: %+v", e)
			}
		}
		body = append(body, e.Data...)
	}
	if headers != 1 || end.Kind != "eof" || string(body) != "final" {
		t.Fatalf("headers=%d end=%+v body=%q", headers, end, body)
	}
}

func TestH1ResponseHeaderBudget(t *testing.T) {
	for _, tt := range []struct{ name, wire string }{
		{"single block", "HTTP/1.1 200 OK\r\nX-Big: " + strings.Repeat("a", maxResponseHeaderBytes) + "\r\nContent-Length: 0\r\n\r\n"},
		{"cumulative", "HTTP/1.1 103 Early Hints\r\nX-Hint: " + strings.Repeat("a", maxResponseHeaderBytes/2) + "\r\n\r\n" +
			"HTTP/1.1 200 OK\r\nX-Big: " + strings.Repeat("b", maxResponseHeaderBytes/2) + "\r\nContent-Length: 0\r\n\r\n"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			url, cfg, count := auditRawH1(t, []string{"http/1.1"}, func(c net.Conn) {
				if _, err := http.ReadRequest(bufio.NewReader(c)); err == nil {
					_, _ = io.WriteString(c, tt.wire)
				}
			})
			s := requestFor(t, cfg, requestIn{Method: "GET", URL: url, Timeout: 2, ReadTimeout: 1})
			es, end := auditDrain(t, s)
			for _, e := range es {
				if e.Kind == "headers" || e.Kind == "data" {
					t.Fatalf("oversized headers exposed: kind=%s status=%d", e.Kind, e.Status)
				}
			}
			if end.Kind != "error" || end.Code != "read" || end.Message != errResponseHeaderLimit.Error() || !end.Dispatched || count.Load() != 1 {
				t.Fatalf("want a dispatched read failure without replay, got %+v (dialed %d)", end, count.Load())
			}
		})
	}
}

func TestH1FinalHeaderWaitAndUpgrade(t *testing.T) {
	for _, status := range []int{103, 101} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			url, cfg := localServer(t, func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(status)
				if status == 103 {
					<-r.Context().Done()
				}
			})
			s := requestFor(t, cfg, requestIn{Method: "GET", URL: url, Timeout: 2, ReadTimeout: .1})
			es, end := auditDrain(t, s)
			for _, e := range es {
				if e.Kind == "headers" {
					t.Fatalf("unexpected header event: %+v", e)
				}
			}
			want := "read_timeout"
			if status == 101 {
				want = "read"
			}
			if end.Kind != "error" || end.Code != want || !end.Dispatched {
				t.Fatalf("want dispatched %s, got %+v", want, end)
			}
		})
	}
}

func TestAuditHeaderWaitCancelAndTotal(t *testing.T) {
	url, cfg := localServer(t, func(w http.ResponseWriter, r *http.Request) { <-r.Context().Done() })
	for _, mode := range []string{"read", "total", "cancel"} {
		t.Run(mode, func(t *testing.T) {
			in := requestIn{Method: "GET", URL: url}
			if mode == "read" {
				in.ReadTimeout = .06
			}
			if mode == "total" {
				in.Timeout = .06
			}
			s := requestFor(t, cfg, in)
			nextKind(t, s, "uploaded")
			if mode == "cancel" {
				s.cancel()
			}
			_, e := auditDrain(t, s)
			want := mode + "_timeout"
			if mode == "cancel" {
				want = "cancelled"
			}
			if e.Code != want || !e.Dispatched {
				t.Fatal(e)
			}
		})
	}
}
func TestH1InvalidHostFailsBeforeDialOrDispatch(t *testing.T) {
	target, cfg, accepted := auditRawH1(t, []string{"http/1.1"}, func(c net.Conn) {
		// Even a peer which sends no response must not delay a local error.
		_, _ = io.Copy(io.Discard, c)
	})
	s := requestFor(t, cfg, requestIn{Method: "GET", URL: target, Timeout: .5,
		ReadTimeout: .05, WriteTimeout: .05, Headers: [][2]string{{"Host", "xn--0.café.example"}}})
	es, end := auditDrain(t, s)
	if len(es) != 0 || end.Code != "invalid_request" || end.Phase != "setup" || end.Dispatched || accepted.Load() != 0 {
		t.Fatalf("want pre-send local failure without dial, got %+v (events=%+v, dials=%d)", end, es, accepted.Load())
	}
}

var errAuditBodyWrite = errors.New("fixture upload write failed")

type auditFailBodyWriteConn struct {
	net.Conn
	wrote  bool // Only the upload goroutine writes.
	failed chan struct{}
}

func (c *auditFailBodyWriteConn) Write(p []byte) (int, error) {
	if c.wrote {
		close(c.failed)
		return 0, errAuditBodyWrite
	}
	c.wrote = true
	return c.Conn.Write(p)
}

func TestH1WriteFailureCoordinatesWithResponseRead(t *testing.T) {
	for _, mode := range []string{"silent_peer", "response_after_write_error", "response_during_blocked_upload"} {
		t.Run(mode, func(t *testing.T) {
			// Use a duplex pipe to independently control the fate of the upload
			// and the response. A TCP reset would abort both directions at once.
			wire, peer := net.Pipe()
			defer peer.Close()
			_ = peer.SetDeadline(time.Now().Add(3 * time.Second))
			var conn net.Conn = wire
			var failed chan struct{}
			if mode != "response_during_blocked_upload" {
				failed = make(chan struct{})
				conn = &auditFailBodyWriteConn{Conn: wire, failed: failed}
			}
			target, _ := url.Parse("https://127.0.0.1:1/")
			cid := newClient(clientConfig{})
			t.Cleanup(func() { closeClient(cid) })
			owner := handles.clients[cid]
			if !owner.putIdle(originPoolKey(target, nil), conn, newH1ResponseReader(conn)) {
				t.Fatal("could not install fixture connection")
			}
			peerDone := make(chan error, 1)
			go func() {
				if _, err := http.ReadRequest(bufio.NewReader(peer)); err != nil {
					peerDone <- err
					return
				}
				if mode == "silent_peer" {
					// Keep the read side alive until the transport closes it.
					_, err := io.Copy(io.Discard, peer)
					peerDone <- err
					return
				}
				if failed != nil {
					select {
					case <-failed:
					case <-time.After(time.Second):
						peerDone <- errors.New("fixture write did not fail")
						return
					}
				}
				_, err := io.WriteString(peer, "HTTP/1.1 413 Payload Too Large\r\nContent-Length: 8\r\n\r\n")
				if err == nil {
					// Body arrives after both the upload timer and write-error
					// header grace; neither may kill an accepted final response.
					time.Sleep(350 * time.Millisecond)
					_, err = io.WriteString(peer, "too big!")
				}
				peerDone <- err
			}()
			in := requestIn{Method: "POST", URL: target.String(), Body: make([]byte, 64<<10), Timeout: 2, WriteTimeout: .2}
			if mode != "silent_peer" {
				in.ReadTimeout = 1
			}
			rid, err := startRequest(cid, in)
			if err != nil {
				t.Fatal(err)
			}
			es, end := auditDrain(t, getRequest(rid))
			if mode == "silent_peer" {
				if end.Code != "protocol" || end.Phase != "write" || end.Message != errAuditBodyWrite.Error() || !end.Dispatched ||
					len(es) != 1 || es[0].Kind != "dispatch" {
					t.Fatalf("want promptly reported dispatched write error, got %+v events=%+v", end, es)
				}
			} else if end.Kind != "eof" || !end.Dispatched || len(es) != 3 || es[0].Kind != "dispatch" ||
				es[1].Kind != "headers" || es[1].Status != 413 || es[2].Kind != "data" || string(es[2].Data) != "too big!" {
				t.Fatalf("lost the valid early response or falsely reported an upload, got %+v events=%+v", end, es)
			}
			if err := <-peerDone; err != nil {
				t.Fatal(err)
			}
			if len(owner.idle) != 0 {
				t.Fatal("connection with unfinished upload was reused")
			}
		})
	}
}

func TestAuditBlockedUploadCancelAndTimeout(t *testing.T) {
	url, cfg, _ := auditRawH1(t, []string{"http/1.1"}, func(c net.Conn) {
		tc := c.(*tls.Conn)
		if err := tc.Handshake(); err != nil {
			return
		}
		// Never read body so TCP send buffer fills and blocks req.Write.
		time.Sleep(3 * time.Second)
	})
	for _, mode := range []string{"cancel", "write", "total"} {
		t.Run(mode, func(t *testing.T) {
			in := requestIn{Method: "POST", URL: url, Body: make([]byte, 16<<20)}
			if mode == "write" {
				in.WriteTimeout = .06
			}
			if mode == "total" {
				in.Timeout = .06
			}
			s := requestFor(t, cfg, in)
			nextKind(t, s, "dispatch")
			if mode == "cancel" {
				time.Sleep(20 * time.Millisecond)
				s.cancel()
			}
			_, e := auditDrain(t, s)
			want := mode + "_timeout"
			if mode == "cancel" {
				want = "cancelled"
			}
			if e.Code != want || !e.Dispatched {
				t.Fatal(e)
			}
		})
	}
}
func TestAuditNoReplayResetGoAway(t *testing.T) {
	for _, mode := range []string{"eof", "close_after_headers"} {
		t.Run(mode, func(t *testing.T) {
			var requests atomic.Int64
			url, cfg, count := auditRawH1(t, []string{"http/1.1"}, func(c net.Conn) {
				r := bufio.NewReader(c)
				if _, e := http.ReadRequest(r); e != nil {
					return
				}
				requests.Add(1)
				if mode == "close_after_headers" {
					_, _ = io.WriteString(c, "HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\npartial")
				}
			})
			s := requestFor(t, cfg, requestIn{Method: "POST", URL: url, Body: []byte("x"), Timeout: 1})
			_, e := auditDrain(t, s)
			if e.Kind != "error" || !e.Dispatched || count.Load() != 1 || requests.Load() != 1 {
				t.Fatalf("%+v connections=%d requests=%d", e, count.Load(), requests.Load())
			}
		})
	}
}
func TestAuditDNScancel(t *testing.T) {
	old := net.DefaultResolver
	entered := make(chan struct{}, 1)
	net.DefaultResolver = &net.Resolver{PreferGo: true, Dial: func(ctx context.Context, network, address string) (net.Conn, error) {
		select {
		case entered <- struct{}{}:
		default:
		}
		<-ctx.Done()
		return nil, ctx.Err()
	}}
	defer func() { net.DefaultResolver = old }()
	s := requestFor(t, clientConfig{}, requestIn{Method: "GET", URL: "https://audit-only.invalid/", ConnectTimeout: 1})
	select {
	case <-entered:
	case <-time.After(time.Second):
		t.Fatal("not resolving")
	}
	s.cancel()
	_, e := auditDrain(t, s)
	if e.Code != "cancelled" || e.Dispatched {
		t.Fatal(e)
	}
}
func TestAuditCertHostnameAndALPN(t *testing.T) {
	url, cfg := localServer(t, func(w http.ResponseWriter, r *http.Request) { t.Error("bad hostname reached HTTP") })
	s := requestFor(t, cfg, requestIn{Method: "GET", URL: strings.Replace(url, "127.0.0.1", "wrong-host.invalid", 1), DialIPs: []string{"127.0.0.1"}, RequireResolved: true})
	_, e := auditDrain(t, s)
	if e.Code != "certificate" || e.Dispatched {
		t.Fatal(e)
	}
	// Verify ClientHello offers strictly ["http/1.1"] and never negotiates h2 even when server supports both.
	var offered []string
	var proto string
	base := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		proto = r.Proto
		w.WriteHeader(200)
	}))
	base.EnableHTTP2 = true
	base.TLS = &tls.Config{
		GetConfigForClient: func(chi *tls.ClientHelloInfo) (*tls.Config, error) {
			offered = append([]string(nil), chi.SupportedProtos...)
			return nil, nil
		},
	}
	base.StartTLS()
	defer base.Close()
	cfg.CAPEM = string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: base.Certificate().Raw}))
	s = requestFor(t, cfg, requestIn{Method: "GET", URL: base.URL})
	_, e = auditDrain(t, s)
	if e.Kind != "eof" {
		t.Fatal(e)
	}
	if len(offered) != 1 || offered[0] != "http/1.1" || proto != "HTTP/1.1" {
		t.Fatalf("offered=%v proto=%q", offered, proto)
	}
}
func TestAuditH1KeepAliveReuseAndStaleRecovery(t *testing.T) {
	var handshakes atomic.Int64
	var closeFirst atomic.Bool
	base := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/close" {
			w.Header().Set("Connection", "close")
		}
		_, _ = io.WriteString(w, "ok")
	}))
	base.Config.ConnState = func(c net.Conn, st http.ConnState) {
		if st == http.StateNew {
			handshakes.Add(1)
		}
		if st == http.StateIdle && closeFirst.Swap(false) {
			c.Close()
		}
	}
	base.StartTLS()
	defer base.Close()
	cfg := clientConfig{CAPEM: string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: base.Certificate().Raw}))}
	cid := newClient(cfg)
	defer closeClient(cid)

	doReq := func(path string) {
		rid, err := startRequest(cid, requestIn{Method: "GET", URL: base.URL + path, Timeout: 2})
		if err != nil {
			t.Fatal(err)
		}
		s := getRequest(rid)
		_, end := auditDrain(t, s)
		closeRequest(rid)
		if end.Kind != "eof" {
			t.Fatalf("path=%s end=%+v", path, end)
		}
	}
	doReq("/1")
	doReq("/2")
	if handshakes.Load() != 1 {
		t.Fatalf("expected HTTP/1.1 Keep-Alive reuse (1 handshake), got %d", handshakes.Load())
	}
	// Server closes idle connection before 3rd request; probeAlive must redial cleanly without failure.
	closeFirst.Store(true)
	doReq("/3")
	time.Sleep(30 * time.Millisecond)
	doReq("/4")
	if handshakes.Load() < 2 {
		t.Fatalf("expected redial after server closed idle conn, handshakes=%d", handshakes.Load())
	}
}
func TestH1ExplicitConnectionClosePreventsReuse(t *testing.T) {
	var requestClose atomic.Bool
	url, cfg, _ := auditRawH1(t, []string{"http/1.1"}, func(c net.Conn) {
		br := bufio.NewReader(c)
		req, err := http.ReadRequest(br)
		if err != nil {
			return
		}
		requestClose.Store(req.Close)
		// Send an ordinary keep-alive response even when the request says
		// close. Our client must not depend on the peer to close its socket.
		time.Sleep(20 * time.Millisecond)
		_, _ = io.WriteString(c, "HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
		_, _ = br.ReadByte()
	})
	s := requestFor(t, cfg, requestIn{Method: "GET", URL: url, Timeout: 2,
		Headers: [][2]string{{"Connection", "keep-alive, Close"}}})
	_, end := auditDrain(t, s)
	if end.Kind != "eof" || !requestClose.Load() {
		t.Fatalf("want a successful request with explicit close, got %+v", end)
	}
	s.owner.mu.Lock()
	defer s.owner.mu.Unlock()
	if len(s.owner.idle) != 0 {
		t.Fatal("connection was pooled despite explicit close")
	}
}

func TestAuditSlowConsumerDoesNotReadTimeout(t *testing.T) {
	url, cfg := localServer(t, func(w http.ResponseWriter, r *http.Request) { w.Write(bytes.Repeat([]byte("A"), 128<<10)) })
	s := requestFor(t, cfg, requestIn{Method: "GET", URL: url, ReadTimeout: .05, Timeout: 2})
	nextKind(t, s, "headers")
	nextKind(t, s, "data")
	time.Sleep(150 * time.Millisecond)
	_, e := auditDrain(t, s)
	if e.Kind != "eof" {
		t.Fatal(e)
	}
}
func TestAuditCloseRaces(t *testing.T) {
	url, cfg := localServer(t, func(w http.ResponseWriter, r *http.Request) { w.(http.Flusher).Flush(); <-r.Context().Done() })
	for i := 0; i < 20; i++ {
		cid := newClient(cfg)
		var wg sync.WaitGroup
		for j := 0; j < 12; j++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				rid, e := startRequest(cid, requestIn{Method: "POST", URL: url, Body: []byte("x")})
				if e != nil {
					return
				}
				s := getRequest(rid)
				if s != nil {
					s.poll(time.Millisecond)
					s.cancel()
				}
				closeRequest(rid)
			}()
		}
		wg.Add(1)
		go func() { defer wg.Done(); time.Sleep(time.Millisecond); closeClient(cid) }()
		wg.Wait()
		closeClient(cid)
	}
	handles.Lock()
	defer handles.Unlock()
	if len(handles.clients) != 0 || len(handles.requests) != 0 {
		t.Fatalf("leaked %d/%d", len(handles.clients), len(handles.requests))
	}
}
func TestAuditOversizedProxyHeader(t *testing.T) {
	ln, e := net.Listen("tcp", "127.0.0.1:0")
	if e != nil {
		t.Fatal(e)
	}
	defer ln.Close()
	written := make(chan error, 1)
	go func() {
		c, e := ln.Accept()
		if e != nil {
			written <- e
			return
		}
		defer c.Close()
		r := bufio.NewReader(c)
		if _, e = http.ReadRequest(r); e != nil {
			written <- e
			return
		}
		_, e = fmt.Fprintf(c, "HTTP/1.1 407 No\r\nX-Huge: %s\r\n\r\n", strings.Repeat("x", 16<<20))
		written <- e
	}()
	s := requestFor(t, clientConfig{Proxy: "http://" + ln.Addr().String()}, requestIn{Method: "GET", URL: "https://remote.invalid", ConnectTimeout: 2})
	_, end := auditDrain(t, s)
	t.Logf("16MiB CONNECT header terminal=%+v writer=%v", end, <-written)
	if end.Message != errConnectHeaderLimit.Error() || end.Dispatched {
		t.Fatal(end)
	}
}
func TestAuditEarlyResponseUploadedOrder(t *testing.T) {
	url, cfg, _ := auditRawH1(t, []string{"http/1.1"}, func(c net.Conn) {
		r := bufio.NewReader(c)
		// Read only request line + headers, then reply 413 immediately without draining the 4MiB body.
		for {
			line, e := r.ReadString('\n')
			if e != nil || line == "\r\n" {
				break
			}
		}
		_, _ = io.WriteString(c, "HTTP/1.1 413 Payload Too Large\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
	})
	s := requestFor(t, cfg, requestIn{Method: "POST", URL: url, Body: make([]byte, 4<<20), Timeout: 2, WriteTimeout: .5})
	es, end := auditDrain(t, s)
	t.Logf("early response events=%+v terminal=%+v", es, end)
	if end.Kind != "eof" {
		t.Fatal(end)
	}
}
