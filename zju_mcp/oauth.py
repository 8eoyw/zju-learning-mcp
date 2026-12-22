import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import time
from urllib.parse import parse_qs, unquote, urlsplit

log = logging.getLogger("zju_mcp.oauth")

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .config import Settings, verify_passphrase
from .db import Database

HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
}


def digest(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


class RevocationForm:
    """MCP 1.30 requires a client_secret key even for public and Basic clients."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope["path"] != "/revoke"
            or scope["method"] != "POST"
            or not Headers(scope=scope)
            .get("content-type", "")
            .startswith("application/x-www-form-urlencoded")
        ):
            return await self.app(scope, receive, send)

        # Starlette takes the last occurrence, preserving an explicit secret.
        # The SDK still enforces its body limit and authenticates the client.
        first = True

        async def receive_form():
            nonlocal first
            message = await receive()
            if first and message["type"] == "http.request":
                first = False
                return dict(message, body=b"client_secret=&" + message.get("body", b""))
            return message

        await self.app(scope, receive_form, send)


def allowed_redirect(uri: str, prefixes: tuple[str, ...]) -> bool:
    try:
        target = urlsplit(uri)
        loopback = target.hostname in ("127.0.0.1", "localhost", "::1")
        if target.scheme != "https" and not (loopback and target.scheme == "http"):
            return False
        if (
            not target.hostname
            or target.username is not None
            or "#" in uri
            or len(uri) > 2048
            or target.port == 0
            or re.search(r"[\\*\s\x00-\x1f]", unquote(uri))
            or "%" in target.path
            or "//" in target.path
            or ".." in target.path.split("/")
            or {"code", "state", "error"} & parse_qs(target.query, keep_blank_values=True).keys()
        ):
            return False
        for raw in prefixes:
            base = urlsplit(raw)
            if (target.scheme, target.hostname) != (base.scheme, base.hostname):
                continue
            if target.port != base.port and not (loopback and base.port is None):
                continue
            path = base.path.rstrip("/")
            if (target.path == path or target.path.startswith(path + "/")) and (
                not base.query or target.query == base.query
            ):
                return True
    except ValueError:
        return False
    return False


COPY = {
    "zh-CN": {
        "title": "授权 ZJU 学习助手",
        "app": "应用（自报名称）",
        "redirect": "回调地址",
        "scope": "权限范围",
        "default": "默认",
        "passphrase": "访问口令",
        "allow": "同意并授权",
        "notice": "应用可读取课件与作业、同步课程、读写学习记录，但不能提交作业。"
        "如果不认识此应用，请关闭页面。",
        "invalid": "授权请求无效或已过期",
        "origin": "来源无效",
        "limit": "尝试次数过多，请稍后再试",
        "unavailable": "暂时无法授权",
        "wrong": "访问口令错误",
    },
    "zh-TW": {
        "title": "授權 ZJU 學習助手",
        "app": "應用程式（自行申報）",
        "redirect": "回呼網址",
        "scope": "要求範圍",
        "default": "預設",
        "passphrase": "通行密語",
        "allow": "同意並授權",
        "notice": "應用程式可讀取課件與作業、同步課程、讀寫學習紀錄，但不能繳交作業。"
        "如果不認識此應用程式，請關閉此頁。",
        "invalid": "授權要求無效或已逾期",
        "origin": "來源無效",
        "limit": "嘗試次數過多，請稍後再試",
        "unavailable": "目前無法授權",
        "wrong": "通行密語錯誤",
    },
    "en": {
        "title": "Authorize ZJU Study Assistant",
        "app": "App (self-reported)",
        "redirect": "Redirect URL",
        "scope": "Requested scopes",
        "default": "Default",
        "passphrase": "Passphrase",
        "allow": "Authorize",
        "notice": "This app can read materials and assignments, sync courses, and read and write learning "
        "records. It cannot submit assignments. Close this page if you don’t recognize the app.",
        "invalid": "Invalid or expired authorization request",
        "origin": "Invalid origin",
        "limit": "Too many attempts. Try again later.",
        "unavailable": "Authorization unavailable",
        "wrong": "Incorrect passphrase",
    },
}


def consent_page(req, name, params, lang="zh-CN", *, nonce=""):
    t = COPY[lang]
    scopes = " ".join(params.scopes or []) or t["default"]
    return f"""<!doctype html><html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{t["title"]}</title>
<style nonce="{nonce}">
body {{font: 1rem/1.6 system-ui, sans-serif; color: #142c45; background: #f3f6fa; margin: 1rem}}
main {{max-width: 28rem; margin: 7vh auto; background: white; padding: 2rem; border-radius: 1rem}}
h1 {{font-size: 1.5rem; margin-top: 0}} dd {{margin: 0 0 .75rem; overflow-wrap: anywhere}}
dt, label {{font-weight: 600}} input, button {{box-sizing: border-box; width: 100%; font: inherit;
padding: .6rem; border-radius: .4rem; border: 1px solid #657989; margin-top: .5rem}}
button {{background: #1258a5; color: white; cursor: pointer; border: 0}}
</style></head><body><main>
<h1>{t["title"]}</h1><dl>
<dt>{t["app"]}</dt><dd><bdi>{html.escape(name)}</bdi></dd>
<dt>{t["redirect"]}</dt><dd><bdi>{html.escape(str(params.redirect_uri))}</bdi></dd>
<dt>{t["scope"]}</dt><dd><bdi>{html.escape(scopes)}</bdi></dd></dl>
<p>{t["notice"]}</p>
<form method="post" action="/login"><input type="hidden" name="req" value="{html.escape(req)}">
<label>{t["passphrase"]}<input name="passphrase" type="password" autocomplete="current-password" required></label>
<button>{t["allow"]}</button></form></main></body></html>"""


class Provider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db

    def _client_secret(self, client_id):
        # SDK authenticates confidential clients by comparing raw values. Derive
        # rather than persist them. Changing the verifier requires re-registration.
        key = self.settings.passphrase_hash_file.read_bytes().strip()
        if not key.startswith(b"pbkdf2_sha256$"):
            raise ValueError("Missing verifier")
        return hmac.digest(key, b"zju-mcp/dcr/v1:" + client_id.encode(), "sha256").hex()

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self.db.connect() as con:
            row = con.execute("SELECT metadata FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
        if not row:
            return None
        client = OAuthClientInformationFull.model_validate_json(row[0])
        if not all(
            allowed_redirect(str(u), self.settings.allowed_redirect_prefixes)
            for u in client.redirect_uris or []
        ):
            return None
        if client.token_endpoint_auth_method != "none":
            try:
                client.client_secret = self._client_secret(client_id)
            except (OSError, ValueError):
                return None
        return client

    def _valid_resource(self, resource: str | None) -> bool:
        return resource in (
            None,
            self.settings.public_url,
            self.settings.public_url + "/",
            self.settings.public_url + "/mcp",
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = client_info.redirect_uris
        if (
            not uris
            or len(uris) > 16
            or not all(allowed_redirect(str(uri), self.settings.allowed_redirect_prefixes) for uri in uris)
        ):
            log.warning("DCR rejected invalid_redirect_uri: client=%r uris=%r", client_info.client_name, [str(u) for u in (uris or [])])
            raise RegistrationError("invalid_redirect_uri", "Untrusted redirect URI")
        if client_info.token_endpoint_auth_method is None:
            client_info.token_endpoint_auth_method = (
                "client_secret_post" if client_info.client_secret else "none"
            )
        if (
            not client_info.client_id
            or len(client_info.client_name or "") > 160
            or client_info.token_endpoint_auth_method
            not in ("none", "client_secret_post", "client_secret_basic")
        ):
            log.warning("DCR rejected invalid_client_metadata: client=%r auth_method=%r", client_info.client_name, client_info.token_endpoint_auth_method)
            raise RegistrationError("invalid_client_metadata")
        if client_info.token_endpoint_auth_method != "none":
            try:
                client_info.client_secret = self._client_secret(client_info.client_id)
            except (OSError, ValueError):
                raise RegistrationError(
                    "invalid_client_metadata", "Client authentication unavailable"
                ) from None
        metadata = client_info.model_dump_json(exclude={"client_secret"})
        with self.db.connect(write=True) as con:
            con.execute("INSERT INTO oauth_clients VALUES(?,?)", (client_info.client_id, metadata))

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if (
            params.redirect_uri not in (client.redirect_uris or [])
            or not allowed_redirect(str(params.redirect_uri), self.settings.allowed_redirect_prefixes)
            or not re.fullmatch("[A-Za-z0-9_-]{43}", params.code_challenge)
            or not self._valid_resource(params.resource)
        ):
            log.warning("Authorize rejected: client=%r redirect_uri=%r resource=%r", client.client_name, str(params.redirect_uri), params.resource)
            raise AuthorizeError("invalid_request", "Invalid redirect URI, PKCE challenge or resource")
        raw = secrets.token_urlsafe(32)
        now = int(time.time())
        with self.db.connect(write=True) as con:
            for table in ("oauth_pending_auth", "oauth_codes", "oauth_tokens"):
                con.execute(f"DELETE FROM {table} WHERE expires_at<=?", (now,))
            con.execute(
                "INSERT INTO oauth_pending_auth VALUES(?,?,?,?)",
                (digest(raw), client.client_id, params.model_dump_json(), now + 600),
            )
        return f"{self.settings.public_url}/login?req={raw}"

    async def login(self, request: Request) -> Response:
        def error(message="invalid", status=400):
            return HTMLResponse(COPY[self.settings.lang][message], status, headers=HEADERS)

        post = request.method == "POST"
        if post:
            origin = request.headers.get("origin")
            sec_fetch_site = request.headers.get("sec-fetch-site")
            same_origin_null = origin == "null" and sec_fetch_site == "same-origin"
            if origin and origin != self.settings.public_url and not same_origin_null:
                return error("origin", 403)
            if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
                return error()
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 8192:
                    return error()
                body.extend(chunk)
            try:
                form = parse_qs(body.decode(), max_num_fields=4, keep_blank_values=True)
            except ValueError:
                return error()
            req = form.get("req", [""])[0]
            password = form.get("passphrase", [""])[0]
        else:
            req = request.query_params.get("req", "")
        if not re.fullmatch("[A-Za-z0-9_-]{43}", req):
            return error()
        with self.db.connect() as con:
            row = con.execute(
                "SELECT * FROM oauth_pending_auth WHERE req_hash=? AND expires_at>?",
                (digest(req), time.time()),
            ).fetchone()
        if not row:
            return error()
        client = await self.get_client(row["client_id"])
        params = AuthorizationParams.model_validate_json(row["params"])
        if not client or params.redirect_uri not in (client.redirect_uris or []):
            return error()
        if not post:
            nonce = secrets.token_urlsafe(18)
            headers = HEADERS.copy()
            headers["Content-Security-Policy"] += f"; style-src 'nonce-{nonce}'"
            page = consent_page(
                req, client.client_name or row["client_id"], params, self.settings.lang, nonce=nonce
            )
            return HTMLResponse(page, headers=headers)

        # Reserve an attempt before doing expensive work, including concurrent POSTs.
        ip = request.client.host if request.client else "unknown"
        with self.db.connect(write=True) as con:
            now = time.time()
            con.execute("DELETE FROM auth_failures WHERE ts<=?", (now - 900,))
            count = con.execute("SELECT count(*) FROM auth_failures WHERE ip=?", (ip,)).fetchone()[0]
            if count >= 5:
                return error("limit", 429)
            attempt = con.execute("INSERT INTO auth_failures VALUES(?,?)", (ip, now)).lastrowid
        try:
            encoded = self.settings.passphrase_hash_file.read_text().strip()
        except (OSError, UnicodeError):
            return error("unavailable", 503)
        if not await run_in_threadpool(verify_passphrase, password, encoded):
            return error("wrong", 403)

        code = secrets.token_urlsafe(32)
        with self.db.connect(write=True) as con:
            con.execute("DELETE FROM auth_failures WHERE rowid=? AND ip=? AND ts=?", (attempt, ip, now))
            consumed = con.execute(
                "DELETE FROM oauth_pending_auth WHERE req_hash=? AND expires_at>?", (digest(req), time.time())
            )
            if not consumed.rowcount:
                return error()
            con.execute(
                "INSERT INTO oauth_codes VALUES(?,?,?,?)",
                (digest(code), row["client_id"], row["params"], int(time.time()) + 120),
            )
        url = construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)
        return RedirectResponse(url, status_code=303, headers=HEADERS)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self.db.connect() as con:
            row = con.execute(
                "SELECT * FROM oauth_codes WHERE code_hash=? AND client_id=? AND expires_at>?",
                (digest(authorization_code), client.client_id, time.time()),
            ).fetchone()
        if row:
            data = json.loads(row["params"])
            data["scopes"] = data["scopes"] or []
            return AuthorizationCode(
                code=authorization_code, client_id=row["client_id"], expires_at=row["expires_at"], **data
            )
        return None

    def _issue(self, con, client_id, scopes, resource, family):
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        for raw, kind, ttl in (
            (access, "access", self.settings.access_token_ttl),
            (refresh, "refresh", self.settings.refresh_token_ttl),
        ):
            con.execute(
                """INSERT INTO oauth_tokens
                (token_hash,kind,client_id,scopes,resource,expires_at,family) VALUES(?,?,?,?,?,?,?)""",
                (digest(raw), kind, client_id, json.dumps(scopes), resource, now + ttl, family),
            )
        return OAuthToken(
            access_token=access,
            refresh_token=refresh,
            expires_in=self.settings.access_token_ttl,
            scope=" ".join(scopes),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self.db.connect(write=True) as con:
            row = con.execute(
                """DELETE FROM oauth_codes WHERE code_hash=? AND client_id=?
                AND expires_at>? RETURNING params""",
                (digest(authorization_code.code), client.client_id, time.time()),
            ).fetchone()
            if row:
                params = AuthorizationParams.model_validate_json(row[0])
                return self._issue(
                    con, client.client_id, params.scopes or [], params.resource, secrets.token_hex(16)
                )
        raise TokenError("invalid_grant")

    def _token(self, raw, kind, model):
        with self.db.connect() as con:
            row = con.execute(
                """SELECT * FROM oauth_tokens WHERE token_hash=? AND kind=?
                AND revoked=0 AND expires_at>?""",
                (digest(raw), kind, time.time()),
            ).fetchone()
        if row and self._valid_resource(row["resource"]):
            return model(
                token=raw,
                client_id=row["client_id"],
                scopes=json.loads(row["scopes"]),
                resource=row["resource"],
                expires_at=row["expires_at"],
            )
        return None

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        token = self._token(refresh_token, "refresh", RefreshToken)
        return token if token and token.client_id == client.client_id else None

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        with self.db.connect(write=True) as con:
            row = con.execute(
                """SELECT * FROM oauth_tokens WHERE token_hash=? AND client_id=?
                AND kind='refresh' AND revoked=0 AND expires_at>?""",
                (digest(refresh_token.token), client.client_id, time.time()),
            ).fetchone()
            if row and set(scopes).issubset(json.loads(row["scopes"])):
                con.execute("UPDATE oauth_tokens SET revoked=1 WHERE family=?", (row["family"],))
                return self._issue(con, client.client_id, scopes, row["resource"], row["family"])
        raise TokenError("invalid_grant")

    async def load_access_token(self, token: str) -> AccessToken | None:
        return self._token(token, "access", AccessToken)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self.db.connect(write=True) as con:
            con.execute(
                """UPDATE oauth_tokens SET revoked=1 WHERE family=(
                SELECT family FROM oauth_tokens WHERE token_hash=? AND client_id=?)""",
                (digest(token.token), token.client_id),
            )
