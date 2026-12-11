import datetime
import glob
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from functools import wraps
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, redirect, request, send_from_directory, session

app = Flask(__name__, static_folder="static")

ADMIN_CONF       = "/etc/smb2s3/admin.conf"
SMB_CONF         = "/etc/samba/smb.conf"
RCLONE_BIN       = "/usr/bin/rclone"
RCLONE_CONF_PFX  = "/etc/rclone-"   # {name}.conf
MOUNT_PREFIX     = "/mnt/r2-"
VERSION_FILE     = "/etc/smb2s3/version"
# Updates come from the latest GitHub release, never from main.
LATEST_RELEASE_URL = "https://api.github.com/repos/jonaskul/smb2s3/releases/latest"
CHANGELOG_URL      = "https://raw.githubusercontent.com/jonaskul/smb2s3/{tag}/web/changelog.md"
CACHE_PREFIX     = "/var/cache/rclone/"

NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")


# ─── Config ───────────────────────────────────────────────────────────────────

# The dev server handles requests in threads. Every read-modify-write of a
# config file (admin.conf, smb.conf, rclone and unit files) happens under this
# lock, so two requests cannot interleave and lose each other's change.
_conf_lock = threading.RLock()


def _locked(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        with _conf_lock:
            return f(*args, **kwargs)
    return wrapper


def _atomic_write(path: str, content: str, mode: int = 0o644):
    """Replace path with content so that readers see the old or the new file,
    never a half-written one, even if the process dies mid-write."""
    d = os.path.dirname(path) or "."
    # A dot-prefixed name in the same directory: os.replace needs the same
    # filesystem, and the leading dot keeps systemd, globs and Samba off it.
    fd, tmp = tempfile.mkstemp(dir=d, prefix=f".{os.path.basename(path)}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _read_conf() -> dict:
    cfg = {}
    try:
        with open(ADMIN_CONF) as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k:
                    cfg[k] = v
    except FileNotFoundError:
        pass
    return cfg


def _write_conf(cfg: dict):
    for k, v in cfg.items():
        if "\n" in f"{k}{v}" or "=" in k:
            raise ValueError(f"Invalid config entry: {k!r}")
    _atomic_write(ADMIN_CONF, "".join(f"{k}={v}\n" for k, v in cfg.items()), 0o600)


def _load_conf():
    cfg = _read_conf()
    if "session_secret" not in cfg:
        with _conf_lock:
            cfg = _read_conf()
            if "session_secret" not in cfg:
                cfg["session_secret"] = secrets.token_hex(32)
                _write_conf(cfg)
    return cfg


def _save_conf_keys(updates: dict):
    with _conf_lock:
        cfg = _load_conf()
        cfg.update(updates)
        _write_conf(cfg)


_cfg = _load_conf()
app.secret_key = _cfg["session_secret"]
app.config["SESSION_COOKIE_SAMESITE"] = "Strict"
app.config["SESSION_COOKIE_HTTPONLY"] = True


# ─── rclone mount services ────────────────────────────────────────────────────

def _service_name(name: str) -> str:
    return f"smb2s3-mount-{name}.service"


def _write_mount_service(name: str):
    cfg          = _load_conf()
    cache_gb     = int(cfg.get("vfs_cache_gb",  "70"))
    transfers    = int(cfg.get("transfers",      "2"))
    buffer_mb    = int(cfg.get("buffer_mb",      "64"))
    write_back_s = int(cfg.get("write_back_s",   "5"))
    checkers     = int(cfg.get("checkers",       "2"))
    conf  = f"{RCLONE_CONF_PFX}{name}.conf"
    mount = f"{MOUNT_PREFIX}{name}"
    cache = f"{CACHE_PREFIX}{name}"
    content = (
        f"[Unit]\n"
        f"Description=rclone R2 mount — {name}\n"
        f"After=network-online.target\n"
        f"Wants=network-online.target\n"
        f"\n"
        f"[Service]\n"
        f"Type=simple\n"
        f"ExecStart={RCLONE_BIN} mount {name}:{name} {mount}"
        f" --config {conf}"
        f" --vfs-cache-mode writes"
        f" --cache-dir {cache}"
        f" --vfs-cache-max-size {cache_gb}G"
        f" --vfs-write-back {write_back_s}s"
        f" --buffer-size {buffer_mb}M"
        f" --transfers {transfers}"
        f" --checkers {checkers}"
        f" --dir-cache-time 5m"
        f" --poll-interval 30s"
        f" --allow-other"
        f" --umask 022"
        f" --log-level INFO\n"
        f"ExecStop=fusermount3 -uz {mount}\n"
        f"Restart=on-failure\n"
        f"RestartSec=30\n"
        f"\n"
        f"[Install]\n"
        f"WantedBy=multi-user.target\n"
    )
    _atomic_write(f"/etc/systemd/system/{_service_name(name)}", content, 0o644)


def _ensure_rclone_services():
    sections = _parse_smb_conf()
    written = False
    for name in sections:
        try:
            _write_mount_service(name)
            written = True
        except Exception:
            pass
    if written:
        subprocess.run(["systemctl", "daemon-reload"], check=False)
    for name in sections:
        svc = _service_name(name)
        subprocess.run(["systemctl", "enable", "--now", svc], check=False)

# ─── Watchdog ─────────────────────────────────────────────────────────────────

WATCHDOG_SCRIPT  = "/usr/local/bin/smb2s3-watchdog"
WATCHDOG_SERVICE = "/etc/systemd/system/smb2s3-watchdog.service"
WATCHDOG_TIMER   = "/etc/systemd/system/smb2s3-watchdog.timer"


def _ensure_watchdog():
    script = """\
#!/usr/bin/env bash
set -euo pipefail
for svc_path in /etc/systemd/system/smb2s3-mount-*.service; do
    [[ -f "$svc_path" ]] || continue
    svc="${svc_path##*/}"
    name="${svc#smb2s3-mount-}"; name="${name%.service}"
    mp="/mnt/r2-${name}"
    grep -q " ${mp} " /proc/mounts && continue
    logger -t smb2s3-watchdog "unmounted: ${mp} — restarting service"
    if systemctl restart "${svc}" 2>/dev/null; then
        sleep 10
        if grep -q " ${mp} " /proc/mounts; then
            logger -t smb2s3-watchdog "remounted: ${mp}"
        else
            logger -t smb2s3-watchdog "remount failed: ${mp}"
        fi
    else
        logger -t smb2s3-watchdog "remount failed: ${mp}"
    fi
done
"""
    service = """\
[Unit]
Description=smb2s3 mount watchdog
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/smb2s3-watchdog
"""
    timer = """\
[Unit]
Description=smb2s3 mount watchdog timer

[Timer]
OnBootSec=60
OnUnitActiveSec=60

[Install]
WantedBy=timers.target
"""
    try:
        changed = False
        for path, content, mode in [
            (WATCHDOG_SCRIPT,  script,  0o755),
            (WATCHDOG_SERVICE, service, 0o644),
            (WATCHDOG_TIMER,   timer,   0o644),
        ]:
            existing = open(path).read() if os.path.exists(path) else ""
            if existing != content:
                _atomic_write(path, content, mode)
                changed = True
        if changed:
            subprocess.run(["systemctl", "daemon-reload"], check=False)
            subprocess.run(["systemctl", "enable", "--now", "smb2s3-watchdog.timer"], check=False)
    except Exception:
        pass

# ─── Auth ─────────────────────────────────────────────────────────────────────

def require_login(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if _load_conf().get("no_auth") == "true" or session.get("logged_in"):
            return f(*args, **kwargs)
        return jsonify({"error": "Unauthorized"}), 401
    return wrapper


# ─── Cross-site and DNS-rebinding guards ─────────────────────────────────────

def _host_name(netloc: str) -> str:
    """The host part of a Host header or URL netloc, lower-case, without port."""
    netloc = netloc.strip().lower()
    if netloc.startswith("["):                      # [IPv6]:port
        return netloc[1:].split("]", 1)[0]
    if netloc.count(":") == 1:
        return netloc.split(":", 1)[0]
    return netloc


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _allowed_hosts(cfg: dict) -> set:
    names = {"localhost"}
    for n in (socket.gethostname(), socket.getfqdn()):
        if n:
            names.update({n.lower(), f"{n.lower()}.local"})
    names.update(h.strip().lower() for h in cfg.get("allowed_hosts", "").split(",") if h.strip())
    return names


def _host_allowed(host: str, cfg: dict) -> bool:
    return _is_ip(host) or host in _allowed_hosts(cfg)


@app.before_request
def _guard_requests():
    # Refuse state-changing requests sent by another site's page. Browsers send
    # Origin (and Sec-Fetch-Site) on cross-site POSTs; tools like curl send
    # neither and are let through.
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            return jsonify(error="Cross-site request refused"), 403
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).netloc.lower() != request.host.lower():
            return jsonify(error="Cross-site request refused"), 403
    # Without login, a site that points its own hostname at this address (DNS
    # rebinding) would be same-origin with the UI. Only answer to IP addresses
    # and to names known to be this host.
    cfg = _load_conf()
    if cfg.get("no_auth") == "true" and not _host_allowed(_host_name(request.host), cfg):
        return Response(
            f"Host {request.host!r} is not allowed while login is disabled. Open the "
            "web UI by its IP address and add this name under Settings > Admin > "
            "Hostnames allowed without login.\n",
            status=403, mimetype="text/plain")
    return None


def _verify_password(password: str) -> bool:
    cfg = _load_conf()
    try:
        salt = bytes.fromhex(cfg["salt"])
        expected = cfg["hash"]
    except (KeyError, ValueError):
        return False
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 260000).hex()
    return secrets.compare_digest(h, expected)


@app.route("/login", methods=["POST"])
def login():
    # The login form also posts here directly when it is submitted before
    # app.js has run (method="post" in index.html). That path sends form
    # fields instead of JSON and gets a redirect back to the page.
    from_form = not request.is_json
    data = request.form if from_form else (request.get_json(silent=True) or {})
    cfg = _load_conf()
    ok = data.get("username") == cfg.get("username") and _verify_password(data.get("password", ""))
    if ok:
        session["logged_in"] = True
    if from_form:
        return redirect("/" if ok else "/?login=failed", code=303)
    if ok:
        return jsonify({"ok": True})
    return jsonify({"error": "Invalid credentials"}), 401


@app.route("/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


# ─── Static ───────────────────────────────────────────────────────────────────

@app.route("/")
@app.route("/index.html")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/favicon.svg")
def favicon():
    return send_from_directory(app.static_folder, "favicon.svg", mimetype="image/svg+xml")


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _validate_name(name: str):
    if not NAME_RE.match(name):
        return jsonify({"error": f"Invalid share name: {name!r}"}), 400
    return None


def _run(*cmd, input=None, check=True):
    result = subprocess.run(cmd, capture_output=True, text=True, input=input)
    if check and result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return result


def _parse_smb_text(text: str) -> dict:
    sections = {}
    current = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            if current.lower() != "global":
                sections[current] = {}
        elif current and current.lower() != "global" and "=" in line:
            k, _, v = line.partition("=")
            sections[current][k.strip().lower()] = v.strip()
    return sections


def _parse_smb_conf():
    try:
        with open(SMB_CONF) as f:
            return _parse_smb_text(f.read())
    except FileNotFoundError:
        return {}


def _is_mounted(name: str) -> bool:
    mount_path = f"{MOUNT_PREFIX}{name}"
    try:
        with open("/proc/mounts") as f:
            # Compare the mountpoint field exactly: a substring test would
            # report "backup" as mounted whenever "backup2" is.
            return any(line.split()[1] == mount_path
                       for line in f if len(line.split()) > 1)
    except FileNotFoundError:
        return False


def _r2_url(account_id: str, eu: bool) -> str:
    region = "eu." if eu else ""
    return f"https://{account_id}.{region}r2.cloudflarestorage.com"


def _write_rclone_conf(name: str, access_key_id: str, secret: str,
                       account_id: str = "", eu: bool = True, endpoint_url: str = ""):
    if endpoint_url:
        provider = "Other"
        endpoint = endpoint_url
    else:
        provider = "Cloudflare"
        endpoint = _r2_url(account_id, eu)
    content = (
        f"[{name}]\n"
        f"type = s3\n"
        f"provider = {provider}\n"
        f"access_key_id = {access_key_id}\n"
        f"secret_access_key = {secret}\n"
        f"endpoint = {endpoint}\n"
    )
    _atomic_write(f"{RCLONE_CONF_PFX}{name}.conf", content, 0o600)


def _parse_rclone_conf(name: str) -> dict:
    path = f"{RCLONE_CONF_PFX}{name}.conf"
    cfg = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("[") or line.startswith("#"):
                    continue
                k, _, v = line.partition("=")
                cfg[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    endpoint = cfg.get("endpoint", "")
    is_r2    = ".r2.cloudflarestorage.com" in endpoint
    eu, account_id = False, ""
    if is_r2:
        eu = ".eu.r2." in endpoint
        m  = re.search(r"https://([^.]+)\.", endpoint)
        account_id = m.group(1) if m else ""
    return {
        "is_r2":             is_r2,
        "account_id":        account_id,
        "eu_jurisdiction":   eu,
        "endpoint_url":      "" if is_r2 else endpoint,
        "access_key_id":     cfg.get("access_key_id", ""),
        "secret_access_key": cfg.get("secret_access_key", ""),
    }


def _smb_conf_has_share(name: str) -> bool:
    return f"[{name}]" in open(SMB_CONF).read() if os.path.exists(SMB_CONF) else False


def _smb_share_block(name: str, samba_user: str) -> str:
    mount = f"{MOUNT_PREFIX}{name}"
    return (
        f"\n[{name}]\n"
        f"   path = {mount}\n"
        f"   browseable = yes\n"
        f"   read only = no\n"
        f"   guest ok = no\n"
        f"   valid users = {samba_user}\n"
        f"   create mask = 0644\n"
        f"   directory mask = 0755\n"
        f"   force user = root\n"
    )


def _read_smb_conf() -> str:
    try:
        with open(SMB_CONF) as f:
            return f.read()
    except FileNotFoundError:
        return ""


@_locked
def _smb_conf_append_share(name: str, samba_user: str):
    _atomic_write(SMB_CONF, _read_smb_conf() + _smb_share_block(name, samba_user), 0o644)


@_locked
def _smb_conf_remove_share(name: str):
    with open(SMB_CONF) as f:
        lines = f.readlines()
    out, skip = [], False
    for line in lines:
        s = line.strip()
        if s == f"[{name}]":
            skip = True
            continue
        if skip and s.startswith("[") and s.endswith("]"):
            skip = False
        if not skip:
            out.append(line)
    _atomic_write(SMB_CONF, "".join(out), 0o644)


@_locked
def _smb_conf_update_user(name: str, new_user: str):
    with open(SMB_CONF) as f:
        lines = f.readlines()
    in_section, out = False, []
    for line in lines:
        s = line.strip()
        if s == f"[{name}]":
            in_section = True
        elif in_section and s.startswith("["):
            in_section = False
        if in_section and s.lower().startswith("valid users"):
            line = f"   valid users = {new_user}\n"
        out.append(line)
    _atomic_write(SMB_CONF, "".join(out), 0o644)


def _ensure_samba_user(username: str, password: str):
    r = _run("id", "-u", username, check=False)
    if r.returncode != 0:
        _run("useradd", "-M", "-s", "/sbin/nologin", username)
    _run("smbpasswd", "-a", "-s", username, input=f"{password}\n{password}\n")


def _unmount(name: str):
    mount = f"{MOUNT_PREFIX}{name}"
    r = _run("fusermount3", "-uz", mount, check=False)
    if r.returncode != 0:
        _run("umount", "-l", mount, check=False)


# ─── API: stats ───────────────────────────────────────────────────────────────

def _net_stats():
    try:
        with open("/proc/net/dev") as f:
            for line in f:
                if "eth0" in line:
                    fields = line.split(":")[1].split()
                    return {"rx_bytes": int(fields[0]), "tx_bytes": int(fields[8])}
    except Exception:
        pass
    return {"rx_bytes": 0, "tx_bytes": 0}


def _mem_stats():
    try:
        data = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, v = line.partition(":")
                data[k.strip()] = int(v.split()[0])
        total = data.get("MemTotal", 0)
        avail = data.get("MemAvailable", 0)
        used  = total - avail
        return {
            "total_mb": round(total / 1024),
            "used_mb":  round(used  / 1024),
            "pct":      round(used / total * 100) if total else 0,
        }
    except Exception:
        return {"total_mb": 0, "used_mb": 0, "pct": 0}


# `du` walks the whole cache tree. With tens of GB of cached backup data that
# is real disk work, and the dashboard polls every 3 s per open tab, so the
# result is reused for a while. Cache cleanup drops the entry explicitly.
_DU_TTL   = 30
_du_cache = {}   # name -> (timestamp, bytes)


def _cache_bytes(name: str) -> int:
    hit = _du_cache.get(name)
    if hit and time.monotonic() - hit[0] < _DU_TTL:
        return hit[1]
    size = 0
    try:
        r = _run("du", "-sb", f"{CACHE_PREFIX}{name}", check=False)
        if r.returncode == 0:
            size = int(r.stdout.split()[0])
    except Exception:
        pass
    _du_cache[name] = (time.monotonic(), size)
    return size


@app.route("/api/stats")
@require_login
def get_stats():
    sections = _parse_smb_conf()
    shares = []
    for name in sections:
        shares.append({
            "name":        name,
            "mounted":     _is_mounted(name),
            "cache_bytes": _cache_bytes(name),
        })

    load = 0.0
    try:
        with open("/proc/loadavg") as f:
            load = float(f.read().split()[0])
    except Exception:
        pass

    watchdog_log = []
    try:
        r = subprocess.run(
            ["journalctl", "-t", "smb2s3-watchdog", "-n", "20",
             "--no-pager", "--output=short-iso"],
            capture_output=True, text=True, timeout=5,
        )
        watchdog_log = [l for l in r.stdout.splitlines() if l and not l.startswith("--")]
    except Exception:
        pass

    return jsonify({
        "timestamp":    time.time(),
        "network":      _net_stats(),
        "memory":       _mem_stats(),
        "load_1":       load,
        "shares":       shares,
        "watchdog_log": watchdog_log,
    })


# ─── API: status (unauthenticated) ────────────────────────────────────────────

@app.route("/api/status")
def get_status():
    return jsonify(no_auth=_load_conf().get("no_auth") == "true")


# ─── API: version ─────────────────────────────────────────────────────────────

# GitHub allows 60 unauthenticated API calls an hour per address, and the page
# asks on every load, so the answer is kept for a while.
_release_cache = {"at": 0.0, "tag": None}
RELEASE_CACHE_S = 600


def _latest_release_tag():
    """The tag of the latest GitHub release, or None if it cannot be found."""
    now = time.time()
    if now - _release_cache["at"] < RELEASE_CACHE_S:
        return _release_cache["tag"]
    tag = None
    try:
        req = urllib.request.Request(LATEST_RELEASE_URL, headers={
            "Accept": "application/vnd.github+json", "User-Agent": "smb2s3"})
        with urllib.request.urlopen(req, timeout=4) as r:
            tag = json.load(r).get("tag_name") or None
    except Exception:
        pass
    # A failed lookup is tried again after a minute rather than ten.
    _release_cache.update(at=now if tag else now - RELEASE_CACHE_S + 60, tag=tag)
    return tag


@app.route("/api/version")
@require_login
def get_version():
    installed = "unknown"
    try:
        with open(VERSION_FILE) as f:
            installed = f.read().strip()
    except FileNotFoundError:
        pass

    tag    = _latest_release_tag()
    latest = tag[1:] if tag and tag.startswith("v") else tag

    return jsonify({
        "installed":        installed,
        "latest":           latest,
        "update_available": latest is not None and latest != installed,
    })


@app.route("/api/update", methods=["POST"])
@require_login
def run_update():
    try:
        pid = os.fork()
        if pid == 0:
            os.setsid()
            subprocess.run(["/usr/local/bin/smb2s3-update"], check=False)
            os._exit(0)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _changelog_since(text: str, version: str) -> str:
    result, capturing = [], True
    for line in text.splitlines(keepends=True):
        if line.startswith("## ") and line[3:].strip() == version:
            capturing = False
        if capturing:
            result.append(line)
    return "".join(result).strip()


@app.route("/api/changelog")
@require_login
def get_changelog():
    tag = _latest_release_tag()
    if not tag:
        return jsonify(error="Could not find the latest release"), 503
    try:
        with urllib.request.urlopen(CHANGELOG_URL.format(tag=tag), timeout=5) as r:
            full = r.read().decode()
    except Exception:
        return jsonify(error="Could not fetch changelog"), 503
    installed = "unknown"
    try:
        with open(VERSION_FILE) as f:
            installed = f.read().strip()
    except FileNotFoundError:
        pass
    return jsonify(since=_changelog_since(full, installed))


@app.route("/api/change-password", methods=["POST"])
@require_login
@_locked
def change_password():
    data   = request.get_json(silent=True) or {}
    cur_pw = data.get("current_password", "")
    new_pw = data.get("new_password", "").strip()
    if _load_conf().get("no_auth") != "true" and not _verify_password(cur_pw):
        return jsonify(error="Current password is incorrect"), 401
    if len(new_pw) < 6:
        return jsonify(error="Password must be at least 6 characters"), 400
    salt = os.urandom(32)
    h    = hashlib.pbkdf2_hmac("sha256", new_pw.encode(), salt, 260000).hex()
    _save_conf_keys({"salt": salt.hex(), "hash": h})
    return jsonify(ok=True)


# ─── API: shares ──────────────────────────────────────────────────────────────

@app.route("/api/shares")
@require_login
def list_shares():
    sections = _parse_smb_conf()
    return jsonify([
        {"name": name, "samba_user": attrs.get("valid users", ""), "mounted": _is_mounted(name)}
        for name, attrs in sections.items()
    ])


@app.route("/api/shares/<name>")
@require_login
def get_share(name):
    err = _validate_name(name)
    if err:
        return err
    sections = _parse_smb_conf()
    if name not in sections:
        return jsonify({"error": "Share not found"}), 404
    creds = _parse_rclone_conf(name)
    return jsonify({
        "name":       name,
        "samba_user": sections[name].get("valid users", ""),
        **creds,
    })


@app.route("/api/shares", methods=["POST"])
@require_login
@_locked
def create_share():
    data          = request.get_json(silent=True) or {}
    name          = data.get("name", "")
    err           = _validate_name(name)
    if err:
        return err
    if _smb_conf_has_share(name):
        return jsonify({"error": f"Share '{name}' already exists"}), 409

    account_id    = data.get("account_id", "").strip()
    eu            = bool(data.get("eu", True))
    endpoint_url  = data.get("endpoint_url", "").strip()
    access_key_id = data.get("access_key_id", "").strip()
    secret        = data.get("secret_access_key", "").strip()
    samba_user    = re.sub(r"[^a-zA-Z0-9_.-]", "", data.get("samba_user", "")) or "backupuser"
    samba_password= data.get("samba_password", "")

    if endpoint_url:
        if not all([endpoint_url, access_key_id, secret, samba_password]):
            return jsonify({"error": "Missing required fields"}), 400
    else:
        if not all([account_id, access_key_id, secret, samba_password]):
            return jsonify({"error": "Missing required fields"}), 400

    try:
        _write_rclone_conf(name, access_key_id, secret,
                           account_id=account_id, eu=eu, endpoint_url=endpoint_url)
        os.makedirs(f"{MOUNT_PREFIX}{name}", exist_ok=True)
        os.makedirs(f"{CACHE_PREFIX}{name}", exist_ok=True)
        _write_mount_service(name)
        _run("systemctl", "daemon-reload")
        _run("systemctl", "enable", "--now", _service_name(name))
        _smb_conf_append_share(name, samba_user)
        _ensure_samba_user(samba_user, samba_password)
        _run("systemctl", "reload", "smbd")
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500

    return jsonify({"ok": True}), 201


@app.route("/api/shares/<name>", methods=["PUT"])
@require_login
@_locked
def update_share(name):
    err = _validate_name(name)
    if err:
        return err
    sections = _parse_smb_conf()
    if name not in sections:
        return jsonify({"error": "Share not found"}), 404

    data          = request.get_json(silent=True) or {}
    account_id    = data.get("account_id", "").strip()
    eu            = bool(data.get("eu", True))
    endpoint_url  = data.get("endpoint_url", "").strip()
    access_key_id = data.get("access_key_id", "").strip()
    secret        = data.get("secret_access_key", "").strip()
    samba_user    = re.sub(r"[^a-zA-Z0-9_.-]", "", data.get("samba_user", "")) \
                    or sections[name].get("valid users", "backupuser")
    samba_password= data.get("samba_password", "")

    try:
        if any([account_id, endpoint_url, access_key_id, secret]):
            current  = _parse_rclone_conf(name)
            ak       = access_key_id or current["access_key_id"]
            sk       = secret        or current["secret_access_key"]
            use_ep   = endpoint_url or (not account_id and not current["is_r2"])
            if use_ep:
                _write_rclone_conf(name, ak, sk,
                                   endpoint_url=endpoint_url or current["endpoint_url"])
            else:
                _write_rclone_conf(name, ak, sk,
                                   account_id=account_id or current["account_id"], eu=eu)
            _unmount(name)
            _run("systemctl", "restart", _service_name(name))

        old_user = sections[name].get("valid users", "")
        if samba_user and samba_user != old_user:
            _smb_conf_update_user(name, samba_user)
        if samba_password:
            _ensure_samba_user(samba_user or old_user, samba_password)
        _run("systemctl", "reload", "smbd")
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500

    return jsonify({"ok": True})


def _iter_vfsmeta(name: str):
    """Yield (meta_path, data_path) for every rclone VFS metadata entry.

    rclone mirrors the remote path in two sibling directories:
      vfsMeta/remote/path/file.ext  <- rclone JSON metadata (Dirty flag etc.)
      vfs/remote/path/file.ext      <- actual cached data
    """
    meta_dir = os.path.join(CACHE_PREFIX, name, "vfsMeta")
    data_dir = os.path.join(CACHE_PREFIX, name, "vfs")
    if not os.path.isdir(meta_dir):
        return
    for root, _, files in os.walk(meta_dir):
        for fname in files:
            meta_path = os.path.join(root, fname)
            rel       = os.path.relpath(meta_path, meta_dir)
            data_path = os.path.join(data_dir, rel)
            yield meta_path, data_path


def _scan_cache(name: str) -> dict:
    """Inspect VFS cache metadata to find stale (uploaded) vs dirty (pending) files."""
    stale_bytes = dirty_bytes = stale_count = dirty_count = 0
    for meta_path, data_path in _iter_vfsmeta(name):
        try:
            with open(meta_path) as f:
                meta = json.load(f)
            dirty = meta.get("Dirty", False)
            size = os.path.getsize(data_path) if os.path.exists(data_path) else 0
            if dirty:
                dirty_bytes += size
                dirty_count += 1
            else:
                stale_bytes += size
                stale_count += 1
        except Exception:
            pass
    return {
        "stale_bytes":  stale_bytes,
        "dirty_bytes":  dirty_bytes,
        "stale_count":  stale_count,
        "dirty_count":  dirty_count,
    }


def _clean_stale_files(name: str):
    """Delete cached files whose metadata shows Dirty=false (already uploaded)."""
    for meta_path, data_path in _iter_vfsmeta(name):
        try:
            with open(meta_path) as f:
                meta = json.load(f)
            if not meta.get("Dirty", False):
                try:
                    os.unlink(data_path)
                except FileNotFoundError:
                    pass
                os.unlink(meta_path)
        except Exception:
            pass


@app.route("/api/shares/<name>/cache-status")
@require_login
def cache_status(name):
    err = _validate_name(name)
    if err:
        return err
    if name not in _parse_smb_conf():
        return jsonify({"error": "Share not found"}), 404
    return jsonify(_scan_cache(name))


@app.route("/api/shares/<name>/clean-cache", methods=["POST"])
@require_login
@_locked
def clean_cache(name):
    err = _validate_name(name)
    if err:
        return err
    if name not in _parse_smb_conf():
        return jsonify({"error": "Share not found"}), 404

    data       = request.get_json(silent=True) or {}
    stale_only = bool(data.get("stale_only", False))
    cache_dir  = f"{CACHE_PREFIX}{name}"
    svc        = _service_name(name)
    try:
        _run("systemctl", "stop", svc, check=False)
        _unmount(name)
        if stale_only:
            _clean_stale_files(name)
        else:
            shutil.rmtree(cache_dir, ignore_errors=True)
            os.makedirs(cache_dir, exist_ok=True)
        _du_cache.pop(name, None)
        _run("systemctl", "start", svc, check=False)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500

    return jsonify({"ok": True})


@app.route("/api/shares/<name>", methods=["DELETE"])
@require_login
@_locked
def delete_share(name):
    err = _validate_name(name)
    if err:
        return err
    sections = _parse_smb_conf()
    if name not in sections:
        return jsonify({"error": "Share not found"}), 404

    try:
        svc = _service_name(name)
        _run("systemctl", "disable", "--now", svc, check=False)
        _unmount(name)
        # While the bucket is still mounted, the mountpoint *is* the bucket:
        # anything that deletes under it deletes remote objects. Stop here and
        # leave the config in place so the delete can be retried.
        if _is_mounted(name):
            return jsonify({"error": f"Could not unmount {MOUNT_PREFIX}{name} — "
                                     "share not deleted. Try again in a moment."}), 500
        svc_path = f"/etc/systemd/system/{svc}"
        try:
            os.unlink(svc_path)
        except FileNotFoundError:
            pass
        _smb_conf_remove_share(name)
        try:
            os.unlink(f"{RCLONE_CONF_PFX}{name}.conf")
        except FileNotFoundError:
            pass
        # rmdir, not rmtree: an unmounted mountpoint is empty, and if it is not,
        # something is still mounted there and must not be recursed into.
        try:
            os.rmdir(f"{MOUNT_PREFIX}{name}")
        except OSError:
            pass
        shutil.rmtree(f"{CACHE_PREFIX}{name}", ignore_errors=True)
        _du_cache.pop(name, None)
        _run("systemctl", "daemon-reload")
        _run("systemctl", "reload", "smbd")
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500

    return jsonify({"ok": True})


# ─── API: settings ────────────────────────────────────────────────────────────

SNMP_CONF = "/etc/snmp/snmpd.conf"


DISTRO_SCRIPT = "/usr/bin/distro"
DISTRO_URL    = "https://raw.githubusercontent.com/librenms/librenms-agent/master/snmp/distro"


def _apply_snmp(enabled: bool, community: str, allowed: str):
    if enabled:
        _run("apt-get", "install", "-y", "-qq", "snmpd")

        # LibreNMS distro detection script
        if not os.path.exists(DISTRO_SCRIPT):
            try:
                with urllib.request.urlopen(DISTRO_URL, timeout=10) as r:
                    with open(DISTRO_SCRIPT, "wb") as f:
                        f.write(r.read())
                os.chmod(DISTRO_SCRIPT, 0o755)
            except Exception:
                pass

        source = f" {allowed}" if allowed else ""
        conf = (
            "agentAddress udp:161\n"
            f"rocommunity {community}{source}\n"
            "sysLocation LXC r2-smb\n"
            "sysContact root@localhost\n"
            "\n"
            "# Disk: report all mounted filesystems, warn at 10% free\n"
            "includeAllDisks 10%\n"
            "\n"
            "# Process monitoring\n"
            "proc smbd 1\n"
            "proc python3 1\n"
            "\n"
            "# LibreNMS extensions\n"
            "extend distro /usr/bin/distro\n"
            "extend hardware /bin/cat /proc/cpuinfo\n"
            "extend osupdate /etc/snmp/osupdate\n"
        )
        _atomic_write(SNMP_CONF, conf, 0o644)

        # OS update check script for LibreNMS
        osupdate = (
            "#!/bin/bash\n"
            "apt-get -s upgrade 2>/dev/null | grep -c '^Inst ' || true\n"
        )
        _atomic_write("/etc/snmp/osupdate", osupdate, 0o755)

        _run("systemctl", "enable", "snmpd")
        _run("systemctl", "restart", "snmpd")
    else:
        _run("systemctl", "disable", "--now", "snmpd", check=False)


@app.route("/api/settings")
@require_login
def get_settings():
    cfg = _load_conf()
    return jsonify({
        "snmp_enabled":   cfg.get("snmp_enabled", "false") == "true",
        "snmp_community": cfg.get("snmp_community", "public"),
        "snmp_allowed":   cfg.get("snmp_allowed", ""),
        "vfs_cache_gb":   int(cfg.get("vfs_cache_gb",  "70")),
        "transfers":      int(cfg.get("transfers",      "2")),
        "buffer_mb":      int(cfg.get("buffer_mb",      "64")),
        "write_back_s":   int(cfg.get("write_back_s",   "5")),
        "checkers":       int(cfg.get("checkers",       "2")),
        "no_auth":        cfg.get("no_auth", "false") == "true",
        "allowed_hosts":  cfg.get("allowed_hosts", ""),
    })


@app.route("/api/settings", methods=["POST"])
@require_login
@_locked
def save_settings():
    data          = request.get_json(silent=True) or {}
    snmp_enabled  = bool(data.get("snmp_enabled", False))
    no_auth       = bool(data.get("no_auth", False))
    community     = re.sub(r"[^a-zA-Z0-9_-]", "", data.get("snmp_community", "public")) or "public"
    allowed       = re.sub(r"[^a-zA-Z0-9._:/\-]", "", data.get("snmp_allowed", "").strip())
    hosts = []
    for h in re.split(r"[\s,]+", str(data.get("allowed_hosts", "")).lower()):
        h = re.sub(r"[^a-z0-9.-]", "", h)
        if h and h not in hosts:
            hosts.append(h)
    # Turning login off from a hostname must not lock that hostname out.
    here = _host_name(request.host)
    if no_auth and not _is_ip(here) and here not in hosts and here not in _allowed_hosts({}):
        hosts.append(here)
    allowed_hosts = ",".join(hosts)[:512]
    try:
        vfs_cache_gb  = max(1, int(data.get("vfs_cache_gb", 70)))
        transfers     = max(1, min(16,   int(data.get("transfers",    2))))
        buffer_mb     = max(8, min(1024, int(data.get("buffer_mb",   64))))
        write_back_s  = max(1, min(60,   int(data.get("write_back_s", 5))))
        checkers      = max(1, min(16,   int(data.get("checkers",     2))))
    except (TypeError, ValueError):
        return jsonify({"error": "Performance settings must be whole numbers"}), 400

    # Only these affect the rclone mount command line.
    mount_settings = {
        "vfs_cache_gb":   str(vfs_cache_gb),
        "transfers":      str(transfers),
        "buffer_mb":      str(buffer_mb),
        "write_back_s":   str(write_back_s),
        "checkers":       str(checkers),
    }
    old = _load_conf()
    mounts_changed = any(old.get(k) != v for k, v in mount_settings.items())

    try:
        _apply_snmp(snmp_enabled, community, allowed)
        _save_conf_keys({
            "snmp_enabled":   "true" if snmp_enabled else "false",
            "snmp_community": community,
            "snmp_allowed":   allowed,
            "no_auth":        "true" if no_auth else "false",
            "allowed_hosts":  allowed_hosts,
            **mount_settings,
        })
        # Restarting a mount drops in-flight SMB writes, so only do it when a
        # value that actually changes the rclone command line was edited.
        sections = _parse_smb_conf() if mounts_changed else {}
        if sections:
            for name in sections:
                _write_mount_service(name)
            _run("systemctl", "daemon-reload")
            for name in sections:
                _run("systemctl", "restart", _service_name(name), check=False)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500

    return jsonify({"ok": True, "mounts_restarted": bool(mounts_changed)})


# ─── API: config backup / restore ────────────────────────────────────────────
#
# A backup holds admin.conf (without the session secret: with it, anyone who
# has the file could forge a login cookie), smb.conf and each share's rclone
# config. Restore never writes what the file says verbatim: every value is
# checked and the files are rebuilt from it, and the systemd units are always
# generated here. Whoever can restore could otherwise run any command as root.

_RESTORE_PATH_RE = re.compile(
    r"^(/etc/smb2s3/(admin|settings)\.conf"
    r"|/etc/samba/smb\.conf"
    r"|/etc/rclone-[a-zA-Z0-9_.\-]+\.conf"
    r"|/etc/systemd/system/smb2s3-mount-[a-zA-Z0-9_.\-]+\.service)$"
)
_RCLONE_PATH_RE = re.compile(r"^/etc/rclone-([a-zA-Z0-9_.\-]+)\.conf$")

# admin.conf keys a backup may set, and what their values must look like.
# Anything else in a backup's admin.conf (session_secret above all) is ignored.
_BOOL_RE  = r"true|false"
_INT_RE   = r"[0-9]{1,6}"
_ADMIN_RESTORE_KEYS = {
    "username":       r"[a-zA-Z0-9_.-]{1,64}",
    "salt":           r"[0-9a-f]{16,128}",
    "hash":           r"[0-9a-f]{64}",
    "no_auth":        _BOOL_RE,
    "allowed_hosts":  r"[a-zA-Z0-9.,-]{0,512}",
    "snmp_enabled":   _BOOL_RE,
    "snmp_community": r"[a-zA-Z0-9_-]{1,64}",
    "snmp_allowed":   r"[a-zA-Z0-9._:/\-]{0,128}",
    "vfs_cache_gb":   _INT_RE,
    "transfers":      _INT_RE,
    "buffer_mb":      _INT_RE,
    "write_back_s":   _INT_RE,
    "checkers":       _INT_RE,
}
_SAMBA_USER_RE   = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")
_RESERVED_SHARES = {"global", "homes", "printers"}
_ENDPOINT_RE     = re.compile(r"^https?://[A-Za-z0-9.\-]+(:[0-9]{1,5})?(/[^\s]*)?$")
_RCLONE_VALUE_RE = re.compile(r"^[\x21-\x7e]{1,256}$")   # printable, no spaces


class _BadBackup(ValueError):
    pass


def _collect_backup() -> dict:
    files = {}
    cfg = _read_conf()
    cfg.pop("session_secret", None)
    files[ADMIN_CONF] = "".join(f"{k}={v}\n" for k, v in cfg.items())
    smb = _read_smb_conf()
    if smb:
        files[SMB_CONF] = smb
    for p in sorted(glob.glob("/etc/rclone-*.conf")):
        try:
            with open(p) as f:
                files[p] = f.read()
        except FileNotFoundError:
            pass
    return {"version": 1, "files": files}


def _check_admin_backup(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        k, _, v = line.strip().partition("=")
        if k not in _ADMIN_RESTORE_KEYS:
            continue
        if not re.fullmatch(_ADMIN_RESTORE_KEYS[k], v):
            raise _BadBackup(f"admin.conf: invalid value for {k}")
        out[k] = v
    if ("salt" in out) != ("hash" in out):
        raise _BadBackup("admin.conf: salt and hash must come together")
    return out


def _check_smb_backup(text: str) -> dict:
    """The shares in a backup's smb.conf, as {name: samba_user}."""
    shares = {}
    for name, attrs in _parse_smb_text(text).items():
        if not NAME_RE.match(name) or name.lower() in _RESERVED_SHARES:
            raise _BadBackup(f"smb.conf: invalid share name {name!r}")
        user = attrs.get("valid users", "")
        if not _SAMBA_USER_RE.match(user):
            raise _BadBackup(f"smb.conf: share {name!r} has an invalid user")
        shares[name] = user
    return shares


def _check_rclone_backup(name: str, text: str) -> str:
    """A share's rclone config, rebuilt from the allowed keys only."""
    vals, section = {}, None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            if section is not None:
                raise _BadBackup(f"rclone-{name}.conf: more than one remote")
            section = line[1:-1].strip()
            continue
        k, _, v = line.partition("=")
        vals[k.strip()] = v.strip()
    if section != name:
        raise _BadBackup(f"rclone-{name}.conf: remote must be named {name!r}")
    if vals.get("type") != "s3" or vals.get("provider") not in ("Cloudflare", "Other"):
        raise _BadBackup(f"rclone-{name}.conf: not an S3 remote")
    if set(vals) - {"type", "provider", "access_key_id", "secret_access_key", "endpoint"}:
        raise _BadBackup(f"rclone-{name}.conf: unexpected settings")
    if not _ENDPOINT_RE.match(vals.get("endpoint", "")):
        raise _BadBackup(f"rclone-{name}.conf: invalid endpoint")
    for k in ("access_key_id", "secret_access_key"):
        if not _RCLONE_VALUE_RE.match(vals.get(k, "")):
            raise _BadBackup(f"rclone-{name}.conf: invalid {k}")
    return (
        f"[{name}]\n"
        f"type = s3\n"
        f"provider = {vals['provider']}\n"
        f"access_key_id = {vals['access_key_id']}\n"
        f"secret_access_key = {vals['secret_access_key']}\n"
        f"endpoint = {vals['endpoint']}\n"
    )


def _smb_global_part() -> str:
    """The local smb.conf up to its first share: [global] stays this host's."""
    out = []
    for line in _read_smb_conf().splitlines(keepends=True):
        s = line.strip()
        if s.startswith("[") and s.endswith("]") and s[1:-1].strip().lower() != "global":
            break
        out.append(line)
    return "".join(out).rstrip("\n") + "\n"


@app.route("/api/config-backup")
@require_login
def config_backup():
    payload = json.dumps(_collect_backup(), indent=2)
    today = datetime.date.today().isoformat()
    return Response(
        payload,
        mimetype="application/json",
        headers={"Content-Disposition": f"attachment; filename=smb2s3-config-{today}.json"},
    )


@app.route("/api/config-restore", methods=["POST"])
@require_login
@_locked
def config_restore():
    # JSON only: a cross-site page can send text/plain without a preflight,
    # but not application/json.
    if not request.is_json:
        return jsonify(error="Expected a JSON backup file"), 415
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("files"), dict):
        return jsonify(error="Invalid backup file"), 400
    files = data["files"]

    # Check everything before writing anything.
    admin, shares, rclone = {}, None, {}
    try:
        for path, content in files.items():
            if not isinstance(path, str) or not _RESTORE_PATH_RE.match(path):
                raise _BadBackup(f"Unexpected path in backup: {path!r}")
            if not isinstance(content, str):
                raise _BadBackup(f"Invalid content for {path}")
            if path == ADMIN_CONF:
                admin = _check_admin_backup(content)
            elif path == SMB_CONF:
                shares = _check_smb_backup(content)
            elif m := _RCLONE_PATH_RE.match(path):
                name = m.group(1)
                if not NAME_RE.match(name):
                    raise _BadBackup(f"Invalid share name {name!r}")
                rclone[name] = _check_rclone_backup(name, content)
            # settings.conf and mount units from older backups are ignored:
            # the units are generated from the settings below.
        for name in shares or {}:
            if name not in rclone and not os.path.exists(f"{RCLONE_CONF_PFX}{name}.conf"):
                raise _BadBackup(f"Share {name!r} has no rclone config")
    except _BadBackup as e:
        return jsonify(error=str(e)), 400

    if admin:
        _save_conf_keys(admin)
    for name, content in rclone.items():
        _atomic_write(f"{RCLONE_CONF_PFX}{name}.conf", content, 0o600)
    if shares is not None:
        text = _smb_global_part() + "".join(_smb_share_block(n, u) for n, u in shares.items())
        _atomic_write(SMB_CONF, text, 0o644)
    for name in _parse_smb_conf():
        os.makedirs(f"{MOUNT_PREFIX}{name}", exist_ok=True)
        os.makedirs(f"{CACHE_PREFIX}{name}", exist_ok=True)
        _write_mount_service(name)

    subprocess.run(["systemctl", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "restart", "smbd"], check=False)
    subprocess.run(["systemctl", "restart", "smb2s3-watchdog.timer"], check=False)
    # Restart web service in background so this response is sent first
    pid = os.fork()
    if pid == 0:
        os.setsid()
        time.sleep(1)
        subprocess.run(["systemctl", "restart", "smb2s3-web"], check=False)
        os._exit(0)
    return jsonify(ok=True)


@app.route("/api/config-backup-to-bucket", methods=["POST"])
@require_login
def config_backup_to_bucket():
    data   = request.get_json(silent=True) or {}
    bucket = data.get("bucket", "").strip()
    if not bucket or bucket not in _parse_smb_conf():
        return jsonify(error="Unknown share"), 400
    payload  = json.dumps(_collect_backup(), indent=2).encode()
    filename = f"smb2s3-config-{datetime.date.today().isoformat()}.json"
    conf     = f"{RCLONE_CONF_PFX}{bucket}.conf"
    result   = subprocess.run(
        [RCLONE_BIN, "rcat", f"{bucket}:{bucket}/{filename}", "--config", conf],
        input=payload, capture_output=True, timeout=60,
    )
    if result.returncode != 0:
        msg = result.stderr.decode().strip() or "Upload failed"
        return jsonify(error=msg), 500
    return jsonify(ok=True, filename=filename)


_ensure_rclone_services()
_ensure_watchdog()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
