#!/usr/bin/env python3
"""Tests for remote_hosts.py.

Run: python3 claude/skills/verify-change/scripts/test_remote_hosts.py

Every fixture is a temp .env file. SECRET-* marks text that must never reach the output.
"""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "remote_hosts.py")
results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f"  [{detail}]" if not ok and detail else ""))


def run(td, text, *extra):
    path = os.path.join(td, ".env")
    with open(path, "w") as fh:
        fh.write(text)
    r = subprocess.run([sys.executable, SCRIPT, path, *extra], capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def main():
    with tempfile.TemporaryDirectory() as td:
        rc, out = run(td, "DATABASE_URL=postgres://u:SECRET-PW@localhost:5432/app\n"
                          "REDIS_URL=redis://127.0.0.1:6379/0\nDB_HOST=db\n"
                          "API_BASE=http://host.docker.internal:3000\n")
        check("1. local URLs, a compose service and loopback pass with exit 0", rc == 0, out)
        check("2. the output names key and host, never userinfo",
              "DATABASE_URL localhost" in out and "SECRET" not in out, out)

        rc, out = run(td, "DATABASE_URL='postgres://admin:SECRET-PW@prod-db.example.com/app'\n")
        check("3. a remote URL exits 1 and names the host",
              rc == 1 and "DATABASE_URL prod-db.example.com remote" in out and "SECRET" not in out, out)

        rc, out = run(td, "export DB_HOST=prod-db.example.com\nPGHOST=\"pg.example.com\"\n")
        check("4. bare host keys, export and quotes included, are checked",
              rc == 1 and "DB_HOST prod-db.example.com" in out and "PGHOST pg.example.com" in out, out)

        rc, out = run(td, "SMTP_SERVER_PASSWORD=SECRET-pw\nREDIS_HOST_PASSWORD=SECRET-def\n"
                          "MCP_SERVER_TOKEN=SECRET-tok\nSTRIPE_KEY=SECRET-sk\n")
        check("5. credential keys are never selected or printed", rc == 0 and "SECRET" not in out, out)

        rc, out = run(td, "WEBHOOK=https://api.example.com?api_key=SECRET-q\n")
        check("6. a query string never reaches the output; the host does",
              rc == 1 and "WEBHOOK api.example.com" in out and "SECRET" not in out, out)

        rc, out = run(td, "DATABASE_URL=postgres://u:p@localhost/app?x=a@evil.example.com\n")
        check("7. an @ past the authority fails closed, never naming a host",
              rc == 1 and "evil" not in out and "DATABASE_URL <unparseable> remote" in out, out)

        rc, out = run(td, "KAFKA_BOOTSTRAP_SERVERS=localhost:9092,kafka.prod.example.com:9092\n"
                          "MONGO_URL=mongodb://u:SECRET-PW@localhost,mongo.prod.example.com/db\n")
        check("8. every host in a list is checked",
              rc == 1 and "kafka.prod.example.com" in out and "mongo.prod.example.com" in out
              and "SECRET" not in out, out)

        rc, out = run(td, "DATABASE_URL=${DB_URL}\nREDIS_URL=redis://[::1]:6379\n")
        check("9. an unresolvable value stops the step; bracketed IPv6 loopback passes",
              rc == 1 and "DATABASE_URL <unparseable> remote" in out and "REDIS_URL ::1" in out, out)

        rc, out = run(td, "# DATABASE_URL=postgres://prod.example.com/app\n\nFOO=bar\n")
        check("10. comments, blank lines and unrelated keys are ignored", rc == 0 and out == "", out)

        rc, out = run(td, "not a line\nDB_HOST=localhost # SECRET-comment\nCACHE_SERVERS=a,,b\n"
                          "EMPTY_HOST=\nV6_URL=redis://[::1\nBAD_HOST=[zz]:1\n")
        check("12. inline comments, empty list items and malformed lines are handled; "
              "empty or broken values stop the step",
              rc == 1 and "DB_HOST localhost local" in out and "CACHE_SERVERS b local" in out
              and "EMPTY_HOST <unparseable> remote" in out and "V6_URL <unparseable> remote" in out
              and "BAD_HOST <unparseable> remote" in out and "SECRET" not in out, out)

        rc, out = run(td, "DATABASE_URL=postgres://admin:p#x@prod-db.example.com/app\n"
                          "DB_HOST=admin:p?x@prod-db.example.com\n"
                          "PORT_URL=postgres://admin:pw@localhost:notaport/app\n"
                          "FRAG_URL=postgres://admin:hunter@SECRET-frag#1@prod-db.example.com/app\n")
        check("13. an unencoded @, #, ? or / in a password never passes part of it off as the host",
              rc == 1 and "admin" not in out and "SECRET" not in out
              and out.count("<unparseable> remote") == 4, out)

        rc, out = run(td, "DATABASE_URL=postgres://u:p1,SECRET-mid,p3@prod.example.com/app\n"
                          "MONGO_URL=mongodb://u:pw@localhost,127.0.0.1/db\n")
        check("19. a comma in the userinfo fails closed; a multi-host list after the @ still parses",
              rc == 1 and "SECRET" not in out and "DATABASE_URL <unparseable> remote" in out
              and "MONGO_URL localhost local" in out and "MONGO_URL 127.0.0.1 local" in out, out)

        rc, out = run(td, "MONGO_CONN=mongodb://u:p@localhost,evil.example.com\n"
                          "PG_CONN=postgres://user:pa,SECRET-ss\n")
        check("20. a multi-host URL never passes on its first host alone; a broken part hides the rest",
              rc == 1 and "MONGO_CONN <unparseable> remote" in out and "localhost" not in out
              and "PG_CONN <unparseable> remote" in out and "SECRET" not in out, out)

        rc, out = run(td, "SECRET_KEY=abc://SECRET-leak99\nAPI_TOKEN=https://SECRET-tok@x\n"
                          "DB_PASSWORD=postgres://SECRET-pw\n")
        check("18. a key named for a credential is never checked, even when its value holds ://",
              rc == 0 and out == "", out)

        rc, out = run(td, "A_HOST=127.evil.example.com\nB_HOST=167772165\nC_HOST=0x7f000001\n"
                          "D_HOST=127.0.0.2\nE_HOST=0.0.0.0\n")
        check("14. only real loopback addresses are local; integer and hex hosts are remote",
              rc == 1 and "A_HOST 127.evil.example.com remote" in out
              and "B_HOST 167772165 remote" in out and "C_HOST 0x7f000001 remote" in out
              and "D_HOST 127.0.0.2 local" in out and "E_HOST 0.0.0.0 local" in out, out)

        rc, out = run(td, "CALLBACKS=https://localhost,SECRET-CLIENT\nHOOKS=https://localhost,http://127.0.0.1\n")
        check("15. a key picked only for its :// fails closed on mixed parts, never printing them",
              rc == 1 and "CALLBACKS <unparseable> remote" in out and "SECRET" not in out
              and "HOOKS localhost local" in out and "HOOKS 127.0.0.1 local" in out, out)

        rc, out = run(td, "https://u:SECRET-PW@h/x?u=http://y\n")
        check("16. a line whose key is not an identifier is skipped, never printed",
              rc == 0 and "SECRET" not in out, out)

        missing = os.path.join(td, "nope.env")
        present = os.path.join(td, ".env")
        r = subprocess.run([sys.executable, SCRIPT, missing, present], capture_output=True, text=True)
        check("11. a missing file is named on stderr and skipped when another was read",
              r.returncode == 0 and "nope.env" in r.stderr, r.stderr)
        r = subprocess.run([sys.executable, SCRIPT, missing], capture_output=True, text=True)
        check("17. when no file could be read, exit 1", r.returncode == 1, r.stderr)

    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
