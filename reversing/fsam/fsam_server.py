# on an unrooted router:
# dump /tmp/cert/fullchain.pem from another BHRx router and throw it into this dir
# point sonx-fp.mediasearch.verizon.com to this server via a custom dns server (e.g. adguard home)
# setting a custom host override in the dedicated "dns server" panel doesn't work
# this works because CURLOPT_SSL_VERIFYHOST is 0 in arc_cloud and the cert bundle trusts Fios BHR CA,
# which every router has a router-specific cert for that's allowed to do server auth for some reason
# (no, the non-unique myfiosgateway.com cert doesn't work for this)
# (no, emudhra also doesn't work for this)

# otherwise, on a rooted router:
# set SSL to False, then run this on the router:
# uci set arc_cloud.cloud.ARC_OWL_CLOUD_FSAM_URL='http://<ip>:18080'

# you can also log non-fsam verizon stuff from arc_cloud by redirecting sonx.mediasearch.verizon.com too
# or on a rooted router:
# uci set arc_cloud.cloud.ARC_OWL_CLOUD_Broker_Address='http://<ip>'
# uci set arc_cloud.cloud.ARC_OWL_CLOUD_Broker_Port='18080'


import hashlib
import http.client
import json
import socket
import ssl
import sys
import zlib
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SSL = True
PASSTHROUGH = True

LISTEN = ("0.0.0.0", 55668 if SSL else 18080)
UPSTREAM = "sonx-fp.mediasearch.verizon.com"

CAPTURE_DIR = Path("captures")

class DirectHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, address, **kwargs):
        super().__init__(host, **kwargs)
        self.address = address

    def connect(self):
        sock = socket.create_connection((self.address, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


def forward_headers(headers):
    skip = {"connection", "keep-alive", "transfer-encoding", "content-length",
            "proxy-connection", "proxy-authenticate", "proxy-authorization", "te", "trailer", "upgrade"}
    for name, value in headers:
        if name.lower() == "connection":
            skip.update(part.strip().lower() for part in value.split(","))
    return [(k, v) for k, v in headers if k.lower() not in skip]


def forward_request(method, path, headers, body):
    # oops! redirecting dns is one of the ways to set this up, so time to manually contact a dns server instead
    dns = DirectHTTPSConnection("cloudflare-dns.com", "1.1.1.1", timeout=30)
    try:
        dns.request("GET", f"/dns-query?name={UPSTREAM}&type=A",
                    headers={"Accept": "application/dns-json"})
        response = dns.getresponse()
        answer = json.loads(response.read())
        if response.status != 200 or answer.get("Status") != 0:
            raise OSError("Upstream DNS lookup failed")
        address = next((r["data"] for r in answer.get("Answer", []) if r["type"] == 1), None)
        if address is None:
            raise OSError("No upstream A record")
        socket.inet_pton(socket.AF_INET, address)
    finally:
        dns.close()

    # for some reason, sonx-fp needs the Fios BHR CA
    context = ssl.create_default_context(cafile=Path(__file__).with_name("fios_ca.crt"))
    conn = DirectHTTPSConnection(UPSTREAM, address, port=55668, context=context, timeout=30)
    try:
        conn.putrequest(method, path, skip_accept_encoding=True)
        for name, value in forward_headers(headers):
            if name.lower() != "host":
                conn.putheader(name, value)
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        response = conn.getresponse()
        return response.status, response.reason, response.getheaders(), response.read()
    finally:
        conn.close()


class FSAMHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        self._handle_request()

    def do_GET(self):
        self._handle_request()

    def _handle_request(self):
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self.send_error(501, "Chunked requests are not supported")
            return

        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)

        now = datetime.now(UTC)
        stamp = now.strftime("%Y%m%dT%H%M%S.%fZ")
        digest = hashlib.sha256(body).hexdigest()

        safe_path = self.path.split("?", 1)[0].strip("/").replace("/", "_").replace(".", "_") or "root"
        stem = str(CAPTURE_DIR / f"{stamp}_{safe_path}_{digest[:12]}")
        Path(stem + ".headers").write_text(
            f"{self.requestline}\n{self.headers.as_string()}", encoding="utf-8"
        )

        Path(stem + ".body").write_bytes(body)

        print(f"\n{now.isoformat()}")
        print(f"{self.command} {self.path}")
        print(f"compressed: {len(body)} bytes")
        print(f"sha256: {digest}")

        if body:
            try:
                raw = zlib.decompress(body)

                # arc_cloud appears to compress the null terminator too?
                json_bytes = raw.rstrip(b"\x00")

                try:
                    obj = json.loads(json_bytes)
                    Path(stem + ".json").write_text(
                        json.dumps(obj, indent=2),
                        encoding="utf-8",
                    )
                    print(json.dumps(obj, indent=2))
                except Exception as e:
                    print(f"decoded body isn't JSON: {e}")
            except Exception as e:
                print(f"zlib decode failed: {e}")

        msg = b'{"result":"OK"}'
        status, reason, headers = 200, "OK", []

        if PASSTHROUGH:
            try:
                status, reason, headers, msg = forward_request(
                    self.command, self.path, list(self.headers.items()), body)
            except (OSError, ValueError, http.client.HTTPException) as e:
                Path(stem + ".error.txt").write_text(str(e), encoding="utf-8")
                print(f"upstream failed: {e}")
                status, reason, msg = 502, "Bad Gateway", b'{"error":"upstream failed"}'
            Path(stem + ".response.headers").write_text(
                f"HTTP/1.1 {status} {reason}\n" + "".join(f"{k}: {v}\n" for k, v in headers),
                encoding="utf-8")
            Path(stem + ".response.body").write_bytes(msg)
            print(f"response: {status}, {len(msg)} bytes")

        self.send_response_only(status, reason)
        for name, value in forward_headers(headers):
            self.send_header(name, value)
        if status not in (204, 304):
            self.send_header("Content-Length", str(len(msg)))
        self.end_headers()
        self.wfile.write(msg)

    def log_message(self, format, *args):
        # shut up BaseHTTPRequestHandler's logging
        pass


if __name__ == "__main__":
    CAPTURE_DIR.mkdir(exist_ok=True)
    server = ThreadingHTTPServer(LISTEN, FSAMHandler)
    if SSL:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain("fullchain.pem")
        server.socket = context.wrap_socket(server.socket, server_side=True)

    print(f"listening on {'https' if SSL else 'http'}://{LISTEN[0]}:{LISTEN[1]}")
    server.serve_forever()
