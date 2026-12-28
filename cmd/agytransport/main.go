// agytransport: persistent, account-scoped HTTP/1.1 connections for the AGY channel.
//
// 协议：stdin 逐行读 JSON Request，stdout 逐行写 JSON ResponseHead / BodyChunk / Done。
// 终止帧契约：成功以 {"id":..., "done":true} 结束；任何传输错误（含正文截断、分块非法、超时）
// 以 {"id":..., "error":..., "done":true} 结束，绝不把失败正文标成成功。
package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

type Request struct {
	ID         string      `json:"id"`
	Method     string      `json:"method"`
	URL        string      `json:"url"`
	Headers    [][2]string `json:"headers"`
	Body       []byte      `json:"body"`
	AccountKey string      `json:"account_key"`
	TimeoutSec int         `json:"timeout_sec"`
	CancelID   string      `json:"cancel_id,omitempty"`
	Proxy      string      `json:"proxy,omitempty"`
}

type ResponseHead struct {
	ID      string      `json:"id"`
	Status  int         `json:"status,omitempty"`
	Headers [][2]string `json:"headers,omitempty"`
	Error   string      `json:"error,omitempty"`
}

type pooledConn struct {
	conn     *tls.Conn
	reader   *bufio.Reader
	lastUsed time.Time
}

type hostPool struct {
	mu   sync.Mutex
	idle []*pooledConn
}

type PoolManager struct {
	mu       sync.Mutex
	pools    map[string]*hostPool
	insecure bool
	resolve  map[string]string
}

func NewPoolManager() *PoolManager {
	pm := &PoolManager{
		pools:    make(map[string]*hostPool),
		insecure: os.Getenv("AGY_TRANSPORT_INSECURE") == "1",
		resolve:  make(map[string]string),
	}
	for _, pair := range strings.Split(os.Getenv("AGY_TRANSPORT_RESOLVE"), ",") {
		kv := strings.SplitN(pair, "=", 2)
		if len(kv) == 2 {
			pm.resolve[kv[0]] = kv[1]
		}
	}
	return pm
}

func (pm *PoolManager) getPool(accountKey, addr string, proxy string) *hostPool {
	key := accountKey + "\x00" + addr + "\x00" + proxy
	pm.mu.Lock()
	defer pm.mu.Unlock()
	if p, ok := pm.pools[key]; ok {
		return p
	}
	p := &hostPool{}
	pm.pools[key] = p
	return p
}

// bufferedConn keeps bytes buffered by the CONNECT response reader attached to the tunnel stream.
type bufferedConn struct {
	net.Conn
	r *bufio.Reader
}

func (b *bufferedConn) Read(p []byte) (int, error) {
	if b.r != nil && b.r.Buffered() > 0 {
		return b.r.Read(p)
	}
	return b.Conn.Read(p)
}

func dialTCPThroughProxy(ctx context.Context, proxyRaw, targetAddr string) (net.Conn, error) {
	u, err := url.Parse(proxyRaw)
	if err != nil {
		return nil, fmt.Errorf("parse proxy url: %w", err)
	}
	proxyHost := u.Hostname()
	proxyPort := u.Port()
	if proxyPort == "" {
		if strings.EqualFold(u.Scheme, "socks5") || strings.EqualFold(u.Scheme, "socks5h") {
			proxyPort = "1080"
		} else {
			proxyPort = "8080"
		}
	}
	d := &net.Dialer{Timeout: 15 * time.Second, KeepAlive: 30 * time.Second}
	rawTCP, err := d.DialContext(ctx, "tcp", net.JoinHostPort(proxyHost, proxyPort))
	if err != nil {
		return nil, err
	}
	if dl, ok := ctx.Deadline(); ok {
		_ = rawTCP.SetDeadline(dl)
	} else {
		_ = rawTCP.SetDeadline(time.Now().Add(20 * time.Second))
	}

	// tunnelConn is the stream over which the tunnel protocol runs.
	// For https:// proxies it MUST be the already-handshaked tls.Conn (never rawTCP).
	tunnelConn := rawTCP
	scheme := strings.ToLower(u.Scheme)
	if scheme == "https" {
		tc := tls.Client(rawTCP, &tls.Config{ServerName: proxyHost, MinVersion: tls.VersionTLS12, InsecureSkipVerify: os.Getenv("AGY_TRANSPORT_INSECURE") == "1"})
		if herr := tc.HandshakeContext(ctx); herr != nil {
			rawTCP.Close()
			return nil, fmt.Errorf("https proxy tls handshake: %w", herr)
		}
		tunnelConn = tc
	}

	if scheme == "http" || scheme == "https" {
		br := bufio.NewReaderSize(tunnelConn, 32768)
		req := fmt.Sprintf("CONNECT %s HTTP/1.1\r\nHost: %s\r\n", targetAddr, targetAddr)
		if u.User != nil {
			pw, _ := u.User.Password()
			cred := base64.StdEncoding.EncodeToString([]byte(u.User.Username() + ":" + pw))
			req += "Proxy-Authorization: Basic " + cred + "\r\n"
		}
		req += "\r\n"
		if _, werr := io.WriteString(tunnelConn, req); werr != nil {
			rawTCP.Close()
			return nil, werr
		}
		statusLine, rerr := readStrictLine(br, 16384)
		if rerr != nil {
			rawTCP.Close()
			return nil, fmt.Errorf("proxy CONNECT read status: %w", rerr)
		}
		parts := strings.Fields(statusLine)
		if len(parts) < 2 || parts[1] != "200" {
			rawTCP.Close()
			return nil, fmt.Errorf("proxy CONNECT failed: %s", statusLine)
		}
		for i := 0; i < 100; i++ {
			l, herr := readStrictLine(br, 16384)
			if herr != nil {
				rawTCP.Close()
				return nil, herr
			}
			if l == "" {
				break
			}
		}
		_ = rawTCP.SetDeadline(time.Time{})
		// Return tunnelConn (handshaked TLS conn for https proxy), preserving any buffered tunnel bytes.
		return &bufferedConn{Conn: tunnelConn, r: br}, nil
	}

	if scheme == "socks5" || scheme == "socks5h" {
		tunnelConn = rawTCP // socks5 is plain TCP
		methods := []byte{0x05, 0x01, 0x00}
		if u.User != nil {
			methods = []byte{0x05, 0x02, 0x00, 0x02}
		}
		if _, werr := tunnelConn.Write(methods); werr != nil {
			rawTCP.Close()
			return nil, werr
		}
		resp := make([]byte, 2)
		if _, rerr := io.ReadFull(tunnelConn, resp); rerr != nil {
			rawTCP.Close()
			return nil, rerr
		}
		if resp[0] != 0x05 || resp[1] == 0xff {
			rawTCP.Close()
			return nil, errors.New("socks5 no acceptable auth method")
		}
		if resp[1] == 0x02 {
			if u.User == nil {
				rawTCP.Close()
				return nil, errors.New("socks5 server requested auth but proxy URL has none")
			}
			pw, _ := u.User.Password()
			ub := []byte(u.User.Username())
			pb := []byte(pw)
			if len(ub) > 255 || len(pb) > 255 {
				rawTCP.Close()
				return nil, errors.New("socks5 credentials too long")
			}
			buf := append([]byte{0x01, byte(len(ub))}, ub...)
			buf = append(buf, byte(len(pb)))
			buf = append(buf, pb...)
			if _, werr := tunnelConn.Write(buf); werr != nil {
				rawTCP.Close()
				return nil, werr
			}
			if _, rerr := io.ReadFull(tunnelConn, resp); rerr != nil || resp[1] != 0x00 {
				rawTCP.Close()
				return nil, errors.New("socks5 auth failed")
			}
		}
		host, portStr, serr := net.SplitHostPort(targetAddr)
		if serr != nil {
			rawTCP.Close()
			return nil, serr
		}
		portInt, _ := strconv.Atoi(portStr)
		var reqBuf []byte
		if ip4 := net.ParseIP(host).To4(); ip4 != nil {
			reqBuf = append([]byte{0x05, 0x01, 0x00, 0x01}, ip4...)
		} else if ip6 := net.ParseIP(host).To16(); ip6 != nil {
			reqBuf = append([]byte{0x05, 0x01, 0x00, 0x04}, ip6...)
		} else {
			hb := []byte(host)
			reqBuf = append([]byte{0x05, 0x01, 0x00, 0x03, byte(len(hb))}, hb...)
		}
		reqBuf = append(reqBuf, byte(portInt>>8), byte(portInt&0xff))
		if _, werr := tunnelConn.Write(reqBuf); werr != nil {
			rawTCP.Close()
			return nil, werr
		}
		hdr := make([]byte, 4)
		if _, rerr := io.ReadFull(tunnelConn, hdr); rerr != nil {
			rawTCP.Close()
			return nil, rerr
		}
		if hdr[1] != 0x00 {
			rawTCP.Close()
			return nil, fmt.Errorf("socks5 connect failed rep=%d", hdr[1])
		}
		alen := 0
		switch hdr[3] {
		case 0x01:
			alen = 4
		case 0x04:
			alen = 16
		case 0x03:
			b := make([]byte, 1)
			if _, rerr := io.ReadFull(tunnelConn, b); rerr != nil {
				rawTCP.Close()
				return nil, rerr
			}
			alen = int(b[0])
		}
		if _, rerr := io.ReadFull(tunnelConn, make([]byte, alen+2)); rerr != nil {
			rawTCP.Close()
			return nil, rerr
		}
		_ = rawTCP.SetDeadline(time.Time{})
		return rawTCP, nil
	}
	rawTCP.Close()
	return nil, fmt.Errorf("unsupported proxy scheme: %s", u.Scheme)
}

func (pm *PoolManager) dial(ctx context.Context, host string, port string, proxyRaw string) (*pooledConn, error) {
	if proxyRaw == "" {
		proxyRaw = os.Getenv("AGY_TRANSPORT_PROXY")
	}
	addr := net.JoinHostPort(host, port)
	var rawConn net.Conn
	var err error
	if proxyRaw != "" {
		rawConn, err = dialTCPThroughProxy(ctx, proxyRaw, addr)
	} else {
		dialAddr := addr
		if override, ok := pm.resolve[addr]; ok {
			dialAddr = override
		}
		d := &net.Dialer{Timeout: 15 * time.Second, KeepAlive: 30 * time.Second}
		rawConn, err = d.DialContext(ctx, "tcp", dialAddr)
	}
	if err != nil {
		return nil, err
	}
	// rawConn is now either a direct TCP conn or a connected proxy tunnel stream.
	// Wrap it with TLS to the final target host (NextProtos only http/1.1).
	tconn := tls.Client(rawConn, &tls.Config{
		ServerName:         host,
		NextProtos:         []string{"http/1.1"},
		MinVersion:         tls.VersionTLS12,
		InsecureSkipVerify: pm.insecure,
	})
	if herr := tconn.HandshakeContext(ctx); herr != nil {
		rawConn.Close()
		return nil, herr
	}
	return &pooledConn{conn: tconn, reader: bufio.NewReaderSize(tconn, 32768), lastUsed: time.Now()}, nil
}

func (p *hostPool) popIdle() *pooledConn {
	p.mu.Lock()
	defer p.mu.Unlock()
	n := len(p.idle)
	if n == 0 {
		return nil
	}
	pc := p.idle[n-1]
	p.idle[n-1] = nil
	p.idle = p.idle[:n-1]
	return pc
}

// An idle HTTP/1.1 connection must be quiet. EOF, a read error or stray
// response bytes make it unsafe to send another POST on this connection.
func (pc *pooledConn) reusable() bool {
	if time.Since(pc.lastUsed) > 90*time.Second {
		return false
	}
	if err := pc.conn.SetReadDeadline(time.Now().Add(time.Millisecond)); err != nil {
		return false
	}
	_, err := pc.reader.Peek(1)
	return errors.Is(err, os.ErrDeadlineExceeded) && pc.conn.SetReadDeadline(time.Time{}) == nil
}

func (p *hostPool) acquire(ctx context.Context, pm *PoolManager, host, port string, proxyRaw string) (*pooledConn, bool, error) {
	for {
		if err := ctx.Err(); err != nil {
			return nil, false, err
		}
		pc := p.popIdle()
		if pc == nil {
			fresh, err := pm.dial(ctx, host, port, proxyRaw)
			return fresh, false, err
		}
		// Only this caller owns pc. Never block the pool on TLS I/O.
		if pc.reusable() {
			return pc, true, nil
		}
		p.drop(pc)
	}
}

func (p *hostPool) release(pc *pooledConn) {
	pc.lastUsed = time.Now()
	p.mu.Lock()
	p.idle = append(p.idle, pc)
	p.mu.Unlock()
}

func (p *hostPool) drop(pc *pooledConn) {
	pc.conn.Close()
}

func parseURLTarget(rawURL string) (scheme, host, port, path string, err error) {
	s := rawURL
	if strings.HasPrefix(s, "https://") {
		scheme = "https"
		s = s[len("https://"):]
		port = "443"
	} else if strings.HasPrefix(s, "http://") {
		scheme = "http"
		s = s[len("http://"):]
		port = "80"
	} else {
		return "", "", "", "", errors.New("unsupported URL scheme")
	}
	slash := strings.IndexByte(s, '/')
	hostport := s
	if slash == -1 {
		path = "/"
	} else {
		hostport = s[:slash]
		path = s[slash:]
	}
	if colon := strings.LastIndexByte(hostport, ':'); colon != -1 {
		host = hostport[:colon]
		port = hostport[colon+1:]
	} else {
		host = hostport
	}
	return scheme, host, port, path, nil
}

func doRequest(pm *PoolManager, req Request, parentCtx context.Context, enc *json.Encoder, wmu *sync.Mutex) {
	writeJSON := func(v interface{}) {
		wmu.Lock()
		_ = enc.Encode(v)
		wmu.Unlock()
	}
	dispatched := false
	fail := func(format string, args ...interface{}) {
		msg := fmt.Sprintf(format, args...)
		// 终态同时携带 error 与 done:true，确保读取器无论检查哪一字段都会结束
		writeJSON(map[string]interface{}{"id": req.ID, "error": msg, "done": true, "pre_dispatch": !dispatched})
	}

	scheme, host, port, path, err := parseURLTarget(req.URL)
	if err != nil {
		fail("parse url: %v", err)
		return
	}
	hostHeader := host
	if !(scheme == "https" && port == "443") && !(scheme == "http" && port == "80") {
		hostHeader = net.JoinHostPort(host, port)
	}

	timeout := 120 * time.Second
	if req.TimeoutSec > 0 {
		timeout = time.Duration(req.TimeoutSec) * time.Second
	}
	ctx, cancel := context.WithTimeout(parentCtx, timeout)
	defer cancel()

	hdrMap := map[string]string{}
	for _, kv := range req.Headers {
		hdrMap[strings.ToLower(kv[0])] = kv[1]
	}
	bodyLen := len(req.Body)
	hasBody := bodyLen > 0 || req.Method == "POST" || req.Method == "PUT" || req.Method == "PATCH"

	var b strings.Builder
	b.WriteString(req.Method)
	b.WriteByte(' ')
	b.WriteString(path)
	b.WriteString(" HTTP/1.1\r\n")
	b.WriteString("Host: " + hostHeader + "\r\n")

	writeOrdered := func(name, canonicalLower string) {
		if v, ok := hdrMap[canonicalLower]; ok {
			b.WriteString(name + ": " + v + "\r\n")
		}
	}
	writeOrdered("User-Agent", "user-agent")
	if hasBody {
		b.WriteString(fmt.Sprintf("Content-Length: %d\r\n", bodyLen))
	}
	skip := map[string]bool{"host": true, "user-agent": true, "content-length": true, "accept-encoding": true}
	for _, fixed := range []string{"authorization", "content-type", "x-aicode-account-track"} {
		if v, ok := hdrMap[fixed]; ok {
			display := map[string]string{"authorization": "Authorization", "content-type": "Content-Type", "x-aicode-account-track": "X-Aicode-Account-Track"}[fixed]
			b.WriteString(display + ": " + v + "\r\n")
			skip[fixed] = true
		}
	}
	for _, kv := range req.Headers {
		lower := strings.ToLower(kv[0])
		if !skip[lower] {
			b.WriteString(kv[0] + ": " + kv[1] + "\r\n")
			skip[lower] = true
		}
	}
	if ae, ok := hdrMap["accept-encoding"]; ok {
		b.WriteString("Accept-Encoding: " + ae + "\r\n")
	}
	b.WriteString("\r\n")
	wireHead := []byte(b.String())

	poolKey := host + ":" + port
	pool := pm.getPool(req.AccountKey, poolKey, req.Proxy)

	for attempt := 0; attempt < 2; attempt++ {
		if ctx.Err() != nil {
			fail("request cancelled or timed out: %v", ctx.Err())
			return
		}
		pc, reused, err := pool.acquire(ctx, pm, host, port, req.Proxy)
		if err != nil {
			if ctx.Err() != nil {
				fail("request cancelled or timed out: %v", ctx.Err())
			} else {
				fail("dial: %v", err)
			}
			return
		}

		// 本轮连接的取消监听器：闭包只捕获本连接，连接归池/丢弃前必须停掉并等待其退出
		connDone := make(chan struct{})
		watchWg := &sync.WaitGroup{}
		watchWg.Add(1)
		conn := pc.conn
		go func() {
			defer watchWg.Done()
			select {
			case <-ctx.Done():
				_ = conn.Close()
			case <-connDone:
			}
		}()
		stopConnWatch := func() {
			close(connDone)
			watchWg.Wait()
		}

		keepConn, resErr, earlyRetry := func() (bool, error, bool) {
			deadline := time.Now().Add(timeout)
			pc.conn.SetDeadline(deadline)

			// Only a stale connection that accepted zero bytes is safe to retry.
			// No response headers does not mean the POST was not processed.
			n, werr := pc.conn.Write(wireHead)
			dispatched = n > 0
			if werr == nil && bodyLen > 0 {
				_, werr = pc.conn.Write(req.Body)
			}
			if werr != nil {
				if ctx.Err() != nil {
					return false, fmt.Errorf("write cancelled or timed out: %w", ctx.Err()), false
				}
				if !dispatched && reused && attempt == 0 {
					return false, nil, true
				}
				return false, fmt.Errorf("write request: %w", werr), false
			}

			line, rerr := readStrictLine(pc.reader, 16*1024)
			if rerr != nil {
				if ctx.Err() != nil {
					return false, fmt.Errorf("read status cancelled or timed out: %w", ctx.Err()), false
				}
				return false, fmt.Errorf("read status: %w", rerr), false
			}
			parts := strings.SplitN(line, " ", 3)
			if len(parts) < 2 || !strings.HasPrefix(parts[0], "HTTP/") {
				return false, fmt.Errorf("invalid HTTP status line: %q", line), false
			}
			statusCode, serr := strconv.Atoi(parts[1])
			if serr != nil || statusCode < 100 || statusCode > 999 {
				return false, fmt.Errorf("invalid HTTP status code in line: %q", line), false
			}
			var rHeaders [][2]string
			var hdrErr error
			for i := 0; i < 200; i++ {
				l, herr := readStrictLine(pc.reader, 16*1024)
				if herr != nil {
					hdrErr = herr
					break
				}
				if l == "" {
					hdrErr = nil
					break
				}
				idx := strings.IndexByte(l, ':')
				if idx <= 0 {
					hdrErr = fmt.Errorf("malformed response header line: %q", l)
					break
				}
				rHeaders = append(rHeaders, [2]string{l[:idx], strings.TrimSpace(l[idx+1:])})
			}
			if hdrErr != nil {
				return false, fmt.Errorf("read response headers: %w", hdrErr), false
			}

			// 发出响应头后不再自动重试，所有正文错误明确作为失败终态上报
			writeJSON(ResponseHead{ID: req.ID, Status: statusCode, Headers: rHeaders})

			keepAlive, bodyErr := readBodyFramed(pc.reader, rHeaders, statusCode, req.Method, func(chunk []byte) {
				writeJSON(map[string]interface{}{"id": req.ID, "data": chunk})
			})
			if bodyErr != nil {
				if ctx.Err() != nil {
					return false, fmt.Errorf("response body read failed (request cancelled or timed out): %w", ctx.Err()), false
				}
				return false, fmt.Errorf("response body incomplete: %w", bodyErr), false
			}
			return keepAlive, nil, false
		}()

		// 先停止本轮 watcher 再决定归还或丢弃，彻底杜绝 watcher 误关已归池连接
		stopConnWatch()

		if resErr != nil {
			pool.drop(pc)
			fail("%v", resErr)
			return
		}
		if earlyRetry {
			pool.drop(pc)
			continue
		}
		if keepConn && ctx.Err() == nil {
			pool.release(pc)
		} else {
			pool.drop(pc)
		}
		writeJSON(map[string]interface{}{"id": req.ID, "done": true})
		return
	}
}

// readStrictLine 读取一行并要求以 CRLF 结尾（HTTP 规范行分隔符）
func readStrictLine(r *bufio.Reader, maxLen int) (string, error) {
	line, err := r.ReadString('\n')
	if err != nil {
		return "", err
	}
	if len(line) > maxLen {
		return "", errors.New("header line too long")
	}
	if !strings.HasSuffix(line, "\r\n") {
		return "", fmt.Errorf("line not terminated by CRLF: %q", line)
	}
	return strings.TrimSuffix(line, "\r\n"), nil
}

func readBodyFramed(r *bufio.Reader, rHeaders [][2]string, statusCode int, method string, emit func([]byte)) (bool, error) {
	chunked := false
	contentLen := -1
	shouldClose := false
	for _, kv := range rHeaders {
		lk := strings.ToLower(kv[0])
		lv := strings.ToLower(kv[1])
		if lk == "transfer-encoding" && strings.Contains(lv, "chunked") {
			chunked = true
		}
		if lk == "content-length" {
			n, err := strconv.Atoi(strings.TrimSpace(kv[1]))
			if err != nil || n < 0 {
				return false, fmt.Errorf("invalid Content-Length %q", kv[1])
			}
			contentLen = n
		}
		if lk == "connection" {
			for _, tok := range strings.Split(lv, ",") {
				if strings.TrimSpace(tok) == "close" {
					shouldClose = true
				}
			}
		}
	}
	if statusCode == 204 || statusCode == 304 || method == "HEAD" {
		contentLen = 0
		chunked = false
	}

	if chunked {
		for {
			szLine, err := readStrictLine(r, 1024)
			if err != nil {
				return false, fmt.Errorf("read chunk size line: %w", err)
			}
			rawSz := szLine
			if semi := strings.IndexByte(szLine, ';'); semi != -1 {
				rawSz = szLine[:semi]
			}
			rawSz = strings.TrimSpace(rawSz)
			if rawSz == "" {
				return false, errors.New("empty chunk size")
			}
			sz, perr := strconv.ParseInt(rawSz, 16, 63)
			if perr != nil || sz < 0 {
				return false, fmt.Errorf("invalid hex chunk size %q", rawSz)
			}
			if sz == 0 {
				// consume optional trailer fields terminated by empty CRLF
				for i := 0; i < 100; i++ {
					tl, terr := readStrictLine(r, 16*1024)
					if terr != nil {
						return false, fmt.Errorf("read chunk trailer: %w", terr)
					}
					if tl == "" {
						return !shouldClose, nil
					}
				}
				return false, errors.New("too many chunk trailer lines")
			}
			// Cap single chunk allocation reasonably; loop-read in 32KB slices
			remaining := sz
			buf := make([]byte, 32768)
			for remaining > 0 {
				want := remaining
				if int64(len(buf)) < want {
					want = int64(len(buf))
				}
				n, rerr := io.ReadFull(r, buf[:int(want)])
				if n > 0 {
					emit(buf[:n])
					remaining -= int64(n)
				}
				if rerr != nil {
					return false, fmt.Errorf("chunk data short read (wanted %d more bytes): %w", remaining+int64(n), rerr)
				}
			}
			// chunk data MUST be followed by exact CRLF
			crlf := make([]byte, 2)
			if _, err := io.ReadFull(r, crlf); err != nil {
				return false, fmt.Errorf("missing CRLF after chunk data: %w", err)
			}
			if crlf[0] != '\r' || crlf[1] != '\n' {
				return false, fmt.Errorf("invalid delimiter after chunk data: %q", crlf)
			}
		}
	} else if contentLen >= 0 {
		remaining := contentLen
		buf := make([]byte, 32768)
		for remaining > 0 {
			want := remaining
			if len(buf) < want {
				want = len(buf)
			}
			m, err := io.ReadFull(r, buf[:want])
			if m > 0 {
				emit(buf[:m])
				remaining -= m
			}
			if err != nil {
				return false, fmt.Errorf("content-length short read: wanted %d bytes total, still missing %d: %w", contentLen, remaining, err)
			}
		}
		return !shouldClose, nil
	}

	// No framing: read until EOF; close connection afterwards (not reusable)
	buf := make([]byte, 32768)
	for {
		m, err := r.Read(buf)
		if m > 0 {
			emit(buf[:m])
		}
		if err != nil {
			if errors.Is(err, io.EOF) {
				return false, nil
			}
			return false, fmt.Errorf("read until EOF failed: %w", err)
		}
	}
}

func main() {
	pm := NewPoolManager()
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 0, 64*1024), 256*1024*1024)
	enc := json.NewEncoder(os.Stdout)
	var wmu sync.Mutex

	rootCtx, rootCancel := context.WithCancel(context.Background())
	var cancelsMu sync.Mutex
	activeCancels := make(map[string]context.CancelFunc)
	var activeWg sync.WaitGroup

	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var req Request
		if err := json.Unmarshal([]byte(line), &req); err != nil {
			wmu.Lock()
			_ = enc.Encode(map[string]interface{}{"id": "?", "error": fmt.Sprintf("bad json: %v", err), "done": true})
			wmu.Unlock()
			continue
		}
		if req.CancelID != "" {
			cancelsMu.Lock()
			if cf, ok := activeCancels[req.CancelID]; ok {
				cf()
			}
			cancelsMu.Unlock()
			continue
		}
		reqCtx, reqCancel := context.WithCancel(rootCtx)
		cancelsMu.Lock()
		activeCancels[req.ID] = reqCancel
		cancelsMu.Unlock()

		activeWg.Add(1)
		go func(r Request, c context.Context, rc context.CancelFunc) {
			defer func() {
				cancelsMu.Lock()
				delete(activeCancels, r.ID)
				cancelsMu.Unlock()
				rc()
				activeWg.Done()
			}()
			doRequest(pm, r, c, enc, &wmu)
		}(req, reqCtx, reqCancel)
	}
	// stdin EOF：立即取消所有在途请求并退出，避免在调用方关闭后遗留挂起连接
	rootCancel()
	cancelsMu.Lock()
	for _, cf := range activeCancels {
		cf()
	}
	cancelsMu.Unlock()
	activeWg.Wait()
}
