"""The login page and form, reduced to what a request and a response carry."""
import secrets

from app import config
from app.security import csrf_ok, new_token

SESSIONS = {}
STAFF = {"reception": "Sunrise#2026", "dr.mehta": "Tooth-Fairy-91"}


def show_login():
    """GET /login: starts a session, puts a CSRF token in the form and sets the session cookie."""
    session_id = secrets.token_hex(12)
    token = new_token()
    SESSIONS[session_id] = {"csrf": token}
    cookie = {"name": config.SESSION_COOKIE_NAME, "value": session_id, "domain": config.SESSION_COOKIE_DOMAIN,
              "secure": config.SESSION_COOKIE_SECURE, "httponly": True}
    return {"form": {"csrf": token}, "set_cookie": cookie}


def submit_login(cookies: dict, form: dict):
    """POST /login: cookies are what the browser sent back, form is what the person typed."""
    session = SESSIONS.get(cookies.get(config.SESSION_COOKIE_NAME), {})
    if not csrf_ok(session.get("csrf"), form.get("csrf")):
        return 403, "CSRF token mismatch"
    if STAFF.get(form.get("user")) != form.get("password"):
        return 401, "Wrong user name or password"
    session["user"] = form["user"]
    return 200, "Welcome, " + form["user"]
