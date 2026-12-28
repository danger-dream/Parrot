"""AGY request formatting and tool schemas."""
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Optional


def native_tools_wrapper():
    return json.loads(Path(__file__).with_name('agy_tools.json').read_text(encoding='utf-8'))


def sanitize_acp_value(value: Optional[str], *, is_version: bool = False) -> str:
    """ACP clientInfo 值清洗（经 10 组隔离实验逐字段验证）：
      - name 段：仅允许 [a-z0-9-]，其余字符（含 '.' '_' '/' '+' 空格）均压缩为单个 '-'
          例: 'my.name.test' -> 'my-name-test', 'Example_Web.UI' -> 'example-web-ui'
      - version 段（is_version=True）：额外保留 '.'，其余字符压缩为 '-'
          例: 'v1.2.3_rc.4' -> 'v1.2.3-rc.4', '1.0+meta' -> '1.0-meta'
      - 空或清洗后为空 -> 'unknown'
    """
    if not value:
        return "unknown"
    s = value.strip().lower()
    pat = r"[^a-z0-9.-]+" if is_version else r"[^a-z0-9-]+"
    s = re.sub(pat, "-", s)
    s = s.strip("-")
    return s or "unknown"


def format_user_request(text: str, now: Optional[datetime] = None) -> str:
    """用户消息包装模板（实测原文，含换行位置）。"""
    dt = now or datetime.now().astimezone()
    iso_local = dt.isoformat(timespec="seconds")
    return (
        f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n"
        f"<ADDITIONAL_METADATA>\nThe current local time is: {iso_local}.\n</ADDITIONAL_METADATA>"
    )
