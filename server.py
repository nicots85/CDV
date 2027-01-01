#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Concha de Vidrio 2026 - votacion anonima con resultados privados.

Servidor HTTP en Python estandar (sin frameworks).
- Sin DATABASE_URL: guarda los votos en data/votes.json
- Con DATABASE_URL: usa Postgres (psycopg) para que los votos sobrevivan
  a los reinicios de un hosting gratuito como Render.

Los votos son anonimos: nunca se guarda IP, user-agent, nombre ni fecha
junto al voto. Solo se guarda la asignacion de puntajes.
"""

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
DATA_DIR = Path(os.environ.get("DATA_DIR") or (BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

PORT = int(os.environ.get("PORT") or 8000)
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD") or ""
DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()

TITLE = "Concha de Vidrio · Etapa Finalistas 2026"
QUESTION = "¿Quiénes deberían ser los finalistas del CDV 2026?"
CANDIDATES = [
    "Andy",
    "Cristian",
    "Fede",
    "Terzi",
    "Julito",
    "Faui",
    "Nico Barrionuevo",
    "Nico Arzubi",
    "Pla",
    "Tincho",
    "Diego",
    "Santi Lopez",
    "Santi DM",
    "Dani Stone",
    "Cubo",
    "Avo",
    "Santi Boffi",
    "Gusti Mañay",
]
POINTS = [5, 4, 3, 2, 1]
EXPECTED_VOTERS = len(CANDIDATES)  # al completarse (18), la votacion cierra

SESSION_TTL = 12 * 3600
VOTER_COOKIE_MAX_AGE = 365 * 24 * 3600
MAX_BODY = 16 * 1024


# --------------------------------------------------------------------------
# Almacenamiento
# --------------------------------------------------------------------------
class FileStore:
    """Almacen simple en JSON para desarrollo local."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        if not self.path.exists():
            self._save({"ballots": [], "tokens": []})

    def _load(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {"ballots": [], "tokens": []}

    def _save(self, data):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def has_voted(self, token_hash: str) -> bool:
        with self.lock:
            return token_hash in self._load()["tokens"]

    def add_ballot(self, token_hash: str, scores: dict) -> str:
        with self.lock:
            data = self._load()
            if token_hash in data["tokens"]:
                return "duplicate"
            if len(data["tokens"]) >= EXPECTED_VOTERS:
                return "full"
            data["tokens"].append(token_hash)
            data["ballots"].append(scores)
            self._save(data)
            return "ok"

    def ballots(self):
        with self.lock:
            return list(self._load()["ballots"])

    def get_admin_hash(self):
        with self.lock:
            return self._load().get("admin_pw_hash")

    def set_admin_hash(self, pw_hash: str):
        with self.lock:
            data = self._load()
            data["admin_pw_hash"] = pw_hash
            self._save(data)

    def reset_votes(self):
        with self.lock:
            data = self._load()
            data["ballots"] = []
            data["tokens"] = []
            data["dup_attempts"] = 0
            self._save(data)

    def get_stats(self):
        with self.lock:
            data = self._load()
            return {
                "ballots": len(data.get("ballots", [])),
                "tokens": len(data.get("tokens", [])),
                "dupAttempts": int(data.get("dup_attempts", 0) or 0),
            }

    def register_dup_attempt(self):
        with self.lock:
            data = self._load()
            data["dup_attempts"] = int(data.get("dup_attempts", 0) or 0) + 1
            self._save(data)

    def get_closes_at(self):
        with self.lock:
            return self._load().get("closes_at")

    def set_closes_at(self, value):
        with self.lock:
            data = self._load()
            data["closes_at"] = value
            self._save(data)


class PgStore:
    """Almacen en Postgres (Render). Una fila por voto, sin datos personales."""

    def __init__(self, url: str):
        import psycopg  # import diferido: solo se necesita si hay DATABASE_URL

        self._psycopg = psycopg
        self.url = url
        self.lock = threading.Lock()
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS ballots ("
                " id BIGSERIAL PRIMARY KEY,"
                " scores JSONB NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS voted_tokens ("
                " token_hash TEXT PRIMARY KEY)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS admin_settings ("
                " id INTEGER PRIMARY KEY CHECK (id = 1),"
                " password_hash TEXT NOT NULL,"
                " dup_attempts INTEGER NOT NULL DEFAULT 0)"
            )
            conn.execute(
                "ALTER TABLE admin_settings "
                "ADD COLUMN IF NOT EXISTS dup_attempts INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute(
                "ALTER TABLE admin_settings "
                "ADD COLUMN IF NOT EXISTS closes_at TEXT"
            )
            conn.commit()

    def _connect(self):
        return self._psycopg.connect(self.url)

    def has_voted(self, token_hash: str) -> bool:
        with self.lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM voted_tokens WHERE token_hash = %s", (token_hash,)
            ).fetchone()
            return row is not None

    def add_ballot(self, token_hash: str, scores: dict) -> str:
        with self.lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO voted_tokens (token_hash) "
                "SELECT %s WHERE (SELECT count(*) FROM voted_tokens) < %s "
                "ON CONFLICT DO NOTHING RETURNING token_hash",
                (token_hash, EXPECTED_VOTERS),
            )
            if cur.fetchone() is None:
                exists = conn.execute(
                    "SELECT 1 FROM voted_tokens WHERE token_hash = %s",
                    (token_hash,),
                ).fetchone()
                conn.rollback()
                return "duplicate" if exists else "full"
            conn.execute(
                "INSERT INTO ballots (scores) VALUES (%s::jsonb)",
                (json.dumps(scores, ensure_ascii=False),),
            )
            conn.commit()
            return "ok"

    def ballots(self):
        with self.lock, self._connect() as conn:
            rows = conn.execute("SELECT scores FROM ballots").fetchall()
        out = []
        for (value,) in rows:
            if isinstance(value, str):
                value = json.loads(value)
            out.append(value)
        return out

    def get_admin_hash(self):
        with self.lock, self._connect() as conn:
            row = conn.execute(
                "SELECT password_hash FROM admin_settings WHERE id = 1"
            ).fetchone()
            return row[0] if row else None

    def set_admin_hash(self, pw_hash: str):
        with self.lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO admin_settings (id, password_hash) VALUES (1, %s) "
                "ON CONFLICT (id) DO UPDATE SET password_hash = EXCLUDED.password_hash",
                (pw_hash,),
            )
            conn.commit()

    def reset_votes(self):
        with self.lock, self._connect() as conn:
            conn.execute("DELETE FROM ballots")
            conn.execute("DELETE FROM voted_tokens")
            conn.execute("UPDATE admin_settings SET dup_attempts = 0")
            conn.commit()

    def get_stats(self):
        with self.lock, self._connect() as conn:
            row = conn.execute(
                "SELECT (SELECT count(*) FROM ballots), "
                "(SELECT count(*) FROM voted_tokens), "
                "(SELECT dup_attempts FROM admin_settings WHERE id = 1)"
            ).fetchone()
        ballots, tokens, dup = row
        return {
            "ballots": int(ballots),
            "tokens": int(tokens),
            "dupAttempts": int(dup or 0),
        }

    def register_dup_attempt(self):
        with self.lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO admin_settings (id, password_hash, dup_attempts) "
                "VALUES (1, '', 1) "
                "ON CONFLICT (id) DO UPDATE SET "
                "dup_attempts = admin_settings.dup_attempts + 1"
            )
            conn.commit()

    def get_closes_at(self):
        with self.lock, self._connect() as conn:
            row = conn.execute(
                "SELECT closes_at FROM admin_settings WHERE id = 1"
            ).fetchone()
            return row[0] if row else None

    def set_closes_at(self, value):
        with self.lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO admin_settings (id, password_hash, closes_at) "
                "VALUES (1, '', %s) "
                "ON CONFLICT (id) DO UPDATE SET "
                "closes_at = EXCLUDED.closes_at",
                (value,),
            )
            conn.commit()

def make_store():
    if DATABASE_URL:
        return PgStore(DATABASE_URL)
    return FileStore(DATA_DIR / "votes.json")


# --------------------------------------------------------------------------
# Sesiones de administracion y limite de intentos de login
# --------------------------------------------------------------------------
SESSIONS = {}
SESSIONS_LOCK = threading.Lock()

LOGIN_FAILS = {}
FAILS_LOCK = threading.Lock()


def new_session() -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with SESSIONS_LOCK:
        for k in [k for k, v in SESSIONS.items() if v < now]:
            SESSIONS.pop(k, None)
        SESSIONS[token] = now + SESSION_TTL
    return token


def valid_session(token: str) -> bool:
    if not token:
        return False
    with SESSIONS_LOCK:
        exp = SESSIONS.get(token)
        if exp is None:
            return False
        if exp < time.time():
            SESSIONS.pop(token, None)
            return False
        return True


def drop_session(token: str):
    if not token:
        return
    with SESSIONS_LOCK:
        SESSIONS.pop(token, None)


def clear_all_sessions():
    with SESSIONS_LOCK:
        SESSIONS.clear()


def too_many_fails(ip: str) -> bool:
    now = time.time()
    with FAILS_LOCK:
        arr = [t for t in LOGIN_FAILS.get(ip, []) if t > now - 300]
        LOGIN_FAILS[ip] = arr
        return len(arr) >= 10


def record_fail(ip: str):
    with FAILS_LOCK:
        LOGIN_FAILS.setdefault(ip, []).append(time.time())


def clear_fails(ip: str):
    with FAILS_LOCK:
        LOGIN_FAILS.pop(ip, None)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


PBKDF2_ITERATIONS = 200_000
MIN_PASSWORD_LEN = 10


def hash_admin_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return "pbkdf2_sha256$%d$%s$%s" % (PBKDF2_ITERATIONS, salt.hex(), dk.hex())


def admin_password_ok(password) -> bool:
    """Verifica contra el hash guardado (panel) o, si no hay, contra ADMIN_PASSWORD."""
    if not isinstance(password, str):
        return False
    stored = STORE.get_admin_hash() if STORE is not None else None
    if stored:
        try:
            _, iters, salt_hex, hash_hex = stored.split("$", 3)
            dk = hashlib.pbkdf2_hmac(
                "sha256",
                password.encode("utf-8"),
                bytes.fromhex(salt_hex),
                int(iters),
            )
            return hmac.compare_digest(dk.hex(), hash_hex)
        except Exception:
            return False
    if not ADMIN_PASSWORD:
        return False
    return hmac.compare_digest(
        password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8")
    )


ART = timezone(timedelta(hours=-3))
# Cierre por defecto: hoy 23:59:59 ART (fijo; no se corre al dia siguiente)
DEFAULT_CLOSE_DT = datetime(2026, 12, 31, 23, 59, 59, tzinfo=ART).astimezone(timezone.utc)


def parse_dt(value):
    """Parsea una fecha ISO. Si no trae zona, la interpreta en hora Argentina."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ART)
    return dt.astimezone(timezone.utc)


def iso_utc(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def effective_close_dt():
    """Cierre vigente: el fijado por admin o, por defecto, hoy 23:59:59 ART."""
    stored = None
    if STORE is not None:
        try:
            stored = STORE.get_closes_at()
        except Exception:
            stored = None
    if stored:
        parsed = parse_dt(stored)
        if parsed is not None:
            return parsed
    env_close = os.environ.get("VOTE_CLOSE_ISO") or ""
    if env_close:
        parsed = parse_dt(env_close)
        if parsed is not None:
            return parsed
    return DEFAULT_CLOSE_DT


def voting_open() -> bool:
    if datetime.now(timezone.utc) >= effective_close_dt():
        return False
    if STORE is None:
        return True
    return STORE.get_stats()["tokens"] < EXPECTED_VOTERS


def validate_scores(payload):
    """Devuelve {'5': nombre, ..., '1': nombre} o None si es invalido."""
    if not isinstance(payload, dict):
        return None
    scores = payload.get("scores")
    if not isinstance(scores, dict):
        return None
    out = {}
    seen = set()
    for p in POINTS:
        name = scores.get(str(p))
        if not isinstance(name, str) or name not in CANDIDATES or name in seen:
            return None
        seen.add(name)
        out[str(p)] = name
    return out


def compute_results(ballots):
    stats = {
        name: {"name": name, "total": 0, "counts": {str(p): 0 for p in POINTS}}
        for name in CANDIDATES
    }
    for b in ballots:
        if not isinstance(b, dict):
            continue
        for p in POINTS:
            name = b.get(str(p))
            if name in stats:
                stats[name]["total"] += p
                stats[name]["counts"][str(p)] += 1
    ordered = sorted(
        stats.values(),
        key=lambda c: (-c["total"], -c["counts"]["5"], c["name"].lower()),
    )
    return {"total": len(ballots), "candidates": ordered}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
}

PAGE_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


class Handler(BaseHTTPRequestHandler):
    server_version = "CDV/1.0"
    protocol_version = "HTTP/1.1"

    # ---- utilidades ------------------------------------------------
    def _is_https(self) -> bool:
        return (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"

    def _client_ip(self) -> str:
        fwd = self.headers.get("X-Forwarded-For") or ""
        if fwd:
            return fwd.split(",")[0].strip()
        return self.client_address[0] if self.client_address else "?"

    def _cookies(self):
        raw = self.headers.get("Cookie") or ""
        c = SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return {}
        return {k: v.value for k, v in c.items()}

    def _cookie_header(self, name, value, max_age, http_only=True, same_site="Lax"):
        parts = [f"{name}={value}", "Path=/", f"Max-Age={max_age}", f"SameSite={same_site}"]
        if http_only:
            parts.append("HttpOnly")
        if self._is_https():
            parts.append("Secure")
        return ("Set-Cookie", "; ".join(parts))

    def _respond(self, status, body=b"", ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra:
            for k, v in extra:
                self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            try:
                self.wfile.write(body)
            except Exception:
                pass

    def _json(self, status, obj, extra=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        headers = [("Cache-Control", "no-store")]
        if extra:
            headers.extend(extra)
        self._respond(status, body, "application/json; charset=utf-8", headers)

    def _not_found(self):
        self._json(404, {"error": "no_encontrado"})

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            return None
        if length <= 0 or length > MAX_BODY:
            return None
        try:
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    def _serve_page(self, filename, csp=True):
        path = PUBLIC_DIR / filename
        try:
            body = path.read_bytes()
        except OSError:
            self._respond(500, "Pagina no disponible", "text/plain; charset=utf-8")
            return
        extra = [("Cache-Control", "no-store")]
        if csp:
            extra.append(("Content-Security-Policy", PAGE_CSP))
            extra.append(("X-Frame-Options", "DENY"))
        self._respond(200, body, CONTENT_TYPES[".html"], extra)

    def _serve_asset(self, filename):
        path = PUBLIC_DIR / filename
        suffix = path.suffix.lower()
        ctype = CONTENT_TYPES.get(suffix)
        if not ctype or not path.is_file():
            self._respond(404, "No encontrado", "text/plain; charset=utf-8")
            return
        try:
            body = path.read_bytes()
        except OSError:
            self._respond(500, "No disponible", "text/plain; charset=utf-8")
            return
        self._respond(200, body, ctype, [("Cache-Control", "public, max-age=3600")])

    # ---- GET -------------------------------------------------------
    def do_GET(self):
        try:
            path = urlparse(self.path).path
            if path in ("/", "/index.html", "/felicidades", "/felicidades.html"):
                self._serve_page("felicidades.html")
            elif path in ("/votar", "/votar.html"):
                self._serve_page("index.html")
            elif path in ("/admin", "/admin/", "/admin.html"):
                self._serve_page("admin.html")
            elif path == "/api/config":
                voters = STORE.get_stats()["tokens"]
                self._json(
                    200,
                    {
                        "title": TITLE,
                        "question": QUESTION,
                        "candidates": CANDIDATES,
                        "points": POINTS,
                        "closesAt": iso_utc(effective_close_dt()),
                        "voters": voters,
                        "expectedVoters": EXPECTED_VOTERS,
                        "full": voters >= EXPECTED_VOTERS,
                    },
                )
            elif path == "/api/me":
                self._handle_me()
            elif path == "/api/finalistas":
                self._handle_finalistas()
            elif path == "/api/admin/results":
                self._handle_results()
            elif path in ("/logo.png", "/logo.jpg", "/logo.webp", "/logo.svg"):
                self._serve_asset(path.lstrip("/"))
            elif path == "/robots.txt":
                self._respond(200, "User-agent: *\nDisallow: /\n", "text/plain; charset=utf-8")
            elif path == "/favicon.ico":
                self._respond(204)
            else:
                self._not_found()
        except Exception:
            self._json(500, {"error": "error_interno"})

    def _handle_me(self):
        cookies = self._cookies()
        token = cookies.get("voter") or ""
        extra = []
        if not token:
            token = secrets.token_urlsafe(32)
            extra.append(
                self._cookie_header("voter", token, VOTER_COOKIE_MAX_AGE)
            )
        voted = STORE.has_voted(hash_token(token))
        self._json(200, {"voted": voted}, extra or None)

    def _handle_finalistas(self):
        ballots = STORE.ballots()
        result = compute_results(ballots)
        self._json(
            200,
            {"total": result["total"], "finalists": result["candidates"][:5]},
        )

    def _admin_session(self) -> str:
        return self._cookies().get("admin_session") or ""

    def _handle_results(self):
        if not valid_session(self._admin_session()):
            self._json(401, {"error": "no_autorizado"})
            return
        ballots = STORE.ballots()
        result = compute_results(ballots)
        result["stats"] = STORE.get_stats()
        result["stats"]["closesAt"] = iso_utc(effective_close_dt())
        self._json(200, result)

    # ---- POST ------------------------------------------------------
    def do_POST(self):
        try:
            path = urlparse(self.path).path
            if path == "/api/vote":
                self._handle_vote()
            elif path == "/api/admin/login":
                self._handle_login()
            elif path == "/api/admin/logout":
                self._handle_logout()
            elif path == "/api/admin/change-password":
                self._handle_change_password()
            elif path == "/api/admin/reset-votes":
                self._handle_reset_votes()
            elif path == "/api/admin/close-time":
                self._handle_close_time()
            else:
                self._not_found()
        except Exception:
            self._json(500, {"error": "error_interno"})

    def _handle_vote(self):
        payload = self._read_json()
        scores = validate_scores(payload)
        if scores is None:
            self._json(400, {"error": "voto_invalido"})
            return
        if not voting_open():
            self._json(403, {"error": "votacion_cerrada"})
            return
        cookies = self._cookies()
        token = cookies.get("voter") or ""
        extra = []
        if not token:
            token = secrets.token_urlsafe(32)
            extra.append(self._cookie_header("voter", token, VOTER_COOKIE_MAX_AGE))

        result = STORE.add_ballot(hash_token(token), scores)
        if result == "full":
            self._json(403, {"error": "votacion_cerrada"}, extra or None)
            return
        if result == "duplicate":
            try:
                STORE.register_dup_attempt()
            except Exception:
                pass
            self._json(409, {"error": "ya_votaste"}, extra or None)
            return
        self._json(200, {"ok": True}, extra or None)

    def _handle_login(self):
        ip = self._client_ip()
        if too_many_fails(ip):
            self._json(429, {"error": "demasiados_intentos"})
            return
        if not ADMIN_PASSWORD and not STORE.get_admin_hash():
            self._json(503, {"error": "admin_sin_configurar"})
            return
        payload = self._read_json()
        password = payload.get("password") if isinstance(payload, dict) else None
        if not admin_password_ok(password):
            record_fail(ip)
            self._json(401, {"error": "contrasena_incorrecta"})
            return
        clear_fails(ip)
        token = new_session()
        cookie = self._cookie_header(
            "admin_session", token, SESSION_TTL, same_site="Strict"
        )
        self._json(200, {"ok": True}, [cookie])

    def _handle_logout(self):
        drop_session(self._admin_session())
        cookie = self._cookie_header("admin_session", "", 0, same_site="Strict")
        self._json(200, {"ok": True}, [cookie])

    def _handle_change_password(self):
        if not valid_session(self._admin_session()):
            self._json(401, {"error": "no_autorizado"})
            return
        ip = self._client_ip()
        if too_many_fails(ip):
            self._json(429, {"error": "demasiados_intentos"})
            return
        payload = self._read_json()
        if not isinstance(payload, dict):
            self._json(400, {"error": "datos_invalidos"})
            return
        current = payload.get("currentPassword")
        new = payload.get("newPassword")
        confirm = payload.get("confirmPassword")
        if not all(isinstance(v, str) for v in (current, new, confirm)):
            self._json(400, {"error": "datos_invalidos"})
            return
        if not admin_password_ok(current):
            record_fail(ip)
            self._json(401, {"error": "clave_actual_incorrecta"})
            return
        if len(new) < MIN_PASSWORD_LEN:
            self._json(400, {"error": "clave_debil"})
            return
        if new != confirm:
            self._json(400, {"error": "claves_no_coinciden"})
            return
        if new == current:
            self._json(400, {"error": "clave_igual"})
            return
        STORE.set_admin_hash(hash_admin_password(new))
        clear_fails(ip)
        clear_all_sessions()
        token = new_session()
        cookie = self._cookie_header(
            "admin_session", token, SESSION_TTL, same_site="Strict"
        )
        self._json(200, {"ok": True}, [cookie])

    def _handle_reset_votes(self):
        if not valid_session(self._admin_session()):
            self._json(401, {"error": "no_autorizado"})
            return
        ip = self._client_ip()
        if too_many_fails(ip):
            self._json(429, {"error": "demasiados_intentos"})
            return
        payload = self._read_json()
        current = payload.get("currentPassword") if isinstance(payload, dict) else None
        if not admin_password_ok(current):
            record_fail(ip)
            self._json(401, {"error": "clave_actual_incorrecta"})
            return
        deleted = len(STORE.ballots())
        STORE.reset_votes()
        clear_fails(ip)
        self._json(200, {"ok": True, "deleted": deleted})

    def _handle_close_time(self):
        if not valid_session(self._admin_session()):
            self._json(401, {"error": "no_autorizado"})
            return
        payload = self._read_json()
        if not isinstance(payload, dict) or "closesAt" not in payload:
            self._json(400, {"error": "valor_invalido"})
            return
        value = payload["closesAt"]
        if value is None:
            STORE.set_closes_at(None)
            self._json(200, {"ok": True, "closesAt": iso_utc(effective_close_dt())})
            return
        parsed = parse_dt(value)
        if parsed is None:
            self._json(400, {"error": "valor_invalido"})
            return
        STORE.set_closes_at(iso_utc(parsed))
        self._json(200, {"ok": True, "closesAt": iso_utc(effective_close_dt())})

    def log_message(self, fmt, *args):  # log compacto, sin datos sensibles
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)


# --------------------------------------------------------------------------
# Arranque
# --------------------------------------------------------------------------
STORE = None


def main():
    global STORE, ADMIN_PASSWORD

    STORE = make_store()

    if not ADMIN_PASSWORD and STORE.get_admin_hash():
        print(
            "Clave de administracion guardada en el almacenamiento: "
            "ADMIN_PASSWORD de entorno ignorada.",
            flush=True,
        )
    elif not ADMIN_PASSWORD:
        ADMIN_PASSWORD = secrets.token_urlsafe(9)
        print("=" * 64)
        print("ADMIN_PASSWORD no estaba definida.")
        print("Contrasena temporal de administracion: %s" % ADMIN_PASSWORD)
        print("Definila en la variable de entorno ADMIN_PASSWORD para fijarla.")
        print("=" * 64)

    print(
        "Concha de Vidrio - Etapa Finalistas 2026 | puerto %s | almacenamiento: %s"
        % (PORT, "Postgres" if DATABASE_URL else "archivo JSON"),
        flush=True,
    )
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
