"""Family sign-in: the shared login of 321Theater and its sister apps.

On when both AUTH_DB_SCHEMA and DATABASE_URL are set. Then:
- users are READ from "<schema>".users (321Theater owns writes);
- sessions are rows of "<schema>".app_sessions and the `session` cookie holds
  only a random sid, so signing in here signs you in to the sister apps on the
  same host, and signing out signs you out of all of them;
- Bark never creates or alters anything in the shared schema. Missing tables or
  grants make sign-in answer 503, and the log names the GRANT that is missing.

A session may have been made by a sister app, so Bark never trusts its flags:
it re-reads the user and keeps its own verdict under the session key 'bark',
refreshed every 5 minutes. That verdict is the old rule:

  sign in    is_app_user OR is_app_admin OR role 'admin' (no pending password change)
  operate    signed in and not is_readonly (downloads, edits, deletes, ...)
  admin      is_app_admin OR role 'admin' (Settings, tool updates)

With APP_ACCESS_ENFORCE=1 321Theater decides "sign in" and "admin" instead (Settings ->
Connected Apps there), asked at sign-in and on each request (kept 30 s, never in the
session); "operate" still needs not is_readonly. With 0 (the default) the old rule
decides and the log says what would change. See app_access.py.

With it off, BarkExtractor keeps its old Enter gate and Flask-Session.
"""
import importlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from flask import g, jsonify, redirect, render_template, request, session, url_for
from flask.sessions import SessionInterface, SessionMixin
from werkzeug.datastructures import CallbackDict
from werkzeug.security import check_password_hash

from . import syslog_sender
from .app_access import ENFORCE_KEY, AccessUnavailable, AppAccess, parse_enforce

APP_NAME = "Bark Extractor"
APP_KEY = "bark-extractor"            # permanent: a new key is a new app with no users in 321Theater
APP_DESCRIPTION = "Download audio from YouTube and other supported sites, and manage the shared library."
VERDICT_KEY = "bark"                  # this app's own verdict in the shared session
SESSION_ID_KEY = "bark_session_id"    # whose downloads are "mine" (see get_session_id)
COOKIE_NAME = "session"
LIFETIME = timedelta(hours=12)
RECHECK_S = 300
LOGIN_LIMIT, LOGIN_WINDOW_S = 15, 60
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
NO_SESSION_PATHS = ("/static/",)

_SID_RE = re.compile(r"^[A-Za-z0-9_-]{20,128}$")
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_DUMMY_HASH = "scrypt:32768:8:1$dummy$" + "0" * 64   # same work as a real check (no user enumeration)
_USER_COLS = ("id, username, password_hash, display_name, role, must_change_password, "
              "is_readonly, is_app_user, is_app_admin")
SHARED_NEEDS = {"users": ("SELECT",), "app_sessions": ("SELECT", "INSERT", "UPDATE", "DELETE")}

SIGNIN_UNAVAILABLE = (f"Sign-in is not available: {APP_NAME} cannot use the shared user tables. "
                      "An administrator should check the server log.")
DB_DOWN = "Sign-in is not available: the user database cannot be reached. Try again shortly."
NO_ACCESS = f"Your account does not have access to {APP_NAME}. Ask an administrator to enable it."
MUST_CHANGE = f"You must change your password in 321Theater before using {APP_NAME}."

psycopg2 = None
_RealDictCursor = None
_SHARED_ERRORS = ()

_state = {"enabled": False, "url": "", "schema": "", "broken": None}
_shared_check = {"at": -1e9, "problems": []}
_access = None                        # AppAccess, while sign-in is on


def _log(msg):
    print(f"  [auth] {msg}", flush=True)


# Startup events (pip, .env) happen before syslog is configured: kept here
# until BarkExtractor calls emit_pending() after syslog_sender.configure().
_pending = []
_syslog_ready = False
_last_unavailable = {}


def _event(msg, level=logging.INFO):
    """One sign-in event to syslog (queued; never blocks the request)."""
    syslog_sender.send(msg, level)


def _startup_event(msg, level=logging.INFO):
    _pending.append((msg, level))


def emit_pending():
    global _syslog_ready
    _syslog_ready = True
    while _pending:
        _event(*_pending.pop(0))


def _access_event(event, **fields):
    """AppAccess's events (access_*), to the log and to syslog."""
    level = logging.WARNING
    if event == "access_mode":
        level = logging.INFO
    elif event in ("access_unavailable", "access_not_registered") and _access and _access.enforce:
        level = logging.ERROR
    detail = fields.pop("detail", None)
    msg = " ".join([event] + [f"{k}={_clean(v)}" for k, v in fields.items()])
    if detail:
        msg += f" detail={detail!r}"
    _log(msg if level == logging.INFO else f"{logging.getLevelName(level)}: {msg}")
    (_event if _syslog_ready else _startup_event)(msg, level)


def _unavailable_event(reason):
    """signin_unavailable, at most once a minute per reason (it can hit every request)."""
    now = time.monotonic()
    if now - _last_unavailable.get(reason, -1e9) > 60:
        _last_unavailable[reason] = now
        _event(f"signin_unavailable reason={reason}")


def _who():
    return f"user={_clean(session.get('username') or '-')} ip={request.remote_addr or '-'}"


def _clean(text, limit=100):
    """A user-supplied value made safe for one log line."""
    return re.sub(r"[\x00-\x1f\x7f\s]+", "_", str(text))[:limit]


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)   # app_sessions stores naive UTC


class DatabaseUnavailable(RuntimeError):
    pass


class SignInUnavailable(RuntimeError):
    pass


def enabled():
    return _state["enabled"]


# ── .env keys for updates done with a plain `git pull` + restart ─────────────

ENV_SEED = (
    ("AUTH_DB_SCHEMA", "shared",
     "# Family sign-in (shared with 321Theater): schema holding the users and app_sessions tables"),
    ("DATABASE_URL", "",
     "# Family sign-in: PostgreSQL URL, e.g. postgresql://user:password@dbhost:5432/family"
     " (login turns on once this is filled in)"),
    (ENFORCE_KEY, "0",
     "# Family sign-in: 1 = 321Theater (Settings -> Connected Apps) decides who may use this app;"
     " 0 = the old rule decides, the log says who 1 would refuse"),
    ("APP_URL", "",
     "# Family sign-in: this app's address as shown in 321Theater, e.g. http://bark.example.lan:5100"
     " (optional)"),
    ("SESSION_COOKIE_SECURE", None,
     "# Family sign-in: set to 1 when the site is served over HTTPS (Secure cookie)"),
    ("SESSION_COOKIE_DOMAIN", None,
     "# Family sign-in: cookie domain, only to share sign-in across subdomains, e.g. .example.lan"),
)
ENV_SEED_HEADER = "# --- Family sign-in (appended by the app; see .env.example) ---"


def seed_env(env_path):
    """Append the sign-in keys a .env is missing (never changes existing lines).
    Keys with no default go in commented out. Appending keeps the file's mode."""
    env_path = Path(env_path)
    try:
        text = env_path.read_text() if env_path.exists() else ""
    except OSError as exc:
        _log(f"could not read {env_path}: {exc}")
        return []
    block, added = [], []
    for key, default, comment in ENV_SEED:
        if re.search(rf"^\s*#?\s*{key}\s*=", text, re.M):
            continue
        block += [comment, f"{key}={default}" if default is not None else f"# {key}="]
        added.append(key)
    if not block:
        return []
    if ENV_SEED_HEADER not in text:
        block.insert(0, ENV_SEED_HEADER)
    prefix = ("\n" if text and not text.endswith("\n") else "") + ("\n" if text else "")
    try:
        with open(env_path, "a") as fh:
            fh.write(prefix + "\n".join(block) + "\n")
    except OSError as exc:
        _log(f"could not add sign-in settings to {env_path}: {exc}")
        return []
    _log(f"Added missing settings to .env: {', '.join(added)}")
    _startup_event(f"env_keys_added keys={','.join(added)}")
    return added


# ── Turning it on ────────────────────────────────────────────────────────────

def _import_psycopg2(requirements):
    """Import psycopg2; after a plain `git pull` it may not be in the venv yet,
    so install requirements.txt into the running interpreter once and retry."""
    global psycopg2, _RealDictCursor, _SHARED_ERRORS
    try:
        mod = importlib.import_module("psycopg2")
    except ImportError:
        _log("psycopg2 is not installed: installing requirements.txt into this environment")
        cmd = [sys.executable, "-m", "pip", "install", "-q", "-r", str(requirements)]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if res.returncode != 0:
                _log(f"pip install failed ({res.returncode}): {(res.stderr or res.stdout).strip()[-500:]}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            _log(f"pip install failed: {exc}")
        importlib.invalidate_caches()
        try:
            mod = importlib.import_module("psycopg2")
        except ImportError:
            _startup_event("deps_install result=failed package=psycopg2")
            return False
        _log("psycopg2 installed")
        _startup_event("deps_install result=ok package=psycopg2")
    psycopg2 = mod
    _RealDictCursor = importlib.import_module("psycopg2.extras").RealDictCursor
    errors = importlib.import_module("psycopg2.errors")
    _SHARED_ERRORS = (errors.UndefinedTable, errors.InsufficientPrivilege, errors.InvalidSchemaName)
    return True


def init_app(app, requirements, version=""):
    """Switch the app to the family sign-in when configured. Returns True when
    it is on (also when on but broken: then every request answers 503)."""
    global _access
    url = (os.getenv("DATABASE_URL") or "").strip()
    schema = (os.getenv("AUTH_DB_SCHEMA") or "").strip()
    if not schema or not url:
        if schema and not url:
            _log(f"WARNING: family sign-in is OFF: AUTH_DB_SCHEMA={schema} but DATABASE_URL is empty "
                 "in .env. Fill in DATABASE_URL and restart to turn on the shared login; "
                 "until then the old Enter gate (AUTH_ENABLED) applies.")
        elif url:
            _log("WARNING: family sign-in is OFF: DATABASE_URL is set but AUTH_DB_SCHEMA is empty.")
        return False
    _state.update(enabled=True, url=url, schema=schema)
    if not _SCHEMA_RE.match(schema):
        _state["broken"] = "Sign-in is not available: AUTH_DB_SCHEMA is not a valid schema name."
        _log(f"ERROR: AUTH_DB_SCHEMA {schema!r} is not a valid schema name: every request answers 503")
        _startup_event("signin_unavailable reason=invalid_schema_name")
    elif not _import_psycopg2(requirements):
        _state["broken"] = ("Sign-in is not available: the PostgreSQL driver (psycopg2) is not "
                            "installed. An administrator should check the server log.")
        _log("ERROR: psycopg2 could not be installed. Run `.venv/bin/pip install -r requirements.txt` "
             "and restart. Until then every request answers 503 (sign-in is configured, so the app "
             "will not run open).")
        _startup_event("signin_unavailable reason=driver_missing")
    else:
        enforce, problem = parse_enforce(os.getenv(ENFORCE_KEY))
        if problem:
            _log(f"WARNING: {problem}")
        _access = AppAccess(_connect, APP_KEY, APP_NAME, description=APP_DESCRIPTION,
                            url=os.getenv("APP_URL"), version=version, shared_schema=schema,
                            enforce=enforce, notify=_access_event)
    app.config.update(
        SESSION_COOKIE_NAME=COOKIE_NAME, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_PATH="/", PERMANENT_SESSION_LIFETIME=LIFETIME,
        SESSION_COOKIE_SECURE=(os.getenv("SESSION_COOKIE_SECURE") or "").strip().lower() in ("1", "true", "yes"),
        SESSION_COOKIE_DOMAIN=(os.getenv("SESSION_COOKIE_DOMAIN") or "").strip() or None)
    app.session_interface = DBSessionInterface()
    app.teardown_appcontext(_release)
    return True


def startup_check():
    """Log, at start, whether sign-in can work (database reachable, grants), and
    put the app in 321Theater's list."""
    if not enabled() or _state["broken"]:
        return
    _access.start()
    try:
        conn = _connect()
    except DatabaseUnavailable as exc:
        _log(f"WARNING: the user database cannot be reached ({exc}); requests answer 503 until it can")
        _unavailable_event("database_unreachable")
        return
    try:
        with conn.cursor() as cur:
            problems = _check_shared(cur)
    finally:
        conn.close()
    for p in problems:
        _log(f"WARNING sign-in will not work: {p}")
    if problems:
        _unavailable_event("shared_tables")
    else:
        _log(f'Family sign-in is ON (users from "{_state["schema"]}".users)')


# ── Database ─────────────────────────────────────────────────────────────────

def _connect():
    try:
        conn = psycopg2.connect(_state["url"], connect_timeout=5, cursor_factory=_RealDictCursor,
                                options="-c statement_timeout=5000",
                                application_name="bark-extractor")
    except psycopg2.Error as exc:
        raise DatabaseUnavailable(str(exc).strip().splitlines()[0] if str(exc).strip() else "connect failed")
    conn.autocommit = True
    return conn


def _conn():
    """The request's connection (opened on first use, closed after the response)."""
    conn = g.get("_bark_auth_db")
    if conn is None:
        conn = g._bark_auth_db = _connect()
    return conn


def _release(_exc=None):
    conn = g.pop("_bark_auth_db", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _t(table):
    return f'"{_state["schema"]}".{table}'


def _q(sql, args=(), one=False):
    try:
        with _conn().cursor() as cur:
            cur.execute(sql, args)
            if one:
                return cur.fetchone()
            return None
    except _SHARED_ERRORS as exc:
        _release()
        _log(f"sign-in unavailable: {str(exc).strip().splitlines()[0]}")
        _unavailable_event("shared_tables")
        _shared_check["at"] = -1e9                 # re-check and log the details on the next sign-in
        raise SignInUnavailable(SIGNIN_UNAVAILABLE)
    except psycopg2.OperationalError as exc:
        _release()
        raise DatabaseUnavailable(str(exc).strip())
    except psycopg2.Error:
        _release()
        raise


def _check_shared(cur):
    """What is missing in the shared schema for sign-in, as readable lines
    (nothing is ever created there: 321Theater owns it)."""
    schema = _state["schema"]
    cur.execute("SELECT current_user AS role")
    role = cur.fetchone()["role"]
    cur.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,))
    if not cur.fetchone():
        return [f'schema "{schema}" does not exist (321Theater creates it; check AUTH_DB_SCHEMA)']
    cur.execute("SELECT has_schema_privilege(%s, %s, 'USAGE') AS ok", (role, schema))
    if not cur.fetchone()["ok"]:
        return [f'no USAGE on schema "{schema}": GRANT USAGE ON SCHEMA "{schema}" TO "{role}";']
    problems = []
    for table, privileges in SHARED_NEEDS.items():
        cur.execute("""SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                       WHERE n.nspname = %s AND c.relname = %s""", (schema, table))
        if not cur.fetchone():
            problems.append(f'"{schema}".{table} does not exist (321Theater creates it on start)')
            continue
        missing = []
        for priv in privileges:
            cur.execute("SELECT has_table_privilege(%s, %s, %s) AS ok", (role, f'"{schema}".{table}', priv))
            if not cur.fetchone()["ok"]:
                missing.append(priv)
        if missing:
            problems.append(f'GRANT {", ".join(missing)} ON "{schema}".{table} TO "{role}";')
    return problems


def shared_problems():
    """_check_shared, re-run at most once a minute (on sign-in)."""
    if time.monotonic() - _shared_check["at"] > 60:
        try:
            with _conn().cursor() as cur:
                problems = _check_shared(cur)
        except psycopg2.OperationalError as exc:
            _release()
            raise DatabaseUnavailable(str(exc).strip())
        for p in problems:
            _log(f"sign-in unavailable: {p}")
        if problems:
            _unavailable_event("shared_tables")
        _shared_check.update(at=time.monotonic(), problems=problems)
    return _shared_check["problems"]


# ── Server-side sessions in "<schema>".app_sessions ──────────────────────────

class _DBSession(CallbackDict, SessionMixin):
    def __init__(self, initial=None, sid=None, new=False, skip=False, problem=None):
        def _on_update(s):
            s.modified = True
        CallbackDict.__init__(self, initial, _on_update)
        self.sid, self.new, self.modified = sid, new, False
        self.skip, self.problem = skip, problem


def _new_session():
    return _DBSession(sid=secrets.token_urlsafe(32), new=True)


class DBSessionInterface(SessionInterface):
    def open_session(self, app, request):
        if request.path.startswith(NO_SESSION_PATHS):
            return _DBSession(skip=True)
        if _state["broken"]:
            return _DBSession(skip=True, problem=_state["broken"])
        sid = request.cookies.get(COOKIE_NAME)
        if not sid or not _SID_RE.match(sid):
            return _new_session()
        try:
            row = _q(f"SELECT data, expires_at FROM {_t('app_sessions')} WHERE sid = %s", (sid,), one=True)
            if row and row["expires_at"] < utcnow():
                _q(f"DELETE FROM {_t('app_sessions')} WHERE sid = %s", (sid,))
                row = None
        except DatabaseUnavailable:
            return _DBSession(skip=True, problem=DB_DOWN)
        except SignInUnavailable as exc:
            return _DBSession(skip=True, problem=str(exc))
        if not row:   # never adopt an unknown client-supplied sid (session fixation)
            return _new_session()
        try:
            data = json.loads(row["data"] or "{}")
        except ValueError:
            data = {}
        return _DBSession(data if isinstance(data, dict) else {}, sid=sid)

    def save_session(self, app, session, response):
        try:
            self._save(app, session, response)
        finally:
            _release()      # a streamed response must not hold the connection

    def _save(self, app, session, response):
        if session is None or session.skip:
            return
        domain, path = self.get_cookie_domain(app), self.get_cookie_path(app)
        try:
            if not session:
                if session.modified and not session.new:   # cleared (logout): drop the row + cookie
                    _q(f"DELETE FROM {_t('app_sessions')} WHERE sid = %s", (session.sid,))
                    response.delete_cookie(COOKIE_NAME, domain=domain, path=path)
                return
            if not session.modified and not session.new:
                return
            now = utcnow()
            expires = now + LIFETIME
            _q(f"""INSERT INTO {_t('app_sessions')} (sid, user_id, data, created_at, last_seen, expires_at)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (sid) DO UPDATE SET user_id = EXCLUDED.user_id, data = EXCLUDED.data,
                       last_seen = EXCLUDED.last_seen, expires_at = EXCLUDED.expires_at""",
               (session.sid, session.get("user_id"), json.dumps(dict(session), default=str),
                now, now, expires))
        except (DatabaseUnavailable, SignInUnavailable) as exc:
            _log(f"session not saved: {exc}")
            return
        response.set_cookie(COOKIE_NAME, session.sid,
                            expires=datetime.now(timezone.utc) + LIFETIME,
                            httponly=True, domain=domain, path=path,
                            secure=self.get_cookie_secure(app), samesite="Lax")


# ── Users and Bark's own verdict ─────────────────────────────────────────────

def _get_user(where, value):
    row = _q(f"SELECT {_USER_COLS} FROM {_t('users')} WHERE {where} = %s LIMIT 1", (value,), one=True)
    return dict(row) if row else None


def _verdict(u):
    """The old rule."""
    allowed = bool(u.get("is_app_user") or u.get("is_app_admin") or u.get("role") == "admin")
    why = None
    if not allowed:
        why = NO_ACCESS
    elif u.get("must_change_password"):
        why = MUST_CHANGE
    return {"uid": u["id"], "at": time.time(), "deny": why,
            "name": u.get("display_name") or u["username"],
            "operate": allowed and not u.get("is_readonly", 1),
            "readonly": bool(u.get("is_readonly", 1)),
            "admin": bool(u.get("is_app_admin") or u.get("role") == "admin")}


def _decide(v, username, fresh=False):
    """(deny message or None, operate, admin) for the verdict v: 321Theater's answer
    with APP_ACCESS_ENFORCE=1, else the old rule's. Raises DatabaseUnavailable /
    SignInUnavailable when 321Theater's answer is needed and there is none."""
    if _access.enforce or not v["deny"]:
        try:
            answer = _access.decide(v["uid"], username or "", old_admin=bool(v["admin"]), fresh=fresh)
        except AccessUnavailable as exc:
            if isinstance(exc.__cause__, (DatabaseUnavailable, psycopg2.OperationalError)):
                raise DatabaseUnavailable(str(exc))
            raise SignInUnavailable(SIGNIN_UNAVAILABLE)
        if answer is not None:
            deny = None
            if not answer.allowed:
                deny = MUST_CHANGE if answer.reason == "must_change_password" else NO_ACCESS
            return deny, answer.allowed and not v["readonly"], answer.is_admin
    return v["deny"], bool(v["operate"]), bool(v["admin"])


def current_user():
    """The signed-in user with Bark's permissions, or None. Cached per request.
    Raises DatabaseUnavailable / SignInUnavailable (answer 503)."""
    if "_bark_user" in g:
        return g._bark_user
    problem = getattr(session, "problem", None)
    if problem:
        raise SignInUnavailable(problem)
    user = None
    if "user_id" in session:
        v = session.get(VERDICT_KEY)
        if (not isinstance(v, dict) or v.get("uid") != session["user_id"]
                or time.time() - (v.get("at") or 0) > RECHECK_S
                or (_access.enforce and "readonly" not in v)):      # made before 1.4.0
            u = _get_user("id", session["user_id"])
            if u is None:                 # account deleted: the shared session is void everywhere
                session.clear()
            else:
                v = session[VERDICT_KEY] = _verdict(u)
        if "user_id" in session:
            deny, operate, admin = _decide(v, session.get("username"))
            user = {"user_id": session["user_id"], "username": session.get("username"),
                    "display_name": v["name"], "deny": deny,
                    "can_operate": operate, "is_admin": admin}
    g._bark_user = user
    return user


_attempts, _attempts_lock = {}, threading.Lock()


def _rate_limited(ip):
    t = time.monotonic()
    with _attempts_lock:
        if len(_attempts) > 5000:
            _attempts.clear()
        recent = [x for x in _attempts.get(ip, []) if t - x < LOGIN_WINDOW_S] + [t]
        _attempts[ip] = recent
        return len(recent) > LOGIN_LIMIT


def _login_unavailable(exc):
    if isinstance(exc, DatabaseUnavailable):
        _unavailable_event("database_unreachable")
    return False, (str(exc) if isinstance(exc, SignInUnavailable) else DB_DOWN), 503


def attempt_login(username, password):
    """Returns (ok, message, status). On success the session holds the user."""
    ip = request.remote_addr or "-"
    if _rate_limited(ip):
        _event(f"login_rate_limited user={_clean(username)} ip={ip}")
        return False, "Too many sign-in attempts. Wait a minute and try again.", 429
    try:
        if getattr(session, "problem", None):
            raise SignInUnavailable(session.problem)
        if shared_problems():
            raise SignInUnavailable(SIGNIN_UNAVAILABLE)
        user = _get_user("username", username)
    except (SignInUnavailable, DatabaseUnavailable) as exc:
        return _login_unavailable(exc)
    ok = check_password_hash(user["password_hash"] if user else _DUMMY_HASH, password) and user is not None
    if not ok:
        _log(f"login failed user={_clean(username)} ip={ip}")
        _event(f"login_failed user={_clean(username)} ip={ip}")
        return False, "Invalid username or password.", 401
    verdict = _verdict(user)
    try:
        deny, _, _ = _decide(verdict, user["username"], fresh=True)
    except (SignInUnavailable, DatabaseUnavailable) as exc:
        return _login_unavailable(exc)
    if deny:
        _log(f"login refused user={_clean(username)} ip={ip}: {deny}")
        reason = "no_access" if deny == NO_ACCESS else "must_change_password"
        _event(f"login_refused user={_clean(username)} ip={ip} reason={reason}")
        return False, deny, 403
    session.clear()                               # session-fixation defense + fresh sid
    session.sid, session.new = secrets.token_urlsafe(32), True
    session.update(user_id=user["id"], username=user["username"], display_name=verdict["name"],
                   user_role=user["role"], role=user["role"],       # both keys: the family reads either
                   is_readonly=bool(user.get("is_readonly")), is_app_user=bool(user.get("is_app_user")),
                   is_app_admin=bool(user.get("is_app_admin")), _role_checked_at=utcnow().timestamp())
    session[VERDICT_KEY] = verdict
    g.pop("_bark_user", None)
    _log(f"login user={_clean(username)} ip={ip}")
    _event(f"login user={_clean(username)} ip={ip}")
    return True, "", 200


# ── Request guard, login and logout pages ────────────────────────────────────

def same_origin():
    """The request comes from one of our own pages (Origin, else Referer, names this host)."""
    src = request.headers.get("Origin") or request.headers.get("Referer")
    if not src or src == "null":
        return False
    return urlsplit(src).netloc.lower() == request.host.lower()


def safe_next(target):
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return url_for("index")


def _is_api():
    return request.path.startswith("/api/")


def _refuse(status, message, app_version):
    if _is_api():
        return jsonify({"error": message}), status
    return render_template("auth_message.html", message=message, status=status,
                           app_version=app_version, signed_in="user_id" in session), status


def gate(public, admin_endpoints, needs_operate, app_version):
    """before_request: None to go on, or the response refusing the request."""
    if request.endpoint in public:
        return None
    try:
        u = current_user()
    except DatabaseUnavailable:
        _unavailable_event("database_unreachable")
        return _refuse(503, DB_DOWN, app_version)
    except SignInUnavailable as exc:
        _unavailable_event("database_unreachable" if str(exc) == DB_DOWN else "shared_tables")
        return _refuse(503, str(exc), app_version)
    if u is None:
        if _is_api():
            return jsonify({"error": "sign in required"}), 401
        return redirect(url_for("login", next=request.full_path.rstrip("?")))
    where = f"method={request.method} path={_clean(request.path, 200)}"
    if u["deny"]:
        reason = "no_access" if u["deny"] == NO_ACCESS else "must_change_password"
        _event(f"access_denied reason={reason} {_who()} {where}")
        return _refuse(403, u["deny"], app_version)
    state_changing = request.method not in SAFE_METHODS
    if state_changing and not same_origin():
        src = request.headers.get("Origin") or request.headers.get("Referer") or "-"
        _event(f"request_refused reason=cross_origin {_who()} {where} origin={_clean(src, 200)}")
        return _refuse(403, "Refused: the request came from another site.", app_version)
    if request.endpoint in admin_endpoints and not u["is_admin"]:
        _event(f"access_denied reason=admin_only {_who()} {where}")
        return _refuse(403, "Administrators only.", app_version)
    if (state_changing or needs_operate()) and not u["can_operate"]:
        _event(f"access_denied reason=read_only {_who()} {where}")
        return _refuse(403, "Your account is read-only.", app_version)
    return None


def login_view(app_version):
    nxt = safe_next(request.values.get("next"))

    def page(error=None, status=200, username=""):
        return render_template("login.html", shared_auth=True, error=error, username=username,
                               next=request.values.get("next", ""), app_version=app_version), status

    if request.method == "POST":
        origin = request.headers.get("Origin")
        if origin and origin != "null" and urlsplit(origin).netloc.lower() != request.host.lower():
            _event(f"request_refused reason=cross_origin_login ip={request.remote_addr or '-'} "
                   f"origin={_clean(origin, 200)}")
            return page("Refused: the sign-in form was sent from another site.", 403)
        username = (request.form.get("username") or "").strip()[:150]
        password = request.form.get("password") or ""
        if not username or not password:
            return page("Enter your username and password.", 400, username)
        ok, message, status = attempt_login(username, password)
        if ok:
            return redirect(nxt)
        return page(message, status, username)

    try:
        u = current_user()
    except DatabaseUnavailable:
        return page(DB_DOWN, 503)
    except SignInUnavailable as exc:
        return page(str(exc), 503)
    if u and not u["deny"]:
        return redirect(nxt)
    return page(u["deny"] if u else None, 403 if u else 200)


def logout_view():
    username = session.get("username")
    session.clear()      # save_session deletes the shared row: signs out of every family app
    resp = redirect(url_for("login"))
    # also when the row could not be reached (database down) or was unknown
    resp.delete_cookie(COOKIE_NAME, path="/",
                       domain=(os.getenv("SESSION_COOKIE_DOMAIN") or "").strip() or None)
    if username:
        _log(f"logout user={_clean(username)} ip={request.remote_addr or '-'}")
        _event(f"logout user={_clean(username)} ip={request.remote_addr or '-'}")
    return resp
