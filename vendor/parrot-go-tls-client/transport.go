package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	tlsu "github.com/refraction-networking/utls"
	"golang.org/x/net/http/httpguts"
	"golang.org/x/net/proxy"
)

// A connection is owned by at most one in-flight request. Direct HTTP/1.1
// framing over uTLS deliberately avoids net/http.Transport's implicit retries.
// No redirect or replay, or automatic response decompression.
func (s *requestState) run(in requestIn) {
	var finalErr error
	defer func() {
		if recover() != nil {
			finalErr = errors.New("native transport panic")
		}
		if finalErr == nil && s.ctx.Err() != nil {
			finalErr = s.ctx.Err()
		}
		s.terminal = event{Kind: "eof", Dispatched: s.dispatched.Load(), DurationMS: time.Since(s.started).Milliseconds()}
		if finalErr != nil {
			s.terminal = s.failure(finalErr)
		}
		s.cancel()
		close(s.done)
	}()
	var bodyReader io.Reader
	if len(in.Body) > 0 {
		bodyReader = bytes.NewReader(in.Body)
	}
	req, err := http.NewRequestWithContext(s.ctx, strings.ToUpper(in.Method), in.URL, bodyReader)
	if err != nil {
		finalErr = errors.New("invalid request URL or method")
		return
	}
	req.ContentLength = int64(len(in.Body))
	if req.URL.Scheme != "https" || req.URL.Hostname() == "" || req.URL.User != nil {
		finalErr = errors.New("only HTTPS targets without URL credentials are supported")
		return
	}
	headersIn := in.Headers
	if in.HeadersB64 != nil {
		headersIn = make([][2]string, 0, len(in.HeadersB64))
		for _, h := range in.HeadersB64 {
			headersIn = append(headersIn, [2]string{string(h[0]), string(h[1])})
		}
	}
	hasUserAgent := false
	for _, h := range headersIn {
		if strings.EqualFold(h[0], "host") {
			req.Host = h[1]
		} else if strings.EqualFold(h[0], "content-length") {
			continue
		} else {
			if strings.EqualFold(h[0], "user-agent") {
				hasUserAgent = true
			}
			req.Header.Add(h[0], h[1])
		}
	}
	if !hasUserAgent {
		req.Header["User-Agent"] = nil
	}
	// Request.Write can reject an unencodable Host before writing anything.
	// Validate it while still in setup; the remaining body is an in-memory
	// reader with a known length and NewRequest already checked URL and method.
	host := req.Host
	if host == "" {
		host = req.URL.Host
	}
	if req.Host, err = httpguts.PunycodeHostPort(host); err != nil {
		finalErr = errors.New("invalid HTTP request Host")
		return
	}
	connectTimeout := in.ConnectTimeout
	if connectTimeout == 0 {
		connectTimeout = 15
	}
	var connectCtx context.Context
	var cancelConnect context.CancelFunc
	if connectTimeout < 0 {
		connectCtx, cancelConnect = context.WithCancel(s.ctx)
	} else {
		connectCtx, cancelConnect = context.WithTimeout(s.ctx, seconds(connectTimeout))
	}
	s.phase.Store("connect")
	poolKey := originPoolKey(req.URL, in.DialIPs)
	var conn net.Conn
	var reader *h1ResponseReader
	if pooled := s.owner.takeIdle(poolKey); pooled != nil {
		if s.ctx.Err() == nil && pooled.probeAlive() {
			conn = pooled.conn
			reader = pooled.reader
		} else {
			pooled.close()
			if s.ctx.Err() != nil {
				cancelConnect()
				finalErr = s.ctx.Err()
				return
			}
		}
	}
	if conn == nil {
		dialedConn, err := dialLS(connectCtx, s.owner.config, req.URL, in)
		if err != nil {
			if connectCtx.Err() == context.DeadlineExceeded && s.ctx.Err() == nil {
				s.timeoutPhase.Store("connect")
			}
			cancelConnect()
			finalErr = err
			return
		}
		conn = dialedConn
		reader = newH1ResponseReader(dialedConn)
	}
	cancelConnect()
	reused := false
	stopClose := context.AfterFunc(s.ctx, func() { conn.Close() })
	var writeDone chan error
	writeCollected := false
	var writeErr error
	defer func() {
		if !reused {
			stopClose()
			conn.Close()
		}
		if writeDone != nil && !writeCollected {
			<-writeDone
		}
	}()
	s.phase.Store("write")
	var headerMu sync.Mutex
	headersDone, writeFinished := false, false
	var headerWriteErr error
	stopHeader := func() {}
	var uploadTimer *time.Timer
	if in.WriteTimeout > 0 {
		uploadTimer = time.AfterFunc(seconds(in.WriteTimeout), func() {
			headerMu.Lock()
			defer headerMu.Unlock()
			// A parsed final response takes precedence over an unfinished upload.
			if !writeFinished && !headersDone {
				s.timeoutPhase.Store("write")
				s.cancel()
			}
		})
	}
	finishHeaderWait := func() error {
		headerMu.Lock()
		defer headerMu.Unlock()
		headersDone = true
		stopHeader()
		if uploadTimer != nil {
			uploadTimer.Stop()
		}
		return headerWriteErr
	}
	defer finishHeaderWait()
	// Conservative boundary: after TLS handshake but before HTTP/1.1 bytes leave.
	// Later errors must never be advertised as safe for route failover.
	s.dispatched.Store(true)
	s.notifyLifecycle()
	writeDone = make(chan error, 1)
	go func() {
		err := req.Write(conn)
		headerMu.Lock()
		writeFinished = true
		if uploadTimer != nil {
			uploadTimer.Stop()
		}
		if err == nil {
			s.phase.Store("read")
			if !headersDone {
				stopHeader = s.readGuard(in.ReadTimeout)
			}
		} else if !headersDone && s.ctx.Err() == nil {
			headerWriteErr = err
			// Don't cancel the read: a peer that stops taking upload bytes may
			// already be sending a final response (e.g. 413). Give its headers
			// a bounded window, even when no read/total timeout was configured.
			grace := 250 * time.Millisecond
			if in.ReadTimeout > 0 {
				grace = min(grace, seconds(in.ReadTimeout))
			}
			if conn.SetReadDeadline(time.Now().Add(grace)) != nil {
				conn.Close()
			}
		}
		headerMu.Unlock()
		if err == nil {
			s.uploaded.Store(true)
			s.notifyLifecycle()
		}
		writeDone <- err
	}()
	resp, err := reader.readFinalResponse(req)
	writeBeforeHeaders := finishHeaderWait()
	if err != nil {
		conn.Close()
		writeErr = <-writeDone
		writeCollected = true
		var ne net.Error
		if s.timeoutPhase.Load().(string) == "write" && writeErr != nil {
			finalErr = writeErr
		} else if writeBeforeHeaders != nil && (errors.Is(err, io.ErrUnexpectedEOF) ||
			errors.Is(err, net.ErrClosed) || (errors.As(err, &ne) && ne.Timeout())) {
			finalErr = writeBeforeHeaders
		} else {
			s.phase.Store("read")
			finalErr = err
		}
		return
	}
	if writeBeforeHeaders != nil {
		// The short grace applied only to parsing headers. Use the ordinary
		// body read timeout for the valid final response.
		_ = conn.SetReadDeadline(time.Time{})
	}
	defer resp.Body.Close()
	s.phase.Store("read")
	headers := make([][2]string, 0, len(resp.Header))
	headersB64 := make([][2][]byte, 0, len(resp.Header))
	for k, values := range resp.Header {
		for _, v := range values {
			headers = append(headers, [2]string{k, v})
			headersB64 = append(headersB64, [2][]byte{[]byte(k), []byte(v)})
		}
	}
	if !s.emit(event{Kind: "headers", Status: resp.StatusCode, Proto: resp.Proto, Headers: headers, HeadersB64: headersB64}) {
		finalErr = s.ctx.Err()
		return
	}
	buffer := make([]byte, 32*1024)
	for {
		stopRead := s.readGuard(in.ReadTimeout)
		n, err := resp.Body.Read(buffer)
		stopRead()
		if n > 0 && !s.emit(event{Kind: "data", Data: append([]byte(nil), buffer[:n]...)}) {
			finalErr = s.ctx.Err()
			return
		}
		if err == io.EOF {
			select {
			case writeErr = <-writeDone:
				writeCollected = true
			default:
			}
			if writeCollected && writeErr == nil && finalErr == nil && s.ctx.Err() == nil &&
				!resp.Close && !req.Close && !httpguts.HeaderValuesContainsToken(req.Header.Values("Connection"), "close") &&
				resp.ProtoAtLeast(1, 1) && reader.br.Buffered() == 0 && stopClose() {
				reused = s.owner.putIdle(poolKey, conn, reader)
			}
			return
		}
		if err != nil {
			finalErr = err
			return
		}
	}
}

const maxResponseHeaderBytes = 1 << 20 // Wire bytes, including interim responses.

var errResponseHeaderLimit = errors.New("HTTP response header limit exceeded")

// Enforce the budget below bufio and net/http's MIME parser. There is one
// reader per connection, exclusively owned by the current request. It starts
// each header read with an empty buffer (a condition of idle reuse), and any
// prefetched body bytes stay in that same reader after we disable the budget.
type h1ResponseReader struct {
	source    io.Reader
	br        *bufio.Reader
	remaining int // -1 when reading body or checking an idle socket.
}

func newH1ResponseReader(source io.Reader) *h1ResponseReader {
	r := &h1ResponseReader{source: source, remaining: -1}
	r.br = bufio.NewReaderSize(r, 32*1024)
	return r
}

func (r *h1ResponseReader) Read(p []byte) (int, error) {
	if r.remaining < 0 {
		return r.source.Read(p)
	}
	if r.remaining == 0 {
		return 0, errResponseHeaderLimit
	}
	n, err := r.source.Read(p[:min(len(p), r.remaining)])
	r.remaining -= n
	return n, err
}

func (r *h1ResponseReader) readFinalResponse(req *http.Request) (*http.Response, error) {
	r.remaining = maxResponseHeaderBytes
	defer func() { r.remaining = -1 }()
	closeAfter := false
	for {
		resp, err := http.ReadResponse(r.br, req)
		if err != nil {
			return nil, err
		}
		if resp.ProtoMajor != 1 {
			return nil, errors.New("invalid protocol version in HTTP/1 response")
		}
		if resp.StatusCode == http.StatusSwitchingProtocols {
			return nil, errors.New("HTTP protocol upgrades are not supported")
		}
		if resp.StatusCode < 100 || resp.StatusCode >= 200 {
			resp.Close = resp.Close || closeAfter
			return resp, nil
		}
		// Interim responses have no body. Keep the same buffer, total header
		// budget and header wait timer until the final status arrives.
		closeAfter = closeAfter || resp.Close
	}
}

func (s *requestState) readGuard(timeout float64) func() {
	if timeout <= 0 {
		return func() {}
	}
	timer := time.AfterFunc(seconds(timeout), func() { s.timeoutPhase.Store("read"); s.cancel() })
	return func() { timer.Stop() }
}
func (s *requestState) failure(err error) event {
	phase := s.phase.Load().(string)
	code := "protocol"
	if phase == "setup" {
		code = "invalid_request"
	} else if !s.dispatched.Load() {
		code = "connect"
	} else if phase == "read" {
		code = "read"
	}
	if timed := s.timeoutPhase.Load().(string); timed != "" {
		code = timed + "_timeout"
		phase = timed
	} else if errors.Is(s.ctx.Err(), context.DeadlineExceeded) {
		code = "total_timeout"
	} else if errors.Is(s.ctx.Err(), context.Canceled) {
		code = "cancelled"
	} else {
		var ne net.Error
		if errors.As(err, &ne) && ne.Timeout() {
			code = phase + "_timeout"
		}
		var certErr *tlsu.CertificateVerificationError
		var proxyCertErr *tls.CertificateVerificationError
		if errors.As(err, &certErr) || errors.As(err, &proxyCertErr) {
			code = "certificate"
		}
	}
	return event{Kind: "error", Code: code, Phase: phase, Message: err.Error(), Dispatched: s.dispatched.Load(), DurationMS: time.Since(s.started).Milliseconds()}
}

type resolvedDialer struct {
	ips      []string
	required bool
}

func (d *resolvedDialer) Dial(network, address string) (net.Conn, error) {
	return d.DialContext(context.Background(), network, address)
}
func (d *resolvedDialer) DialContext(ctx context.Context, network, address string) (net.Conn, error) {
	host, port, err := net.SplitHostPort(address)
	if err != nil {
		return nil, err
	}
	addresses := d.ips
	if len(addresses) == 0 {
		if d.required && net.ParseIP(host) == nil {
			return nil, errors.New("caller must resolve immediate peer using its DNS policy")
		}
		addresses = []string{host}
	}
	var last error
	for _, ip := range addresses {
		if len(d.ips) > 0 && net.ParseIP(ip) == nil {
			return nil, errors.New("dial_ips must contain IP literals")
		}
		dialer := net.Dialer{KeepAliveConfig: net.KeepAliveConfig{
			Enable: true, Idle: 15 * time.Second, Interval: 5 * time.Second, Count: 3,
		}, Control: tcpUserTimeout}
		conn, err := dialer.DialContext(ctx, network, net.JoinHostPort(ip, port))
		if err == nil {
			return conn, nil
		}
		last = err
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
	}
	return nil, last
}

type bufferedConn struct {
	net.Conn
	reader *bufio.Reader
}

func (c *bufferedConn) Read(p []byte) (int, error) { return c.reader.Read(p) }
func rootPool(pem string) (*x509.CertPool, error) {
	if pem == "" {
		return nil, nil
	}
	roots, err := x509.SystemCertPool()
	if err != nil {
		roots = x509.NewCertPool()
	}
	if !roots.AppendCertsFromPEM([]byte(pem)) {
		return nil, errors.New("invalid CA PEM")
	}
	return roots, nil
}
func dialLS(ctx context.Context, cfg clientConfig, target *url.URL, in requestIn) (net.Conn, error) {
	roots, err := rootPool(cfg.CAPEM)
	if err != nil {
		return nil, err
	}
	port := target.Port()
	if port == "" {
		port = "443"
	}
	address := net.JoinHostPort(target.Hostname(), port)
	forward := &resolvedDialer{ips: in.DialIPs, required: in.RequireResolved}
	var conn net.Conn
	if cfg.Proxy == "" {
		conn, err = forward.DialContext(ctx, "tcp", address)
	} else {
		pu, parseErr := url.Parse(cfg.Proxy)
		if parseErr != nil || pu.Hostname() == "" {
			return nil, errors.New("invalid proxy URL")
		}
		switch pu.Scheme {
		case "socks5", "socks5h":
			if len(cfg.ProxyAuth) == 2 {
				pu.User = url.UserPassword(cfg.ProxyAuth[0], cfg.ProxyAuth[1])
			}
			pd, e := proxy.FromURL(pu, forward)
			if e != nil {
				return nil, e
			}
			conn, err = pd.(proxy.ContextDialer).DialContext(ctx, "tcp", address)
		case "http", "https":
			pp := pu.Port()
			if pp == "" {
				pp = "80"
				if pu.Scheme == "https" {
					pp = "443"
				}
			}
			conn, err = forward.DialContext(ctx, "tcp", net.JoinHostPort(pu.Hostname(), pp))
			if err != nil {
				return nil, err
			}
			raw := conn
			stop := context.AfterFunc(ctx, func() { raw.Close() })
			if deadline, ok := ctx.Deadline(); ok {
				raw.SetDeadline(deadline)
			}
			if pu.Scheme == "https" {
				pc := tls.Client(conn, &tls.Config{ServerName: pu.Hostname(), RootCAs: roots, MinVersion: tls.VersionTLS12})
				err = pc.HandshakeContext(ctx)
				conn = pc
			}
			if err == nil {
				request := &http.Request{Method: http.MethodConnect, URL: &url.URL{Opaque: address}, Host: address, Header: http.Header{}}
				auth := cfg.ProxyAuth
				if len(auth) == 0 && pu.User != nil {
					password, _ := pu.User.Password()
					auth = []string{pu.User.Username(), password}
				}
				if len(auth) == 2 {
					request.Header.Set("Proxy-Authorization", "Basic "+base64.StdEncoding.EncodeToString([]byte(auth[0]+":"+auth[1])))
				}
				err = request.Write(conn)
				if err == nil {
					reader := bufio.NewReader(conn)
					var response *http.Response
					response, err = readConnectResponse(reader, request)
					if err == nil && response.StatusCode != 200 {
						err = fmt.Errorf("proxy CONNECT status %d", response.StatusCode)
					}
					if err == nil {
						conn = &bufferedConn{Conn: conn, reader: reader}
					}
				}
			}
			stop()
			if err != nil {
				raw.Close()
				return nil, err
			}
		default:
			return nil, errors.New("unsupported proxy scheme")
		}
	}
	if err != nil {
		return nil, err
	}
	raw := conn
	stop := context.AfterFunc(ctx, func() { raw.Close() })
	defer stop()
	if deadline, ok := ctx.Deadline(); ok {
		raw.SetDeadline(deadline)
	}
	uc := tlsu.UClient(conn, &tlsu.Config{ServerName: target.Hostname(), RootCAs: roots, InsecureSkipVerify: cfg.Insecure}, tlsu.HelloCustom)
	if err = uc.ApplyPreset(lsClientHelloSpec()); err == nil {
		err = uc.HandshakeContext(ctx)
	}
	if err == nil {
		proto := uc.ConnectionState().NegotiatedProtocol
		if proto != "" && proto != "http/1.1" {
			err = fmt.Errorf("upstream negotiated unexpected protocol %q; expected http/1.1", proto)
		}
	}
	if err == nil {
		err = ctx.Err()
	}
	if err != nil {
		raw.Close()
		return nil, err
	}
	uc.SetDeadline(time.Time{})
	return uc, nil
}

const (
	maxIdleConnsPerOrigin = 4
	idleConnTTL           = 90 * time.Second
)

type idleH1Conn struct {
	conn     net.Conn
	reader   *h1ResponseReader
	lastUsed time.Time
}

func (ic *idleH1Conn) close() {
	if ic.conn != nil {
		_ = ic.conn.Close()
	}
}

func (ic *idleH1Conn) probeAlive() bool {
	if ic.conn == nil || ic.reader == nil || ic.reader.br.Buffered() > 0 {
		return false
	}
	if err := ic.conn.SetReadDeadline(time.Now().Add(time.Millisecond)); err != nil {
		return false
	}
	_, err := ic.reader.br.Peek(1)
	_ = ic.conn.SetReadDeadline(time.Time{})
	if err == nil {
		return false
	}
	var ne net.Error
	return errors.As(err, &ne) && ne.Timeout()
}

func originPoolKey(u *url.URL, dialIPs []string) string {
	port := u.Port()
	if port == "" {
		port = "443"
	}
	base := strings.ToLower(u.Scheme) + "://" + net.JoinHostPort(strings.ToLower(u.Hostname()), port)
	if len(dialIPs) == 0 {
		return base
	}
	return base + "|" + strings.Join(dialIPs, ",")
}

func (c *clientState) takeIdle(key string) *idleH1Conn {
	var stale []*idleH1Conn
	var chosen *idleH1Conn
	now := time.Now()
	c.mu.Lock()
	if !c.closed {
		list := c.idle[key]
		for len(list) > 0 {
			last := list[len(list)-1]
			list = list[:len(list)-1]
			if now.Sub(last.lastUsed) > idleConnTTL {
				stale = append(stale, last)
				continue
			}
			chosen = last
			break
		}
		if len(list) == 0 {
			delete(c.idle, key)
		} else {
			c.idle[key] = list
		}
	}
	c.mu.Unlock()
	for _, s := range stale {
		s.close()
	}
	return chosen
}

func (c *clientState) putIdle(key string, conn net.Conn, reader *h1ResponseReader) bool {
	if conn == nil || reader == nil {
		return false
	}
	c.mu.Lock()
	if c.closed || len(c.idle[key]) >= maxIdleConnsPerOrigin {
		c.mu.Unlock()
		return false
	}
	c.idle[key] = append(c.idle[key], &idleH1Conn{
		conn:     conn,
		reader:   reader,
		lastUsed: time.Now(),
	})
	c.mu.Unlock()
	return true
}
