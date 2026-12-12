"""共享访问控制。local 是管理员和旧会话所有者，用户令牌只读共享知识库。"""

import hmac
import json
import os

from core import config


def authenticate(provided=""):
    admin = os.getenv(config.api_auth_enabled_env, "").strip()
    raw = os.getenv("API_USER_TOKENS", "").strip()
    if not admin and not raw:
        return "local"
    try:
        users = json.loads(raw) if raw else {}
        if not isinstance(users, dict) or not (users or admin):
            raise ValueError
        tokens = {"local": admin} if admin else {}
        for user, token in users.items():
            if (
                not user.strip()
                or user == "local"
                or not isinstance(token, str)
                or not token.strip()
                or token.strip() in tokens.values()
            ):
                raise ValueError
            tokens[user] = token.strip()
    except ValueError as exc:
        raise RuntimeError("请检查 API_USER_TOKENS 配置") from exc
    for user, token in tokens.items():
        if hmac.compare_digest(token.encode(), provided.strip().encode()):
            return user
    return None


def read_upload(filename, raw):
    if not filename or not filename.lower().endswith(".txt"):
        raise ValueError("目前仅支持 TXT 文件")
    if len(raw) > config.upload_max_bytes:
        raise ValueError("文件超过 20 MB 上限")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("文件必须使用 UTF-8 编码") from None
    if not text.strip():
        raise ValueError("文件内容不能为空")
    return text
