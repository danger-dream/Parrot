# parrot-go-tls-client 0.3.2

Python ctypes + Go/uTLS 的可取消 HTTPS/HTTP/1.1 传输原语。固定 profile：
**`antigravity-ls-2.36.0`**。业务协议、OAuth、SSE 事件解析、路由与业务重试不属于本库。

## 指纹证据边界

当前档案只提议 HTTP/1.1 ALPN；ClientHello 参数见 `ls_spec.go`。早期 LS 2.22.0
样本的 h2 SETTINGS 与 JA3 比较是历史证据，不能当作 2.36.0 的线级验证。
`daily-cloudcode*48676/66913.bin` 来自人工 curl/8.14.1 探测，不是 LS，不能据此改 profile。
回环测试验证 ALPN 与传输契约，不证明官方所有 TLS 字节、会话恢复、动态行为或业务成功。

## 安装与预编译交付

普通使用者只需要 Python >=3.10，不需要安装 Go 或 C 编译器：

```sh
python -m pip install .
```

包内提供维护者预编译的 Linux amd64/arm64 库。安装按机器架构选择、校验 ELF 与 SHA256，
并核对源码身份；产物缺失、不匹配时明确失败，不下载未知库、不现场编译、不回退普通 TLS。
当前产物要求 glibc >=2.34；旧 glibc 主机可使用 Parrot 发布的 Docker 镜像。
wheel 为 `py3-none-linux_<arch>`，不绑定 CPython ABI，不宣称 musl/Windows/macOS 支持。

Parrot 的 `vendor/parrot-go-tls-client/SOURCE.json` 记录源码与产物快照，
`prebuilt/manifest.json` 将每个库绑定到源码 SHA256、架构、Go 版本和最低 glibc。
安装后的 `native_build.json` 与 Go `ParrotBuildInfo` 用于发布前校验实际加载库身份。
只允许这两份受控 `.so` 随仓交付，不复制任意开发目录产物。运行时只导入已安装包。

仅维护者重新构建需要 Go 1.24.x、C 编译器（交叉构建还需对应工具链）：

```sh
# 在 Parrot 仓库执行；先完成独立包修改和测试，再构建与同步
python scripts/build_go_tls.py --source /path/to/parrot-go-tls-client --arch all
python scripts/sync_go_tls_vendor.py /path/to/parrot-go-tls-client
python scripts/sync_go_tls_vendor.py --check
```

`go.mod`/`go.sum` 固定依赖，不要 `go get -u`。交叉编译不等于目标架构运行验收；
两架构 native runner 必须验证随包交付的真实库。同步/验收见 `docker/INTEGRATION.md`。

## 生命周期与流式 API

```python
from parrot_go_tls_client import Client, NativeError

with Client() as client:
    with client.start("GET", "https://example.invalid/", timeout=30) as request:
        while True:
            event = request.poll(1000)  # async adapter uses nonblocking poll(0)
            if event["kind"] == "error":
                raise NativeError(event)
            if event["kind"] == "eof":
                break
            # headers: status + headers_raw byte pairs; data: base64 raw body bytes
```

- `start` 立即返回句柄；事件为 dispatch、uploaded、headers、data、error、eof。
- 有界生命周期事件与 body 队列、32KiB 分块；消费慢时背压，不累积无界 SSE。最终响应前的
  临时状态不会透出，源站状态行和响应头（含全部临时响应）共限 1 MiB。不支持 `101` 协议切换。
- `cancel` 立即取消 Go context；`close` 等待 native 请求停止并释放句柄；Client.close 取消所有所属请求。
- 每个在途请求独占 HTTP/1.1 连接；仅在上传成功且完整读取最终响应后，才允许同一 Client
  按源站及实际拨号地址复用健康空闲连接。无 `net/http.Transport` 隐式重试或重定向；
  带 `Connection: close` 的请求不会归池。上层仅在确定未发时选择另一条路由。
- 无法编码的 Host 在拨号前报错。dispatch 是 TLS 完成后、HTTP 请求字节可能发出前的保守边界；
  一旦跨过就永不回退为“未发”。uploaded 仅在请求写入成功后发出。异常携带 code/phase/dispatched，
  不靠错误字符串判断安全重试。上传失败后最多等待 250 ms 读完最终响应头（若读超时更短则遵从它），
  让已到达的 413 等最终响应仍可按正常读超时交付。
- connect/read/write timeout 为请求私有；可选 timeout 是整个 native 请求上限。
  Parrot 的 firstByte/idle/total 仍由其 runtime 管理，并调用 native cancel 终止 I/O。
- 目标证书默认验证；支持附加 CA PEM。insecure 仅显式本地诊断使用，不能为指纹而关闭验证。
- direct、SOCKS5（目标远端解析）、认证 HTTP CONNECT、验证代理证书的 HTTPS CONNECT。
  SS2022 复用 Parrot 的认证/目标锁定/单次 CONNECT 桥，Go 不实现第二套 Shadowsocks。
- `dial_ips` 注入**直接 socket 对端**的解析结果；`require_resolved=True` 禁止 Go 静默 DNS 回退。
  目标 URL/SNI/Host 不改。代理场景只解析代理主机，不本地解析目标域名。
- **原始压缩响应**，不自动添加 Accept-Encoding，也不解压。Parrot HTTPX 统一解码一次。
- 仅 HTTPS，源站 ALPN 只提议 HTTP/1.1（无 ALPN 的 HTTP/1.x 服务也可用），不回退其他档案。
- TCP 保活配置在实际拨号的第一跳上；Linux 另尽力设置 `TCP_USER_TIMEOUT`。后续代理链路
  和请求是否可切换仍由协议自身及上层控制。

`Client.request/get/post` 是有限响应便利封装，默认最多128MiB，超限明确报错；**不是 SSE API**。
Parrot 适配入口是 `src/transports/go_tls.py` 的 AsyncBaseTransport/AsyncByteStream。

## 本地验收

```sh
GOTOOLCHAIN=local go test -race -count=1 ./...
python -B test/test_compare.py
# 历史 2.22.0 离线 h2 样本工具（不是当前档案验收）
python test/final_compare.py --ls-ch /path/ls.bin --ls-h2 /path/ls-h2.bin \
  --pg-ch /path/client.bin --pg-h2 /path/client-h2.bin
# 不含编译器的容器安装/加载预编译库（Go源码测试另行执行）
 docker build -f docker/Dockerfile.build -t parrot-go-tls-local .
```

Parrot 传输回归：安装 vendor 包后通过 `src/tests/isolated_pytest.py` 运行
`test_go_tls_transport.py`、`test_antigravity_tls_fingerprint.py`、`test_ss2022_curl_bridge.py`。
这些测试不访问真实账号或外部模型；arm64 必须在对应 runner 验证，不能从 amd64 成功推断。
