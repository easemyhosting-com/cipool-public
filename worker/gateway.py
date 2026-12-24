"""The outbound worker's only way out for jobs: an HTTPS proxy that opens allowed public names on port 443 and nothing
else. The runner container's own network has no route to the internet, the laptop or the local network.

The name a job asks for must also be the name in its TLS handshake: on an address shared by many sites, such as a CDN's,
the handshake is what selects the site."""
import ipaddress, os, re, socket, threading, time

PORT = 3128
MAX_CONNECTIONS = 256
IDLE_S = 900
HELLO_S = 15
MAX_HELLO = 65536
NAME = re.compile(r"(?!-)[a-z0-9-]{1,63}(\.[a-z0-9-]{1,63})+")
# What the GitHub runner itself needs, plus the npm and Python package registries. CIPOOL_ALLOW adds names.
ALLOW = """github.com api.github.com codeload.github.com ghcr.io .actions.githubusercontent.com
 .githubusercontent.com .pkg.github.com registry.npmjs.org pypi.org files.pythonhosted.org nodejs.org"""
# GitHub's storage for artifacts, caches and logs, as listed on https://api.github.com/meta (2026-12-24). Not a pattern:
# anyone can register a storage account with a similar name.
ALLOW += "".join(f" productionresultssa{n}.blob.core.windows.net" for n in (*range(20), *range(30, 50), *range(100, 200)))


def rules(text):
    """Allowed names: `host`, or `.suffix` for every name under it."""
    out = []
    for item in text.lower().replace(",", " ").split():
        if not re.fullmatch(r"\.?[a-z0-9-]+(\.[a-z0-9-]+)+", item):
            raise SystemExit(f"gateway: not a host name: {item}")
        out.append(re.compile(("[a-z0-9.-]+" if item.startswith(".") else "") + re.escape(item)))
    return out


def public_addresses(host):
    """Every address of `host`; [] unless all of them are public, None when the lookup fails."""
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        return None
    if not all(ipaddress.ip_address(a).is_global and not ipaddress.ip_address(a).is_multicast for a in found):
        return []
    return sorted(found)


def connect(addresses):
    """A connection to the first checked address that answers."""
    for address in addresses[:-1]:
        try:
            return socket.create_connection((address, 443), 10)
        except OSError:
            pass
    return socket.create_connection((addresses[-1], 443), 10)


def target(request, allowed):
    """The host of an allowed `CONNECT host:443`, else None."""
    parts = request.split(b"\r\n", 1)[0].decode("ascii", "replace").split(" ")
    if len(parts) != 3 or parts[0] != "CONNECT":
        return None
    host, _, port = parts[1].lower().rpartition(":")
    if port != "443" or not NAME.fullmatch(host) or not any(rule.fullmatch(host) for rule in allowed):
        return None
    return host


def server_name(data):
    """The name in a TLS ClientHello. None while `data` is an incomplete one; '' when it is anything else, names no
    server, or hides the real name (encrypted ClientHello)."""
    hello, at = b"", 0
    while len(hello) < 4 or len(hello) < 4 + int.from_bytes(hello[1:4], "big"):  # it may span several records
        head = data[at:at + 5]
        if head and head[0] != 22 or len(head) > 1 and head[1] != 3 or hello and hello[0] != 1:
            return ""
        size = int.from_bytes(head[3:5], "big")
        if len(head) == 5 and not 0 < size <= 16640:
            return ""
        if len(head) < 5 or len(data) < at + 5 + size:
            return None
        hello += data[at + 5:at + 5 + size]
        at += 5 + size
    if hello[0] != 1:
        return ""

    def field(source, start, width):
        """The bytes of a length-prefixed field, and where it ends."""
        end = start + width + int.from_bytes(source[start:start + width], "big")
        if start + width > len(source) or end > len(source):
            raise ValueError
        return source[start + width:end], end
    try:
        body, _ = field(hello, 1, 3)
        _, at = field(body, 34, 1)  # after the version and random: session ID
        _, at = field(body, at, 2)  # cipher suites
        _, at = field(body, at, 1)  # compression methods
        extensions, _ = field(body, at, 2)
        names, at = [], 0
        while at < len(extensions):
            kind = int.from_bytes(extensions[at:at + 2], "big")
            value, at = field(extensions, at + 2, 2)
            if kind == 0xFE0D:
                return ""
            if kind == 0:
                entries, _ = field(value, 0, 2)
                name, end = field(entries, 1, 2)
                if entries[0] != 0 or end != len(entries):
                    return ""
                names.append(name.decode("ascii").lower())
        return names[0] if len(names) == 1 else ""
    except (ValueError, IndexError):
        return ""


def read_hello(client, data):
    """Read until the ClientHello is complete. Returns (server name or '', everything read)."""
    limit = time.monotonic() + HELLO_S
    while (name := server_name(data)) is None:
        left = limit - time.monotonic()
        if left <= 0 or len(data) > MAX_HELLO:
            return "", data
        client.settimeout(left)
        more = client.recv(16384)
        if not more:
            return "", data
        data += more
    return name, data


def copy(source, sink, active):
    """Pass data one way. `active` holds the time of the last data in either direction: a long download is not idle."""
    while True:
        try:
            data = source.recv(65536)
        except TimeoutError:
            if time.monotonic() - active[0] >= IDLE_S:
                break
            continue
        except OSError:
            break
        if not data:
            break
        try:
            sink.sendall(data)
        except OSError:  # a timeout too: part of `data` may be gone, so going on would leave a hole in the stream
            break
        active[0] = time.monotonic()
    for side in (source, sink):
        try:
            side.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def serve(client, allowed):
    with client:
        try:
            client.settimeout(10)
            request = b""
            while b"\r\n\r\n" not in request:
                data = client.recv(4096)
                if not data or len(request) > 8192:
                    return
                request += data
            head, _, early = request.partition(b"\r\n\r\n")
            host = target(head, allowed)
            # Connect to an address that was checked, so a second lookup cannot return a private one.
            addresses = public_addresses(host) if host else []
            if addresses is None:
                print(f"gateway: could not look up {host}", flush=True)
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                return
            if not addresses:
                name = head.split(b"\r\n", 1)[0][:200].decode("ascii", "replace")
                print(f"gateway: refused {''.join(c for c in name if c.isprintable())}", flush=True)
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            named, early = read_hello(client, early)
            if named != host:
                print(f"gateway: refused a connection to {host} that asked for another server", flush=True)
                return
            try:
                upstream = connect(addresses)
            except OSError as error:
                print(f"gateway: could not connect to {host}: {error}", flush=True)
                return
            with upstream:
                client.settimeout(IDLE_S)
                upstream.settimeout(IDLE_S)
                upstream.sendall(early)
                active = [time.monotonic()]
                back = threading.Thread(target=copy, args=(upstream, client, active), daemon=True)
                back.start()
                copy(client, upstream, active)
                back.join()
        except OSError:
            pass


def main():
    allowed = rules(ALLOW + " " + os.environ.get("CIPOOL_ALLOW", ""))
    free = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def one(client):
        try:
            serve(client, allowed)
        finally:
            free.release()
    with socket.create_server(("0.0.0.0", PORT), backlog=128) as server:
        while True:
            client, _ = server.accept()
            if not free.acquire(blocking=False):
                client.close()
                continue
            threading.Thread(target=one, args=(client,), daemon=True).start()


if __name__ == "__main__":
    main()
