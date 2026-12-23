"""The outbound worker's only way out for jobs: an HTTPS proxy that opens allowed public names on port 443 and nothing
else. The runner container's own network has no route to the internet, the laptop or the local network."""
import ipaddress, os, re, socket, threading

PORT = 3128
MAX_CONNECTIONS = 256
IDLE_S = 900
NAME = re.compile(r"(?!-)[a-z0-9-]{1,63}(\.[a-z0-9-]{1,63})+")
# What the GitHub runner itself needs, plus the npm and Python package registries. CIPOOL_ALLOW adds names.
ALLOW = """github.com api.github.com codeload.github.com ghcr.io .actions.githubusercontent.com
 .githubusercontent.com .pkg.github.com productionresultssa*.blob.core.windows.net
 registry.npmjs.org pypi.org files.pythonhosted.org nodejs.org"""


def rules(text):
    """Allowed names: `host`, `.suffix` for every name under it, or `prefix*rest` where * stands for digits."""
    out = []
    for item in text.lower().replace(",", " ").split():
        if not re.fullmatch(r"\.?[a-z0-9-]+\*?(\.[a-z0-9-]+)+", item):
            raise SystemExit(f"gateway: not a host name: {item}")
        pattern = re.escape(item).replace(r"\*", "[0-9]+")
        out.append(re.compile(r"[a-z0-9.-]+" + pattern if item.startswith(".") else pattern))
    return out


def public_address(host):
    """One address for `host`, or None unless every address it has is a public one."""
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        return None
    if not found or not all(ipaddress.ip_address(a).is_global and not ipaddress.ip_address(a).is_multicast for a in found):
        return None
    return sorted(found)[0]


def target(request, allowed):
    """The host of an allowed `CONNECT host:443`, else None."""
    parts = request.split(b"\r\n", 1)[0].decode("ascii", "replace").split(" ")
    if len(parts) != 3 or parts[0] != "CONNECT":
        return None
    host, _, port = parts[1].lower().rpartition(":")
    if port != "443" or not NAME.fullmatch(host) or not any(rule.fullmatch(host) for rule in allowed):
        return None
    return host


def copy(source, sink):
    try:
        while data := source.recv(65536):
            sink.sendall(data)
    except OSError:
        pass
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
            # Connect to the address that was checked, so a second lookup cannot return a private one.
            address = public_address(host) if host else None
            if not address:
                name = head.split(b"\r\n", 1)[0][:200].decode("ascii", "replace")
                print(f"gateway: refused {''.join(c for c in name if c.isprintable())}", flush=True)
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            with socket.create_connection((address, 443), 10) as upstream:
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                client.settimeout(IDLE_S)
                upstream.settimeout(IDLE_S)
                if early:
                    upstream.sendall(early)
                back = threading.Thread(target=copy, args=(upstream, client), daemon=True)
                back.start()
                copy(client, upstream)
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
