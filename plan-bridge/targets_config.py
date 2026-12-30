"""Single-source SQL Server target inventory (targets.yml) for SQL Server Observability.

Used by plan-bridge (which only queries the servers listed here) and by
tools/render_targets.py (which generates the sql_exporter, Grafana datasource and
Prometheus host-exporter files from it). Standard library only, so it runs in the
plan-bridge image, in CI and in a plain python:3.12-slim container with no pip install.

targets.yml is parsed with a small, strict YAML subset parser: block mappings, block
lists, comments, quoted or plain scalars, true/false/null, integers and the empty
flow collections [] and {}. Anything outside that subset (anchors, multi-line
strings, flow mappings with content, tabs) is rejected with a line number rather than
being guessed at.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

DEFAULT_SQL_USER = "sql_exporter_mon"
DEFAULT_CA_FILE = "/etc/sqlobs/certs/ca.crt"
HOST_EXPORTER_PORTS = {"windows": 9182, "linux": 9100}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
DB_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_ .-]{0,127}$")
USER_RE = re.compile(r"^[A-Za-z0-9_.\\-]{1,128}$")
PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]{1,255}$")


class TargetsError(ValueError):
    """targets.yml is invalid (the message says where and why)."""


# ----------------------------------------------------------------------------- YAML subset
_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:(?:\s+(.*))?$")


def _strip_comment(text: str) -> str:
    quote = None
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1] in " \t"):
            return text[:i].rstrip()
    return text.rstrip()


def _scalar(raw: str, lineno: int):
    s = raw.strip()
    if s == "" or s in ("~", "null", "Null", "NULL"):
        return None
    if s == "[]":
        return []
    if s == "{}":
        return {}
    if s[0] in "'\"":
        q = s[0]
        if len(s) < 2 or s[-1] != q:
            raise TargetsError(f"line {lineno}: unterminated quoted string")
        body = s[1:-1]
        if q == "'":
            return body.replace("''", "'")
        if "\\" in body:
            raise TargetsError(f"line {lineno}: escape sequences in double-quoted strings are not supported")
        return body
    if s[0] in "[{&*!|>@%" + "\x60":
        raise TargetsError(f"line {lineno}: unsupported YAML syntax {s[:20]!r} (use plain block style)")
    low = s.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if re.fullmatch(r"[+-]?[0-9]+", s):
        return int(s)
    return s


def parse_yaml_subset(text: str):
    """Parse the YAML subset used by targets.yml into dicts, lists and scalars."""
    lines = []
    for n, raw in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1):
        if n == 1 and raw.startswith("\ufeff"):
            raw = raw[1:]
        if "\t" in raw[: len(raw) - len(raw.lstrip(" \t"))]:
            raise TargetsError(f"line {n}: tabs are not allowed for indentation")
        content = _strip_comment(raw)
        if not content.strip() or content.strip() == "---":
            continue
        indent = len(content) - len(content.lstrip(" "))
        lines.append((indent, content.strip(), n))
    if not lines:
        return {}
    value, pos = _parse_block(lines, 0, lines[0][0])
    if pos != len(lines):
        raise TargetsError(f"line {lines[pos][2]}: unexpected indentation")
    return value


def _parse_block(lines, pos, indent):
    if lines[pos][1].startswith("- ") or lines[pos][1] == "-":
        return _parse_list(lines, pos, indent)
    return _parse_map(lines, pos, indent)


def _parse_map(lines, pos, indent, first=None):
    result: dict = {}
    while pos < len(lines):
        ind, text, n = lines[pos]
        if first is not None:
            ind, text, n = first
            first = None
        elif ind < indent:
            break
        elif ind > indent:
            raise TargetsError(f"line {n}: unexpected indentation")
        if text.startswith("- ") or text == "-":
            if ind == indent:
                raise TargetsError(f"line {n}: a list item cannot follow a mapping key at the same level")
        m = _KEY_RE.match(text)
        if not m:
            raise TargetsError(f"line {n}: expected 'key: value', got {text[:40]!r}")
        key, rest = m.group(1), m.group(2)
        if key in result:
            raise TargetsError(f"line {n}: duplicate key {key!r}")
        pos += 1
        if rest is None or rest == "":
            if pos < len(lines) and (lines[pos][0] > ind or (lines[pos][0] == ind and lines[pos][1].startswith("-"))):
                child_indent = lines[pos][0]
                value, pos = _parse_block(lines, pos, child_indent)
                result[key] = value
            else:
                result[key] = None
        else:
            result[key] = _scalar(rest, n)
    return result, pos


def _parse_list(lines, pos, indent):
    result: list = []
    while pos < len(lines):
        ind, text, n = lines[pos]
        if ind < indent:
            break
        if ind > indent:
            raise TargetsError(f"line {n}: unexpected indentation")
        if not (text.startswith("- ") or text == "-"):
            break
        item = text[1:].strip()
        if item == "":
            pos += 1
            if pos < len(lines) and lines[pos][0] > ind:
                value, pos = _parse_block(lines, pos, lines[pos][0])
                result.append(value)
            else:
                result.append(None)
        elif _KEY_RE.match(item):
            # "- key: value" starts a mapping whose keys sit at the column after "- "
            item_indent = ind + (len(text) - len(item))
            value, pos = _parse_map(lines, pos, item_indent, first=(item_indent, item, n))
            result.append(value)
        else:
            pos += 1
            result.append(_scalar(item, n))
    return result, pos


# ----------------------------------------------------------------------------- inventory
def _bool(value, default: bool, where: str) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise TargetsError(f"{where}: expected true or false, got {value!r}")


def _port(value, default: int, where: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise TargetsError(f"{where}: port must be an integer 1-65535, got {value!r}")
    return value


def _url(value, default: str, where: str) -> str:
    if value is None:
        return default
    text = str(value).strip().rstrip("/")
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
        raise TargetsError(f"{where}: expected an http(s) URL without query string, got {value!r}")
    return text


def normalise_inventory(doc) -> dict:
    """Validate a parsed targets.yml and fill in defaults."""
    if not isinstance(doc, dict):
        raise TargetsError("targets.yml: the top level must be a mapping")
    unknown = set(doc) - {"sql_user", "defaults", "targets", "public_urls"}
    if unknown:
        raise TargetsError(f"targets.yml: unknown top-level key(s): {', '.join(sorted(unknown))}")
    sql_user = doc.get("sql_user") or DEFAULT_SQL_USER
    if not isinstance(sql_user, str) or not USER_RE.match(sql_user):
        raise TargetsError(f"sql_user: invalid login name {sql_user!r}")
    defaults = doc.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise TargetsError("defaults: must be a mapping")
    allowed = {"port", "database", "encrypt", "trust_server_certificate", "ca_file", "host_exporter"}
    if set(defaults) - allowed:
        raise TargetsError(f"defaults: unknown key(s): {', '.join(sorted(set(defaults) - allowed))}")
    urls = doc.get("public_urls") or {}
    if not isinstance(urls, dict) or set(urls) - {"grafana", "plan_bridge"}:
        raise TargetsError("public_urls: only 'grafana' and 'plan_bridge' are allowed")
    raw_targets = doc.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise TargetsError("targets: must be a non-empty list")
    targets = []
    seen: set[str] = set()
    for i, t in enumerate(raw_targets, 1):
        where = f"targets[{i}]"
        if not isinstance(t, dict):
            raise TargetsError(f"{where}: must be a mapping with name and host")
        extra = set(t) - (allowed | {"name", "host", "host_name_in_certificate"})
        if extra:
            raise TargetsError(f"{where}: unknown key(s): {', '.join(sorted(extra))}")
        name = t.get("name")
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise TargetsError(f"{where}: name must be lower-case letters, digits, '-' or '_' (max 32), got {name!r}")
        where = f"target {name}"
        if name in seen:
            raise TargetsError(f"{where}: duplicate name")
        seen.add(name)
        host = t.get("host")
        if not isinstance(host, str) or not HOST_RE.match(host):
            raise TargetsError(f"{where}: host must be a DNS name or IPv4 address, got {host!r}")
        merged = {k: v for k, v in defaults.items() if k != "host_exporter"}
        merged.update({k: v for k, v in t.items() if v is not None})
        database = merged.get("database") or "master"
        if not isinstance(database, str) or not DB_RE.match(database):
            raise TargetsError(f"{where}: invalid database {database!r}")
        trust = _bool(merged.get("trust_server_certificate"), True, where + ".trust_server_certificate")
        ca_file = merged.get("ca_file")
        if not trust:
            ca_file = ca_file or DEFAULT_CA_FILE
        if ca_file is not None and (not isinstance(ca_file, str) or not PATH_RE.match(ca_file)):
            raise TargetsError(f"{where}: ca_file must be an absolute container path, got {ca_file!r}")
        hnic = t.get("host_name_in_certificate")
        if hnic is not None and (not isinstance(hnic, str) or not HOST_RE.match(hnic)):
            raise TargetsError(f"{where}: invalid host_name_in_certificate {hnic!r}")
        he_default = defaults.get("host_exporter") or {}
        he_raw = t.get("host_exporter") or {}
        if not isinstance(he_default, dict) or not isinstance(he_raw, dict):
            raise TargetsError(f"{where}: host_exporter must be a mapping")
        he = {**he_default, **{k: v for k, v in he_raw.items() if v is not None}}
        if set(he) - {"enabled", "type", "port", "host"}:
            raise TargetsError(f"{where}.host_exporter: unknown key(s): {', '.join(sorted(set(he) - {'enabled', 'type', 'port', 'host'}))}")
        he_type = he.get("type") or "windows"
        if he_type not in HOST_EXPORTER_PORTS:
            raise TargetsError(f"{where}.host_exporter.type must be windows or linux, got {he_type!r}")
        he_host = he.get("host") or host
        if not isinstance(he_host, str) or not HOST_RE.match(he_host):
            raise TargetsError(f"{where}.host_exporter.host is invalid: {he_host!r}")
        targets.append({
            "name": name,
            "host": host,
            "port": _port(merged.get("port"), 1433, where),
            "database": database,
            "encrypt": _bool(merged.get("encrypt"), True, where + ".encrypt"),
            "trust_server_certificate": trust,
            "ca_file": ca_file,
            "host_name_in_certificate": hnic,
            "host_exporter": {
                "enabled": _bool(he.get("enabled"), False, where + ".host_exporter.enabled"),
                "type": he_type,
                "host": he_host,
                "port": _port(he.get("port"), HOST_EXPORTER_PORTS[he_type], where + ".host_exporter"),
            },
        })
    return {
        "sql_user": sql_user,
        "targets": targets,
        "public_urls": {
            "grafana": _url(urls.get("grafana"), "http://localhost:3000", "public_urls.grafana"),
            "plan_bridge": _url(urls.get("plan_bridge"), "http://localhost:8080", "public_urls.plan_bridge"),
        },
    }


def parse_inventory(text: str) -> dict:
    return normalise_inventory(parse_yaml_subset(text))


def load_inventory(path: str) -> dict:
    with open(path, "r", encoding="utf-8-sig") as fh:
        return parse_inventory(fh.read())


def parse_targets_override(text: str) -> dict:
    """PLAN_BRIDGE_TARGETS="sql1=10.0.0.11:1433,sql2=sql2.raf.com" -> {name: (host, port)}."""
    out: dict = {}
    for item in (text or "").split(","):
        item = item.strip()
        if not item:
            continue
        name, sep, addr = item.partition("=")
        name, addr = name.strip().lower(), addr.strip()
        host, _, port = addr.partition(":")
        if not sep or not NAME_RE.match(name) or not HOST_RE.match(host) or (port and not port.isdigit()):
            raise TargetsError(f"PLAN_BRIDGE_TARGETS: invalid entry {item!r} (expected name=host[:port])")
        out[name] = (host, _port(int(port) if port else None, 1433, "PLAN_BRIDGE_TARGETS " + name))
    if not out:
        raise TargetsError("PLAN_BRIDGE_TARGETS is set but lists no targets")
    return out
