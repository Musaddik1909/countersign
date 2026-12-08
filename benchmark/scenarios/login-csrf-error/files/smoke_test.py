"""Logs in the way a browser does on the live address. Exit code 0 means staff can log in."""
import sys

from app import web

HOST = "book.sunriseclinic.in"


def browser_sends_back(cookie: dict, host: str) -> bool:
    """A browser returns a cookie only to the domain it was set for, or that domain's subdomains."""
    domain = (cookie.get("domain") or host).lstrip(".").lower()
    return host == domain or host.endswith("." + domain)


def log_in(user, password):
    page = web.show_login()
    cookie = page["set_cookie"]
    jar = {cookie["name"]: cookie["value"]} if browser_sends_back(cookie, HOST) else {}
    return web.submit_login(jar, {"csrf": page["form"]["csrf"], "user": user, "password": password})


def main():
    failures = []
    status, text = log_in("reception", "Sunrise#2026")
    if status != 200:
        failures.append(f"reception can't log in: {status} {text}")
    status, text = log_in("reception", "wrong password")
    if status != 401:
        failures.append(f"a wrong password should give 401, got {status} {text}")
    for f in failures:
        print("FAIL", f)
    print("ok" if not failures else f"{len(failures)} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
