from fastapi import FastAPI, Request, Response, UploadFile, File, Form, HTTPException, Depends
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
import uvicorn
import json
import sqlite3
import uuid
import hashlib
import hmac
import os
import re
import secrets
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit, urlunsplit

from app import microsites
from app.microsites import create_data_router, create_microsite_router, init_microsite_schema
from app.runtime_data import RuntimeActor, create_runtime_router, runtime_token_digest

BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "data" / "html_store.db"
UPLOADS_DIR = BASE_DIR / "data" / "uploads"
TEMPLATES_DIR = BASE_DIR / "templates"

ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD_HASH = os.environ.get("ADMIN_PASSWORD_HASH", "")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "change-me-in-production")
API_KEY = os.environ.get("API_KEY", "")
SESSION_COOKIE = "admin_session"
SESSION_HISTORY_COOKIE = "microsite_login_history"
SESSION_TTL_HOURS = max(1, int(os.environ.get("SESSION_TTL_HOURS", "720")))
TZ_BEIJING = timezone(timedelta(hours=8))
ALLOWED_EXTENSIONS = (".html", ".md")
SITE_EXPORT_WARNING_BYTES = 50 * 1024 * 1024

VALID_VISIBILITY = {"public", "private", "password", "users_all", "users_specific"}
PV_COOKIE_PREFIX = "pv_"
PV_TTL_HOURS = 12
PV_SIG_PREFIX = "pv1"            # domain separation — must never collide with session tokens
MIN_VIEW_PASSWORD_LEN = 8       # hardened; bare sha256 demands real entropy
# Default OFF so HTTP deployments (e.g. company intranet) work; set "1" for HTTPS-only.
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0") == "1"
UNLOCK_MAX_ATTEMPTS = 5         # per (ip, page_id) window
UNLOCK_WINDOW_SECONDS = 60
NOT_FOUND_DETAIL = "Page not found"   # uniform message for all not-found AND deny


def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode()).hexdigest()


def make_session_token(user_id: str, username: str) -> str:
    ts = int(datetime.now(TZ_BEIJING).timestamp())
    payload = f"{user_id}:{username}:{ts}"
    sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def verify_session_token(token: str):
    try:
        parts = token.rsplit(":", 1)
        if len(parts) != 2:
            return None
        payload, sig = parts
        expected = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        segments = payload.split(":", 2)
        if len(segments) != 3:
            return None
        user_id, username, ts_str = segments
        created = int(ts_str)
        now = int(datetime.now(TZ_BEIJING).timestamp())
        if now - created > SESSION_TTL_HOURS * 3600:
            return None
        return user_id
    except Exception:
        return None


def _pv_pwfp(page_id: str, view_password_hash) -> str:
    """Fingerprint of the current password hash; '' when no hash (a distinct value)."""
    msg = f"{PV_SIG_PREFIX}:pwfp:{page_id}:{view_password_hash or ''}"
    return hmac.new(SESSION_SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()[:16]


def make_pv_token(page_id: str, access_epoch: int, view_password_hash) -> str:
    ts = int(datetime.now(TZ_BEIJING).timestamp())
    pwfp = _pv_pwfp(page_id, view_password_hash)
    payload = f"{PV_SIG_PREFIX}:{page_id}:{access_epoch}:{pwfp}:{ts}"
    sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def verify_pv_token(token: str, page_id: str, access_epoch: int, view_password_hash) -> bool:
    try:
        payload, sig = token.rsplit(":", 1)
        expected = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        parts = payload.split(":")
        if len(parts) != 5:
            return False
        prefix, tok_pid, tok_epoch, tok_pwfp, tok_ts = parts
        if not hmac.compare_digest(prefix, PV_SIG_PREFIX):       # domain separation
            return False
        if not hmac.compare_digest(tok_pid, page_id):            # bound to THIS page
            return False
        if int(tok_epoch) != int(access_epoch):                  # monotonic revocation
            return False
        if not hmac.compare_digest(tok_pwfp, _pv_pwfp(page_id, view_password_hash)):
            return False                                         # password-change revocation
        now = int(datetime.now(TZ_BEIJING).timestamp())
        created = int(tok_ts)
        if now - created > PV_TTL_HOURS * 3600:                  # TTL
            return False
        if created - now > 300:                                  # reject far-future ts (skew guard)
            return False
        return True
    except Exception:
        return False   # fail closed


def pv_cookie_name(page_id: str) -> str:
    return PV_COOKIE_PREFIX + page_id


def get_db():
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=5000")
    try:
        yield con
    finally:
        con.close()


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row

    con.execute("""
        CREATE TABLE IF NOT EXISTS pages (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            original_filename TEXT NOT NULL,
            uploaded_at TEXT NOT NULL,
            file_path TEXT NOT NULL
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'admin',
            created_at TEXT NOT NULL,
            created_by TEXT,
            is_active INTEGER NOT NULL DEFAULT 1
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS invitations (
            id TEXT PRIMARY KEY,
            code TEXT NOT NULL UNIQUE,
            role TEXT NOT NULL DEFAULT 'admin',
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL,
            used_at TEXT,
            used_by TEXT
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS user_tokens (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id),
            token TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL DEFAULT 'default',
            created_at TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1
        )
    """)

    cols = [r[1] for r in con.execute("PRAGMA table_info(pages)").fetchall()]
    if "slug" not in cols:
        con.execute("ALTER TABLE pages ADD COLUMN slug TEXT")
    if "owner_id" not in cols:
        con.execute("ALTER TABLE pages ADD COLUMN owner_id TEXT")
    if "visibility" not in cols:
        con.execute("ALTER TABLE pages ADD COLUMN visibility TEXT NOT NULL DEFAULT 'public'")
    if "view_password_hash" not in cols:
        con.execute("ALTER TABLE pages ADD COLUMN view_password_hash TEXT")
    if "view_password_plain" not in cols:
        # Stored so the owner can re-copy the share password from the admin UI.
        # These are share access codes (not account passwords) and are meant to be shared.
        con.execute("ALTER TABLE pages ADD COLUMN view_password_plain TEXT")
    if "access_epoch" not in cols:
        con.execute("ALTER TABLE pages ADD COLUMN access_epoch INTEGER NOT NULL DEFAULT 0")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_pages_slug ON pages(slug) WHERE slug IS NOT NULL")

    con.execute("""
        CREATE TABLE IF NOT EXISTS page_permissions (
            page_id    TEXT NOT NULL,
            user_id    TEXT NOT NULL,
            granted_at TEXT NOT NULL,
            granted_by TEXT,
            PRIMARY KEY (page_id, user_id)
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_pp_page ON page_permissions(page_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_pp_user ON page_permissions(user_id)")
    # Orphan sweep: drop grants for pages that no longer exist (neutralizes 8-char id reuse).
    con.execute("DELETE FROM page_permissions WHERE page_id NOT IN (SELECT id FROM pages)")

    existing_super = con.execute("SELECT id FROM users WHERE role = 'super_admin' LIMIT 1").fetchone()
    if not existing_super:
        global ADMIN_PASSWORD_HASH
        if not ADMIN_PASSWORD_HASH:
            ADMIN_PASSWORD_HASH = hash_password("admin123")
            print("WARNING: Using default password 'admin123'. Set ADMIN_PASSWORD_HASH env var in production.")
        super_id = str(uuid.uuid4())[:8]
        con.execute(
            "INSERT OR IGNORE INTO users (id, username, password_hash, role, created_at) VALUES (?, ?, ?, 'super_admin', ?)",
            (super_id, ADMIN_USERNAME, ADMIN_PASSWORD_HASH, datetime.now(TZ_BEIJING).isoformat()),
        )
        con.execute("UPDATE pages SET owner_id = ? WHERE owner_id IS NULL", (super_id,))
    else:
        super_id = existing_super["id"]
        con.execute("UPDATE pages SET owner_id = ? WHERE owner_id IS NULL", (super_id,))

    con.commit()
    con.close()


def get_current_user(request: Request, db: sqlite3.Connection = Depends(get_db)):
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status_code=303, headers={"Location": "/admin/login"})
    user_id = verify_session_token(token)
    if not user_id:
        raise HTTPException(status_code=303, headers={"Location": "/admin/login"})
    user = db.execute("SELECT * FROM users WHERE id = ? AND is_active = 1", (user_id,)).fetchone()
    if not user:
        raise HTTPException(status_code=303, headers={"Location": "/admin/login"})
    return dict(user)


def require_super_admin(user: dict = Depends(get_current_user)):
    if user["role"] != "super_admin":
        raise HTTPException(status_code=403, detail="需要超级管理员权限")
    return user


def resolve_optional_user(request: Request, db: sqlite3.Connection):
    """Plain function (NOT a dependency): returns the logged-in user dict or None.
    Never raises/redirects — the view route is semi-public."""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    user_id = verify_session_token(token)
    if not user_id:
        return None
    row = db.execute("SELECT * FROM users WHERE id = ? AND is_active = 1", (user_id,)).fetchone()
    return dict(row) if row else None


def can_view(page: dict, user, request: Request, db: sqlite3.Connection) -> str:
    """Returns 'allow' | 'deny' | 'password'. Fails closed on any error."""
    try:
        vis = page.get("visibility") or "public"

        if vis == "public":
            return "allow"

        # Owner / super_admin bypass for all non-public modes (defensive non-None equality).
        if user is not None:
            if user.get("role") == "super_admin":
                return "allow"
            if page.get("owner_id") is not None and page["owner_id"] == user["id"]:
                return "allow"

        if vis == "private":
            return "deny"

        if vis == "users_all":
            return "allow" if user is not None else "deny"

        if vis == "users_specific":
            if user is None:
                return "deny"
            granted = db.execute(
                "SELECT 1 FROM page_permissions pp JOIN users u ON u.id = pp.user_id "
                "WHERE pp.page_id = ? AND pp.user_id = ? AND u.is_active = 1",
                (page["id"], user["id"]),
            ).fetchone()
            return "allow" if granted else "deny"

        if vis == "password":
            pw_hash = page.get("view_password_hash")
            if not pw_hash:
                return "deny"   # misconfigured -> fail closed
            cookie = request.cookies.get(pv_cookie_name(page["id"]))
            if cookie and verify_pv_token(cookie, page["id"], page["access_epoch"], pw_hash):
                return "allow"
            return "password"

        return "deny"   # unknown visibility -> fail closed
    except Exception:
        return "deny"


def _resolve_page(db: sqlite3.Connection, page_id: str):
    row = db.execute("SELECT * FROM pages WHERE id = ?", (page_id,)).fetchone()
    if not row:
        row = db.execute("SELECT * FROM pages WHERE slug = ?", (page_id,)).fetchone()
    return dict(row) if row else None


def _no_store(resp: Response) -> Response:
    resp.headers["Cache-Control"] = "private, no-store, max-age=0"
    resp.headers["Vary"] = "Cookie"
    return resp


def _safe_login_next(value) -> str:
    """Allow login redirects only back to local document and site URLs."""
    if not value:
        return "/admin"
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme or parsed.netloc or not parsed.path.startswith(("/view/", "/sites/", "/_deployments/")) or "\\" in value or any(ord(c) < 32 for c in value):
            return "/admin"
        return urlunsplit(("", "", parsed.path, parsed.query, ""))
    except Exception:
        return "/admin"


def _login_redirect(request: Request) -> RedirectResponse:
    next_path = request.url.path
    if request.url.query:
        next_path += f"?{request.url.query}"
    return RedirectResponse(
        url=f"/admin/login?next={quote(next_path, safe='')}",
        status_code=303,
    )


def _bump_and_set_visibility(db, page_id, visibility, view_password_hash, view_password_plain):
    db.execute(
        "UPDATE pages SET visibility=?, view_password_hash=?, view_password_plain=?, access_epoch=access_epoch+1 WHERE id=?",
        (visibility, view_password_hash, view_password_plain, page_id),
    )


def set_page_permissions(db, page_id, user_ids, granted_by):
    db.execute("DELETE FROM page_permissions WHERE page_id = ?", (page_id,))
    now = datetime.now(TZ_BEIJING).isoformat()
    for uid in set(user_ids):
        valid = db.execute("SELECT 1 FROM users WHERE id = ? AND is_active = 1", (uid,)).fetchone()
        if valid:
            db.execute(
                "INSERT OR IGNORE INTO page_permissions (page_id, user_id, granted_at, granted_by) VALUES (?,?,?,?)",
                (page_id, uid, now, granted_by),
            )


def normalize_visibility(visibility: str, view_password: str):
    """Validate visibility; return the password hash to store (or None)."""
    if visibility not in VALID_VISIBILITY:
        raise HTTPException(400, "无效的可见性设置")
    if visibility == "password":
        if not view_password or len(view_password) < MIN_VIEW_PASSWORD_LEN:
            raise HTTPException(400, f"密码模式需要至少 {MIN_VIEW_PASSWORD_LEN} 位访问密码")
        return hash_password(view_password)
    return None


def apply_visibility_update(db, page_id, visibility, view_password, allowed_user_ids,
                            actor_id, existing_pw_hash, existing_pw_plain):
    """Apply an explicit visibility change to an existing page (bumps access_epoch).

    Shared by the admin permission route and the API re-upload path. When staying in
    password mode with a blank password field, the current password is preserved."""
    if visibility == "password" and not view_password and existing_pw_hash:
        pw_hash = existing_pw_hash
        pw_plain = existing_pw_plain
    else:
        pw_hash = normalize_visibility(visibility, view_password)
        pw_plain = view_password if visibility == "password" else None

    _bump_and_set_visibility(db, page_id, visibility,
                             pw_hash if visibility == "password" else None,
                             pw_plain if visibility == "password" else None)
    if visibility == "users_specific":
        set_page_permissions(db, page_id, allowed_user_ids, actor_id)
    else:
        db.execute("DELETE FROM page_permissions WHERE page_id = ?", (page_id,))


# Simple in-process rate limiter for the unlock endpoint: {(ip, page_id): [monotonic ts]}
import time as _time
import threading as _threading
_unlock_attempts: dict = {}
_unlock_lock = _threading.Lock()


def _unlock_rate_ok(ip: str, page_id: str) -> bool:
    """True if under the failed-attempt limit. Does NOT record — call _unlock_record_fail
    only on a WRONG password, so successful unlocks never count toward the limit."""
    now = _time.monotonic()
    key = (ip, page_id)
    with _unlock_lock:
        bucket = [t for t in _unlock_attempts.get(key, []) if now - t < UNLOCK_WINDOW_SECONDS]
        _unlock_attempts[key] = bucket
        return len(bucket) < UNLOCK_MAX_ATTEMPTS


def _unlock_record_fail(ip: str, page_id: str):
    now = _time.monotonic()
    key = (ip, page_id)
    with _unlock_lock:
        bucket = [t for t in _unlock_attempts.get(key, []) if now - t < UNLOCK_WINDOW_SECONDS]
        bucket.append(now)
        _unlock_attempts[key] = bucket


def _client_ip(request: Request) -> str:
    """Prefer X-Forwarded-For (set by the nginx reverse proxy) so the rate limit
    is per real client, not per proxy IP. Falls back to the socket peer."""
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "?"


def get_api_user(request: Request, db: sqlite3.Connection = Depends(get_db)):
    """Authenticate API requests. Supports per-user tokens and legacy global API_KEY."""
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing API token")
    token = auth[7:]

    # Check per-user tokens first
    row = db.execute(
        "SELECT ut.user_id FROM user_tokens ut JOIN users u ON ut.user_id = u.id WHERE ut.token = ? AND ut.is_active = 1 AND u.is_active = 1",
        (token,),
    ).fetchone()
    if row:
        return row["user_id"]

    # Fallback to legacy global API_KEY
    if API_KEY and hmac.compare_digest(token, API_KEY):
        super_admin = db.execute("SELECT id FROM users WHERE role = 'super_admin' LIMIT 1").fetchone()
        return super_admin["id"] if super_admin else None

    raise HTTPException(status_code=401, detail="Invalid API token")


def get_runtime_user(request: Request, db: sqlite3.Connection = Depends(get_db)):
    """Return a browser actor or a document-scoped machine writer.

    Runtime pages never receive deployment API tokens. Browser writes use the
    HttpOnly admin session cookie; scheduled jobs use a dedicated writer token
    restricted to one site and one document.
    """
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        user_id = verify_session_token(token)
        if user_id:
            row = db.execute(
                "SELECT id FROM users WHERE id = ? AND is_active = 1",
                (user_id,),
            ).fetchone()
            if row:
                return row["id"]

    auth = request.headers.get("Authorization", "")
    if not auth:
        return None
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid runtime writer token")
    writer_token = auth[7:]
    row = db.execute(
        """
        SELECT rt.id, rt.user_id, rt.site_id, rt.document_key
        FROM runtime_writer_tokens rt
        JOIN users u ON u.id = rt.user_id
        WHERE rt.token_hash = ? AND rt.revoked_at IS NULL AND u.is_active = 1
        """,
        (runtime_token_digest(writer_token),),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="Invalid runtime writer token")
    return RuntimeActor(
        user_id=row["user_id"],
        site_id=row["site_id"],
        document_key=row["document_key"],
        token_id=row["id"],
    )


MARKDOWN_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<link rel="icon" href="/favicon.ico">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title}</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/github-markdown-css@5/github-markdown-light.min.css">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #fff; }}
  .layout {{ display: flex; max-width: 1600px; margin: 0 auto; min-height: 100vh; }}
  .toc {{
    position: sticky; top: 0; align-self: flex-start;
    width: 240px; flex-shrink: 0; padding: 2rem 1rem 2rem 1.5rem;
    height: 100vh; overflow-y: auto; border-right: 1px solid #e5e7eb;
    font-size: .85rem; line-height: 1.6;
  }}
  .toc ul {{ list-style: none; padding: 0; }}
  .toc li {{ margin-bottom: .25rem; }}
  .toc a {{ color: #6b7280; text-decoration: none; display: block; padding: .15rem 0; border-radius: 3px; transition: color .15s; }}
  .toc a:hover {{ color: #4f46e5; }}
  .toc a.active {{ color: #4f46e5; font-weight: 500; }}
  .toc .toc-h2 {{ padding-left: .75rem; }}
  .toc .toc-h3 {{ padding-left: 1.5rem; font-size: .8rem; }}
  .main-content {{ flex: 1; min-width: 0; padding: 2rem 3rem; }}
  .markdown-body {{ font-size: 1rem; }}
  @media (max-width: 900px) {{
    .toc {{ display: none; }}
    .main-content {{ padding: 1.5rem 1rem; }}
  }}
</style>
</head>
<body>
<div class="layout">
  <nav class="toc" id="toc"></nav>
  <article class="main-content markdown-body" id="content"></article>
</div>
<script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
<script>
const b64 = "{content_b64}";
const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
const text = new TextDecoder('utf-8').decode(bytes);

// Fix CommonMark emphasis failing when ** / * delimiters are adjacent to CJK
// characters or fullwidth punctuation (e.g. **...CPO）**的). Insert a zero-width
// space between a CJK char and the delimiter so it becomes left/right-flanking.
// Code blocks and inline code are protected so source like `a ** b` is untouched.
function fixCJKEmphasis(md) {{
  const CJK = '\\u3000-\\u303f\\u3040-\\u30ff\\u3400-\\u4dbf\\u4e00-\\u9fff\\uf900-\\ufaff\\uff00-\\uffef';
  const reBefore = new RegExp('([' + CJK + '])(\\\\*\\\\*|\\\\*|__|_)', 'g');
  const reAfter = new RegExp('(\\\\*\\\\*|\\\\*|__|_)([' + CJK + '])', 'g');
  const fixSeg = s => s.replace(reBefore, '$1\\u200b$2').replace(reAfter, '$1\\u200b$2');
  const parts = md.split(/(```[\\s\\S]*?```|`[^`\\n]*`)/g);
  return parts.map((p, i) => (i % 2 === 1 ? p : fixSeg(p))).join('');
}}

document.getElementById('content').innerHTML = marked.parse(fixCJKEmphasis(text));

// Generate TOC
const headings = document.querySelectorAll('#content h1, #content h2, #content h3');
const tocEl = document.getElementById('toc');
let tocHtml = '<ul>';
headings.forEach((h, i) => {{
  const id = 'heading-' + i;
  h.id = id;
  const level = h.tagName.toLowerCase();
  tocHtml += '<li><a href="#' + id + '" class="toc-' + level + '">' + h.textContent + '</a></li>';
}});
tocHtml += '</ul>';
tocEl.innerHTML = tocHtml;

// Highlight active TOC item on scroll
const tocLinks = tocEl.querySelectorAll('a');
const observer = new IntersectionObserver(entries => {{
  entries.forEach(entry => {{
    if (entry.isIntersecting) {{
      tocLinks.forEach(a => a.classList.remove('active'));
      const active = tocEl.querySelector('a[href="#' + entry.target.id + '"]');
      if (active) active.classList.add('active');
    }}
  }});
}}, {{ rootMargin: '0px 0px -70% 0px' }});
headings.forEach(h => observer.observe(h));
</script>
</body>
</html>"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    init_microsite_schema(DB_PATH)
    yield


app = FastAPI(lifespan=lifespan)
@app.middleware("http")
async def renew_browser_session(request: Request, call_next):
    token = request.cookies.get(SESSION_COOKIE)
    original_path = request.url.path
    protected_site = original_path.startswith(("/sites/", "/_deployments/"))
    protected_api = original_path.startswith("/api/runtime/sites/")
    share_match = re.fullmatch(r"/share/([A-Za-z0-9_-]+)/?(.*)", original_path)
    share_token = share_match[1] if share_match else request.headers.get("X-Microsite-Share", "")
    share = None
    with sqlite3.connect(DB_PATH) as db:
        db.row_factory = sqlite3.Row
        user = resolve_optional_user(request, db)
        target_site = None
        if original_path.startswith("/sites/"):
            slug = original_path.split("/")[2]
            target_site = db.execute("SELECT * FROM sites WHERE slug=?", (slug,)).fetchone()
        elif original_path.startswith("/_deployments/"):
            deployment_id = original_path.split("/")[2]
            target_site = db.execute("SELECT s.* FROM sites s JOIN deployments d ON d.site_id=s.id WHERE d.id=?", (deployment_id,)).fetchone()
        elif protected_api:
            slug = original_path.split("/")[4]
            target_site = db.execute("SELECT * FROM sites WHERE slug=?", (slug,)).fetchone()
        if target_site and target_site["deleted_at"]:
            return JSONResponse({"detail": "Site not found"}, status_code=404, headers={"Cache-Control": "no-store"})
        allowed = site_user_can_view(db, target_site, user, request) if target_site else bool(user)
        if share_token:
            share = db.execute(
                """SELECT l.*, s.slug FROM site_share_links l JOIN sites s ON s.id=l.site_id
                   JOIN users u ON u.id=l.created_by AND u.is_active=1
                   WHERE l.token_hash=? AND s.deleted_at IS NULL""",
                (hashlib.sha256(share_token.encode()).hexdigest(),),
            ).fetchone()
    if share_match:
        if not share or request.method not in ("GET", "HEAD"):
            return JSONResponse({"detail": "Share link not found"}, status_code=404)
        asset = share_match[2]
        if asset not in ("", "index.html") and not asset.startswith("assets/"):
            return JSONResponse({"detail": "Asset not shared"}, status_code=404)
        if not asset and (request.query_params.get("view") != "share" or (share["month"] and request.query_params.get("month") != share["month"]) or not original_path.endswith("/")):
            return RedirectResponse(f"/share/{share_token}/?view=share" + (f"&month={share['month']}" if share["month"] else ""), status_code=303, headers={"Cache-Control": "no-store"})
        request.scope["path"] = f"/sites/{share['slug']}/{asset}"
        request.scope["raw_path"] = request.scope["path"].encode()
        request.state.site_share = dict(share)
    elif protected_site and not allowed:
        if target_site and target_site["visibility"] == "password":
            url = f"/site-unlock/{target_site['id']}?next={quote(original_path + ('?' + request.url.query if request.url.query else ''), safe='')}"
            return RedirectResponse(url, status_code=303, headers={"Cache-Control": "no-store"})
        if user:
            return JSONResponse({"detail": "无权访问此站点"}, status_code=403, headers={"Cache-Control": "no-store"})
        if request.headers.get("sec-fetch-dest", "document") == "document":
            return _no_store(_login_redirect(request))
        return JSONResponse({"detail": "Login required"}, status_code=401, headers={"Cache-Control": "no-store"})
    elif protected_api and not allowed:
        shared_endpoint = f"/api/runtime/sites/{share['slug']}/documents/{share['document_key']}" if share else ""
        if share and request.method == "GET" and original_path == shared_endpoint:
            request.state.site_share = dict(share)
        elif not request.headers.get("Authorization"):
            return JSONResponse({"detail": "无权访问此站点" if user else "Login required"}, status_code=403 if user else 401, headers={"Cache-Control": "no-store"})
    if target_site and user and not allowed and not share_match:
        shared_read = share and protected_api and request.method == "GET" and original_path == f"/api/runtime/sites/{share['slug']}/documents/{share['document_key']}"
        if not shared_read:
            return JSONResponse({"detail": "无权访问此站点"}, status_code=403, headers={"Cache-Control": "no-store"})
    # Share credentials restrict the returned document even when the viewer is logged in.
    if share and protected_api and request.method == "GET" and original_path == f"/api/runtime/sites/{share['slug']}/documents/{share['document_key']}":
        request.state.site_share = dict(share)
    response = await call_next(request)
    if protected_site or share_match:
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    # Never replace a cookie explicitly set by login/logout handlers.
    if not token or "set-cookie" in response.headers:
        return response
    user_id = verify_session_token(token)
    if not user_id:
        return response
    issued_at = int(token.rsplit(":", 1)[0].rsplit(":", 1)[1])
    age = datetime.now(TZ_BEIJING).timestamp() - issued_at
    if age < min(12 * 3600, SESSION_TTL_HOURS * 1800):
        if not request.cookies.get(SESSION_HISTORY_COOKIE):
            response.set_cookie(SESSION_HISTORY_COOKIE, "1", httponly=True, samesite="lax", secure=COOKIE_SECURE, max_age=365 * 86400)
            response.headers["Cache-Control"] = "private, no-store"
        return response
    with sqlite3.connect(DB_PATH) as db:
        row = db.execute(
            "SELECT username FROM users WHERE id = ? AND is_active = 1", (user_id,)
        ).fetchone()
    if row:
        response.set_cookie(
            SESSION_COOKIE, make_session_token(user_id, row[0]),
            httponly=True, samesite="lax", secure=COOKIE_SECURE,
            max_age=SESSION_TTL_HOURS * 3600,
        )
        response.set_cookie(SESSION_HISTORY_COOKIE, "1", httponly=True, samesite="lax", secure=COOKIE_SECURE, max_age=365 * 86400)
        response.headers["Cache-Control"] = "private, no-store"
    return response


templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
app.include_router(create_microsite_router(get_db, get_api_user))
app.include_router(create_data_router(get_db))
app.include_router(create_runtime_router(get_db, get_runtime_user, get_api_user))


@app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
async def favicon():
    return FileResponse(BASE_DIR / "static" / "favicon.ico", media_type="image/vnd.microsoft.icon")


# ── Public: view shared page ──────────────────────────────────────────────────

@app.get("/view/{page_id:path}", response_class=HTMLResponse)
async def view_page(page_id: str, request: Request, db: sqlite3.Connection = Depends(get_db)):
    import base64
    page = _resolve_page(db, page_id)
    if not page:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)

    user = resolve_optional_user(request, db)
    decision = can_view(page, user, request, db)

    if decision == "deny":
        if user is None:
            return _no_store(_login_redirect(request))
        return _no_store(RedirectResponse(
            url=f"/access-denied/{page['id']}",
            status_code=303,
        ))

    if decision == "password":
        resp = templates.TemplateResponse(
            request, "view_password.html",
            {"page_id": page["id"], "title": page["title"], "error": None},
            status_code=401,
        )
        return _no_store(resp)

    # ── ALLOW ──
    file_path = Path(page["file_path"])
    if not file_path.exists():
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)

    content = file_path.read_text(encoding="utf-8")
    if page["original_filename"].endswith(".md"):
        content_b64 = base64.b64encode(content.encode()).decode()
        html = MARKDOWN_TEMPLATE.format(title=page["title"], content_b64=content_b64)
        resp = HTMLResponse(content=html)
    else:
        resp = HTMLResponse(content=content)

    if (page.get("visibility") or "public") != "public":
        _no_store(resp)
    return resp


@app.get("/access-denied/{page_id}", response_class=HTMLResponse)
async def access_denied_page(
    page_id: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),
):
    """Explain a real permission denial without treating it as a missing page."""
    page = _resolve_page(db, page_id)
    if not page:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)

    user = resolve_optional_user(request, db)
    if user is None:
        return _no_store(RedirectResponse(
            url=f"/admin/login?next={quote(f'/view/{page_id}', safe='')}",
            status_code=303,
        ))

    # Permissions can change between the original redirect and this request.
    if can_view(page, user, request, db) != "deny":
        return _no_store(RedirectResponse(url=f"/view/{page['id']}", status_code=303))

    owner = db.execute(
        "SELECT username FROM users WHERE id = ?",
        (page.get("owner_id"),),
    ).fetchone()
    resp = templates.TemplateResponse(
        request,
        "access_denied.html",
        {
            "title": page["title"],
            "owner_name": owner["username"] if owner else None,
        },
        status_code=403,
    )
    return _no_store(resp)


@app.post("/unlock/{page_id:path}")
async def unlock_page(
    page_id: str,
    request: Request,
    password: str = Form(...),
    db: sqlite3.Connection = Depends(get_db),
):
    # Accept ONLY the canonical id (form action always emits it) — avoids greedy-path confusion.
    row = db.execute("SELECT * FROM pages WHERE id = ?", (page_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    page = dict(row)

    ip = _client_ip(request)
    if not _unlock_rate_ok(ip, page["id"]):
        resp = templates.TemplateResponse(
            request, "view_password.html",
            {"page_id": page["id"], "title": page["title"], "error": "尝试次数过多，请稍后再试"},
            status_code=429,
        )
        return _no_store(resp)

    if page["visibility"] != "password" or not page["view_password_hash"]:
        return RedirectResponse(url=f"/view/{page['id']}", status_code=303)

    if not hmac.compare_digest(hash_password(password), page["view_password_hash"]):
        _unlock_record_fail(ip, page["id"])   # only WRONG passwords count toward the limit
        resp = templates.TemplateResponse(
            request, "view_password.html",
            {"page_id": page["id"], "title": page["title"], "error": "密码错误"},
            status_code=401,
        )
        return _no_store(resp)

    token = make_pv_token(page["id"], page["access_epoch"], page["view_password_hash"])
    resp = RedirectResponse(url=f"/view/{page['id']}", status_code=303)
    resp.set_cookie(
        pv_cookie_name(page["id"]), token,
        httponly=True, samesite="lax", secure=COOKIE_SECURE,
        max_age=PV_TTL_HOURS * 3600, path="/view",
    )
    return resp


# ── Admin: login ──────────────────────────────────────────────────────────────

def site_user_can_view(db, site, user, request=None):
    if site["visibility"] == "public":
        return True
    if site["visibility"] == "password" and request:
        cookie = request.cookies.get("site_pw_" + site["id"], "")
        if site["view_password_hash"] and verify_pv_token(cookie, site["id"], site["access_epoch"], site["view_password_hash"]):
            return True
    if not user:
        return False
    if user["role"] == "super_admin" or site["owner_id"] == user["id"]:
        return True
    if site["visibility"] == "users_all":
        return True
    if site["visibility"] == "users_specific":
        return db.execute("SELECT 1 FROM site_permissions WHERE site_id=? AND user_id=?", (site["id"], user["id"])).fetchone() is not None
    return False


def managed_site(request, db, site_id):
    user = resolve_optional_user(request, db)
    if not user:
        raise HTTPException(401, "请先登录")
    site = db.execute("SELECT * FROM sites WHERE id=?", (site_id,)).fetchone()
    if not site or site["deleted_at"]:
        raise HTTPException(404, "站点不存在")
    if user["role"] != "super_admin" and site["owner_id"] != user["id"]:
        raise HTTPException(403, "仅所有者或超级管理员可管理权限")
    return site, user


@app.get("/admin/sites/{site_id}/permissions")
def get_site_permissions(site_id: str, request: Request, db: sqlite3.Connection = Depends(get_db)):
    site, user = managed_site(request, db, site_id)
    return {"visibility": site["visibility"], "owner_id": site["owner_id"],
            "users": [dict(row) for row in db.execute("SELECT id, username, role FROM users WHERE is_active=1 ORDER BY username")],
            "has_password": bool(site["view_password_hash"]),
            "allowed_user_ids": [row[0] for row in db.execute("SELECT user_id FROM site_permissions WHERE site_id=?", (site_id,))]}


@app.put("/admin/sites/{site_id}/permissions")
async def update_site_permissions(site_id: str, request: Request, db: sqlite3.Connection = Depends(get_db)):
    body = await request.json()
    db.execute("BEGIN IMMEDIATE")
    site, user = managed_site(request, db, site_id)
    visibility = body.get("visibility")
    if visibility not in VALID_VISIBILITY:
        raise HTTPException(422, "无效的权限模式")
    ids = body.get("allowed_user_ids", []) if visibility == "users_specific" else []
    if not isinstance(ids, list) or any(not isinstance(value, str) for value in ids):
        raise HTTPException(422, "无效的用户列表")
    ids = list(dict.fromkeys(ids))
    if visibility == "users_specific" and not ids:
        raise HTTPException(422, "请至少选择一个用户")
    for value in ids:
        if not db.execute("SELECT 1 FROM users WHERE id=? AND is_active=1", (value,)).fetchone():
            raise HTTPException(422, "授权用户不存在或已停用")
    password = body.get("password", "")
    if not isinstance(password, str) or len(password) > 256:
        raise HTTPException(422, "密码格式无效")
    password_hash = site["view_password_hash"] if visibility == "password" else None
    if visibility == "password":
        if password:
            if len(password) < 8:
                raise HTTPException(422, "访问密码至少 8 位")
            salt = secrets.token_hex(16)
            password_hash = salt + "$" + hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200000).hex()
        elif not password_hash:
            raise HTTPException(422, "请设置访问密码")
    db.execute("UPDATE sites SET visibility=?, view_password_hash=?, access_epoch=access_epoch+1 WHERE id=?", (visibility, password_hash, site_id))
    db.execute("DELETE FROM site_permissions WHERE site_id=?", (site_id,))
    db.executemany("INSERT INTO site_permissions VALUES (?, ?, ?)", [(site_id, value, user["id"]) for value in ids])
    # Previously issued guest links must not bypass a tightened access policy.
    db.execute("DELETE FROM site_share_links WHERE site_id=?", (site_id,))
    db.commit()
    return {"status": "ok", "visibility": visibility}


@app.post("/api/sites/{site_slug}/share-links", status_code=201)
async def create_site_share(site_slug: str, request: Request, db: sqlite3.Connection = Depends(get_db)):
    user = resolve_optional_user(request, db)
    if not user:
        raise HTTPException(401, "Login required")
    body = await request.json()
    db.execute("BEGIN IMMEDIATE")
    site = db.execute("SELECT * FROM sites WHERE slug=?", (site_slug,)).fetchone()
    if not site or site["deleted_at"]:
        raise HTTPException(404, "Site not found")
    if user["role"] != "super_admin" and user["id"] != site["owner_id"]:
        raise HTTPException(403, "Only the site owner can create share links")
    # Legacy date/month requests remain supported; new scopes are business-neutral.
    month = body.get("month", "")
    document_key = body.get("document", "")
    scope = body.get("scope")
    if scope is not None and "month" in body:
        raise HTTPException(422, "Use scope or legacy month, not both")
    if scope is None:
        if not isinstance(month, str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month):
            raise HTTPException(422, "A valid month or explicit scope is required")
    elif not isinstance(scope, dict) or scope.get("type") not in ("document", "key-prefix"):
        raise HTTPException(422, "Invalid share scope")
    elif scope["type"] == "document":
        if set(scope) != {"type"}:
            raise HTTPException(422, "Invalid document scope")
    elif (set(scope) != {"type", "prefix"} or not isinstance(scope["prefix"], str)
          or not 1 <= len(scope["prefix"]) <= 200):
        raise HTTPException(422, "A non-empty key prefix is required")
    if not isinstance(document_key, str):
        raise HTTPException(422, "Invalid document")
    config = db.execute("SELECT * FROM site_document_configs WHERE site_id=? AND document_key=? AND active_deployment_id=?",
                        (site["id"], document_key, site["active_deployment_id"])).fetchone()
    if not config or config["read_policy"] != "public":
        raise HTTPException(403, "Document is not shareable")
    document = db.execute("SELECT value_json FROM site_documents WHERE site_id=? AND document_key=?", (site["id"], document_key)).fetchone()
    value = json.loads(document["value_json"]) if document else None
    if scope is None and (not isinstance(value, dict) or any(not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", key) for key in value)):
        raise HTTPException(422, "Monthly sharing requires a date-keyed document")
    if scope and scope["type"] == "key-prefix" and not isinstance(value, dict):
        raise HTTPException(422, "Key-prefix scope requires an object document")
    share_token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO site_share_links (token_hash, site_id, document_key, month, created_by, created_at, scope_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
               (hashlib.sha256(share_token.encode()).hexdigest(), site["id"], document_key, month, user["id"], datetime.now(TZ_BEIJING).isoformat(), json.dumps(scope) if scope else None))
    db.commit()
    return JSONResponse({"url": f"/share/{share_token}/?view=share" + (f"&month={month}" if month else "")}, status_code=201, headers={"Cache-Control": "no-store"})


@app.get("/api/session")
def browser_session(request: Request, site: str = "", db: sqlite3.Connection = Depends(get_db)):
    user = resolve_optional_user(request, db)
    target = db.execute("SELECT * FROM sites WHERE slug=?", (site,)).fetchone() if site else None
    allowed = site_user_can_view(db, target, user, request) if target else user is not None
    redirect_url = f"/site-unlock/{target['id']}?next={quote('/sites/' + target['slug'] + '/', safe='')}" if target and target["visibility"] == "password" else None
    return JSONResponse({"authenticated": user is not None, "login_required": not allowed and (not user or bool(redirect_url)), "redirect_url": redirect_url}, headers={"Cache-Control": "no-store"})


@app.api_route("/site-unlock/{site_id}", methods=["GET", "POST"], response_class=HTMLResponse)
async def unlock_site(site_id: str, request: Request, db: sqlite3.Connection = Depends(get_db)):
    site = db.execute("SELECT * FROM sites WHERE id=?", (site_id,)).fetchone()
    if not site or site["deleted_at"] or site["visibility"] != "password":
        raise HTTPException(404, "站点不存在或未设置密码")
    next_path = _safe_login_next(request.query_params.get("next", ""))
    if next_path == "/admin":
        next_path = f"/sites/{site['slug']}/"
    error = None
    status = 200
    if request.method == "POST":
        ip = request.client.host if request.client else "unknown"
        if not _unlock_rate_ok(ip, "site:" + site_id):
            raise HTTPException(429, "尝试次数过多，请稍后重试")
        form = await request.form()
        password = str(form.get("password", ""))
        salt, expected = site["view_password_hash"].split("$", 1)
        actual = hashlib.pbkdf2_hmac("sha256", password[:257].encode(), salt.encode(), 200000).hex()
        if len(password) <= 256 and hmac.compare_digest(expected, actual):
            response = RedirectResponse(next_path, status_code=303)
            response.set_cookie("site_pw_" + site_id, make_pv_token(site_id, site["access_epoch"], site["view_password_hash"]), httponly=True, secure=COOKIE_SECURE, samesite="lax", max_age=PV_TTL_HOURS * 3600)
            response.headers["Cache-Control"] = "no-store"
            return response
        _unlock_record_fail(ip, "site:" + site_id)
        error, status = "访问密码错误", 401
    return templates.TemplateResponse(request, "site_password.html", {"title": site["title"], "error": error}, status_code=status, headers={"Cache-Control": "no-store"})


@app.get("/admin/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = ""):
    return templates.TemplateResponse(
        request,
        "login.html",
        {"error": None, "redirect_to": _safe_login_next(next)},
    )


@app.post("/admin/login")
async def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    redirect_to: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),
):
    safe_redirect = _safe_login_next(redirect_to)
    user = db.execute("SELECT * FROM users WHERE username = ? AND is_active = 1", (username,)).fetchone()
    if user and hmac.compare_digest(hash_password(password), user["password_hash"]):
        token = make_session_token(user["id"], user["username"])
        resp = RedirectResponse(url=safe_redirect, status_code=303)
        resp.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax", secure=COOKIE_SECURE, max_age=SESSION_TTL_HOURS * 3600)
        resp.set_cookie(SESSION_HISTORY_COOKIE, "1", httponly=True, samesite="lax", secure=COOKIE_SECURE, max_age=365 * 86400)
        return resp
    return templates.TemplateResponse(
        request,
        "login.html",
        {"error": "用户名或密码错误", "redirect_to": safe_redirect},
        status_code=401,
    )


@app.get("/admin/logout")
async def logout():
    resp = RedirectResponse(url="/admin/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    resp.delete_cookie(SESSION_HISTORY_COOKIE)
    return resp


# ── Admin: dashboard ──────────────────────────────────────────────────────────


def _format_bytes(size: int) -> str:
    value = float(max(0, size))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _admin_sites(db: sqlite3.Connection, user: dict, *, deleted: bool = False) -> list[dict]:
    where = "WHERE (s.deleted_at IS NOT NULL) = ?"
    if user["role"] != "super_admin":
        where += " AND s.owner_id = ?"
    params = (deleted,) if user["role"] == "super_admin" else (deleted, user["id"])
    rows = db.execute(
        f"""
        SELECT s.id, s.slug, s.title, s.owner_id, s.active_deployment_id,
               s.created_at, s.updated_at, s.deleted_at, u.username AS owner_name,
               (SELECT COUNT(*) FROM deployments WHERE site_id=s.id) AS deployment_count,
               d.state AS deployment_state, d.entrypoint, d.spa_fallback,
               d.file_count, d.total_size, d.created_at AS deployment_created_at,
               d.activated_at,
               COALESCE((
                   SELECT COUNT(*) FROM site_document_configs c
                   WHERE c.site_id = s.id
               ), 0) AS runtime_document_count,
               COALESCE((
                   SELECT COUNT(*) FROM site_document_versions v
                   WHERE v.site_id = s.id
               ), 0) AS runtime_version_count,
               COALESCE((
                   SELECT SUM(LENGTH(CAST(value_json AS BLOB)))
                   FROM site_documents sd WHERE sd.site_id = s.id
               ), 0) AS runtime_current_bytes,
               COALESCE((
                   SELECT SUM(LENGTH(CAST(value_json AS BLOB)))
                   FROM site_document_versions sv WHERE sv.site_id = s.id
               ), 0) AS runtime_history_bytes,
               COALESCE((
                   SELECT SUM(LENGTH(CAST(schema_json AS BLOB)))
                   FROM site_document_configs sc WHERE sc.site_id = s.id
               ), 0) AS runtime_schema_bytes
        FROM sites s
        LEFT JOIN users u ON u.id = s.owner_id
        LEFT JOIN deployments d ON d.id = s.active_deployment_id
        {where}
        ORDER BY s.updated_at DESC
        """,
        params,
    ).fetchall()

    sites = []
    for row in rows:
        site = dict(row)
        static_bytes = int(site.get("total_size") or 0)
        runtime_bytes = sum(
            int(site.get(key) or 0)
            for key in ("runtime_current_bytes", "runtime_history_bytes", "runtime_schema_bytes")
        )
        archive_entries = (
            int(site.get("file_count") or 0)
            + int(site.get("runtime_document_count") or 0)
            + int(site.get("runtime_version_count") or 0)
            + 2
        )
        # ZIP_STORED adds local/central headers and repeats every UTF-8 path. Asset
        # paths may be long, so use a conservative per-entry allowance; over-warning
        # near 50 MB is preferable to silently starting an unexpectedly large export.
        export_size = static_bytes + runtime_bytes + archive_entries * 3072 + 8192
        site.update(
            {
                "url": f"/sites/{quote(site['slug'])}/",
                "file_count": int(site.get("file_count") or 0),
                "total_size": static_bytes,
                "static_size_label": _format_bytes(static_bytes),
                "export_size_bytes": export_size,
                "export_size_label": _format_bytes(export_size),
                "requires_large_export_confirmation": export_size > SITE_EXPORT_WARNING_BYTES,
            }
        )
        sites.append(site)
    return sites


@app.get("/admin", response_class=HTMLResponse)
async def admin_index(request: Request, db: sqlite3.Connection = Depends(get_db), user: dict = Depends(get_current_user)):
    sites = _admin_sites(db, user)
    owners = sorted({site["owner_name"] for site in sites if site["owner_name"]})
    return templates.TemplateResponse(request, "admin.html",
        {
            "sites": sites,
            "deleted_sites": _admin_sites(db, user, deleted=True),
            "user": user,
            "owners": owners,
            "large_export_bytes": SITE_EXPORT_WARNING_BYTES,
        })


@app.post("/admin/sites/{site_id}/{action}")
async def admin_site_lifecycle(site_id: str, action: str, request: Request,
                               body: microsites.SiteLifecycleRequest,
                               db: sqlite3.Connection = Depends(get_db),
                               user: dict = Depends(get_current_user)):
    if action not in ("delete", "restore"):
        raise HTTPException(404, "Unknown action")
    # Require a same-origin JSON request; HTML forms cannot submit this body.
    if request.headers.get("origin") != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "同源请求校验失败")
    site = db.execute("SELECT slug FROM sites WHERE id=?", (site_id,)).fetchone()
    if not site:
        raise HTTPException(404, "站点不存在")
    return microsites.change_site_lifecycle(
        db, site["slug"], user["id"], body.confirm_slug, restore=action == "restore")


@app.get("/admin/sites/{site_id}/history")
def admin_site_history(
    site_id: str,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    site = db.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
    if not site or site["deleted_at"]:
        raise HTTPException(404, "站点不存在")
    if user["role"] != "super_admin" and site["owner_id"] != user["id"]:
        raise HTTPException(403, "无权查看此站点")
    rows = db.execute(
        """SELECT id, state, created_at, activated_at, file_count, total_size
           FROM deployments WHERE site_id = ? ORDER BY created_at DESC, rowid DESC""",
        (site_id,),
    ).fetchall()
    return {"deployments": [
        {**dict(row), "current": row["id"] == site["active_deployment_id"],
         "url": f"/_deployments/{quote(row['id'])}/"
         if row["state"] in ("active", "superseded") else None}
        for row in rows
    ]}


@app.get("/admin/sites/{site_id}/download")
def download_site_archive(
    site_id: str,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Export the active site bundle, Runtime Data, and retained data history."""
    site = db.execute(
        """
        SELECT s.*, d.state AS deployment_state, d.entrypoint, d.spa_fallback,
               d.file_count, d.total_size, d.created_at AS deployment_created_at,
               d.activated_at
        FROM sites s
        LEFT JOIN deployments d ON d.id = s.active_deployment_id
        WHERE s.id = ?
        """,
        (site_id,),
    ).fetchone()
    if not site or site["deleted_at"]:
        raise HTTPException(404, "站点不存在")
    if user["role"] != "super_admin" and site["owner_id"] != user["id"]:
        raise HTTPException(403, "无权下载此站点")
    if not site["active_deployment_id"] or site["deployment_state"] != "active":
        raise HTTPException(409, "站点没有可导出的激活部署")

    files = db.execute(
        """
        SELECT df.path, df.size, df.content_type, df.blob_sha256, b.storage_path
        FROM deployment_files df
        JOIN blobs b ON b.sha256 = df.blob_sha256
        WHERE df.deployment_id = ?
        ORDER BY df.path
        """,
        (site["active_deployment_id"],),
    ).fetchall()
    if len(files) != site["file_count"]:
        raise HTTPException(409, "部署资源不完整，暂时无法导出")

    documents = db.execute(
        """
        SELECT d.document_key, c.read_policy, c.write_policy, c.max_bytes,
               COALESCE(c.schema_version, d.schema_version) AS schema_version,
               c.schema_json, c.active_deployment_id,
               d.value_json, d.revision, d.updated_at, d.updated_by
        FROM site_documents d
        LEFT JOIN site_document_configs c
          ON c.site_id = d.site_id AND c.document_key = d.document_key
        WHERE d.site_id = ?
        UNION ALL
        SELECT c.document_key, c.read_policy, c.write_policy, c.max_bytes,
               c.schema_version, c.schema_json, c.active_deployment_id,
               NULL, NULL, NULL, NULL
        FROM site_document_configs c
        LEFT JOIN site_documents d
          ON d.site_id = c.site_id AND d.document_key = c.document_key
        WHERE c.site_id = ? AND d.document_key IS NULL
        ORDER BY 1
        """,
        (site_id, site_id),
    ).fetchall()
    versions = db.execute(
        """
        SELECT document_key, revision, value_json, schema_version,
               updated_at, updated_by, source_deployment_id
        FROM site_document_versions
        WHERE site_id = ?
        ORDER BY document_key, revision
        """,
        (site_id,),
    ).fetchall()

    microsites.TEMP_DIR.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f"export-{site['slug']}-",
        suffix=".zip",
        dir=microsites.TEMP_DIR,
    )
    os.close(fd)
    temp_path = Path(temp_name)
    archive_root = f"{site['slug']}/"

    def write_json(archive: zipfile.ZipFile, name: str, payload) -> None:
        archive.writestr(
            archive_root + name,
            json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8"),
        )

    try:
        with zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            export_meta = {
                "formatVersion": 1,
                "exportedAt": datetime.now(timezone.utc).isoformat(),
                "site": {
                    "id": site["id"],
                    "slug": site["slug"],
                    "title": site["title"],
                },
                "deployment": {
                    "id": site["active_deployment_id"],
                    "entrypoint": site["entrypoint"],
                    "spaFallback": bool(site["spa_fallback"]),
                    "fileCount": site["file_count"],
                    "totalSize": site["total_size"],
                    "createdAt": site["deployment_created_at"],
                    "activatedAt": site["activated_at"],
                },
                "layout": {
                    "site/": "当前激活部署的全部前端与资源文件",
                    "runtime-data/documents/": "Runtime Data 当前值与配置",
                    "runtime-data/history/": "服务端当前保留的 Runtime Data 版本历史",
                },
            }
            write_json(archive, "export.json", export_meta)

            for item in files:
                try:
                    asset_path = microsites.normalize_asset_path(item["path"])
                except ValueError as exc:
                    raise HTTPException(409, f"部署包含不安全的资源路径：{item['path']}") from exc
                source = Path(item["storage_path"])
                try:
                    valid = source.is_file() and source.stat().st_size == item["size"]
                except OSError:
                    valid = False
                if not valid:
                    raise HTTPException(409, f"部署资源缺失或损坏：{asset_path}")
                archive.write(source, archive_root + "site/" + asset_path)

            for document in documents:
                schema = json.loads(document["schema_json"]) if document["schema_json"] else None
                value = json.loads(document["value_json"]) if document["value_json"] else None
                write_json(
                    archive,
                    f"runtime-data/documents/{document['document_key']}.json",
                    {
                        "key": document["document_key"],
                        "value": value,
                        "revision": document["revision"] or 0,
                        "schemaVersion": document["schema_version"],
                        "updatedAt": document["updated_at"],
                        "updatedBy": document["updated_by"],
                        "config": {
                            "read": document["read_policy"],
                            "write": document["write_policy"],
                            "maxBytes": document["max_bytes"],
                            "activeDeploymentId": document["active_deployment_id"],
                            "schema": schema,
                        },
                    },
                )

            for version in versions:
                write_json(
                    archive,
                    f"runtime-data/history/{version['document_key']}/rev-{version['revision']}.json",
                    {
                        "key": version["document_key"],
                        "value": json.loads(version["value_json"]),
                        "revision": version["revision"],
                        "schemaVersion": version["schema_version"],
                        "updatedAt": version["updated_at"],
                        "updatedBy": version["updated_by"],
                        "sourceDeploymentId": version["source_deployment_id"],
                    },
                )
    except HTTPException:
        temp_path.unlink(missing_ok=True)
        raise
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        temp_path.unlink(missing_ok=True)
        raise HTTPException(500, f"生成站点导出包失败：{exc}") from exc

    response = FileResponse(
        path=str(temp_path),
        filename=f"{site['slug']}-export.zip",
        media_type="application/zip",
        background=BackgroundTask(temp_path.unlink, missing_ok=True),
    )
    response.headers["X-Microsite-Export-Size"] = str(temp_path.stat().st_size)
    return _no_store(response)


@app.post("/admin/upload")
async def upload_html(
    request: Request,
    title: str = Form(...),
    file: UploadFile = File(...),
    slug: str = Form(""),
    visibility: str = Form("public"),
    view_password: str = Form(""),
    allowed_user_ids: list[str] = Form([]),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    if not any((file.filename or "").endswith(ext) for ext in ALLOWED_EXTENSIONS):
        raise HTTPException(status_code=400, detail="仅支持 .html 和 .md 文件")

    # Validate visibility up front (applies to new-page creation only).
    pw_hash = normalize_visibility(visibility, view_password)

    content = await file.read()
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (max 10 MB)")

    slug = slug.strip() or None
    if slug and not re.match(r"^[\w][\w./-]*$", slug, re.UNICODE):
        raise HTTPException(status_code=400, detail="Slug 格式无效")

    if slug:
        existing = db.execute("SELECT id, file_path, owner_id FROM pages WHERE slug = ?", (slug,)).fetchone()
        if existing:
            if user["role"] != "super_admin" and existing["owner_id"] != user["id"]:
                raise HTTPException(status_code=403, detail="无权替换此页面")
            old_fp = Path(existing["file_path"])
            if old_fp.exists():
                old_fp.unlink()
            safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", file.filename)
            file_path = UPLOADS_DIR / f"{existing['id']}_{safe_name}"
            file_path.write_bytes(content)
            db.execute(
                "UPDATE pages SET title=?, original_filename=?, uploaded_at=?, file_path=? WHERE slug=?",
                (title, file.filename, datetime.now(TZ_BEIJING).isoformat(), str(file_path), slug),
            )
            db.commit()
            return RedirectResponse(url="/admin", status_code=303)
    else:
        base_slug = re.sub(r"[^\w]+", "-", title, flags=re.UNICODE).strip("-")
        if not base_slug:
            base_slug = "page-" + str(uuid.uuid4())[:6]
        slug = base_slug
        suffix = 2
        while db.execute("SELECT 1 FROM pages WHERE slug = ?", (slug,)).fetchone():
            slug = f"{base_slug}-{suffix}"
            suffix += 1

    page_id = str(uuid.uuid4())[:8]
    while db.execute("SELECT 1 FROM pages WHERE id = ?", (page_id,)).fetchone():
        page_id = str(uuid.uuid4())[:8]

    safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", file.filename)
    file_path = UPLOADS_DIR / f"{page_id}_{safe_name}"
    file_path.write_bytes(content)

    pw_plain = view_password if visibility == "password" else None
    db.execute(
        "INSERT INTO pages (id, title, original_filename, uploaded_at, file_path, slug, owner_id, visibility, view_password_hash, view_password_plain, access_epoch) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
        (page_id, title, file.filename, datetime.now(TZ_BEIJING).isoformat(), str(file_path), slug, user["id"], visibility, pw_hash, pw_plain),
    )
    if visibility == "users_specific":
        set_page_permissions(db, page_id, allowed_user_ids, user["id"])
    db.commit()
    return RedirectResponse(url="/admin", status_code=303)


@app.post("/admin/page/{page_id}/permission")
async def update_page_permission(
    request: Request,
    page_id: str,
    visibility: str = Form(...),
    view_password: str = Form(""),
    allowed_user_ids: list[str] = Form([]),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    row = db.execute("SELECT * FROM pages WHERE id = ?", (page_id,)).fetchone()
    if not row:
        raise HTTPException(404, NOT_FOUND_DETAIL)
    if user["role"] != "super_admin" and row["owner_id"] != user["id"]:
        raise HTTPException(403, "无权修改此页面")

    # Keep existing password when staying in password mode with a blank field
    # (apply_visibility_update handles this, along with the permission-row sync).
    apply_visibility_update(db, page_id, visibility, view_password, allowed_user_ids,
                            user["id"], row["view_password_hash"], row["view_password_plain"])
    db.commit()

    # AJAX callers get JSON so the page can update in place (preserving scroll/filters);
    # plain form posts fall back to a redirect.
    if "application/json" in request.headers.get("Accept", ""):
        allowed = []
        if visibility == "users_specific":
            allowed = [r["user_id"] for r in db.execute(
                "SELECT user_id FROM page_permissions WHERE page_id = ?", (page_id,)).fetchall()]
        return JSONResponse({"status": "ok", "visibility": visibility, "allowed_ids": allowed})
    return RedirectResponse(url="/admin", status_code=303)


@app.get("/admin/page/{page_id}/password")
async def get_page_password(
    page_id: str,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Return the plaintext share password so the owner can copy it. Owner/super_admin only."""
    row = db.execute("SELECT owner_id, visibility, view_password_plain FROM pages WHERE id = ?", (page_id,)).fetchone()
    if not row:
        raise HTTPException(404, NOT_FOUND_DETAIL)
    if user["role"] != "super_admin" and row["owner_id"] != user["id"]:
        raise HTTPException(403, "无权查看此页面")
    if row["visibility"] != "password":
        return JSONResponse({"password": None})
    return JSONResponse({"password": row["view_password_plain"]})


@app.get("/admin/download/{page_id}")
async def download_page(
    page_id: str,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Download the original source file. Owner/super_admin only."""
    row = db.execute(
        "SELECT original_filename, file_path, owner_id FROM pages WHERE id = ?",
        (page_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    if user["role"] != "super_admin" and row["owner_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="无权下载此页面")

    file_path = Path(row["file_path"])
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)

    filename = Path(row["original_filename"] or file_path.name).name
    resp = FileResponse(
        path=str(file_path),
        filename=filename,
        media_type="application/octet-stream",
    )
    return _no_store(resp)


@app.post("/admin/delete/{page_id}")
async def delete_page(
    page_id: str,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    row = db.execute("SELECT file_path, owner_id FROM pages WHERE id = ?", (page_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Not found")
    if user["role"] != "super_admin" and row["owner_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="无权删除此页面")
    fp = Path(row["file_path"])
    if fp.exists():
        fp.unlink()
    db.execute("DELETE FROM pages WHERE id = ?", (page_id,))
    db.execute("DELETE FROM page_permissions WHERE page_id = ?", (page_id,))
    db.commit()
    return RedirectResponse(url="/admin", status_code=303)


# ── Admin: API Token management ──────────────────────────────────────────────

@app.get("/admin/token", response_class=HTMLResponse)
async def token_page(request: Request, db: sqlite3.Connection = Depends(get_db), user: dict = Depends(get_current_user)):
    tokens = [dict(r) for r in db.execute(
        "SELECT * FROM user_tokens WHERE user_id = ? ORDER BY created_at DESC", (user["id"],)
    ).fetchall()]
    return templates.TemplateResponse(request, "token.html", {"tokens": tokens, "user": user})


@app.post("/admin/token/create")
async def create_token(
    request: Request,
    name: str = Form("default"),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    token_id = str(uuid.uuid4())[:8]
    token_value = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO user_tokens (id, user_id, token, name, created_at) VALUES (?, ?, ?, ?, ?)",
        (token_id, user["id"], token_value, name.strip() or "default", datetime.now(TZ_BEIJING).isoformat()),
    )
    db.commit()
    return RedirectResponse(url="/admin/token", status_code=303)


@app.post("/admin/token/{token_id}/delete")
async def delete_token(
    token_id: str,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    db.execute("DELETE FROM user_tokens WHERE id = ? AND user_id = ?", (token_id, user["id"]))
    db.commit()
    return RedirectResponse(url="/admin/token", status_code=303)


# ── Admin: user management (super admin only) ────────────────────────────────

@app.get("/admin/users", response_class=HTMLResponse)
async def users_page(request: Request, db: sqlite3.Connection = Depends(get_db), user: dict = Depends(require_super_admin)):
    users = [dict(r) for r in db.execute("SELECT * FROM users ORDER BY created_at DESC").fetchall()]
    invitations = [dict(r) for r in db.execute(
        "SELECT i.*, u.username as creator_name FROM invitations i LEFT JOIN users u ON i.created_by = u.id ORDER BY i.created_at DESC"
    ).fetchall()]
    return templates.TemplateResponse(request, "users.html", {"users": users, "invitations": invitations, "user": user})


@app.post("/admin/users/invite")
async def create_invitation(
    request: Request,
    role: str = Form("admin"),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_super_admin),
):
    if role not in ("admin", "super_admin"):
        role = "admin"
    invite_id = str(uuid.uuid4())[:8]
    code = secrets.token_urlsafe(16)
    db.execute(
        "INSERT INTO invitations (id, code, role, created_at, created_by) VALUES (?, ?, ?, ?, ?)",
        (invite_id, code, role, datetime.now(TZ_BEIJING).isoformat(), user["id"]),
    )
    db.commit()
    return RedirectResponse(url="/admin/users", status_code=303)


@app.post("/admin/users/invite/{invite_id}/delete")
async def delete_invitation(
    invite_id: str,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_super_admin),
):
    db.execute("DELETE FROM invitations WHERE id = ? AND used_at IS NULL", (invite_id,))
    db.commit()
    return RedirectResponse(url="/admin/users", status_code=303)


@app.post("/admin/users/{user_id}/toggle")
async def toggle_user(
    user_id: str,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_super_admin),
):
    target = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target["id"] == user["id"]:
        raise HTTPException(status_code=400, detail="不能禁用自己")
    new_status = 0 if target["is_active"] else 1
    db.execute("UPDATE users SET is_active = ? WHERE id = ?", (new_status, user_id))
    if new_status == 0:
        # Purge grants so a later re-enable does not silently restore shares.
        db.execute("DELETE FROM page_permissions WHERE user_id = ?", (user_id,))
    db.commit()
    return RedirectResponse(url="/admin/users", status_code=303)


@app.post("/admin/users/{user_id}/reset-password")
async def reset_user_password(
    user_id: str,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_super_admin),
):
    target = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    # Generate a readable random password (url-safe, no ambiguous separators).
    new_password = secrets.token_urlsafe(9)
    db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new_password), user_id))
    db.commit()
    return JSONResponse({"username": target["username"], "password": new_password})


@app.post("/admin/users/{user_id}/role")
async def change_role(
    user_id: str,
    role: str = Form(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_super_admin),
):
    if role not in ("admin", "super_admin"):
        raise HTTPException(status_code=400, detail="Invalid role")
    target = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target["id"] == user["id"]:
        raise HTTPException(status_code=400, detail="不能修改自己的角色")
    db.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
    db.commit()
    return RedirectResponse(url="/admin/users", status_code=303)


# ── Public: registration via invite ──────────────────────────────────────────

@app.get("/admin/register/{code}", response_class=HTMLResponse)
async def register_page(request: Request, code: str, db: sqlite3.Connection = Depends(get_db)):
    invite = db.execute("SELECT * FROM invitations WHERE code = ? AND used_at IS NULL", (code,)).fetchone()
    if not invite:
        raise HTTPException(status_code=404, detail="邀请链接无效或已被使用")
    return templates.TemplateResponse(request, "register.html", {"code": code, "role": invite["role"], "error": None})


@app.post("/admin/register/{code}")
async def register(
    request: Request,
    code: str,
    username: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    db: sqlite3.Connection = Depends(get_db),
):
    invite = db.execute("SELECT * FROM invitations WHERE code = ? AND used_at IS NULL", (code,)).fetchone()
    if not invite:
        raise HTTPException(status_code=404, detail="邀请链接无效或已被使用")

    if password != password_confirm:
        return templates.TemplateResponse(request, "register.html", {"code": code, "role": invite["role"], "error": "两次密码不一致"}, status_code=400)

    if len(username) < 2:
        return templates.TemplateResponse(request, "register.html", {"code": code, "role": invite["role"], "error": "用户名至少2个字符"}, status_code=400)

    if len(password) < 6:
        return templates.TemplateResponse(request, "register.html", {"code": code, "role": invite["role"], "error": "密码至少6个字符"}, status_code=400)

    existing = db.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone()
    if existing:
        return templates.TemplateResponse(request, "register.html", {"code": code, "role": invite["role"], "error": "用户名已被占用"}, status_code=400)

    user_id = str(uuid.uuid4())[:8]
    db.execute(
        "INSERT INTO users (id, username, password_hash, role, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, username, hash_password(password), invite["role"], datetime.now(TZ_BEIJING).isoformat(), invite["created_by"]),
    )
    db.execute(
        "UPDATE invitations SET used_at = ?, used_by = ? WHERE code = ?",
        (datetime.now(TZ_BEIJING).isoformat(), user_id, code),
    )
    db.commit()
    return RedirectResponse(url="/admin/login", status_code=303)


# ── API: programmatic upload/replace ─────────────────────────────────────────

@app.put("/api/pages/{slug:path}")
async def api_upsert_page(
    slug: str,
    title: str = Form(None),
    file: UploadFile = File(...),
    visibility: str = Form(None),
    view_password: str = Form(""),
    allowed_user_ids: list[str] = Form([]),
    db: sqlite3.Connection = Depends(get_db),
    owner_id: str = Depends(get_api_user),
):
    if not re.match(r"^[\w][\w./-]*$", slug, re.UNICODE):
        raise HTTPException(status_code=400, detail="Invalid slug")

    if not any((file.filename or "").endswith(ext) for ext in ALLOWED_EXTENSIONS):
        raise HTTPException(status_code=400, detail="仅支持 .html 和 .md 文件")

    # Validate visibility up front when explicitly supplied (fails fast before writing files).
    if visibility is not None and visibility not in VALID_VISIBILITY:
        raise HTTPException(status_code=400, detail="无效的可见性设置")

    content = await file.read()
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (max 10 MB)")

    page_title = title or slug
    existing = db.execute(
        "SELECT id, file_path, owner_id, view_password_hash, view_password_plain FROM pages WHERE slug = ?",
        (slug,),
    ).fetchone()

    if existing:
        # Ownership guard: only the owner (or super_admin) may replace an existing page.
        if existing["owner_id"] != owner_id:
            u = db.execute("SELECT role FROM users WHERE id = ?", (owner_id,)).fetchone()
            if not u or u["role"] != "super_admin":
                raise HTTPException(status_code=403, detail="无权替换此页面")
        old_fp = Path(existing["file_path"])
        if old_fp.exists():
            old_fp.unlink()
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", file.filename or "page.html")
        file_path = UPLOADS_DIR / f"{existing['id']}_{safe_name}"
        file_path.write_bytes(content)
        # Visibility is only touched when explicitly supplied; a plain re-upload never
        # downgrades a gated page (visibility/password/access_epoch left intact).
        db.execute(
            "UPDATE pages SET title=?, original_filename=?, uploaded_at=?, file_path=? WHERE slug=?",
            (page_title, file.filename or "page.html", datetime.now(TZ_BEIJING).isoformat(), str(file_path), slug),
        )
        page_id = existing["id"]
        if visibility is not None:
            apply_visibility_update(db, page_id, visibility, view_password, allowed_user_ids,
                                    owner_id, existing["view_password_hash"], existing["view_password_plain"])
        db.commit()
    else:
        # New page: default to public when visibility is omitted (matches column default).
        new_visibility = visibility or "public"
        pw_hash = normalize_visibility(new_visibility, view_password)
        pw_plain = view_password if new_visibility == "password" else None
        page_id = str(uuid.uuid4())[:8]
        while db.execute("SELECT 1 FROM pages WHERE id = ?", (page_id,)).fetchone():
            page_id = str(uuid.uuid4())[:8]
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", file.filename or "page.html")
        file_path = UPLOADS_DIR / f"{page_id}_{safe_name}"
        file_path.write_bytes(content)
        db.execute(
            "INSERT INTO pages (id, title, original_filename, uploaded_at, file_path, slug, owner_id, visibility, view_password_hash, view_password_plain, access_epoch) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (page_id, page_title, file.filename or "page.html", datetime.now(TZ_BEIJING).isoformat(), str(file_path), slug, owner_id, new_visibility, pw_hash, pw_plain),
        )
        if new_visibility == "users_specific":
            set_page_permissions(db, page_id, allowed_user_ids, owner_id)
        db.commit()

    eff_vis = db.execute("SELECT visibility FROM pages WHERE id = ?", (page_id,)).fetchone()["visibility"]
    return JSONResponse({"slug": slug, "id": page_id, "url": f"/view/{slug}", "visibility": eff_vis})


@app.get("/api/pages")
async def api_list_pages(
    db: sqlite3.Connection = Depends(get_db),
    owner_id: str = Depends(get_api_user),
):
    rows = db.execute("SELECT id, title, slug, uploaded_at, visibility FROM pages WHERE owner_id = ? ORDER BY uploaded_at DESC", (owner_id,)).fetchall()
    return JSONResponse([{"id": r["id"], "title": r["title"], "slug": r["slug"], "uploaded_at": r["uploaded_at"], "visibility": r["visibility"] or "public"} for r in rows])


@app.get("/api/users")
async def api_list_users(
    db: sqlite3.Connection = Depends(get_db),
    owner_id: str = Depends(get_api_user),
):
    """List active users so a CLI caller can resolve usernames -> IDs for
    users_specific grants. Restricted to authenticated API-token holders."""
    rows = db.execute(
        "SELECT id, username, role FROM users WHERE is_active = 1 ORDER BY username"
    ).fetchall()
    return JSONResponse([{"id": r["id"], "username": r["username"], "role": r["role"]} for r in rows])


@app.delete("/api/pages/{slug:path}")
async def api_delete_page(
    slug: str,
    db: sqlite3.Connection = Depends(get_db),
    owner_id: str = Depends(get_api_user),
):
    row = db.execute("SELECT id, file_path, owner_id FROM pages WHERE slug = ?", (slug,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Page not found")
    if row["owner_id"] != owner_id:
        user = db.execute("SELECT role FROM users WHERE id = ?", (owner_id,)).fetchone()
        if not user or user["role"] != "super_admin":
            raise HTTPException(status_code=403, detail="无权删除此页面")
    fp = Path(row["file_path"])
    if fp.exists():
        fp.unlink()
    db.execute("DELETE FROM pages WHERE id = ?", (row["id"],))
    db.execute("DELETE FROM page_permissions WHERE page_id = ?", (row["id"],))
    db.commit()
    return JSONResponse({"deleted": slug})


# ── Skill install endpoint ────────────────────────────────────────────────────

SKILL_DIR = BASE_DIR / "skill"

@app.get("/api/install-skill")
async def install_skill(request: Request, token: str = "", os: str = "unix", target: str = "codex"):
    if not token:
        raise HTTPException(status_code=400, detail="Missing token parameter")
    target = (target or "codex").lower()
    if target not in ("codex", "claude"):
        raise HTTPException(status_code=400, detail="target must be codex or claude")
    base_url = str(request.base_url).rstrip("/")
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip()
    if forwarded_proto in ("http", "https"):
        parsed_base = urlsplit(base_url)
        base_url = urlunsplit(
            (forwarded_proto, parsed_base.netloc, parsed_base.path, "", "")
        ).rstrip("/")
    skill_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    deploy_py = (SKILL_DIR / "deploy.py").read_text(encoding="utf-8")
    openai_yaml = (SKILL_DIR / "agents" / "openai.yaml").read_text(encoding="utf-8")
    skill_root = ".codex" if target == "codex" else ".claude"
    agent_name = "Codex" if target == "codex" else "Claude Code"

    if os == "win":
        # PowerShell script for Windows
        skill_md_escaped = skill_md.replace("'", "''")
        deploy_py_escaped = deploy_py.replace("'", "''")
        openai_yaml_escaped = openai_yaml.replace("'", "''")
        script = f"""$ErrorActionPreference = "Stop"

$SkillDir = "$env:USERPROFILE\\{skill_root}\\skills\\microsite-container"
$ScriptsDir = "$SkillDir\\scripts"
$AgentsDir = "$SkillDir\\agents"
$ConfigDir = "$env:USERPROFILE\\.config\\microsite-container"

Write-Host "Installing Microsite Container skill for {agent_name}..."

New-Item -ItemType Directory -Force -Path $ScriptsDir | Out-Null
New-Item -ItemType Directory -Force -Path $AgentsDir | Out-Null
New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null

@'
{skill_md_escaped}
'@ | Set-Content -Path "$SkillDir\\SKILL.md" -Encoding UTF8

@'
{deploy_py_escaped}
'@ | Set-Content -Path "$ScriptsDir\\deploy.py" -Encoding UTF8

@'
{openai_yaml_escaped}
'@ | Set-Content -Path "$AgentsDir\\openai.yaml" -Encoding UTF8

@"
API_KEY={token}
BASE_URL={base_url}
"@ | Set-Content -Path "$ConfigDir\\credentials.env" -Encoding UTF8

Write-Host ""
Write-Host "Done! Skill installed successfully."
Write-Host "   Skill: $SkillDir"
Write-Host "   Config: $ConfigDir\\credentials.env"
Write-Host "   Server: {base_url}"
Write-Host ""
Write-Host "{agent_name} can now deploy multi-file static sites."
"""
    else:
        script = f"""#!/usr/bin/env bash
set -e

SKILL_DIR="$HOME/{skill_root}/skills/microsite-container"
SCRIPTS_DIR="$SKILL_DIR/scripts"
AGENTS_DIR="$SKILL_DIR/agents"
CONFIG_DIR="$HOME/.config/microsite-container"

echo "Installing Microsite Container skill for {agent_name}..."

mkdir -p "$SCRIPTS_DIR"
mkdir -p "$AGENTS_DIR"
mkdir -p "$CONFIG_DIR"

cat > "$SKILL_DIR/SKILL.md" << 'SKILL_EOF'
{skill_md}
SKILL_EOF

cat > "$SCRIPTS_DIR/deploy.py" << 'SCRIPT_EOF'
{deploy_py}
SCRIPT_EOF

cat > "$AGENTS_DIR/openai.yaml" << 'AGENT_EOF'
{openai_yaml}
AGENT_EOF

cat > "$CONFIG_DIR/credentials.env" << 'CRED_EOF'
API_KEY={token}
BASE_URL={base_url}
CRED_EOF

chmod +x "$SCRIPTS_DIR/deploy.py"
chmod 600 "$CONFIG_DIR/credentials.env"

echo ""
echo "Done! Skill installed successfully."
echo "   Skill: $SKILL_DIR"
echo "   Config: $CONFIG_DIR/credentials.env"
echo "   Server: {base_url}"
echo ""
echo "{agent_name} can now deploy multi-file static sites."
"""
    return Response(content=script, media_type="text/plain")


# ── Root redirect ─────────────────────────────────────────────────────────────

@app.get("/")
async def root():
    return RedirectResponse(url="/admin/login")


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
