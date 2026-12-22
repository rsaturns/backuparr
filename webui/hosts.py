"""Which addresses Backuparr answers on for the requests that need no login.

Every request names the address the browser used, in its Host header. An IP
address, a name without a dot (backuparr, tower) and a name under a suffix
that public DNS doesn't have (.lan, .local) are always known. Any other name,
such as your reverse proxy's domain, is known once it's listed in
BACKUPARR_ALLOWED_HOSTS.

A proxy may put its own upstream name in Host and the browser's in
X-Forwarded-Host, and forwarded.py may replace one with the other. So every
name a request came with must be known, whatever the proxy settings are.

webui/auth.py says which requests are checked."""
import ipaddress
import logging
import os
import re

log = logging.getLogger("backuparr.webui")

# The Host header as it arrived, left here by webui/forwarded.py before it
# applies X-Forwarded-Host.
ORIGINAL_HOST = "backuparr.original_host"

# Reserved for private networks, or never handed out in public DNS.
_LOCAL_SUFFIXES = (".localhost", ".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain")
_NAME = re.compile(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*")
_WITH_PORT = re.compile(r"(\[[0-9a-f:.]+\]|[^:\[\]]+)(:[0-9]*)?")

REFUSED = ("Backuparr doesn't know this address: open it by its IP address, "
           "or add this name to BACKUPARR_ALLOWED_HOSTS")

_allowed = frozenset()
_logged = set()
_MAX_LOGGED = 50


def _hostname(value):
    """The name or IP address in a Host header, without its port, or None
    when it isn't one."""
    match = _WITH_PORT.fullmatch(value.strip().lower())
    if not match:
        return None
    name = match[1]
    if name.startswith("["):
        return name[1:-1]
    name = name.removesuffix(".")
    return name if _NAME.fullmatch(name) else None


def _is_ip(name):
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def load():
    """Reads BACKUPARR_ALLOWED_HOSTS: names separated by commas or spaces. A
    whole address (https://backuparr.example.com/) counts as its name. Called
    once at startup (webui/app.py create_app)."""
    global _allowed
    names = set()
    for entry in re.split(r"[\s,]+", os.environ.get("BACKUPARR_ALLOWED_HOSTS", "")):
        if not entry:
            continue
        name = _hostname(re.sub(r"^[a-zA-Z]+://", "", entry).split("/", 1)[0])
        if name:
            names.add(name)
        else:
            log.warning("BACKUPARR_ALLOWED_HOSTS: %r isn't a name, so it's ignored "
                        "(list each name in full: wildcards don't work)", entry)
    own = _hostname(os.environ.get("WEBUI_HOST", ""))  # healthcheck.py asks for this one
    if own:
        names.add(own)
    _allowed = frozenset(names)


def _known_name(value):
    name = _hostname(value)
    if name is None:
        return False
    return _is_ip(name) or "." not in name or name.endswith(_LOCAL_SUFFIXES) or name in _allowed


def known(environ):
    """Whether every address this request came with is a known one. A name
    that isn't is logged, once."""
    values = [environ.get(ORIGINAL_HOST, environ.get("HTTP_HOST", ""))]
    if environ.get("HTTP_X_FORWARDED_HOST"):
        values += environ["HTTP_X_FORWARDED_HOST"].split(",")
    unknown = [value.strip()[:255] for value in values if not _known_name(value)]
    for value in unknown:
        if value not in _logged and len(_logged) < _MAX_LOGGED:
            _logged.add(value)
            log.warning("refused a request for the address %r: if it's yours, add it to BACKUPARR_ALLOWED_HOSTS", value)
    return not unknown
