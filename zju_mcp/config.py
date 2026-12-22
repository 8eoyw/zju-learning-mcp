import hashlib
import hmac
import os
import re
import shlex
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

REDIRECTS = (
    "https://chatgpt.com/connector_platform_oauth_redirect,"
    "https://chatgpt.com/connector/oauth,"
    "https://chatgpt.com/aip,"
    "https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback,"
    "https://oauth-redirect.googleusercontent.com/r,https://oauth-redirect.googleusercontent.com/a,"
    "http://127.0.0.1,http://localhost,https://gemini.google.com,https://vertexaisearch.cloud.google.com"
)


@dataclass(frozen=True)
class Settings:
    public_url: str
    host: str
    port: int
    courses_dir: Path
    data_dir: Path
    db: Path
    passphrase_hash_file: Path
    sync_config: Path
    sync_status: Path
    sync_courses: Path
    python: Path
    cli: Path
    sync_lock: Path
    sync_cmd: tuple[str, ...]
    allowed_redirect_prefixes: tuple[str, ...]
    allowed_hosts: tuple[str, ...]
    todo_cache_seconds: int
    access_token_ttl: int
    refresh_token_ttl: int
    no_auth: bool
    sync_cwd: Path | None = None
    sync_interval_seconds: int = 7200
    lang: str = "zh-CN"
    log_dir: Path = Path("./logs")

    @classmethod
    def from_env(cls):
        def env(key, default):
            return os.environ.get("ZJU_" + key, str(default))

        def csv(key, default):
            return tuple(x.strip() for x in env(key, default).split(",") if x.strip())

        data = Path(env("DATA_DIR", "./data"))
        url = env("MCP_PUBLIC_URL", "http://127.0.0.1:8460").rstrip("/")
        origin = urlsplit(url)
        if (
            not origin.hostname
            or origin.username is not None
            or origin.path
            or origin.port == 0
            or origin.query
            or origin.fragment
            or (
                origin.scheme != "https"
                and not (origin.scheme == "http" and origin.hostname in {"127.0.0.1", "localhost", "::1"})
            )
        ):
            raise ValueError("Invalid public URL")
        host = env("MCP_HOST", "127.0.0.1")
        no_auth = env("MCP_NO_AUTH", "0") == "1"
        if no_auth and host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("No-auth requires loopback")
        lang = env("MCP_LANG", "zh-CN")
        if lang not in {"zh-CN", "zh-TW", "en"}:
            raise ValueError("Invalid ZJU_MCP_LANG")
        hosts = dict.fromkeys((origin.netloc, origin.hostname, "127.0.0.1:*", "localhost:*"))
        cwd = env("SYNC_CWD", "")
        cli = env("CLI", "") or shutil.which("zju") or "./vendor/zju-learning-cli/zju.py"
        settings = cls(
            public_url=url,
            host=host,
            port=int(env("MCP_PORT", 8460)),
            courses_dir=Path(env("COURSES_DIR", "./courses")),
            data_dir=data,
            db=Path(env("MCP_DB", data / "zju_mcp.sqlite3")),
            passphrase_hash_file=Path(env("PASSPHRASE_HASH_FILE", data / "passphrase.hash")),
            sync_config=Path(env("SYNC_CONFIG", data / "sync_config.json")),
            sync_status=Path(env("SYNC_STATUS", data / "sync_status.json")),
            sync_courses=Path(env("SYNC_COURSES", data / "sync_courses.json")),
            python=Path(env("PYTHON", sys.executable)),
            cli=Path(cli),
            sync_lock=Path(env("SYNC_LOCK", data / "sync.lock")),
            sync_cmd=tuple(shlex.split(env("SYNC_CMD", ""))),
            allowed_redirect_prefixes=csv("ALLOWED_REDIRECT_PREFIXES", REDIRECTS),
            allowed_hosts=csv("ALLOWED_HOSTS", "") or tuple(hosts),
            todo_cache_seconds=int(env("TODO_CACHE_SECONDS", 600)),
            access_token_ttl=int(env("ACCESS_TOKEN_TTL", 86400)),
            refresh_token_ttl=int(env("REFRESH_TOKEN_TTL", 2592000)),
            no_auth=no_auth,
            sync_cwd=Path(cwd) if cwd else None,
            sync_interval_seconds=max(300, int(env("SYNC_INTERVAL_SECONDS", 7200))),
            lang=lang,
            log_dir=Path(env("MCP_LOG_DIR", "./logs")),
        )
        if not 1 <= settings.port <= 65535 or min(settings.access_token_ttl, settings.refresh_token_ttl) < 1:
            raise ValueError("Invalid port or TTL")
        return settings


def hash_passphrase(passphrase: str, *, salt: bytes | None = None, iterations: int = 600_000) -> str:
    if not isinstance(passphrase, str) or not 1 <= len(passphrase) <= 1024:
        raise ValueError("Passphrase must contain 1–1024 characters")
    salt = os.urandom(16) if salt is None else salt
    if not isinstance(salt, bytes) or not 1 <= len(salt) <= 256:
        raise ValueError("Invalid salt")
    bounded(iterations, 1, 10_000_000)
    digest = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_passphrase(passphrase: str, encoded: str) -> bool:
    if not isinstance(encoded, str) or not isinstance(passphrase, str) or not 1 <= len(passphrase) <= 1024:
        return False
    match = re.fullmatch(
        r"pbkdf2_sha256\$([0-9]{1,8})\$([a-fA-F0-9]{2,512})\$([a-fA-F0-9]{64})", encoded.strip()
    )
    if not match:
        return False
    count, salt, digest = match.groups()
    if not 1 <= int(count) <= 10_000_000 or len(salt) % 2:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), bytes.fromhex(salt), int(count))
    return hmac.compare_digest(actual, bytes.fromhex(digest))


def bounded(value: int, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"Expected integer {low}..{high}")
    return value


def checked(value: str, size: int, optional=False) -> str:
    if not isinstance(value, str) or len(value) > size or not value.isprintable():
        raise ValueError("Invalid text")
    value = value.strip()
    if not value and not optional:
        raise ValueError("Empty text")
    return value


def course_allowed(keys, include, ignore):
    def matches(patterns):
        return any(token and any(token in key for key in keys) for token in patterns)

    return not matches(ignore) and (not include or matches(include))


def check_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{12}", value):
        raise ValueError("Invalid material_id")
    return value


def truncate(text: str, max_chars: int) -> str:
    note = "\n…（已截斷）"
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - len(note))].rstrip() + note[:max_chars]
