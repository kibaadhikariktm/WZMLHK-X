"""Temporary Heroku maintenance endpoint while startup updates are prepared."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from os import environ


class MaintenanceHandler(BaseHTTPRequestHandler):
    def unavailable(self):
        self.send_response(503)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Retry-After", "10")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b"Bot is starting. Please try again shortly.\n")

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = unavailable

    def log_message(self, *_):
        pass


class MaintenanceServer(HTTPServer):
    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(3)
        return conn, addr


if __name__ == "__main__":
    with MaintenanceServer(("0.0.0.0", int(environ["PORT"])), MaintenanceHandler) as server:
        print("Startup maintenance endpoint listening", flush=True)
        server.serve_forever()
