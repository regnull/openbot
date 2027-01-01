"""The allowlisting egress proxy for the shell sandbox's `egress` network mode (#450).

The proxy is what makes an *enforceable* network policy possible. A container on a plain Docker bridge
can reach the host, the LAN and OpenBot's own API (a bridge is a route to everything the host can
reach); no Docker option closes that. A container on an **internal** network cannot — the kernel gives
it no route off the network — but then it cannot reach GitHub either. So the container joins an
internal network the proxy is also on, and the proxy is what has a route out (it is also attached to a
normal bridge). The manager points the command's tools at the proxy with `http_proxy`/`https_proxy`.
That is the only route out, and not because anything redirects: on an `--internal` network Docker's
embedded DNS (`127.0.0.11`) is all `/etc/resolv.conf` holds, and **name resolution simply fails** from
inside the container, so a command that ignores the proxy variables still cannot resolve an allowed
host, let alone reach one.

The network is not a per-thread isolation boundary: every egress-mode thread's container is on it too,
so a command can reach a sibling thread's address directly, without the proxy and with no `BLOCKED`
line. What the network confines is the *outside* (host, LAN, OpenBot's API); isolating threads from each
other would need a network per thread and is not built here.

Policy, in order:

* A `CONNECT host:port` (or a plain HTTP `Host:`) is refused unless the host is in the allowlist. A
  configured name matches a host exactly or as a parent domain, so `github.com` allows `api.github.com`.
* The host is then resolved, **every** address is checked, and the connection is made to a checked
  address — so a name that resolves to a private, loopback, link-local or otherwise non-public address
  is refused even if it is in the allowlist, and a DNS answer that changes between resolution and
  connection cannot smuggle a private address through (DNS rebinding).
* The upstream connection itself comes from the proxy's own bridge attachment, not from the command's
  container, so the command's network namespace still has no route.

This module is the proxy's *source*. It is sent to the daemon as `python -c <source>` (the container
mode already runs everything with the configured image, and `python:3.14-bookworm` — the default — and
any image that can run the command has python3 only if it has it; the daemon side picks the interpreter
and this file is the program). It has no third-party imports and no dependencies beyond the standard
library, and it is unit-tested in-process by `tests/test_shell_egress_proxy.py` — the parts that need
no network: allowlist matching, the address check, and the decision function the socket loop calls.
"""
from __future__ import annotations

import ipaddress

# Ports a CONNECT tunnel may target. 443 is HTTPS; the git and rsync-over-ssh cases use 22 (github.com
# answers on it), 9418 is git's own protocol. Anything else — 25, 5432, 6379, the Docker API on 2375 —
# is refused so a command cannot use an allowed host as a tunnel to a service neither side allowed.
ALLOWED_PORTS = (22, 443, 9418)

# A request line or header longer than this is not something a browser or git sends; it is a probe.
MAX_LINE = 8192


def allowed_host(host: str, allow_hosts: tuple[str, ...]) -> bool:
    """Whether `host` is in the allowlist, exactly or as a subdomain of a listed name. A leading dot
    or a trailing dot in the list entry is ignored; a host is lowercased first, because DNS is
    case-insensitive and `GITHUB.COM` is the same destination as `github.com`.

    The suffix test is on a whole label (`.github.com`), not a bare `endswith`: `notgithub.com` ends
    with `github.com` as a string but is a different host."""
    name = host.strip().lower().strip(".")
    if not name:
        return False
    for entry in allow_hosts:
        candidate = entry.strip().lower().strip(".")
        if not candidate:
            continue
        if name == candidate or name.endswith(f".{candidate}"):
            return True
    return False


def public_address(address: str) -> bool:
    """Whether an IP the proxy resolved is one a sandboxed command may reach: a *global* address only.

    `is_global` is the single test that covers the whole refuse-list at once — loopback (OpenBot's own
    API), RFC1918 and link-local (the LAN and the cloud metadata endpoint), the Docker bridge gateways,
    and the IPv6 equivalents. A reserved or documentation range is not a destination either."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    return parsed.is_global


def decide(host: str, port: int, allow_hosts: tuple[str, ...]) -> tuple[bool, str]:
    """The whole policy for one connection, as a decision plus the line to log and (for a refusal) to
    hand back to the command. Refusing with a reason is the point: the bot sees what was blocked and
    why, not a bare connection error (acceptance criterion 4)."""
    if not host:
        return False, "no host in the request"
    if not allowed_host(host, allow_hosts):
        return False, (f"host {host!r} is not in the shell sandbox egress allowlist "
                       f"(allowed: {', '.join(sorted(allow_hosts))})")
    if port not in ALLOWED_PORTS:
        return False, (f"port {port} on {host!r} is not allowed (the sandbox permits only "
                       f"{', '.join(str(p) for p in ALLOWED_PORTS)})")
    return True, f"allowed {host}:{port}"


def resolve_public(host: str, port: int) -> tuple[str | None, str]:
    """Resolve `host` and return one address that passed the public-address check, or the reason none
    did. Every resolved address is checked and any non-public one refuses the whole request: a name
    that resolves to both a public and a private address must not be reachable just because the public
    answer was tried, and connecting to a *checked* address is what closes the rebinding window."""
    import socket

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        return None, f"could not resolve {host!r}: {e}"
    addresses = []
    for info in infos:
        address = info[4][0]
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        return None, f"{host!r} did not resolve to any address"
    for address in addresses:
        if not public_address(address):
            return None, (f"{host!r} resolves to {address}, which is not a public address; the sandbox "
                          "does not reach the host, private networks or OpenBot's own API")
    return addresses[0], f"{host} -> {', '.join(addresses)}"


def main(argv: list[str] | None = None) -> int:
    """Serve the proxy. `--allow HOST[,HOST]`, `--port N`. One thread per connection; a CONNECT tunnel
    is relayed byte for byte after the check, so TLS is end-to-end and the proxy reads no payload."""
    import argparse
    import socket
    import threading

    parser = argparse.ArgumentParser(description="shell sandbox egress proxy")
    parser.add_argument("--allow", default="")
    parser.add_argument("--port", type=int, default=8888)
    parser.add_argument("--max-conns", type=int, default=256)
    args = parser.parse_args(argv)
    allow_hosts = tuple(h.strip() for h in args.allow.split(",") if h.strip())

    def log(message: str) -> None:
        # stdout, so `docker logs` shows it and the manager can read it back for the bot.
        print(message, flush=True)

    def relay(source, sink) -> None:
        try:
            while True:
                chunk = source.recv(65536)
                if not chunk:
                    break
                sink.sendall(chunk)
        except OSError:
            pass
        finally:
            try:
                sink.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def read_line(stream) -> bytes | None:
        return stream.readline(MAX_LINE)

    def handle(client: socket.socket, peer: str) -> None:
        client.settimeout(30)
        client_addr = f"{peer}:{client.getpeername()[1]}"
        stream = client.makefile("rb")
        try:
            request = read_line(stream)
            if not request:
                return
            parts = request.split()
            if len(parts) < 2:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                return
            method, target = parts[0].decode("latin-1").upper(), parts[1].decode("latin-1")
            headers = []
            while True:
                line = read_line(stream)
                if line in (b"\r\n", b"\n", b""):
                    break
                headers.append(line)
            if method == "CONNECT":
                host, _, port_text = target.partition(":")
            else:
                # Plain HTTP: the destination is the Host header.
                host, _, port_text = next((h.decode("latin-1").split(":", 1)[1].strip()
                                           for h in headers
                                           if h.lower().startswith(b"host:")), "").partition(":")
            try:
                port = int(port_text) if port_text else (443 if method == "CONNECT" else 80)
            except ValueError:
                port = 0
            ok, why = decide(host, port, allow_hosts)
            if not ok:
                log(f"BLOCKED {client_addr} {why}")
                client.sendall(f"HTTP/1.1 403 Forbidden\r\nContent-Length: {len(why)}\r\n\r\n{why}".encode())
                return
            address, resolved = resolve_public(host, port)
            if address is None:
                log(f"BLOCKED {client_addr} {resolved}")
                client.sendall(f"HTTP/1.1 403 Forbidden\r\nContent-Length: {len(resolved)}\r\n\r\n{resolved}".encode())
                return
            upstream = socket.create_connection((address, port), 15)
            log(f"ALLOWED {client_addr} {host}:{port} via {resolved}")
            if method == "CONNECT":
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                upstream.sendall(request + b"".join(headers))
            thread = threading.Thread(target=relay, args=(upstream, client), daemon=True)
            thread.start()
            relay(client, upstream)
        except (OSError, ValueError) as e:
            log(f"BLOCKED connection from the sandbox failed: {e}")
        finally:
            try:
                client.close()
            except OSError:
                pass

    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", args.port))
    server.listen(args.max_conns)
    log(f"egress proxy listening on :{args.port}; allowed hosts: {', '.join(allow_hosts)}")
    while True:
        client, peer_addr = server.accept()
        # The client's address is part of every line: the proxy is one container shared by every
        # thread on the network, and the manager reads these lines back to tell a thread what *it* had
        # blocked. Without the address the note would report another thread's refusals.
        threading.Thread(target=handle, args=(client, peer_addr[0]), daemon=True).start()


if __name__ == "__main__":
    raise SystemExit(main())
