"""Synthetic read-only WebDAV (PROPFIND Depth:1 + GET) over a tiny sample vault, Basic auth."""

import base64, os
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote

USER, PW = os.environ.get("DAV_USER", "e2e"), os.environ.get("DAV_PASS", "e2e-pass")
VAULT = {
    "00-Inbox/welcome.md": "# Welcome\nSynthetic vault for the RITSU end-to-end test.\n",
    "05-Idea/ritsu-gateway.md": "# RITSU gateway idea\nOne door in front of every MCP server.\n",
    "10-Notes/netbox-tips.md": "# NetBox tips\nSites, racks and devices.\n",
}


def dirs():
    out = {""}
    for p in VAULT:
        parts = p.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            out.add("/".join(parts[:i]))
    return out


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _auth(self):
        want = "Basic " + base64.b64encode(f"{USER}:{PW}".encode()).decode()
        if self.headers.get("Authorization") != want:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="dav"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        return True

    def _rel(self):
        return unquote(self.path.split("?")[0]).strip("/")

    def do_PROPFIND(self):
        if not self._auth():
            return
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        rel = self._rel()
        D = dirs()
        if rel not in D and rel not in VAULT:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        def entry(p, isdir):
            href = "/" + quote(p) + ("/" if isdir and p else "") if p else "/"
            body = "" if isdir else VAULT[p]
            rt = (
                "<D:resourcetype><D:collection/></D:resourcetype>"
                if isdir
                else "<D:resourcetype/>"
            )
            ln = (
                ""
                if isdir
                else f"<D:getcontentlength>{len(body.encode())}</D:getcontentlength>"
            )
            return (
                f"<D:response><D:href>{href}</D:href><D:propstat><D:prop>{rt}{ln}"
                f"<D:getlastmodified>{formatdate(1700000000, usegmt=True)}</D:getlastmodified>"
                f'<D:getetag>"{abs(hash(p)) % 10**8}"</D:getetag></D:prop>'
                "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
            )

        items = [entry(rel, rel in D)]
        if rel in D:
            pre = rel + "/" if rel else ""
            for d in sorted(D):
                if d and d.startswith(pre) and "/" not in d[len(pre) :] and d != rel:
                    items.append(entry(d, True))
            for f in sorted(VAULT):
                if f.startswith(pre) and "/" not in f[len(pre) :]:
                    items.append(entry(f, False))
        xml = (
            '<?xml version="1.0"?><D:multistatus xmlns:D="DAV:">'
            + "".join(items)
            + "</D:multistatus>"
        )
        b = xml.encode()
        self.send_response(207)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if not self._auth():
            return
        rel = self._rel()
        if rel not in VAULT:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        b = VAULT[rel].encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/markdown")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("ETag", f'"{abs(hash(rel)) % 10**8}"')
        self.send_header("Last-Modified", formatdate(1700000000, usegmt=True))
        self.end_headers()
        self.wfile.write(b)

    do_HEAD = do_GET

    def do_PUT(self):
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_MKCOL = do_DELETE = do_PUT


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8000), H).serve_forever()
