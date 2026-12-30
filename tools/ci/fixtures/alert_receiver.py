"""T18 only. Stand-in HTTPS receiver and independently stoppable Laravel listener."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import ssl
import threading
import time


class Endpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.server.server_port != 80 or self.path != "/api/system/scheduler/metrics":
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(b"scheduler_ok 1\n")

    def do_POST(self):
        external = self.server.server_port == 8443
        path, token = ("/notify", "outside") if external else ("/api/alerts/webhook", "inside")
        if self.path != path or self.headers.get("Authorization") != "Bearer " + token:
            print("invalid destination or credentials", flush=True)
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        for alert in data["alerts"]:
            labels = alert["labels"]
            note = alert["annotations"]
            print(json.dumps([time.time(), "external" if external else "laravel",
                              labels.get("site"), labels["alertname"], alert["status"],
                              note.get("observed_at"), bool(note.get("action"))]), flush=True)
        self.send_response(200)
        self.end_headers()


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/certs/server.crt", "/certs/server.key")
receiver = ThreadingHTTPServer(("", 8443), Endpoint)
receiver.socket = context.wrap_socket(receiver.socket, server_side=True)
threading.Thread(target=receiver.serve_forever, daemon=True).start()

while True:
    with ThreadingHTTPServer(("", 80), Endpoint) as laravel:
        laravel.timeout = 0.2
        while not Path("/tmp/stop-laravel").exists():
            laravel.handle_request()
    while Path("/tmp/stop-laravel").exists():
        time.sleep(0.2)
