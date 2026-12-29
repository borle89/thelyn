"""Approval domain HTTP handlers (routing and access guards stay in web_ui)."""
from __future__ import annotations
from hmac import compare_digest
from html import escape
import json
from urllib.parse import parse_qs
from .approvals import ApprovalError


def approval_handler(*, operator, issue_approval, policy_pages, _t, _subpage, _web_lang):
    """Bind route dependencies for each server instance."""
    class ApprovalHandler:
        def _issue_approval(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 32768:
                    raise ValueError
                fields = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True,
                                  strict_parsing=True, max_num_fields=6)
                if set(fields) != {"csrf", "principal", "action", "class", "parameters", "ttl"} or any(
                        len(values) != 1 for values in fields.values()):
                    raise ValueError
                if not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                command = {k: fields[k][0] for k in ("principal", "action", "class")}
                command["parameters"] = json.loads(fields["parameters"][0])
                command["ttl"] = int(fields["ttl"][0])
                if not isinstance(command["parameters"], dict):
                    raise ValueError
            except (ValueError, UnicodeError, OSError, RecursionError):
                self.send_error(400)
                return
            try:
                result = issue_approval(command)
                content = (f'<p>{_t("One-time approval granted. The action was not executed.", "Einmalige Freigabe erteilt. Die Aktion wurde dadurch nicht ausgeführt.")}</p>'
                           f'<p>{_t("Receipt:", "Beleg:")} <code>{escape(result["grant"])}</code></p>'
                           f'<p><a href="/operator/approvals">{_t("Approval history", "Zur Freigabehistorie")}</a></p>')
            except (ApprovalError, OSError, ValueError, TypeError, KeyError):
                self.send_error(503)
                return
            self._send(200, "text/html; charset=utf-8", _subpage(f"{_t('Approval granted', 'Freigabe erteilt')}", content).encode())

        def _policy_page(self, path, *, preview=None):
            from .web_policy import RULES
            try:
                if path == RULES:
                    title = _t("Policy rules", "Policy-Regeln")
                    body = policy_pages.rules(operator.csrf, _web_lang.get(), preview=preview)
                else:
                    title = _t("Approvals", "Freigaben")
                    body = policy_pages.approvals(operator.csrf, _web_lang.get())
            except (OSError, ValueError, KeyError, OverflowError):
                self.send_error(503)
                return
            self._send(200, "text/html; charset=utf-8", _subpage(title, body).encode(), allow_script=True)

        def _policy_action(self, path):
            from .policy_runtime import PolicyStateError
            from .semantic_approvals import ContinuationError
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                count = int(self.headers["Content-Length"])
                if not 0 < count <= 4096:
                    raise ValueError
                from .action_policy import CATEGORIES
                max_fields = 4 + 3 * max(map(len, CATEGORIES.values())) if path == "/operator/policy" else 8
                fields = parse_qs(self.rfile.read(count).decode(), keep_blank_values=True,
                                  strict_parsing=True, max_num_fields=max_fields)
                if any(len(values) != 1 for values in fields.values()):
                    raise ValueError
                form = {key: values[0] for key, values in fields.items()}
                if not compare_digest(form.pop("csrf", "").encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                preview = policy_pages.apply(path, form)
            except (PolicyStateError, ContinuationError):
                self.send_error(409)
                return
            except (ValueError, UnicodeError, OSError, KeyError, OverflowError, TypeError):
                self.send_error(400)
                return
            if preview is not None:
                self._policy_page(path, preview=preview)
            else:
                self._send(303, "text/plain; charset=utf-8", b"", location=path)

        def _approval_content(self, url, path):
            if not self._require_operator():
                return
            try:
                query = parse_qs(url.query, strict_parsing=True, max_num_fields=1)
                if set(query) != {"job"} or len(query["job"]) != 1:
                    raise ValueError
                content = policy_pages.content_preview(query["job"][0], _web_lang.get())
            except (ValueError, KeyError, UnicodeError):
                self.send_error(400)
                return
            if content is None:
                self.send_error(404)
            else:
                self._send(200, "text/html; charset=utf-8",
                           _subpage(_t("Requested file content", "Angeforderter Dateiinhalt"), content).encode())
            return

        def _approval_issue_page(self, url, path):
            if self._require_operator():
                form = (f'<p>{_t("This approval is valid once for these exact parameters. It does not execute the action.", "Diese Freigabe gilt einmal für genau diese Parameter. Der Vorgang wird nicht ausgeführt.")}</p>'
                        '<form method="post" action="/operator/approvals/issue">'
                        f'<input type="hidden" name="csrf" value="{escape(operator.csrf)}">'
                        f'<p><label>{_t("Identity", "Identität")} <input name="principal" required maxlength="64"></label></p>'
                        f'<p><label>{_t("Action", "Aktion")} <input name="action" required maxlength="160"></label></p>'
                        f'<p><label>{_t("Class", "Klasse")} <select name="class"><option value="write">{_t("Write access", "Schreibzugriff")}</option>'
                        f'<option value="destructive">{_t("Destructive access", "Destruktiver Zugriff")}</option></select></label></p>'
                        '<p><label>Parameter (JSON) <textarea name="parameters" rows="5" required>{}</textarea></label></p>'
                        f'<p><label>{_t("Valid for (seconds)", "Gültig für Sekunden")} <input name="ttl" type="number" min="1" max="86400" value="900" required></label></p>'
                        f'<button type="submit">{_t("Grant one-time approval", "Einmalige Freigabe erteilen")}</button></form>')
                self._send(200, "text/html; charset=utf-8", _subpage(f"{_t('Grant approval', 'Freigabe erteilen')}", form).encode())
            return

    return ApprovalHandler
