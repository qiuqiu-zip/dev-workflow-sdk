from __future__ import annotations

import json
import socket
import sys


def request(path: str) -> dict:
    sock = socket.socket()
    sock.settimeout(5)
    result: dict = {"path": path}
    try:
        sock.connect(("127.0.0.1", 18766))
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode(
                "ascii"
            )
        )
        chunks = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
        text = b"".join(chunks).decode("utf-8", "replace")
        result["ok"] = text.startswith("HTTP/1.0 200") or text.startswith("HTTP/1.1 200")
        result["head"] = text[:1000]
    except Exception as exc:
        result["ok"] = False
        result["error"] = repr(exc)
    finally:
        sock.close()
    return result


def main() -> int:
    results = [request("/health"), request("/api/conversations")]
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all(item.get("ok") for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
