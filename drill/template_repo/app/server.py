"""Minimal pure-stdlib HTTP server exposing store inventory API and static UI."""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .inventory import InventoryStore

DEFAULT_UI_DIR = Path(__file__).resolve().parent.parent / "ui"


def _make_handler(store: InventoryStore, ui_dir: Path) -> type[BaseHTTPRequestHandler]:
    class InventoryHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", raw)

        def _caller_role(self) -> str:
            return (self.headers.get("X-User-Role") or "clerk").strip()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            store_code = qs.get("store_code", [None])[0]

            if parsed.path == "/ui/index.html":
                html_path = ui_dir / "index.html"
                if not html_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "ui page not found"})
                    return
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_path.read_bytes())
                return

            if parsed.path == "/api/inventory/items":
                items = [item.to_dict() for item in store.list_items(store_code=store_code)]
                self._send_json(HTTPStatus.OK, {"items": items})
                return

            if parsed.path == "/api/inventory/summary":
                self._send_json(HTTPStatus.OK, {"stores": store.summarize_by_store()})
                return

            if parsed.path == "/api/inventory/export":
                fmt = (qs.get("format", ["json"])[0] or "json").strip().lower()
                role = self._caller_role()
                try:
                    if fmt == "csv":
                        csv_text = store.export_csv(store_code=store_code, role=role)
                        self._send_bytes(HTTPStatus.OK, "text/csv; charset=utf-8", csv_text.encode("utf-8"))
                    else:
                        json_text = store.export_json(store_code=store_code, role=role)
                        self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", json_text.encode("utf-8"))
                except PermissionError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {parsed.path}"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/api/inventory/items":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {parsed.path}"})
                return
            length = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(length) if length > 0 else b""
            try:
                data = json.loads(raw_body.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("JSON body must be an object")
                item = store.add_item(
                    sku=data.get("sku", ""),
                    name=data.get("name", ""),
                    store_code=data.get("store_code", ""),
                    quantity=data.get("quantity", -1),
                    unit_price=data.get("unit_price", ""),
                    role=self._caller_role(),
                )
            except PermissionError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
                return
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.CREATED, item.to_dict())

    return InventoryHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    store: InventoryStore | None = None,
    ui_dir: Path | None = None,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to the given host/port."""
    active_store = store if store is not None else InventoryStore()
    active_ui = ui_dir if ui_dir is not None else DEFAULT_UI_DIR
    return ThreadingHTTPServer((host, port), _make_handler(active_store, active_ui))


def main() -> None:
    server = create_server("127.0.0.1", 8080)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
