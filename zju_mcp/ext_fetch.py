"""Safe fetcher for assignment inline images and allowlisted external problem pages."""

import hashlib
import io
import ipaddress
import json
import os
import re
import socket
import ssl
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from PIL import Image

MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_REDIRECTS = 5
FETCH_TIMEOUT = 15
CACHE_TTL = 3600 * 12
IMAGE_MARKER_RE = re.compile(r"\[圖\s+(https://[^\s\]]+)\]")
EXT_LINK_RE = re.compile(r"(https://[^\s)\]>\"']+)")
SKIP_TAGS = {"script", "style", "noscript", "nav", "header", "footer", "aside", "button"}
BLOCK_TAGS = {"p", "div", "section", "article", "li", "tr", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6", "br", "hr"}
ZJU_HOSTS = {"courses.zju.edu.cn"}


def _is_global_ip(raw: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    return ip.is_global and not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified
    )


def validate_public_url(url: str, *, allowed_hosts: set[str] | None = None) -> str:
    if not isinstance(url, str) or len(url) > 2000:
        raise ValueError("Invalid URL")
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None:
        raise ValueError("Only HTTPS URLs without credentials are allowed")
    host = parts.hostname.lower()
    if allowed_hosts is not None and host not in allowed_hosts:
        raise ValueError("Host not allowed")
    port = parts.port or 443
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise ValueError("DNS lookup failed") from None
    if not infos or any(not _is_global_ip(info[4][0]) for info in infos):
        raise ValueError("Non-public address rejected")
    return parts.geturl()


class _SafeRedirect(HTTPRedirectHandler):
    def __init__(self, allowed_hosts: set[str] | None = None):
        self.allowed_hosts = allowed_hosts
        self.hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops += 1
        if self.hops > MAX_REDIRECTS:
            raise ValueError("Too many redirects")
        # Redirect targets never receive cookies, so allow public HTTPS CDN hosts after stripping Cookie.
        target = validate_public_url(urljoin(req.full_url, newurl))
        return Request(target, headers={k: v for k, v in req.headers.items() if k.lower() != "cookie"})


def _read_limited(resp, limit: int) -> bytes:
    chunks = []
    total = 0
    while chunk := resp.read(65536):
        total += len(chunk)
        if total > limit:
            raise ValueError("Response too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _load_zju_cookies(host: str) -> str:
    """Read session cookies for courses.zju.edu.cn from zju-learning-cli state dir (never returned)."""
    state_dir = Path(os.environ.get("ZJU_STATE_DIR") or (Path.home() / ".config" / "zju-learning"))
    cookie_file = state_dir / "cookies.json"
    if not cookie_file.is_file():
        return ""
    try:
        raw = json.loads(cookie_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    now = time.time()
    pairs = []
    items = raw if isinstance(raw, list) else raw.get("cookies", []) if isinstance(raw, dict) else []
    for item in items:
        if not isinstance(item, dict):
            continue
        domain = str(item.get("domain") or "").lstrip(".").lower()
        if not domain or not (host == domain or host.endswith("." + domain)):
            continue
        expires = item.get("expires")
        if isinstance(expires, (int, float)) and 0 < expires < now:
            continue
        name = str(item.get("name") or "")
        value = str(item.get("value") or "")
        if name and re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", name) and "\r" not in value and "\n" not in value:
            pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def fetch_bytes(
    url: str,
    *,
    max_bytes: int,
    allowed_hosts: set[str] | None = None,
    use_zju_cookies: bool = False,
    expect_image: bool = False,
) -> tuple[bytes, str]:
    target = validate_public_url(url, allowed_hosts=allowed_hosts)
    host = (urlsplit(target).hostname or "").lower()
    headers = {"User-Agent": "zju-mcp/0.2 (+https://github.com/8eoyw/zju-learning-mcp)"}
    if use_zju_cookies and host in ZJU_HOSTS:
        cookie = _load_zju_cookies(host)
        if cookie:
            headers["Cookie"] = cookie
    opener = build_opener(HTTPSHandler(context=ssl.create_default_context()), _SafeRedirect(allowed_hosts))
    req = Request(target, headers=headers)
    try:
        with opener.open(req, timeout=FETCH_TIMEOUT) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            data = _read_limited(resp, max_bytes)
            if expect_image and not ctype.startswith("image/"):
                # Some signed OSS/CDN endpoints return application/octet-stream for images.
                try:
                    with Image.open(io.BytesIO(data)) as probe:
                        probe.verify()
                except Exception:
                    raise ValueError(f"Expected image, got {ctype or 'unknown'}") from None
            return data, ctype
    except HTTPError as exc:
        raise ValueError(f"HTTP {exc.code}") from None
    except (URLError, TimeoutError, OSError):
        raise ValueError("Network fetch failed or timed out") from None


def to_jpeg(raw: bytes, *, max_dim: int = 1400, quality: int = 82) -> tuple[bytes, str]:
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                # Flatten transparent circuit diagrams onto white instead of black.
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                out_img = bg
            else:
                out_img = img.convert("RGB")
            out_img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            out_img.save(buf, "JPEG", quality=quality)
            return buf.getvalue(), "image/jpeg"
    except Exception:
        raise ValueError("Invalid image data") from None


def extract_inline_image_urls(raw_text: str) -> list[str]:
    """Return unique HTTPS image URLs found in `[圖 https://...]` markers (preserving query strings)."""
    return list(dict.fromkeys(IMAGE_MARKER_RE.findall(raw_text)))


def extract_external_links(raw_text: str, *, skip_hosts: set[str] | None = None) -> list[str]:
    skip = skip_hosts or ZJU_HOSTS
    links = []
    for raw in EXT_LINK_RE.findall(raw_text):
        cleaned = raw.rstrip(".,;:!?。，；：！？")
        parts = urlsplit(cleaned)
        host = (parts.hostname or "").lower()
        if not host or host in skip or "/api/uploads/" in parts.path:
            continue
        if cleaned not in links:
            links.append(cleaned)
    return links


class _HtmlExtractor(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.skip_depth = 0
        self.svg_depth = 0
        self.mjx_depth = 0
        self.in_main = 0
        self.saw_main = False
        self.title = ""
        self.in_title = False
        self.parts: list[str] = []
        self.main_parts: list[str] = []
        self.images: list[str] = []

    def _emit(self, text: str):
        self.parts.append(text)
        if self.in_main:
            self.main_parts.append(text)

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr = {k.lower(): v or "" for k, v in attrs}
        if tag == "title":
            self.in_title = True
            return
        if tag == "main":
            self.in_main += 1
            self.saw_main = True
        if tag in SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag == "mjx-container":
            self.mjx_depth += 1
            label = attr.get("aria-label") or attr.get("data-latex") or ""
            self._emit(f" {label} " if label else " [formula] ")
            return
        if tag == "svg":
            self.svg_depth += 1
            if not self.mjx_depth:
                label = attr.get("aria-label") or ""
                if label:
                    self._emit(f" [svg: {label}] ")
            return
        if self.svg_depth or self.mjx_depth:
            return
        if tag == "img":
            src = attr.get("src", "").strip()
            if src and not src.startswith("data:"):
                resolved = urljoin(self.base_url, src)
                if resolved.startswith("https://"):
                    if resolved not in self.images:
                        self.images.append(resolved)
                    self._emit(f"\n[IMG:{resolved}]\n")
            return
        if tag in BLOCK_TAGS:
            if tag in ("h1", "h2", "h3", "h4"):
                self._emit("\n\n" + "#" * int(tag[1]) + " ")
            elif tag == "li":
                self._emit("\n- ")
            else:
                self._emit("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "title":
            self.in_title = False
            return
        if tag == "main" and self.in_main:
            self.in_main -= 1
        if tag in SKIP_TAGS and self.skip_depth:
            self.skip_depth -= 1
            return
        if tag == "mjx-container" and self.mjx_depth:
            self.mjx_depth -= 1
            return
        if tag == "svg" and self.svg_depth:
            self.svg_depth -= 1
            return
        if not self.skip_depth and tag in BLOCK_TAGS:
            self._emit("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
            return
        if self.skip_depth or self.svg_depth or self.mjx_depth:
            return
        self._emit(data)


def html_to_markdown(html_text: str, base_url: str) -> tuple[str, str, list[str]]:
    parser = _HtmlExtractor(base_url)
    parser.feed(html_text)
    parser.close()
    raw = "".join(parser.main_parts if parser.saw_main and parser.main_parts else parser.parts)
    # Normalize blank lines without collapsing intentional line breaks.
    lines = [" ".join(line.split()) for line in raw.splitlines()]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    images = list(dict.fromkeys(re.findall(r"\[IMG:(https://[^\]]+)\]", text)))
    return parser.title.strip(), text, images


def slice_by_problem_ids(text: str, problem_ids: list[str]) -> tuple[str, list[str]]:
    """Extract sections matching given problem IDs (e.g. CH10-KP1-06) up to the next problem ID."""
    if not problem_ids:
        return text, list(dict.fromkeys(re.findall(r"\[IMG:(https://[^\]]+)\]", text)))
    wanted = [p.strip() for p in problem_ids if p.strip()]
    if not wanted:
        return text, list(dict.fromkeys(re.findall(r"\[IMG:(https://[^\]]+)\]", text)))
    # Detect sibling problem codes with the same generic pattern (e.g. CH10-KP3-01, Q12, 10.1).
    marker_re = re.compile(r"(?m)^[^\n]{0,12}\b([A-Z]{2,6}\d+-[A-Z0-9]+-\d+)\b")
    matches = list(marker_re.finditer(text))
    wanted_upper = {w.upper() for w in wanted}
    chunks = []
    found = set()
    if matches:
        for idx, m in enumerate(matches):
            code = m.group(1).upper()
            if code in wanted_upper:
                start = m.start()
                end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
                chunks.append(text[start:end].strip())
                found.add(code)
    else:
        # Fallback: locate literal substring blocks separated by blank lines.
        paras = re.split(r"\n\s*\n", text)
        for i, para in enumerate(paras):
            for w in wanted:
                if w.lower() in para.lower():
                    chunks.append("\n\n".join(paras[i : i + 2]))
                    found.add(w.upper())
                    break
    missing = [w for w in wanted if w.upper() not in found]
    out = "\n\n---\n\n".join(chunks)
    if missing:
        out = (out + "\n\n" if out else "") + "未找到題號：" + "、".join(missing)
    images = list(dict.fromkeys(re.findall(r"\[IMG:(https://[^\]]+)\]", out)))
    return out, images


PROBLEM_MARKER_RE = re.compile(r"(?m)^[^\n]{0,12}\b([A-Z]{2,6}\d+-[A-Z0-9]+-\d+)\b")
IMG_RE = re.compile(r"\[IMG:(https://[^\]]+)\]")


def split_solutions(text: str) -> tuple[str, list[dict]]:
    """Remove worked solutions from a problem bank page.

    Each problem runs from its ID marker to the next one. Its solution starts at the first Markdown
    blockquote line ('>') and runs to the end of the problem, including images and lazy continuation
    lines; only headings after it are kept. Fails closed: everything after the first '>' is hidden.
    Returns (statement-only page, [{problem_id, statement, solution, solution_images, solution_detected}]).
    """
    matches = list(PROBLEM_MARKER_RE.finditer(text))
    if not matches:
        return text, []
    out = [text[: matches[0].start()]]
    sections = []
    for idx, m in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        chunk = text[m.start() : end]
        lines = chunk.splitlines(keepends=True)
        first = next((i for i, ln in enumerate(lines) if ln.lstrip().startswith(">")), None)
        if first is None:
            statement, solution, tail = chunk, "", ""
        else:
            statement = "".join(lines[:first])
            rest = lines[first:]
            keep_from = len(rest)
            for i in range(len(rest) - 1, -1, -1):  # trailing headings belong to the page structure
                if rest[i].lstrip().startswith("#") or not rest[i].strip():
                    if rest[i].lstrip().startswith("#"):
                        keep_from = i
                    continue
                break
            solution, tail = "".join(rest[:keep_from]), "".join(rest[keep_from:])
        sections.append(
            {
                "problem_id": m.group(1).upper(),
                "statement": statement.strip(),
                "solution": solution.strip(),
                "solution_images": list(dict.fromkeys(IMG_RE.findall(solution))),
                "solution_detected": first is not None,
            }
        )
        marker = "\n> [詳解已隱藏]\n" if first is not None else ""
        out.append(statement.rstrip() + "\n" + marker + ("\n" + tail if tail else "\n"))
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip(), sections


def _try_github_pages_markdown(url: str) -> tuple[str, list[str]] | None:
    """For *.github.io/<repo>/<page>.html sites with stripped MathJax SVGs, fetch raw Markdown source."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host.endswith(".github.io"):
        return None
    owner = host.removesuffix(".github.io")
    segs = [s for s in parts.path.split("/") if s]
    if not owner or len(segs) < 2 or not re.fullmatch(r"[A-Za-z0-9._-]+", owner):
        return None
    repo = segs[0]
    page = "/".join(segs[1:])
    if not page.endswith(".html") or ".." in page:
        return None
    stem = page[:-5] + ".md"
    for candidate in (
        f"https://raw.githubusercontent.com/{owner}/{repo}/main/docs/{stem}",
        f"https://raw.githubusercontent.com/{owner}/{repo}/main/{stem}",
        f"https://raw.githubusercontent.com/{owner}/{repo}/master/docs/{stem}",
    ):
        try:
            raw, ctype = fetch_bytes(candidate, max_bytes=MAX_HTML_BYTES)
        except ValueError:
            continue
        if ctype and "html" in ctype:
            continue
        md = raw.decode("utf-8", errors="replace")
        base_dir = candidate.rsplit("/", 1)[0] + "/"

        def _abs_url(src: str) -> str:
            return urljoin(base_dir, src.strip())

        def _repl_md_img(m):
            resolved = _abs_url(m.group(1))
            return f"\n[IMG:{resolved}]\n" if resolved.startswith("https://") else m.group(0)

        def _repl_html_img(m):
            resolved = _abs_url(m.group(1))
            return f"\n[IMG:{resolved}]\n" if resolved.startswith("https://") else m.group(0)

        md = re.sub(r"!\[[^\]]*\]\(([^)\s]+)\)", _repl_md_img, md)
        md = re.sub(r'(?i)<img\b[^>]*?src=["\']([^"\']+)["\'][^>]*>', _repl_html_img, md)
        md = re.sub(r"\n{3,}", "\n\n", md).strip()
        images = list(dict.fromkeys(re.findall(r"\[IMG:(https://[^\]]+)\]", md)))
        return md, images
    return None


def fetch_cached_page(cache_dir: Path, url: str) -> tuple[str, str, list[str]]:
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(url.encode()).hexdigest()[:24]
    meta_file = cache_dir / f"{key}.json"
    if meta_file.is_file() and (time.time() - meta_file.stat().st_mtime) < CACHE_TTL:
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            return data["title"], data["text"], data["images"]
        except (OSError, ValueError, KeyError):
            pass
    raw, ctype = fetch_bytes(url, max_bytes=MAX_HTML_BYTES)
    if ctype and "html" not in ctype and "text" not in ctype and "xml" not in ctype:
        raise ValueError(f"Unsupported page content type: {ctype}")
    html_text = raw.decode("utf-8", errors="replace")
    title, text, images = html_to_markdown(html_text, url)
    # Recover exact LaTeX equations when a GitHub Pages site renders MathJax SVGs without labels.
    if "[formula]" in text and "mjx-container" in html_text:
        gh_md = _try_github_pages_markdown(url)
        if gh_md is not None:
            text, images = gh_md
    tmp = cache_dir / f"{key}.tmp"
    tmp.write_text(json.dumps({"url": url, "title": title, "text": text, "images": images}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(meta_file)
    return title, text, images


def fetch_cached_image(
    cache_dir: Path, url: str, *, use_zju_cookies: bool = False, allowed_hosts: set[str] | None = None
) -> tuple[bytes, str]:
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(url.encode()).hexdigest()[:24]
    img_file = cache_dir / f"{key}.jpg"
    if img_file.is_file() and (time.time() - img_file.stat().st_mtime) < CACHE_TTL * 14:
        return img_file.read_bytes(), "image/jpeg"
    raw, _ = fetch_bytes(
        url,
        max_bytes=MAX_IMAGE_BYTES,
        allowed_hosts=allowed_hosts,
        use_zju_cookies=use_zju_cookies,
        expect_image=True,
    )
    jpeg, mime = to_jpeg(raw)
    tmp = cache_dir / f"{key}.tmp"
    tmp.write_bytes(jpeg)
    tmp.replace(img_file)
    return jpeg, mime
