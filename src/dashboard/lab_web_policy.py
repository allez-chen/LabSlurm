"""Request and session boundaries shared by the Slurm dashboard's handlers."""

import hashlib
import hmac
import ipaddress
import json
import re
import time
from lab_ha_role import MAX_WIRE as HA_LIMIT
from urllib.parse import parse_qs, urlsplit

FORM_LIMIT = 65536
BROKER_LIMIT = 262144
INTERNAL_LIMIT = 8388608
SESSION_FIELDS = (
    "primary_user",
    "login_user",
    "login_node",
    "uid",
    "gid",
    "is_root",
    "is_personal",
    "primary_5090",
    "csrf",
    "email_csrf",
    "created",
    "exp",
    "remember",
)


def csrf_ok(session, provided, *keys):
    """Empty fields never authenticate. Non-ASCII form data is an ordinary mismatch."""
    if not isinstance(provided, str) or not provided or not session:
        return False
    return any(
        isinstance(value, str) and hmac.compare_digest(value.encode(), provided.encode())
        for value in (session.get(k) for k in (keys or ("csrf",)))
    )


def active_sessions(snapshot, nodes, now, max_ttl):
    """Use one parser for local persistence and replicated session snapshots."""
    if not isinstance(snapshot, dict):
        return {}
    result = {}
    for key, session in snapshot.items():
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            continue
        if not isinstance(session, dict) or session.get("login_node") not in nodes:
            continue
        if any(type(session.get(k)) is not bool for k in ("is_personal", "is_root")):
            continue
        if any(type(session.get(k)) is not int for k in ("uid", "gid")):
            continue
        if session["is_personal"] != (1000 <= session["uid"] < 60000):
            continue
        if any(
            not isinstance(session.get(k), str) or not session[k]
            for k in ("login_user", "primary_user", "csrf")
        ):
            continue
        expires = session.get("exp")
        if type(expires) not in (int, float) or not now < expires <= now + max_ttl + 60:
            continue
        result[key] = {k: session[k] for k in SESSION_FIELDS if k in session}
    return result


def valid_post_origin(headers, allowed_hosts):
    """Browser requests are same-site. Preserve clients without browser provenance headers."""
    if headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
        return False
    source = headers.get("Origin") or headers.get("Referer")
    if source is None:
        return True
    try:
        origin = urlsplit(source)
        return (
            origin.scheme in ("http", "https")
            and origin.hostname in allowed_hosts
            and origin.username is None
            and origin.password is None
            and origin.port != 0
        )
    except ValueError:
        return False


def client_address(peer, headers, proxy_prefix):
    """Only the last address appended by an already trusted proxy participates in throttling."""
    if peer.startswith(proxy_prefix):
        chain = (headers.get_all("X-Forwarded-For", []) if hasattr(headers, 'get_all')
                 else [headers.get('X-Forwarded-For', '')])
        forwarded = ','.join(chain).rsplit(",", 1)[-1].strip()
        try:
            if "%" not in forwarded:
                return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return peer


def read_body(headers, stream, limit, *, allow_empty=False):
    if headers.get("Transfer-Encoding"):
        raise ValueError("unsupported request framing")
    if hasattr(headers, "get_all") and len(headers.get_all("Content-Length", [])) > 1:
        raise ValueError("duplicate request length")
    raw = headers.get("Content-Length", "0").strip()
    if not re.fullmatch("[0-9]{1,10}", raw):
        raise ValueError("invalid request length")
    size = int(raw)
    if size > limit or (not allow_empty and not size):
        raise ValueError("request size out of range")
    data = stream.read(size) if size else b""
    if len(data) != size:
        raise ValueError("incomplete request")
    return data


def form_data(headers, stream):
    payload = read_body(headers, stream, FORM_LIMIT, allow_empty=True)
    fields = parse_qs(
        payload.decode("utf8"), keep_blank_values=True, errors="strict", max_num_fields=256
    )
    if any(len(values) != 1 for values in fields.values()):
        raise ValueError("repeated form field")
    return {k: values[0] for k, values in fields.items()}


def signed_payload(headers, stream, key_file, *, broker, snapshot=False):
    """Validate the existing internal wire format before any endpoint acts on it."""
    stamp = headers.get("X-Lab-Ts", "").strip()
    signature = headers.get("X-Lab-Sig", "").strip()
    if not re.fullmatch(r"[0-9]{1,12}", stamp) or abs(time.time() - int(stamp)) > 60:
        raise PermissionError("stale or invalid timestamp")
    if not re.fullmatch(r"[0-9a-f]{64}", signature):
        raise PermissionError("invalid signature")
    cap = BROKER_LIMIT if broker else HA_LIMIT if snapshot else INTERNAL_LIMIT
    data = read_body(headers, stream, cap, allow_empty=not broker)
    key = key_file.read_bytes().strip()
    if not key:
        raise PermissionError("unavailable signing key")
    verifier = hmac.new(key, stamp.encode() + b"\n", hashlib.sha256)
    verifier.update(data)
    expected = verifier.hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise PermissionError("invalid signature")
    request = json.loads(data.decode("utf8")) if data else {}
    if not isinstance(request, dict):
        raise ValueError("invalid request object")
    return key, data, request
