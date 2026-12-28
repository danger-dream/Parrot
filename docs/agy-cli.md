# AGY CLI 渠道（实验性）

AGY CLI 的 `promptRules.match.providers` 使用 `antigravity-cli`，原生渠道仍用 `antigravity`。全局规则和匹配两者的通配规则仍然生效。OAuth 账号继续使用 `antigravity`。

在管理页的「AGY 渠道」里选择已有的 Antigravity OAuth 账号，设置模型和独立别名，保存后用别名请求。账号邮箱应唯一，模型须在该账号当前端点的目录中。原生 Antigravity 渠道仍可使用。这个后端直接请求上游，不会运行本地 CLI 或执行工具。

也可以在 `channels` 数组添加一项：

```json
{
  "name": "agy-example",
  "customBackend": "agy-acp-cli",
  "protocol": "openai-responses",
  "accountEmail": "example@example.invalid",
  "models": [{"real": "gemini-3.1-pro-low", "alias": "agy/pro"}],
  "toolsMode": "client_only",
  "systemPromptMode": "replace",
  "enabled": true
}
```

- `client_only` 只传客户端工具，适合一般客户端。`native_only` 只发内置声明，`merge` 合并同名时优先内置；客户端需要能处理相应调用。
- `replace` 优先用客户端系统提示，`append_system` 追加到简短默认提示后，`user_wrapper` 放到用户消息中。默认提示和工具说明为简写版。
- 默认从客户端 User-Agent 提取名称和版本，作为请求元数据发给上游。用 `followHarnessUA: false` 关闭跟随。不要把密钥放进客户端标识。
- `baseUrl` 会覆盖账号端点并接收 OAuth 令牌，正常使用请省略。仅向可信代理和端点发送请求。`AGY_TRANSPORT_INSECURE=1` 仅限断网测试。
- 首次请求会为轨迹写入 ACL。账号冷却与原生渠道共享。断连后发生跨账号故障切换时，上游可能已处理先前的请求。

## 构建和离线检查

Dockerfile 增加 Go 构建阶段。源码运行时在 `cmd/agytransport` 下执行 `go build -o /path/to/agytransport .`，将 `AGY_CLI_TRANSPORT_BIN` 指向生成文件。更新 Go 代码后须重新构建，单独更新 Python 代码不会更新这个文件。

在仓库根目录执行（测试镜像需含 OpenSSL CLI）：

```sh
docker build -t parrot-agy-test .
check() {
  docker run --rm --network none -v "$PWD/scripts/agy-tests:/tests:ro" \
    --tmpfs /data:uid=1000,gid=1000,mode=0700 --entrypoint sh parrot-agy-test -ec "$1"
}
check 'export ANTHROPIC_PROXY_DATA_DIR=/tmp/agy-v2-offline/data ANTHROPIC_PROXY_CONFIG=/tmp/agy-v2-offline/data/config.json; python -B /tests/offline.py'
check 'mkdir /tmp/agy-v2-offline; ln -s /data /tmp/agy-v2-offline/data; ANTHROPIC_PROXY_DATA_DIR=/data AGY_TRANSPORT_INSECURE=1 AGY_TEST_RECOVERY=1 python -B /tests/recovery_check.py'
check 'python -B - </tests/panel_check.py'
```
