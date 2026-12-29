"""History domain HTTP handlers (routing and access guards stay in web_ui)."""
from __future__ import annotations
import sqlite3
from urllib.parse import parse_qs


def history_handler(
    *,
    history_store_path,
    history_page,
    audit_path,
    bootstrap,
    client_names,
    issue_approval,
    _operator_page,
    _subpage,
):
    """Bind route dependencies for each server instance."""
    class HistoryHandler:
        def _history_measurements(self, url, path):
            if not self._require_operator():
                return
            if not history_store_path:
                self.send_error(404)
                return
            from .history_store import Store
            from .history_metrics import render
            from .history import stamp
            try:
                query = parse_qs(url.query, strict_parsing=True, keep_blank_values=True, max_num_fields=8)
                keys = {"source", "target", "metric", "unit", "since", "until", "offset", "cursor"}
                if set(query) - keys or any(len(v) != 1 or len(v[0]) > (1000 if k == "cursor" else 200) for k, v in query.items()):
                    raise ValueError("invalid measurement query")
                values = {k: v[0] for k, v in query.items()}
                if any(values.get(k) and stamp(values[k]) is None for k in ("since", "until")):
                    raise ValueError("invalid measurement timestamp")
                body = render(Store(history_store_path), values)
                self._send(200, "text/html; charset=utf-8", _subpage("Retained measurements", body).encode())
            except (ValueError, OverflowError):
                self.send_error(400)
            except (OSError, sqlite3.Error):
                self.send_error(502)
            return

        def _history_detail(self, url, path):
            if not self._require_operator():
                return
            if not history_store_path:
                self.send_error(404)
                return
            from .history_store import Store
            from .history_trace import render_trace, render_event_detail
            try:
                store = Store(history_store_path)
                if path == "/operator/history/trace":
                    query = parse_qs(url.query, strict_parsing=True, keep_blank_values=False, max_num_fields=1)
                    if set(query) - {"page"} or any(len(values) != 1 for values in query.values()):
                        raise ValueError("invalid trace query")
                    page = int(query.get("page", ["1"])[0])
                    body = render_trace(store, page=page)
                else:
                    query = parse_qs(url.query, strict_parsing=True, keep_blank_values=False, max_num_fields=2)
                    if set(query) != {"source", "key"} or any(len(v) != 1 or len(v[0]) > 200 for v in query.values()):
                        raise ValueError("invalid detail query")
                    body = render_event_detail(store, query["source"][0], query["key"][0])
                    if body is None:
                        self.send_error(404)
                        return
                self._send(200, "text/html; charset=utf-8", _subpage("History details", body).encode())
            except ValueError:
                self.send_error(400)
            except (OSError, sqlite3.Error):
                self.send_error(502)
            return

        def _history_overview(self, url, path):
            if not self._require_operator():
                return
            try:
                query = parse_qs(url.query, strict_parsing=True, keep_blank_values=True, max_num_fields=11)
                self._send(200, "text/html; charset=utf-8", history_page(query).encode())
            except ValueError:
                self.send_error(400)
            return

        def _audit_page(self, url, path):
            if url.query:
                self.send_error(400)
                return
            if self._require_operator():
                link = path == "/operator/approvals" and bootstrap is not None and issue_approval is not None
                self._send(200, "text/html; charset=utf-8", _operator_page(path, audit_path, issue=link, identities=client_names()).encode())
            return

    return HistoryHandler
