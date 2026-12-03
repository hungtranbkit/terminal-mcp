"""Local mock SMTP server for the Dot attention-mail pilot sandbox.

Listens on 127.0.0.1 only, accepts plain SMTP (no AUTH, no relay) and
writes each received message to ``<dir>/<n>.eml`` plus a JSON line in
``<dir>/receipts.jsonl`` (envelope from/to, Message-ID, size). It never
forwards anything. ``--fail-first N`` answers the first N DATA commands
with 451 to exercise the outbox retry path.

    python scripts/dot_mock_smtp.py --port 2525 --dir /path/to/mock-inbox
"""
from __future__ import annotations

import argparse
import email
import json
import socketserver
import threading
from pathlib import Path


class _Handler(socketserver.StreamRequestHandler):
    def _reply(self, line: str) -> None:
        self.wfile.write((line + "\r\n").encode())

    def handle(self) -> None:
        server = self.server
        self._reply("220 dot-mock-smtp ready")
        mail_from, rcpt = None, []
        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            verb = line.split(" ", 1)[0].upper()
            if verb in ("EHLO", "HELO"):
                self._reply("250 dot-mock-smtp")
            elif verb == "MAIL":
                mail_from, rcpt = line.split(":", 1)[1].strip().strip("<>").split(">")[0], []
                self._reply("250 OK")
            elif verb == "RCPT":
                rcpt.append(line.split(":", 1)[1].strip().strip("<>").split(">")[0])
                self._reply("250 OK")
            elif verb == "DATA":
                with server.lock:
                    server.data_commands += 1
                    fail = server.data_commands <= server.fail_first
                self._reply("354 end with <CRLF>.<CRLF>")
                chunks = []
                while True:
                    part = self.rfile.readline()
                    if not part or part in (b".\r\n", b".\n"):
                        break
                    chunks.append(part[1:] if part.startswith(b"..") else part)
                if fail:
                    self._reply("451 mock temporary failure")
                    continue
                data = b"".join(chunks)
                with server.lock:
                    server.count += 1
                    number = server.count
                    (server.directory / f"{number}.eml").write_bytes(data)
                    message = email.message_from_bytes(data)
                    with (server.directory / "receipts.jsonl").open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"n": number, "envelope_from": mail_from,
                                             "envelope_to": rcpt,
                                             "message_id": message.get("Message-ID"),
                                             "event_id": message.get("X-TMCP-Event-Id"),
                                             "bytes": len(data)}) + "\n")
                self._reply(f"250 OK queued as mock-{number}")
            elif verb == "RSET":
                mail_from, rcpt = None, []
                self._reply("250 OK")
            elif verb == "NOOP":
                self._reply("250 OK")
            elif verb == "QUIT":
                self._reply("221 bye")
                return
            else:
                self._reply("502 not implemented")


class MockSmtpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, directory: str | Path, port: int = 0, fail_first: int = 0) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.fail_first = fail_first
        self.data_commands = 0
        self.count = 0
        self.lock = threading.Lock()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def start(self) -> "MockSmtpServer":
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=2525)
    parser.add_argument("--dir", required=True)
    parser.add_argument("--fail-first", type=int, default=0)
    args = parser.parse_args()
    server = MockSmtpServer(args.dir, args.port, args.fail_first)
    print(json.dumps({"listening": f"127.0.0.1:{server.port}", "dir": args.dir}), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
