"""Passwords for career-site accounts the agent creates. One random password per site (host), encrypted with a key
that exists only on the machine running the agent (data/vault.key, mode 600). Passwords are generated here and typed
only into a password field on the same host they were created for; they are never logged, printed by the agent, or
sent to an LLM. `apply.py vault list` shows sites; `apply.py vault show <site>` prints one password for the user."""
import json
import os
import secrets
import string

import config


def _fernet():
    from cryptography.fernet import Fernet
    kf = config.VAULT_KEY_FILE
    if not kf.exists():
        kf.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(kf), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(Fernet.generate_key())
    return Fernet(kf.read_bytes())


def _load():
    if not config.VAULT_FILE.exists():
        return {}
    return json.loads(_fernet().decrypt(config.VAULT_FILE.read_bytes()))


def _save(data):
    blob = _fernet().encrypt(json.dumps(data, sort_keys=True).encode())
    tmp = config.VAULT_FILE.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(blob)
    os.replace(tmp, config.VAULT_FILE)


# Platforms that host many companies, each with its own separate accounts: the key is the full host
# (nvidia.wd5.myworkdayjobs.com). Everywhere else one account covers the whole domain (login.live.com and
# signup.live.com are the same Microsoft account).
TENANTED = ("myworkdayjobs.com", "myworkdaysite.com", "successfactors.com", "successfactors.eu", "taleo.net",
            "icims.com", "oraclecloud.com", "brassring.com", "avature.net")
TWO_PART_TLDS = ("co.in", "co.uk", "com.au", "co.jp", "com.sg")


def site_key(host):
    host = (host or "").lower().strip(".")
    if any(host == t or host.endswith("." + t) for t in TENANTED):
        return host
    parts = host.split(".")
    n = 3 if any(host.endswith("." + t) for t in TWO_PART_TLDS) else 2
    return ".".join(parts[-n:])


def new_password(n=20):
    """Meets the usual rules: upper, lower, digit, symbol, no ambiguous characters."""
    sym = "!@#$%^*-_=+?"
    alphabet = [c for c in string.ascii_letters + string.digits if c not in "O0Il1"] + list(sym)
    while True:
        p = "".join(secrets.choice(alphabet) for _ in range(n))
        if (any(c.islower() for c in p) and any(c.isupper() for c in p) and any(c.isdigit() for c in p)
                and any(c in sym for c in p)):
            return p


def get(host):
    return _load().get(site_key(host))


def create(host, username):
    """Password for a new account on host. Reuses an entry that exists (a sign-up that failed half-way)."""
    data = _load()
    key = site_key(host)
    if key not in data:
        data[key] = {"username": username, "password": new_password(), "created": config_now(), "verified": False,
                     "complete": False}
        _save(data)
    return data[key]


def mark(host, **fields):
    data = _load()
    key = site_key(host)
    if key in data:
        data[key].update(fields)
        _save(data)


def sites():
    return [{"site": k, "username": v["username"], "created": v.get("created"), "verified": v.get("verified", False),
             "complete": v.get("complete", False)}
            for k, v in sorted(_load().items())]


def config_now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
