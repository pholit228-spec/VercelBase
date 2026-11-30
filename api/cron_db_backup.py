from http.server import BaseHTTPRequestHandler
import json
import traceback

from db_backup import run_hourly_backup


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        self._run()

    def do_GET(self):
        self._run()

    def _run(self):
        print("[scheduled-backup] START", flush=True)
        try:
            result = run_hourly_backup()
            print(f"[scheduled-backup] SUCCESS: {result}", flush=True)
            payload = {"ok": True, **result}
            self.send_response(200)
        except Exception as exc:
            print(f"[scheduled-backup] FAILED: {exc}", flush=True)
            traceback.print_exc()
            payload = {"ok": False, "error": str(exc)}
            self.send_response(500)

        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    pass
