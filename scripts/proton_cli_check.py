#!/usr/bin/env python3
"""Runs Proton's CLI itself in the image (scripts/smoke_test.sh), with no
Proton account and no internet: a server here answers it. Checks what only the
real CLI can show, so a newer one that works differently fails CI (#299):

- it keeps its session through Backuparr's `pass` (destinations/proton_pass.py),
  and each of the three calls is made the way that expects: show to load it,
  insert to keep a refreshed one, rm when Proton refuses to refresh it;
- its shell's prompt and answers are what proton_cli.Shell reads;
- its requests name Backuparr, in a form Proton takes;
- nothing it writes has the session in it in plain text.

    docker run --rm -i --network none --entrypoint python <image> - < scripts/proton_cli_check.py
"""
import json
import os
import re
import ssl
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

sys.path.insert(0, "/app")
CONFIG = tempfile.mkdtemp()
os.environ["BACKUPARR_CONFIG"] = f"{CONFIG}/config.json"
os.environ["BACKUPARR_SECRETS_KEY_PATH"] = f"{CONFIG}/secrets.key"

from core import secrets_crypto  # noqa: E402
from destinations import proton_cli  # noqa: E402

SECRETS = ["key-password-0001", "access-token-0001", "refresh-token-0001", "access-token-0002", "refresh-token-0002"]
seen = {"versions": set(), "refreshes": []}
refuse = False


class Proton(BaseHTTPRequestHandler):
    """Refuses the first access token, so the CLI refreshes its session. The
    new one gets an ordinary error; with refuse, there's no new one."""

    def answer(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        seen["versions"].add(self.headers.get("x-pm-appversion"))
        if self.headers.get("Authorization") == f"Bearer {SECRETS[3]}" and not refuse:
            status, data = 422, {"Code": 2000, "Error": "Nothing to see here"}
        else:
            status, data = 401, {"Code": 401, "Error": "Invalid access token"}
        if self.path.startswith("/auth/v4/refresh"):
            seen["refreshes"].append(json.loads(body)["RefreshToken"])
            status, data = (400, {"Code": 10013, "Error": "Invalid refresh token"}) if refuse else (
                200, {"Code": 1000, "UID": "uid", "AccessToken": SECRETS[3], "RefreshToken": SECRETS[4]})
        data = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = answer

    def log_message(self, *args):
        pass


def session():
    with open(proton_cli.session_path(), encoding="utf-8") as f:
        return json.loads(secrets_crypto.decrypt(f.read()))


def ask():
    """One command; the error it ends in."""
    try:
        with proton_cli.session() as shell:
            shell.run("filesystem", "list", "/my-files", timeout=60)
    except proton_cli.ProtonDriveError as exc:
        return exc.detail
    return None


def check(what, ok, found=""):
    print(f"{'ok  ' if ok else 'FAIL'} {what}" + ("" if ok else f": {found}"))
    if not ok:
        sys.exit(1)


def plain_text():
    """The files the CLI keeps with any part of the session in them."""
    found = []
    for folder, _dirs, files in os.walk(proton_cli.folder()):
        for name in files:
            with open(os.path.join(folder, name), "rb") as f:
                data = f.read()
            found += [name for secret in SECRETS if secret.encode() in data]
    return found


secrets_crypto.current_key()  # the check's own
# The CLI only speaks HTTPS, and only trusts a certificate that's a CA's.
key = ec.generate_private_key(ec.SECP256R1())
name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "check")])
now = datetime.now(timezone.utc)
certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
               .serial_number(1).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
               .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
               .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
               .sign(key, hashes.SHA256()))
pem = serialization.Encoding.PEM
with open(f"{CONFIG}/cert.pem", "wb") as f:
    f.write(certificate.public_bytes(pem))
with open(f"{CONFIG}/key.pem", "wb") as f:
    f.write(key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.minimum_version = ssl.TLSVersion.TLSv1_2
context.load_cert_chain(f"{CONFIG}/cert.pem", f"{CONFIG}/key.pem")
server = ThreadingHTTPServer(("127.0.0.1", 0), Proton)
server.handle_error = lambda request, client: None  # a connection the CLI closed
server.socket = context.wrap_socket(server.socket, server_side=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
real_env = proton_cli._env
proton_cli._env = lambda: {**real_env(), "PROTON_DRIVE_BASE_URL": f"localhost:{server.server_port}",
                           "NODE_EXTRA_CA_CERTS": f"{CONFIG}/cert.pem"}

os.makedirs(proton_cli.folder(), mode=0o700)
with proton_cli.locked(1):
    shell = proton_cli.Shell()
    try:
        shell.run("filesystem", "list", "/my-files")
        said = None
    except proton_cli.ProtonDriveError as exc:
        said = exc.detail
    shell.close()
check("with no session it asks for a sign-in", said == proton_cli.SESSION_ENDED, said)

with open(proton_cli.session_path(), "w", encoding="utf-8") as f:
    f.write(secrets_crypto.encrypt(json.dumps({
        "userKeyPassword": SECRETS[0], "telemetryEnabled": True,
        "session": {"uid": "uid", "accessToken": SECRETS[1], "refreshToken": SECRETS[2]}})))
with open(os.path.join(proton_cli.folder(), "events.lock"), "w", encoding="utf-8"):
    pass  # as a power failure can leave it, which stops the CLI
said = ask()
check("it loads the session", SECRETS[2] in seen["refreshes"], said)
check("its shell gives an error Proton answers with", "Nothing to see here" in (said or ""), said)
kept = session()
check("it keeps a refreshed session", kept["session"]["refreshToken"] == SECRETS[4], "the old one is still there")
check("it keeps the key password", kept["userKeyPassword"] == SECRETS[0])
refuse = True
said = ask()
check("it deletes a session that's refused", not os.path.exists(proton_cli.session_path()), said)
check("which Backuparr takes for ended", said == proton_cli.SESSION_ENDED, said)
form = r"external-drive-backuparr@\d+\.\d+\.\d+-(stable|beta)"
check("its requests name Backuparr", seen["versions"] and all(re.fullmatch(form, v or "") for v in seen["versions"]),
      sorted(map(str, seen["versions"])))
check("nothing of the session is in plain text", not plain_text(), plain_text())
print("versions:", *sorted(seen["versions"]))
