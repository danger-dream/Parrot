import json
from pathlib import Path

base_acc = {
    "provider": "antigravity",
    "enabled": True,
    "project_id": "offline-proj",
    "access_token": "ya29.OFFLINE_TOKEN",
    "refresh_token": "1//OFFLINE_REFRESH",
    "expired": "2099-01-01T00:00:00Z",
    "generationId": "offgen1",
    "account_model_catalog": {
        "antigravityGenerationBaseUrl": "https://127.0.0.1:18443",
        "models": [
            {"id": "gemini-3.1-pro-low", "modelEnum": "MODEL_PLACEHOLDER_M36", "maxOutputTokens": 65535},
            {"id": "gemini-4-carbon-high", "modelEnum": "MODEL_PLACEHOLDER_M427", "maxOutputTokens": 262144},
        ],
    },
}

cfg = {
    "listen": {"host": "127.0.0.1", "port": 22131},
    "apiKeys": {
        "keyA": {"key": "sk-offline-key-A", "allowedModels": [], "enabled": True},
        "keyB": {"key": "sk-offline-key-B", "allowedModels": [], "enabled": True},
    },
    "channels": [
        {
            "name": "agy-client-only",
            "protocol": "openai-responses",
            "customBackend": "agy-acp-cli",
            "accountEmail": "off1@example.com",
            "baseUrl": "https://127.0.0.1:18443",
            "models": [{"real": "gemini-3.1-pro-low", "alias": "alias/pro"}, {"real": "gemini-4-carbon-high", "alias": "agy/acp-carbon"}],
            "enabled": True, "priority": 1, "toolsMode": "client_only", "systemPromptMode": "append_system",
        },
        {
            "name": "agy-merge-fixed",
            "protocol": "openai-responses",
            "customBackend": "agy-acp-cli",
            "accountEmail": "off1@example.com",
            "baseUrl": "https://127.0.0.1:18443",
            "clientInfoName": "omp", "clientInfoVersion": "19.8.14",
            "models": [{"real": "gemini-3.1-pro-low", "alias": "alias/merge"}],
            "enabled": True, "priority": 1, "toolsMode": "merge", "followHarnessUA": False, "systemPromptMode": "user_wrapper",
        },
        {
            "name": "agy-https-proxy",
            "protocol": "openai-responses",
            "customBackend": "agy-acp-cli",
            "accountEmail": "off1@example.com",
            "baseUrl": "https://127.0.0.1:18443",
            "proxy": "https://127.0.0.1:18446",
            "models": [{"real": "gemini-3.1-pro-low", "alias": "alias/httpsproxy"}],
            "enabled": True, "priority": 1, "toolsMode": "client_only", "maxSessions": 16,
        },
    ],
    "oauthAccounts": [
        {**base_acc, "email": "off1@example.com"},
        {**base_acc, "email": "off2-disabled@example.com", "enabled": False},
    ],
    "antigravityOAuth": {"enabled": True},
    "management": {"managementKey": "pmk-offline123", "allowedOrigins": []},
    "telegram": {"enabled": False}, "notifications": {}, "updateChecker": {"enabled": False},
    "oauth": {"refreshIntervalMinutes": 99999},
    "stateDbPath": "state.db",
}
p = Path("/tmp/agy-v2-offline/data/config.json")
p.write_text(json.dumps(cfg))
print("wrote", p)
