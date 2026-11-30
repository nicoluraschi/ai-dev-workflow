#!/usr/bin/env python3
"""remote_hosts: does the app's env point anywhere but this machine?

    python3 remote_hosts.py .env .env.development ...

Reads the given dotenv files and prints one line per host found: `KEY host local|remote`. Exit 1
when any host is remote or cannot be parsed, or when none of the files could be read; else 0.
A missing file is named on stderr and skipped.

Only hosts are printed, never a value: userinfo, ports, paths and queries are dropped, and a
value that does not parse to a clean host prints as `<unparseable>`, alone: one broken part
hides the others. A key is checked when its name ends in a host-like suffix, or when its value
holds `://` (then every comma-separated part must hold one, else `<unparseable>`). A key
ending in a credential word never matches, and a line whose key is not an identifier is skipped.
"""
import ipaddress
import re
import sys
from urllib.parse import urlsplit

HOST_SUFFIXES = ("HOST", "HOSTNAME", "HOSTS", "SERVER", "SERVERS", "ADDR", "ADDRESS", "URL",
                 "URI", "DSN")
CREDENTIAL_SUFFIXES = ("KEY", "SECRET", "TOKEN", "PASSWORD", "PASS", "PWD", "AUTH", "CREDENTIALS")
KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
HOST_CHARS = re.compile(r"[A-Za-z0-9.-]+\Z")
IPV6_CHARS = re.compile(r"[0-9A-Fa-f:.]+\Z")
UNPARSEABLE = "<unparseable>"


def entries(text):
    """(key, value) pairs of a dotenv text; comments, blanks and malformed lines are skipped."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if not KEY.match(key):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        out.append((key, value))
    return out


def by_name(key):
    return any(key.upper().endswith(s) for s in HOST_SUFFIXES)


def clean(host):
    if host and (HOST_CHARS.match(host) or IPV6_CHARS.match(host)):
        return host
    return UNPARSEABLE


def authority(part):
    """The `user:pw@host:port` part, or None when any `@` follows the first `/`, `?` or `#`.

    Such an `@` may belong to a password holding an unencoded delimiter, and then the real host
    is past it: fail closed rather than guess.
    """
    head, _, rest = (re.split(r"([/?#])", part, maxsplit=1) + ["", ""])[:3]
    return None if "@" in rest else head


def bare_host(part):
    """Host of `user:pw@host:port/path?q`, or UNPARSEABLE."""
    head = authority(part)
    if head is None:
        return UNPARSEABLE
    head = head.rsplit("@", 1)[-1]
    if head.startswith("["):
        host = head[1:].split("]", 1)[0]
        return host if host and IPV6_CHARS.match(host) else UNPARSEABLE
    return clean(head.split(":", 1)[0])


def url_host(part):
    after = part.partition("://")[2]
    if authority(after) is None:
        return UNPARSEABLE
    try:
        split = urlsplit(part)
        split.port  # raises on a port that is not a number
        return clean(split.hostname)
    except ValueError:
        return UNPARSEABLE


def hosts(key, value):
    if "," in value.rpartition("@")[0]:
        return [UNPARSEABLE]  # a comma in the userinfo: splitting would print part of a password
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if not by_name(key) and not all("://" in p for p in parts):
        return [UNPARSEABLE]  # a host list or other data: no way to tell, so print nothing of it
    found = [url_host(p) if "://" in p else bare_host(p) for p in parts]
    if not found or UNPARSEABLE in found:
        return [UNPARSEABLE]  # one broken part may hold a password fragment in the next
    return found


def is_local(host):
    if host == UNPARSEABLE:
        return False
    host = host.lower()
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_unspecified
    except ValueError:
        pass
    if host.isdigit() or host.startswith("0x"):
        return False  # an integer or hex IPv4 the resolver would accept
    return (host in ("localhost", "host.docker.internal") or host.endswith(".localhost")
            or "." not in host)  # a compose service name


def main(paths):
    read_any = remote = False
    for path in paths:
        try:
            with open(path) as fh:
                text = fh.read()
        except FileNotFoundError:
            print(f"remote_hosts: {path} not found, skipped", file=sys.stderr)
            continue
        read_any = True
        for key, value in entries(text):
            if key.upper().endswith(CREDENTIAL_SUFFIXES) or not (by_name(key) or "://" in value):
                continue
            for host in hosts(key, value):
                local = is_local(host)
                remote = remote or not local
                print(f"{key} {host} {'local' if local else 'remote'}")
    return 1 if remote or not read_any else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
