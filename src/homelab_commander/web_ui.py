"""Optional read-only HTTP overview. Keep behind the deployment's operator access."""
from __future__ import annotations

from contextvars import ContextVar
import base64
import binascii
from hmac import compare_digest
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
import subprocess
from pathlib import Path
import re
import stat
import sqlite3
from secrets import token_urlsafe
from queue import Empty, Queue
from threading import Thread
from time import monotonic
from urllib.parse import parse_qs, urlencode, urlsplit

from . import __version__
from . import web_tune, web_tune_docker, web_agent_install, web_tune_releases
from .approvals import ApprovalError
from .web_approval_issuer import issue_via_socket
from .docker import DockerError
from .gitea import GiteaError
from .proxmox import ProxmoxError
from .targets import TargetConfigError
from .rest_provider import RestError
from .web_bootstrap import WebBootstrap, WebBootstrapError
from .web_local_session import LocalSessions
from .web_oidc import FLOW_COOKIE, OIDCError, WebOIDC, cookie, cookie_value
from .web_target_headers import HeaderConflict, TargetHeaderEditor, render_headers
from . import web_shell, web_pwa, web_push, web_push_ui
from .web_push_runtime import PushHTTPServer, bind_web_push
from . import web_incoming_webhooks
from . import web_outgoing_webhooks
from . import web_triage
from . import web_turnback
from . import web_uninstall


# API Targets keeps its own compact list layout without changing shared controls.
_API_TARGET_STYLE = """
.api-target-list { list-style:none; padding:0; margin:.7rem 0; }
.api-target-row { padding:.65rem .8rem; margin:.45rem 0; border:1px solid var(--line); border-radius:.6rem;
  background:var(--paper); overflow-wrap:anywhere; }
.api-target-row > div { margin-top:.25rem; font-size:.88rem; }
.api-target-actions { display:flex; flex-wrap:wrap; align-items:center; gap:.55rem; }
.api-target-actions form { margin:0; padding:0; }
.api-target-actions button.danger-link:not(.mobile-nav-control) { background:#b42318; border-color:#b42318; color:#fff; }
#new-target > summary { cursor:pointer; font-weight:650; color:var(--accent); margin:.6rem 0; }
"""

_web_lang = ContextVar("commander_web_lang", default="en")


def _t(english, german):
    return german if _web_lang.get() == "de" else english


def _languages(*, setup=False):
    params = '&amp;view=setup' if setup else ''
    return (f'<p><a lang="en" href="/language?lang=en{params}">English</a> · '
            f'<a lang="de" href="/language?lang=de{params}">Deutsch</a></p>')


def _catalog_sections(catalog, match=lambda entry: True):
    modules = {}
    for entry in catalog["operations"]:
        if match(entry):
            modules.setdefault(entry["module"], []).append(entry["id"])
    sections = []
    for module, resources in sorted(modules.items()):
        entries = "".join(f"<li><code>{escape(resource)}</code></li>" for resource in sorted(resources))
        sections.append(f"<section><h2>{escape(module)}</h2><ul>{entries}</ul></section>")
    return "".join(sections) or f"<p>{_t('No connected features to show.', 'Keine angebundenen Funktionen vorhanden.')}</p>"


_WEB_CALL_TOOLS = frozenset({"operation_query", "operation_execute", "operation_job",
                             "operation_transfer", "operation_configure"})


def _web_routes(catalog):
    routes = {}
    seen = set()
    for entry in catalog["operations"]:
        ident, tool = entry["id"], entry["tool"]
        if ident in seen:
            # Do not choose a route if future categories reuse an id.
            routes.pop(ident, None)
            continue
        seen.add(ident)
        if entry.get("web_read") is True and entry.get("read_only") is True and tool in _WEB_CALL_TOOLS:
            routes[ident] = tool
    return routes


def _mcp_session(args, *, discover_only):
    deadline = monotonic() + 15
    env = {key: value for key, value in os.environ.items()
           if key not in {"COMMANDER_HTTP_CREDENTIAL_FILE", "MCP_PROXY_AUTH_TOKEN"}}
    with subprocess.Popen([sys.executable, "-m", "homelab_commander.server"], env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as child:
        reader = None

        def write(msg):
            child.stdin.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
            child.stdin.flush()

        def result(rid):
            nonlocal reader
            inbox = Queue(maxsize=1)
            reader = Thread(target=lambda: inbox.put(child.stdout.readline()), daemon=True)
            reader.start()
            try:
                line = inbox.get(timeout=max(0, deadline - monotonic()))
            except Empty:
                raise TimeoutError("MCP read timed out") from None
            obj = json.loads(line)
            if (not isinstance(obj, dict) or obj.get("id") != rid or "error" in obj
                    or not isinstance(obj.get("result"), dict) or obj["result"].get("isError")):
                raise ValueError("MCP read rejected")
            return obj["result"]

        def call(rid, name, arguments):
            write({"id": rid, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
            return json.loads(result(rid)["content"][0]["text"])

        try:
            write({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
                   "capabilities": {}, "clientInfo": {"name": "commander-web", "version": "1"}}})
            result(1)
            write({"method": "notifications/initialized"})
            catalog = call(2, "operation_discover", {} if discover_only else {"operation": args["operation"]})
            if discover_only:
                return catalog
            tool = _web_routes(catalog).get(args["operation"])
            if tool is None:
                raise ValueError("MCP operation is not available for web reads")
            return call(3, tool, args)
        finally:
            # Terminate the dedicated short-lived dispatcher even when its current
            # read is stalled; the blocked reader is then released by EOF.
            child.stdin.close()
            try:
                child.wait(timeout=max(0, deadline - monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            if reader is not None:
                reader.join()


def mcp_read(args):
    return _mcp_session(args, discover_only=False)


class OperatorAuth:
    """Reuse the HTTP gateway's operator credential; OIDC catalog tokens are not accepted."""
    def __init__(self, path):
        self.path = Path(path)
        self.csrf = token_urlsafe(32)

    def valid(self, values):
        if len(values) != 1 or len(values[0]) > 8192:
            return False
        scheme, _, supplied = values[0].partition(" ")
        try:
            if scheme.lower() == "basic":
                decoded = base64.b64decode(supplied, validate=True)
                name, separator, token = decoded.partition(b":")
                if name != b"operator" or not separator:
                    return False
            elif scheme.lower() == "bearer":
                token = supplied.encode("ascii")
            else:
                return False
            with self.path.open("rb") as stream:
                expected = stream.read(4097).rstrip(b"\r\n")
            return bool(len(expected) <= 4096 and re.fullmatch(rb"[A-Za-z0-9._~+/-]+=*", expected)
                        and compare_digest(token, expected))
        except (OSError, UnicodeError, binascii.Error):
            return False



class BootstrapOperatorAuth:
    """Browser-only operator credential; the MCP bearer is not read or rotated."""
    def __init__(self, bootstrap, *, access_mode="https"):
        self.bootstrap = bootstrap
        self.setup_csrf = token_urlsafe(32)
        self.csrf = token_urlsafe(32)
        self.sessions = LocalSessions(store=bootstrap, mode=access_mode)

    def valid(self, values):
        if len(values) != 1 or len(values[0]) > 4096:
            return False
        scheme, _, value = values[0].partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            name, sep, password = base64.b64decode(value, validate=True).partition(b":")
            return bool(sep and self.bootstrap.verify_operator(password.decode("utf-8"), name.decode("utf-8")))
        except (ValueError, UnicodeError, WebBootstrapError):
            return False



_AUDIT_FIELDS = ("ts", "event", "identity", "tool", "outcome")
_APPROVAL_NAMES = {
    "approval-denied": "Nicht freigegeben",
    "approval-unavailable": "Freigabe nicht verfügbar",
    "approval-consumed": "Freigabe verbraucht",
}
_AUDIT_TAIL = 256 * 1024


def _audit_rows(path, *, approvals=False):
    """Bounded, projected read; never expose raw JSON or incomplete lines."""
    if path is None:
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("invalid audit input")
        offset = max(0, info.st_size - _AUDIT_TAIL)
        stream.seek(offset)
        raw = stream.read(_AUDIT_TAIL)
    lines = raw.split(b"\n")
    rows = []
    for line in reversed(lines[bool(offset):-1]):
        if not line or len(line) > 4096:
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or row.get("v") != 1 or any(
                not isinstance(row.get(k), str) or len(row[k]) > 200
                for k in ("ts", "event", "tool", "outcome")):
            continue
        if approvals and row["outcome"] not in _APPROVAL_NAMES:
            continue
        rows.append(tuple(row[k] if isinstance(row.get(k), str) and len(row[k]) <= 200 else "–"
                          for k in _AUDIT_FIELDS))
        if len(rows) == 100:
            break
    return rows


def _actor_markup(identity, identities=None):
    from .actor_display import actor_label
    label = actor_label(identity, identities.get if identities is not None else None, _t)
    return escape(label)


def _operator_page(path, audit_path, *, issue=False, identities=None):
    approvals = path == "/operator/approvals"
    title = f"{_t('Approvals', 'Freigaben')}" if approvals else "Audit-Log"
    intro = (f"{_t('This page shows recorded approval events, not pending requests. ', 'Diese Seite zeigt beobachtete Freigabe-Ereignisse. Sie ist keine Liste offener Anfragen. ')}"
             f"{_t('To grant approval, use the existing operator CLI. ', 'Das Ausstellen von Freigaben verbleibt bei der vorhandenen Betreiber-CLI; ')}"
             f"{_t('This interface does not change approvals.', 'diese Oberfläche ändert keine Freigaben.')}"
             if approvals else f"{_t('Up to 100 recorded events, newest first. ', 'Die letzten bis zu 100 erfassten Ereignisse, neueste zuerst. ')}"
             f"{_t('Arguments, results and credentials are not shown here.', 'Argumente, Rückgaben und Zugangsdaten werden hier nicht angezeigt.')}")
    try:
        rows = _audit_rows(audit_path, approvals=approvals)
    except (OSError, ValueError):
        content = f"<p>{_t('The configured audit file cannot currently be read.', 'Die konfigurierte Audit-Datei ist gerade nicht lesbar.')}</p>"
    else:
        if rows is None:
            content = f"<p>{_t('No persistent audit file is configured for this interface.', 'Keine persistente Audit-Datei für diese Oberfläche eingerichtet.')}</p>"
        elif not rows:
            content = f"<p>{_t('No matching events were found in the latest log entries.', 'In der letzten Log-Auswahl wurden keine passenden Ereignisse gefunden.')}</p>"
        else:
            body = []
            for ts, event, identity, tool, outcome in rows:
                status = (_t({"approval-denied": "Not approved", "approval-unavailable": "Approval unavailable",
                              "approval-consumed": "Approval consumed"}[outcome], _APPROVAL_NAMES[outcome])
                          if approvals else outcome)
                body.append(f"<li><time>{escape(ts)}</time> <strong>{escape(status)}</strong>"
                            f"<br><code>{escape(tool)}</code> · {escape(event)} · {_actor_markup(identity, identities)}</li>")
            content = "<ol class=\"audit-entries\">" + "".join(body) + "</ol>"
    if issue:
        intro = f"{_t('This list shows recorded approval events, not pending requests.', 'Diese Liste zeigt beobachtete Freigabe-Ereignisse, nicht offene Anfragen.')}"
    link = f'<p><a href="/operator/approvals/issue">{_t("Grant one-time approval", "Einmalige Freigabe erteilen")}</a></p>' if issue else ""
    return _subpage(title, f"<p>{intro}</p>{link}<section>{content}</section>")


def _subpage(title, content, *, setup=False):
    settings = web_shell.current_shell.get() or {}
    return web_shell.page(title, content, language=_web_lang.get(), translate=_t, setup=setup, **settings)


_SESSION_STATUS = "/operator/session-status"
SESSION_WATCH_JS = """
(() => {
  const login = document.body?.dataset.sessionLogin;
  if (!login || typeof window.fetch !== 'function') return;
  let checking = false;
  const check = async () => {
    if (checking || document.visibilityState === 'hidden') return;
    checking = true;
    try {
      const response = await window.fetch('/operator/session-status', {
        credentials: 'same-origin', cache: 'no-store', redirect: 'error'
      });
      if (response.status === 401) window.location.replace(login);
    } catch (_) {
      // A transport interruption is not an expired session.
    } finally {
      checking = false;
    }
  };
  window.setInterval(check, 30000);
  document.addEventListener('visibilitychange', check);
  window.addEventListener('pageshow', check);
})();
"""

_AGENT_OVERVIEW = "/operator/host-agents"
_AGENT_INSTALL = "/operator/host-agents/install"
_AGENT_UPDATE = "/operator/host-agents/update"
_AGENT_COPY_PATH = "/operator/host-agents/copy.js"
_AGENT_QEMU_HELP = "/operator/host-agents/qemu-guest-agent"
_AGENT_COPY_JS = web_agent_install.JS + b"""
const input = document.getElementById('agent-install-command');
const button = document.getElementById('agent-install-copy');
if (button) button.addEventListener('click', async () => {
    input.focus();
    input.select();
    let copied = false;
    try {
        if (navigator.clipboard) {
            await navigator.clipboard.writeText(input.value);
            copied = true;
        }
    } catch (_) {}
    if (!copied) {
        try { copied = document.execCommand('copy'); } catch (_) {}
    }
    const status = document.getElementById('agent-copy-status');
    status.textContent = copied ? status.dataset.copied : status.dataset.manual;
});
"""


from .web_ai_clients import PAGES as _AI_CLIENT_PAGES, COPY_PATH as _AI_COPY_PATH, COPY_JS as _AI_COPY_JS

def make_server(host, port, catalog, *, read=mcp_read, operator=None, editor=None, audit_path=None, bootstrap=None, oidc=None, issue_approval=None, issue_agent_install=None, agent_updates=None, release_actions=None, agent_overview=None, catalog_reader=None, invocation_policy=None, policy_pages=None, ai_client_pages=None, push_service=None, push_runtime=None, incoming_webhooks=None, outgoing_webhooks=None, history_store_path=None, tune_actions=None, tune_apply=None, tune_package_apply=None, tune_package_worker=None, turnback=None, agent_uninstalls=None, uninstall=None, triage_actions=None, ssh_pages=None, channel_actions=None, openbao_actions=None):
    def triage_actor_display():
        names = None
        if ai_client_pages is not None and hasattr(ai_client_pages,"identity_names"):
            try:
                names = ai_client_pages.identity_names()
            except (OSError,ValueError,sqlite3.Error):
                pass
        return web_triage.actor_display(names,_t)
    from . import web_ssh
    target_views = {
        "/operator/connections/apis": (frozenset({"rest", "fritz"}), ("APIs", "APIs")),
        "/operator/connections/external-mcp": (frozenset({"mcp"}), ("External MCP Servers", "Externe MCP-Server")),
    }

    def current_catalog():
        if catalog_reader is None:
            return catalog
        try:
            return catalog_reader()
        except (OSError, ValueError):
            return {"operations": []}
    push_enabled = operator is not None and push_service is not None
    incoming_enabled = operator is not None and incoming_webhooks is not None
    outgoing_enabled = operator is not None and outgoing_webhooks is not None
    turnback_enabled = operator is not None and turnback is not None
    uninstall = uninstall or web_uninstall.Page()
    releases_enabled = operator is not None and release_actions is not None
    editor_enabled = operator is not None and editor is not None and bool(editor.paths)
    agent_install_enabled = operator is not None and issue_agent_install is not None
    agent_update_enabled = operator is not None and agent_updates is not None
    update_policy_bindings = {}
    if invocation_policy is not None and agent_update_enabled:
        from .api_tools import api_tools, bindings
        from .agent_update import update_api_operations
        from .tools import Tool
        registry = {tool.name: tool for tool in api_tools(Tool, {"host-agent": update_api_operations(agent_updates)})}
        update_policy_bindings = {b.id: b for b in bindings(registry).values()}
    agent_overview_enabled = operator is not None and agent_overview is not None
    from . import web_agent_uninstall
    agent_uninstall_enabled = agent_overview_enabled and agent_uninstalls is not None
    tune_enabled = operator is not None and tune_actions is not None
    def client_names():
        if ai_client_pages is None:
            return None
        try:
            return ai_client_pages.identity_names()
        except (OSError,ValueError):
            return {}

    def history_page(query):
        from . import history
        keys = ("source", "kind", "target", "actor", "outcome", "since", "until", "agent", "route", "format")
        values = {key: items[0] for key, items in query.items() if key in keys}
        if set(query) - (set(keys) | {"cursor"}) or any(
                len(items) != 1 or len(items[0]) > (1000 if key == "cursor" else 200) for key, items in query.items()):
            raise ValueError("invalid history filters")
        for key in ("since", "until"):
            if values.get(key) and history.stamp(values[key]) is None:
                raise ValueError("invalid history timestamp")
        identities = client_names()
        requested_actor = values.get("actor", "")
        # A registered OIDC client can have both its canonical and legacy actor ID.
        # Resolve all matching stable IDs before the store applies pagination.
        matches = tuple(ident for ident,(label,_) in (identities or {}).items()
                        if requested_actor and not requested_actor.startswith(("ai:", "oidc:"))
                        and label.casefold() == requested_actor.casefold())
        next_cursor = None
        kinds = []
        if history_store_path:
            from datetime import datetime, timedelta, timezone
            from .history_store import Store
            # A selected route or agent narrows the source scope, while the
            # audit context stays visible as on the direct-source view.
            selected = []
            if values.get("agent"):
                selected.append("agent:" + values["agent"])
            if values.get("route"):
                selected.append("webhook:" + values["route"])
            if selected:
                selected.append("commander")
            filters = dict(values)
            if not filters.get("since"):
                filters["since"] = (datetime.now(timezone.utc) - timedelta(days=history.DEFAULT_DAYS)).isoformat()
            try:
                store = Store(history_store_path)
                results, next_cursor = store.page(
                    filters, cursor=query.get("cursor", [None])[0], sources=selected, actor_ids=matches)
                kinds = store.event_kinds()
                statuses = ["Persistent History: collected records only; source windows may be incomplete"]
                try:
                    coverage = store.collection_status()
                except (OSError, sqlite3.Error):
                    coverage = []
                    statuses.append("Collection status unavailable")
                if not any(row["source"] == "audit" for row in coverage):
                    statuses.append("Audit collection: not yet checked")
                for row in coverage:
                    statuses.append(f'{row["source"]}: {row["status"]}; last checked: '
                                    f'{row["checked_at"] or "unknown"}; last success: '
                                    f'{row["last_success_at"] or "unknown"}')
            except (OSError, sqlite3.Error):
                results = []
                statuses = ["Persistent History: unavailable"]
            if next_cursor:
                values["since"] = filters["since"]
        else:
            if "cursor" in query:
                raise ValueError("History pagination requires a persistent store")
            routes = _web_routes(current_catalog())
            statuses = []
            rows = []
            try:
                rows, status = history.audit(audit_path)
            except (OSError, ValueError):
                status = "unavailable"
            statuses.append("Audit: " + status)
            from .history_worker import discover
            agent, route = values.get("agent"), values.get("route")
            discovered_agents, discovered_routes, _, coverage = discover(os.environ)
            agents = [agent] if agent else ([] if route else discovered_agents)
            routes_to_read = [(route, values.get("format") or "-")] if route else ([] if agent else discovered_routes)
            if "host-agent.observation_events" in routes:
                for target in agents:
                    try:
                        page = read(dict(operation="host-agent.observation_events",
                                         parameters={"target": target, "limit": 100}))
                        rows.extend(history.observations(page, target))
                        statuses.append("Agent observations: " + target + " (recent bounded records)")
                    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                        statuses.append("Agent observations: " + target + " unavailable")
            if not agents or "host-agent.observation_events" not in routes:
                statuses.append("Agent observations: no available configured source")
            if "monitoring.events" in routes:
                for name, fmt in routes_to_read:
                    try:
                        params = {"route": name, "limit": 100}
                        gap = False
                        if fmt != "-":
                            params["source_format"] = fmt
                        # Walk only bounded receipt pages. The persistent worker
                        # remains the path for longer collected history.
                        for _ in range(10):
                            page = read(dict(operation="monitoring.events", parameters=params))
                            gap = gap or page.get("cursor_expired") is True
                            rows.extend(history.external(page))
                            after = page.get("next_after")
                            if after is None:
                                break
                            params["after"] = after
                        statuses.append("External events: " + name + " " +
                                        ("partial (bounded receipt pages)" if after is not None else "available") +
                                        ("; receipts expired" if gap else ""))
                    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                        statuses.append("External events: " + name + " unavailable (legacy routes require format)")
            if not routes_to_read or "monitoring.events" not in routes:
                statuses.append("External events: no available configured route")
            kinds = [row["kind"] for row in rows]
            results, truncated = history.select(rows, values, actor_ids=matches)
            if truncated:
                statuses.append("Results limited to 200 rows")
        def field(key, label):
            if key == "actor":
                from .actor_display import actor_label
                # Submit names from UI suggestions; retain stable actor IDs in the store.
                names = sorted({meta[0] for meta in (identities or {}).values()}, key=str.casefold)
                options = "".join(f'<option value="{escape(name,quote=True)}"></option>' for name in names)
                displayed = values.get(key, "")
                if displayed.startswith(("ai:", "oidc:")):
                    info = identities.get(displayed) if identities else None
                    displayed = info[0] if info else actor_label(displayed, None, _t)
                return (f'<p><label>{escape(label)} <input name="actor" list="known-client-identities" '
                        f'value="{escape(displayed,quote=True)}"></label>'
                        f'<datalist id="known-client-identities">{options}</datalist></p>')
            return f'<p><label>{escape(label)} <input name="{key}" value="{escape(values.get(key, ""))}"></label></p>'
        selected_kind = values.get("kind", "")
        options = [f'<option value=""{" selected" if not selected_kind else ""}>{_t("All events", "Alle Ereignisse")}</option>']
        for kind in history.kind_choices(kinds, selected_kind):
            label = _t(*history.KIND_LABELS.get(kind, (kind, kind)))
            options.append(f'<option value="{escape(kind)}"{" selected" if kind == selected_kind else ""}>{escape(label)}</option>')
        kind_filter = (f'<p><label>{_t("Event type", "Ereignistyp")} <select name="kind">' +
                       "".join(options) + '</select></label></p>')
        simple = kind_filter + field("source", _t("Source", "Quelle")) + field("target", _t("Target", "Ziel"))
        advanced_labels = (("actor", _t("Actor", "Akteur")), ("outcome", _t("Result", "Ergebnis")),
                           ("since", _t("From (ISO-8601)", "Von (ISO-8601)")),
                           ("until", _t("Until (ISO-8601)", "Bis (ISO-8601)")),
                           ("agent", _t("Agent source", "Agent-Quelle")),
                           ("route", _t("Webhook route", "Webhook-Route")),
                           ("format", _t("Legacy webhook format", "Altes Webhook-Format")))
        advanced = ('<details' + (' open' if any(values.get(k) for k,_ in advanced_labels) else '') +
                    f'><summary>{_t("More filters", "Weitere Filter")}</summary>' +
                    "".join(field(k,label) for k,label in advanced_labels) + '</details>')
        form = ('<form action="/operator/history" method="get">' + simple + advanced +
                f'<button type="submit">{_t("Filter", "Filtern")}</button> ' +
                f'<a href="/operator/history">{_t("Reset to all events", "Alle Ereignisse anzeigen")}</a></form>')
        from .history_trace import detail_link
        items = "".join("<li>" + " · ".join(_actor_markup(row[key], identities) if key == "actor"
                                              else escape(row[key] or "–") for key in history.FIELDS) +
                        detail_link(row) + "</li>" for row in results)
        note = "<p>" + _t("All recorded event types, newest first. Default time window: last 90 days. Change the time filters to inspect other retained events.",
                            "Alle erfassten Ereignistypen, neueste zuerst. Standard-Zeitraum: letzte 90 Tage. Zeitfilter ändern, um weitere aufbewahrte Ereignisse zu sehen.") + "</p>"
        status_html = "<ul>" + "".join("<li>" + escape(status) + "</li>" for status in statuses) + "</ul>"
        paging = ('<p><a href="/operator/history?' + escape(urlencode({**values, "cursor": next_cursor})) +
                  '">Next page</a></p>') if next_cursor else ""
        trace_link = ('<p><a href="/operator/history/trace">Inventory coverage and monitoring incidents</a> · '
                      '<a href="/operator/history/measurements">Retained measurements</a></p>') if history_store_path else ""
        if outgoing_enabled:
            trace_link += f'<p><a href="{web_outgoing_webhooks.PATH}">{_t("Outgoing webhook delivery history", "Zustellverlauf ausgehender Webhooks")}</a></p>'
        return _subpage("History", note + form + trace_link + status_html + ('<ol class="audit-entries">' + items + '</ol>' if items else f'<p>{_t("No matching retained events.", "Keine passenden aufbewahrten Ereignisse.")}</p>') + paging)

    local_enabled = isinstance(bootstrap, WebBootstrap) and isinstance(operator, BootstrapOperatorAuth)
    if isinstance(oidc, WebOIDC) and local_enabled:
        oidc.account = bootstrap

    def oidc_linked():
        # Established OIDC adapters need only the original session interface.
        return oidc is not None and (not isinstance(oidc, WebOIDC) or oidc.identity() is not None)
    def nav(signed=False):
        groups = [
            (_t("Home", "Start"), "/", "home", ()),
            (_t("Connections", "Verbindungen"), _AGENT_OVERVIEW, "api", (
                (_t("Host Agents", "Host-Agenten"), _AGENT_OVERVIEW),
                ("SSH", web_ssh.PATH),
                (_t("External MCP Servers", "Externe MCP-Server"), "/operator/connections/external-mcp"),
                ("APIs", "/operator/connections/apis"),
                ("Webhooks", "/webhooks"),
            )),
        ]
        if operator is not None:
            policy_children = ()
            if policy_pages is not None and signed:
                try:
                    count = policy_pages.pending_count()
                except (OSError, ValueError):
                    count = None
                label = _t("Approvals", "Freigaben") + (f" ({count})" if count else "")
                policy_children = ((_t("Rules", "Regeln"), "/operator/policy"), (label, "/operator/approvals"))
            elif policy_pages is None:
                policy_children = ((_t("Approvals", "Freigaben"), "/operator/approvals"),)
            policy_children += ((_t("Settings", "Einstellungen"), "/operator/mcp-settings"),)
            groups.append(("MCP", policy_children[0][1], "settings", policy_children))
        if ai_client_pages is not None and signed:
            groups.append((_t("AI Clients", "KI-Clients"), "/operator/ai-clients", "chip", (
                (_t("Overview", "Übersicht"), "/operator/ai-clients"),
                (_t("Chat applications", "Chat-Anwendungen"), "/operator/ai-clients/chat-applications"),
                (_t("Command line", "Kommandozeile"), "/operator/ai-clients/command-line"),
                ("API", "/operator/ai-clients/api"),
            )))
        groups.append((_t("Infrastructure", "Infrastruktur"), "/inventory", "network",
                       (("InfraScan", "/inventory"),)))
        if operator is not None:
            trace_children = (((_t("Analysis", "Analyse"), "/operator/history/trace"),)
                              if history_store_path else ())
            trace_children += (("Audit-Log", "/operator/audit"), ("History", "/operator/history"))
            groups.append(("Trace", trace_children[0][1], "timeline", trace_children))
        if turnback_enabled:
            groups.append(("Turnback", web_turnback.PATH, "restore", (
                (_t("Backups", "Sicherungen"), web_turnback.PATH + "#backups"),
                (_t("Recovery", "Wiederherstellung"), web_turnback.PATH + "#recovery"),
            )))
        if operator is not None:
            groups.append(("Triage", "/operator/triage/start", "stethoscope", (
                (_t("Start diagnosis", "Diagnose starten"), "/operator/triage/start"),
                (_t("Results", "Ergebnisse"), web_triage.PATH),
            )))
        if tune_enabled or releases_enabled:
            tune_children = (
                (_t("Host packages", "Host-Pakete"), web_tune.PATH),
                (_t("Docker containers", "Docker-Container"), "/operator/tune/docker"),
            ) if tune_enabled else ()
            if releases_enabled:
                tune_children += ((_t("Thelyn updates", "Thelyn-Updates"), "/operator/tune/thelyn"),)
            groups.append(("Tune", tune_children[0][1], "refresh", tune_children))
        return groups

    from . import web_progress
    live_jobs = web_progress.Jobs()
    pages = {
        "/health": ("application/json", json.dumps({
            "status": "ok", "component": "web-ui", "version": __version__}).encode()),
        "/favicon.svg": ("image/svg+xml; charset=utf-8", web_shell.BRAND_ICON.encode()),
        "/favicon-dark.svg": ("image/svg+xml; charset=utf-8", web_shell.BRAND_ICON_DARK.encode()),
        "/style.css": ("text/css; charset=utf-8", (STYLE + web_pwa.STYLE + _API_TARGET_STYLE + web_progress.STYLE).encode()),
        "/operation-progress.js": ("application/javascript; charset=utf-8", web_progress.SCRIPT.encode()),
        "/navigation.js": ("application/javascript; charset=utf-8", MOBILE_NAV_JS.encode()),
        "/credential-storage.js": ("application/javascript; charset=utf-8", CREDENTIAL_STORAGE_JS.encode()),
        "/session-watch.js": ("application/javascript; charset=utf-8", SESSION_WATCH_JS.encode()),
        "/theme.js": ("application/javascript; charset=utf-8", web_shell.THEME_JS.encode()),
        "/account-menu.js": ("application/javascript; charset=utf-8", web_shell.ACCOUNT_MENU_JS.encode()),
        **web_pwa.assets(),
        web_push_ui.SCRIPT_PATH: ("application/javascript; charset=utf-8", web_push_ui.SCRIPT),
    }

    if policy_pages is not None:
        from .web_policy import SCRIPT
        pages["/policy.js"] = ("application/javascript; charset=utf-8", SCRIPT.encode())

    class Handler(BaseHTTPRequestHandler):
        def parse_request(self):
            _web_lang.set("en")
            web_shell.current_shell.set({})
            self.__dict__.pop("_agent_snapshot_cache", None)
            self.__dict__.pop("_channel_status_cache", None)
            if not super().parse_request():
                return False
            if cookie_value(self.headers.get_all("Cookie", []), "commander_web_lang") == "de":
                _web_lang.set("de")
            try:
                path = urlsplit(self.path).path
            except ValueError:
                path = "/"
            # Public static resources can be requested by browser/PWA background
            # updates. They do not represent operator activity or need a session.
            if self.command in {"GET", "HEAD"} and (path in pages or path == _SESSION_STATUS):
                return True
            signed = self._operator_valid()
            try:
                username = bootstrap.username() if signed and local_enabled else None
                local_signin = local_enabled and not oidc_linked()
            except WebBootstrapError:
                username, local_signin = None, False
            cookie_session = signed and not self.headers.get_all("Authorization", []) and self._browser_session_valid(touch=False)
            logout_path = ("/logout" if local_enabled else "/oidc/logout" if oidc else None) if cookie_session else None
            web_shell.current_shell.set(dict(navigation=nav(signed), active="/operator/mcp-settings" if path == "/operator/settings" else path, signed=signed,
                                             signin=bool((oidc or bootstrap) and not signed),
                                             username=username, local_signin=local_signin, local_available=local_enabled,
                                             session_login=self._browser_login_target() if cookie_session else None,
                                             logout_path=logout_path, logout_csrf=getattr(operator, "csrf", None) if logout_path else None,
                                             version_status=self._header_versions))
            return True

        def log_message(self, *_):
            pass

        def send_error(self, code, message=None, explain=None):
            # In particular, do not reflect untrusted HTTP methods or paths.
            self._send(code, "text/plain; charset=utf-8", _t("Request rejected", "Anfrage abgelehnt").encode())

        def _send(self, status, kind, body, *, allow=None, location=None, cookies=(), allow_script=False):
            if getattr(self, "_live_key", None):
                live_jobs.finish(self._live_key, status, location, body)
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            csp = "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
            if allow_script or b'src="/navigation.js"' in body or b'src="/pwa/approval-return.js"' in body:
                csp += "; script-src 'self'"
            if kind.startswith("text/html") and b'href="/manifest.webmanifest"' in body:
                csp += "; manifest-src 'self'; img-src 'self'; worker-src 'self'"
            if kind.startswith("text/html") and (b'src="/pwa/push.js"' in body or b'src="/session-watch.js"' in body or b'src="/operation-progress.js"' in body):
                csp += "; connect-src 'self'"
            if kind.startswith("application/javascript") and body == web_pwa.WORKER_JS:
                csp += "; connect-src 'self'; img-src 'self'"
            self.send_header("Content-Security-Policy", csp)
            if allow:
                self.send_header("Allow", allow)
            if location:
                self.send_header("Location", location)
            for value in cookies:
                self.send_header("Set-Cookie", value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _browser_session_valid(self, *, touch=True):
            cookies = self.headers.get_all("Cookie", [])
            return bool(operator is not None and (
                (oidc and oidc.valid(cookies))
                or (bootstrap is not None and isinstance(operator, BootstrapOperatorAuth)
                    and operator.sessions.username(cookies, touch=touch))))

        def _operator_valid(self):
            return bool(operator is not None and (
                self._browser_session_valid()
                or operator.valid(self.headers.get_all("Authorization", []))))

        def _browser_login_target(self):
            if operator is None:
                return None
            if local_enabled:
                try:
                    return "/login" if bootstrap.state() == "ready" else None
                except WebBootstrapError:
                    return None
            return "/oidc/login" if oidc else None

        def _browser_document(self):
            """Only HTML document navigation uses interactive login redirects."""
            if self.headers.get_all("Authorization", []):
                return False
            try:
                url = urlsplit(self.path)
                path = url.path
            except ValueError:
                return False
            if path == _SESSION_STATUS or path in pages or path.endswith(".js"):
                return False
            if not (path.startswith("/operator/") or path in {
                    "/", "/inventory", "/webhooks", "/api/providers", "/logout",
                    "/oidc/logout", "/oidc/session"}):
                return False
            if path == "/operator/history":
                try:
                    if parse_qs(url.query, max_num_fields=16).get("format", [None])[0] not in {None, "html"}:
                        return False
                except ValueError:
                    return False
            accept = {part.split(";", 1)[0].strip().lower() for part in self.headers.get("Accept", "").split(",")}
            if not accept.intersection({"text/html", "application/xhtml+xml"}):
                return False
            mode = self.headers.get("Sec-Fetch-Mode")
            dest = self.headers.get("Sec-Fetch-Dest")
            return mode in {None, "navigate"} and dest in {None, "document"}

        def _login_redirect(self):
            target = self._browser_login_target() if self._browser_document() else None
            if not target:
                return False
            self._send(303, "text/plain; charset=utf-8", b"", location=target)
            return True

        def _require_operator(self):
            if not self._operator_valid():
                if not self._login_redirect():
                    self._send(401, "text/plain; charset=utf-8", _t("Thelyn operator authentication required", "Thelyn-Betreiberanmeldung erforderlich").encode())
                return False
            return True

        def _dashboard(self):
            from .web_oidc import SESSION_COOKIE
            cookies = self.headers.get_all("Cookie", [])
            if (self._browser_document() and ((isinstance(operator, BootstrapOperatorAuth) and cookie_value(cookies, operator.sessions.cookie_name)) or cookie_value(cookies, SESSION_COOKIE))
                    and not self._operator_valid() and self._login_redirect()):
                return
            if bootstrap is not None:
                try:
                    if bootstrap.state() == "setup":
                        title = _t("Set up operator", "Betreiber einrichten")
                        body = f'<section><p><a href="/setup">{title}</a></p></section>'
                        self._send(200, "text/html; charset=utf-8", _subpage(title, body, setup=True).encode())
                        return
                except WebBootstrapError:
                    pass
            from . import web_dashboard
            signed = self._operator_valid()
            snap = self._agent_overview_snapshot() if agent_overview_enabled and signed else {}
            pending = None
            if signed and policy_pages is not None:
                try:
                    pending = policy_pages.pending_count()
                except (OSError, ValueError, sqlite3.Error):
                    pass
            release = self._release_channel_status()[0] if signed and releases_enabled else None
            try:
                chosen, preference = web_dashboard.filters(self.path.partition("?")[2], cookie_value(cookies, web_dashboard.COOKIE))
            except ValueError:
                chosen, preference = tuple(web_dashboard.CATEGORIES), None
            content = web_dashboard.render(_t, signed=signed, snap=snap, release=release,
                tune_actions=tune_actions if tune_enabled else None, pending_count=pending,
                history_path=history_store_path, audit_path=audit_path, turnback=turnback if turnback_enabled else None,
                chosen=chosen)
            self._send(200, "text/html; charset=utf-8", _subpage(_t("Overview", "Übersicht"), content).encode(),
                       cookies=(preference,) if signed and preference else ())

        def _category(self, path):
            if path == "/api/providers":
                title = _t("API targets", "API-Ziele")
                if editor_enabled:
                    self._send(303, "text/plain; charset=utf-8", b"", location="/operator/headers")
                    return
                content = f'<p>{_t("Target editing is not configured in this installation.", "Zielbearbeitung ist in dieser Installation nicht eingerichtet.")}</p>'
            elif path == "/webhooks":
                title = "Webhooks"
                content = (f'<section class="settings-card"><h2>{_t("Incoming", "Eingehend")}</h2>'
                           + (f'<p><a href="{web_incoming_webhooks.PATH}">{_t("Manage incoming routes", "Eingangsroute verwalten")}</a></p>' if incoming_enabled else
                              f'<p>{_t("Incoming routes are not configured.", "Eingangsroute ist nicht eingerichtet.")}</p>')
                           + f'</section><section class="settings-card"><h2>{_t("Outgoing", "Ausgehend")}</h2>'
                           + (f'<p><a href="{web_outgoing_webhooks.PATH}">{_t("Manage outgoing destinations", "Ausgehende Ziele verwalten")}</a></p>' if outgoing_enabled else
                              f'<p>{_t("Outgoing destinations are not configured.", "Ausgehende Ziele sind nicht eingerichtet.")}</p>') + '</section>')
            else:
                self.send_error(404)
                return
            self._send(200, "text/html; charset=utf-8", _subpage(title, content).encode())

        def _header_versions(self):
            from .web_header import versions
            channel, _ = self._channel_status_cache if "_channel_status_cache" in self.__dict__ else self._release_channel_status()
            snapshot = (self._agent_snapshot_cache if "_agent_snapshot_cache" in self.__dict__ else self._agent_overview_snapshot()) if agent_overview_enabled else {}
            route = "/operator/tune/thelyn" if releases_enabled else "/operator/mcp-settings#update-channel"
            return versions(channel, snapshot, __version__, _t, commander_route=route)

        def _release_channel_status(self):
            from .release_channels import channel_status
            from .host_client import HostClientError
            try:
                value = (channel_actions["status"](), True) if channel_actions is not None else (channel_status("stable"), False)
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, HostClientError):
                value = channel_status(None, state="unavailable"), False
            self._channel_status_cache = value
            return value

        def _release_channel_card(self):
            from .release_channels import CHANNELS
            status, configured = self._release_channel_status()
            unavailable = _t("No version available", "Keine Version verfügbar")
            installed = status.get("installed") or _t("Unknown", "Unbekannt")
            options = []
            for key, title in zip(CHANNELS, ("Stable", "Beta")):
                candidate = status.get("versions", {}).get(key)
                version = candidate["version"] if candidate else unavailable
                selected = " selected" if status["channel"] == key else ""
                options.append(f'<option value="{key}"{selected}>{escape(title + " – " + version)}</option>')
            disabled = "" if configured else " disabled"
            return (f'<section id="update-channel" class="settings-card"><h2>{_t("Update channel", "Update-Kanal")}</h2>'
                    f'<p>{_t("Installed version", "Installierte Version")}: {escape(installed)}</p>'
                    f'<p role="status">{escape(web_tune_releases.public_channel_notice(status, _t))}</p>'
                    '<form method="post" action="/operator/mcp-settings/channel">'
                    f'<input type="hidden" name="csrf" value="{escape(operator.csrf)}">'
                    f'<label>{_t("Public release channel", "Öffentlicher Release-Kanal")} <select name="channel"{disabled}>{"".join(options)}</select></label>'
                    f'<button type="submit"{disabled}>{_t("Save channel", "Kanal speichern")}</button></form>'
                    f'<p>{_t("Stable receives final releases; Beta receives published beta versions. Changing this setting does not install or downgrade anything.", "Stable enthält finale Versionen; Beta enthält veröffentlichte Betaversionen. Eine Änderung installiert nichts und löst kein Downgrade aus.")}</p></section>')

        def _save_release_channel(self):
            if not self._require_operator():
                return
            if channel_actions is None:
                self.send_error(503)
                return
            from .release_channels import CHANNELS
            from .host_client import HostClientError
            try:
                form = self._local_form(fields=("csrf", "channel"))
                if not compare_digest(form["csrf"].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                if form["channel"] not in CHANNELS:
                    raise ValueError
            except (UnicodeError, ValueError, KeyError):
                self.send_error(400)
                return
            try:
                channel_actions["save"](form["channel"])
            except (OSError, ValueError, sqlite3.Error, HostClientError):
                self.send_error(503)
                return
            self._send(303, "text/plain", b"", location="/operator/mcp-settings#update-channel")

        def _openbao_card(self, notice=None):
            status = None
            if openbao_actions is not None:
                try:
                    status = openbao_actions["status"]()
                except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                    pass
            title = _t("Credential storage", "Credential-Speicher")
            intro = _t("Choose where Thelyn keeps credentials for connected services.", "Wähle, wo Thelyn die Zugangsdaten für verbundene Dienste speichert.")
            start = f'<section id="credential-storage" class="settings-card"><h2>{title}</h2><p>{intro}</p>'
            if not isinstance(status, dict):
                return start + f'<p>{_t("OpenBao configuration is unavailable.", "OpenBao-Konfiguration ist nicht verfügbar.")}</p></section>'
            enabled = bool(status.get("enabled"))
            configured = bool(status.get("token_configured"))
            intern = "" if enabled else " selected"
            external = " selected" if enabled else ""
            csrf = f'<input type="hidden" name="csrf" value="{escape(operator.csrf)}">'
            token_state = _t("Token configured. Leave empty to keep it.", "Token hinterlegt. Leer lassen, um ihn beizubehalten.") if configured else _t("No token configured.", "Kein Token hinterlegt.")
            disabled = "" if enabled and configured else " disabled"
            note = f'<p role="status">{escape(notice)}</p>' if notice else ""
            storage_form = ""
            if enabled and "store" in openbao_actions:
                storage_form = (
                    f'<h3>{_t("Save a credential", "Credential speichern")}</h3>'
                    f'<p>{_t("Use a new reference for an OpenBao credential; existing local references are not automatically migrated.", "Nutze für ein OpenBao-Credential eine neue Referenz; vorhandene lokale Referenzen werden nicht automatisch migriert.")}</p>'
                    '<form method="post" action="/operator/mcp-settings/openbao/store">' + csrf +
                    f'<label>{_t("Credential reference", "Credential-Referenz")} <input name="reference" required{disabled}></label>'
                    f'<label>{_t("Credential token", "Credential-Token")} <input type="password" name="value" autocomplete="new-password" required{disabled}></label>'
                    f'<button type="submit"{disabled}>{_t("Store or update credential", "Credential speichern oder aktualisieren")}</button></form>')

            internal_help = _t("Thelyn keeps credentials locally in protected credential files in its configuration. File permissions protect them; no separate encrypted vault or additional service is required. Protect the host and its backups.", "Thelyn speichert Zugangsdaten lokal in geschützten Credential-Dateien seiner Konfiguration. Dateiberechtigungen schützen sie; ein separater verschlüsselter Tresor ist nicht erforderlich. Schütze den Host und seine Backups.")
            external_help = _t("OpenBao is a separate secret vault. Thelyn uses a dedicated token to store and retrieve credentials via HTTPS in the encrypted KV v2 store. Existing local credentials are not automatically moved. Save the settings before testing the connection.", "OpenBao ist ein separater Tresor für Zugangsdaten. Thelyn speichert und liest Credentials mit einem eigenen Token über HTTPS im verschlüsselten KV-v2-Speicher. Vorhandene lokale Zugangsdaten werden nicht automatisch verschoben. Speichere die Einstellungen vor dem Verbindungstest.")
            test_form = (
                '<div class="credential-openbao" data-credential-openbao>'
                '<form method="post" action="/operator/mcp-settings/openbao/test">' + csrf +
                f'<button type="submit"{disabled}>{_t("Test connection", "Verbindung testen")}</button></form>'
                f'<p>{_t("The connection test uses saved settings. The token is never displayed.", "Der Verbindungstest nutzt die gespeicherten Einstellungen. Das Token wird nicht angezeigt.")}</p>' + storage_form + "</div>") if enabled else ""
            return (start + note + '<form method="post" action="/operator/mcp-settings/openbao">'
                    + csrf +
                    f'<label>{_t("Storage", "Speicher")} <select name="enabled"><option value="0"{intern}>{_t("Built-in", "Intern")}</option><option value="1"{external}>OpenBao</option></select></label>'
                    f'<p class="credential-internal" data-credential-internal>{internal_help}</p>'
                    '<div class="credential-openbao" data-credential-openbao data-credential-fields>'
                    f'<p>{external_help}</p>'
                    f'<label>{_t("Server address", "Serveradresse")} <input type="url" name="address" value="{escape(status.get("address") or "")}" placeholder="https://bao.example.org"></label>'
                    f'<label>{_t("Public CA / server certificate (optional)", "Öffentliches CA-/Serverzertifikat (optional)")} <textarea name="ca_certificate" rows="4" placeholder="-----BEGIN CERTIFICATE-----">{escape(status.get("ca_certificate") or "")}</textarea></label>'
                    f'<p>{_t("Leave empty for a trusted HTTPS certificate (for example a reverse proxy with Let’s Encrypt). For a private CA or self-signed server, paste the public PEM certificate here. Replace it when renewed; clear the field to use system trust only. Never paste a private key.", "Bei einem vertrauenswürdigen HTTPS-Zertifikat (z. B. Reverse Proxy mit Let’s Encrypt) leer lassen. Bei privater CA oder selbstsigniertem Server das öffentliche PEM-Zertifikat einfügen. Bei Erneuerung ersetzen; zum Systemvertrauen zurückkehren: Feld leeren. Niemals einen privaten Schlüssel einfügen.")}</p>'
                    f'<label>{_t("Access token", "Zugangstoken")} <input type="password" name="token" autocomplete="new-password"></label><p>{token_state}</p>'
                    f'<label>{_t("KV v2 mount", "KV-v2-Mount")} <input name="mount" value="{escape(status.get("mount") or "")}" placeholder="secret"></label>'
                    f'<label>{_t("Secret path", "Secret-Pfad")} <input name="path" value="{escape(status.get("path") or "")}" placeholder="thelyn"></label>'
                    '</div>'
                    f'<button type="submit">{_t("Save", "Speichern")}</button></form>'
                    + test_form + '<script src="/credential-storage.js" defer></script></section>')

        def _openbao_action(self, *, test=False, store=False):
            if not self._require_operator():
                return
            if openbao_actions is None:
                self.send_error(503)
                return
            try:
                fields = ("csrf",) if test else (("csrf", "reference", "value") if store else ("csrf", "enabled"))
                form = self._local_form(fields=fields, optional=("address", "mount", "path", "token", "ca_certificate") if not test and not store else (),
                                        max_length=65536 if not test and not store else 8192)
                if not compare_digest(form["csrf"].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                if not test and not store:
                    if form["enabled"] not in {"0", "1"}:
                        raise ValueError
                    if form["enabled"] == "1" and not {"address", "mount", "path", "token"} <= form.keys():
                        raise ValueError
            except (UnicodeError, ValueError, KeyError):
                self.send_error(400)
                return
            try:
                if test:
                    result = openbao_actions["test"]()
                    if result.get("ok") is True:
                        notice = _t("Connection successful.", "Verbindung erfolgreich.")
                    elif result.get("reason") == "tls_certificate":
                        notice = _t("TLS certificate verification failed. Check the server address and public CA/server certificate.", "TLS-Zertifikatsprüfung fehlgeschlagen. Prüfe Serveradresse und öffentliches CA-/Serverzertifikat.")
                    else:
                        notice = _t("Connection failed. Check the address, token and permissions.", "Verbindung fehlgeschlagen. Prüfe Adresse, Token und Berechtigungen.")
                    self._settings_page(openbao_notice=notice)
                    return
                if store:
                    result = openbao_actions["store"](form["reference"], form["value"])
                    notice = _t("Credential stored.", "Credential gespeichert.") if result.get("ok") is True else _t("Credential could not be stored.", "Credential konnte nicht gespeichert werden.")
                    self._settings_page(openbao_notice=notice)
                    return
                if form["enabled"] == "0":
                    # Preserve the saved OpenBao configuration when selecting local storage.
                    current = openbao_actions["status"]()
                    openbao_actions["save"](enabled=False, address=current["address"], mount=current["mount"],
                                            path=current["path"], token=None, ca_certificate=None)
                else:
                    openbao_actions["save"](enabled=True, address=form["address"], mount=form["mount"],
                                            path=form["path"], token=form["token"] or None, ca_certificate=form.get("ca_certificate"))
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                self._settings_page(openbao_notice=_t("OpenBao settings or connection unavailable.", "OpenBao-Einstellungen oder Verbindung nicht verfügbar."))
                return
            self._send(303, "text/plain", b"", location="/operator/mcp-settings#credential-storage")

        def _settings_page(self, openbao_notice=None):
            lang = _web_lang.get()
            if ai_client_pages is not None:
                try:
                    addresses = ai_client_pages.endpoint_settings(operator.csrf, lang)
                except (OSError, ValueError):
                    addresses = (f'<section id="endpoint-settings" class="settings-card"><h2>{_t("MCP addresses", "MCP-Adressen")}</h2>'
                                 f'<p>{_t("Endpoint address management unavailable.", "Adressverwaltung nicht verfügbar.")}</p></section>')
            else:
                addresses = (f'<section id="endpoint-settings" class="settings-card"><h2>{_t("MCP addresses", "MCP-Adressen")}</h2>'
                             f'<p>{_t("Endpoint address management is not configured in this installation.", "Die Verwaltung der Endpunktadressen ist in dieser Installation nicht eingerichtet.")}</p></section>')
            activity = (f'<section class="settings-card"><h2>{_t("Operations", "Betrieb")}</h2><div class="setting-actions">'
                        f'<a href="/operator/audit">Audit-Log</a><a href="/operator/history">History</a>')
            if push_enabled:
                activity += f'<a href="{web_push_ui.PATH}">{_t("Browser notifications", "Browser-Benachrichtigungen")}</a>'
            activity += '</div></section>'
            system = (f'<section id="system" class="settings-card settings-danger danger-zone"><div class="setting-row"><h2>System</h2>'
                      f'<a class="danger-link" href="{web_uninstall.PATH}">{_t("Uninstall", "Deinstallation")}</a></div></section>')
            self._send(200, "text/html; charset=utf-8", _subpage(_t("Settings", "Einstellungen"),
                                                               addresses + self._release_channel_card() + self._openbao_card(openbao_notice) + activity + system).encode())

        def _account_page(self):
            user = f'<section id="account" class="settings-card"><h2>{_t("Account", "Konto")}</h2>'
            if oidc is not None:
                if oidc_linked():
                    user += f'<p>{_t("Pocket ID is linked to this account.", "Pocket ID ist mit diesem Konto verknüpft.")}</p>'
                else:
                    user += ('<form method="post" action="/operator/oidc/link">'
                             f'<input type="hidden" name="csrf" value="{escape(operator.csrf)}">'
                             f'<button type="submit">{_t("Link Pocket ID", "Pocket ID verknüpfen")}</button></form>')
            else:
                user += f'<p>{_t("The existing operator access is active.", "Der bestehende Betreiberzugang ist aktiv.")}</p>'
            if local_enabled:
                user += (f'<div class="setting-row"><span>{_t("Account", "Konto")}: {escape(bootstrap.username() or "")}</span>'
                         '<form method="post" action="/logout">'
                         f'<input type="hidden" name="csrf" value="{escape(operator.csrf)}">'
                         f'<button type="submit" class="account-logout">{_t("Sign out", "Abmelden")}</button></form></div>')
            user += "</section>"
            self._send(200, "text/html; charset=utf-8", _subpage(_t("Personal settings", "Persönliche Einstellungen"), user).encode())

        def _ssh_page(self, *, feedback=None, error=None):
            if not self._require_operator():
                return
            try:
                snapshot = ssh_pages.snapshot() if ssh_pages is not None else None
                content = web_ssh.render(snapshot, operator.csrf, _t, feedback=feedback, error=error)
            except (OSError, ValueError, KeyError, TypeError):
                self.send_error(503)
                return
            self._send(200, "text/html; charset=utf-8", _subpage("SSH", content).encode())

        def _ssh_action(self):
            if not self._require_operator():
                return
            if ssh_pages is None:
                self.send_error(503)
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                count = int(self.headers["Content-Length"])
                if not 0 < count <= 4096:
                    raise ValueError
                fields = parse_qs(self.rfile.read(count).decode(), keep_blank_values=True,
                                  strict_parsing=True, max_num_fields=8)
                if any(len(values) != 1 for values in fields.values()):
                    raise ValueError
                form = {key: values[0] for key, values in fields.items()}
                if not compare_digest(form.pop("csrf", "").encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                result = ssh_pages.submit(form)
            except web_ssh.SSHActionError:
                self._ssh_page(error=True)
                return
            except (OSError, UnicodeError, ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            self._ssh_page(feedback=result)

        def _get_editor(self, query, *, path="/operator/headers"):
            if not self._require_operator():
                return
            try:
                fields = parse_qs(query, strict_parsing=True, max_num_fields=3) if query else {}
                if (set(fields) not in (set(), {"saved"}, {"kind", "target"}, {"kind", "target", "saved"})
                        or any(len(values) != 1 for values in fields.values())):
                    raise ValueError
                kind, target = (fields.get(k, [None])[0] for k in ("kind", "target"))
                kinds, title = target_views.get(path, (None, None))
                body = render_headers(editor, operator.csrf, kind, target, saved=fields.get("saved") == ["1"],
                                      translate=_t, language=_web_lang.get(), layout=_subpage,
                                      kinds=kinds, path=path, title=_t(*title) if title is not None else None)
            except (OSError, ValueError, TypeError, KeyError):
                self.send_error(400)
                return
            self._send(200, "text/html; charset=utf-8", body.encode())

        def _release_page(self):
            if not self._require_operator():
                return
            status = None
            try:
                if releases_enabled:
                    status = release_actions["status"]()
            except (KeyError, TypeError, OSError, ValueError, sqlite3.Error):
                pass
            refresh_path = ("/operator/releases/refresh" if self.path == "/operator/releases" else
                            web_tune_releases.PATH + "/refresh")
            self_update = None
            try:
                if _web_routes(current_catalog()).get("self-update.status") == "operation_query":
                    self_update = read({"operation":"self-update.status","parameters":{}})
            except (OSError,ValueError,TypeError,KeyError,GiteaError,ProxmoxError,RestError):
                self_update = {"status":"unavailable"}
            body = web_tune_releases.render(status, operator.csrf, _t, agent_page=_AGENT_OVERVIEW,
                                            refresh_path=refresh_path, self_update=self_update)
            channel_status, _ = self._release_channel_status()
            channel = {"stable": "Stable", "beta": "Beta"}.get(channel_status.get("channel"), _t("Unavailable", "Nicht verfügbar"))
            body = (f'<p>{_t("Active public update channel", "Aktiver öffentlicher Update-Kanal")}: <strong>{escape(channel)}</strong> '
                    f'<a href="/operator/mcp-settings#update-channel">{_t("Change", "Ändern")}</a></p>'
                    f'<p role="status">{escape(web_tune_releases.public_channel_notice(channel_status, _t))}</p>' + body)
            self._send(200, "text/html; charset=utf-8", _subpage(_t("Thelyn updates", "Thelyn-Updates"), body).encode())

        def _refresh_releases(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 2048:
                    raise ValueError
                data = self.rfile.read(length)
                if len(data) != length:
                    raise ValueError
                form = parse_qs(data.decode("utf-8"), strict_parsing=True, max_num_fields=1)
                if set(form) != {"csrf"} or len(form["csrf"]) != 1 or not compare_digest(
                        form["csrf"][0].encode("utf-8"), operator.csrf.encode()):
                    self.send_error(403)
                    return
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            try:
                release_actions["refresh"]()
            except (OSError, ValueError, sqlite3.Error):
                self.send_error(503)
                return
            self._send(303, "text/plain", b"", location=web_tune_releases.PATH
                       if self.path == web_tune_releases.PATH + "/refresh" else "/operator/releases")

        def _uninstall_page(self):
            if not self._require_operator():
                return
            try:
                content = uninstall.render(operator.csrf, _t)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                self.send_error(503)
                return
            self._send(200, "text/html; charset=utf-8", _subpage(_t("Uninstall", "Deinstallation"), content).encode())

        def _uninstall_action(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 16384:
                    raise ValueError
                data = self.rfile.read(length)
                if len(data) != length:
                    raise ValueError
                form = parse_qs(data.decode("utf-8"), strict_parsing=True, max_num_fields=8)
                if any(len(values) != 1 for values in form.values()):
                    raise ValueError
                csrf = form.pop("csrf", [])
                if len(csrf) != 1 or not compare_digest(csrf[0].encode("utf-8"), operator.csrf.encode()):
                    self.send_error(403)
                    return
                body = uninstall.action({key: values[0] for key, values in form.items()}, operator.csrf, _t)
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            except (OSError, RuntimeError):
                self.send_error(503)
                return
            self._send(200, "text/html; charset=utf-8", _subpage(_t("Uninstall", "Deinstallation"), body).encode())

        def _turnback_page(self):
            if not self._require_operator():
                return
            try:
                body = turnback.render(operator.csrf, _t)
            except (OSError, ValueError, TypeError, KeyError):
                self.send_error(503)
                return
            self._send(200, "text/html; charset=utf-8", _subpage("Turnback", body).encode())

        def _turnback_action(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 16384:
                    raise ValueError
                data = self.rfile.read(length)
                if len(data) != length:
                    raise ValueError
                form = parse_qs(data.decode("utf-8"), strict_parsing=True, max_num_fields=6)
                if any(len(values) != 1 for values in form.values()):
                    raise ValueError
                csrf = form.pop("csrf", [])
                if len(csrf) != 1 or not compare_digest(csrf[0].encode("utf-8"), operator.csrf.encode()):
                    self.send_error(403)
                    return
                turnback.action({key: values[0] for key, values in form.items()})
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            except OSError:
                self.send_error(503)
                return
            self._send(303, "text/plain", b"", location=web_turnback.PATH)

        def _with_live_operation(self, kind, handler):
            key = self.headers.get("X-Thelyn-Operation")
            if kind is None or key is None:
                return handler()
            if not self._require_operator():
                return
            if not web_progress.valid_id(key):
                self.send_error(400)
                return
            if not live_jobs.begin(key, kind):
                self.send_error(409)
                return
            self._live_key = key
            try:
                with web_progress.observe(lambda event: live_jobs.progress(key, event)):
                    return handler()
            finally:
                live_jobs.finish(key, 502)
                self._live_key = None

        def _live_operation_read(self, url):
            if not self._require_operator():
                return
            try:
                fields = parse_qs(url.query, strict_parsing=True)
                key, = fields["job"]
                if set(fields) != {"job"} or not web_progress.valid_id(key):
                    raise ValueError
            except (KeyError, ValueError):
                self.send_error(400)
                return
            if url.path.endswith("/result"):
                result = live_jobs.result(key)
                if result is None:
                    self.send_error(404)
                    return
                status, location, body = result
                self._send(status, "text/html; charset=utf-8", body or b"", location=location)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            revision = 0
            try:
                # A finite stream permits proxies and expired sessions to reconnect.
                for _ in range(12):
                    if not self._operator_valid():
                        return
                    row = live_jobs.snapshot(key, revision, wait=5)
                    if row is None:
                        self.wfile.write(b'data: {"state":"missing"}\n\n')
                        self.wfile.flush()
                        return
                    if row["revision"] != revision:
                        revision = row["revision"]
                        self.wfile.write(b"data: " + json.dumps(row).encode() + b"\n\n")
                    else:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    if row["state"] != "running":
                        return
            except (OSError, BrokenPipeError):
                return

        def do_GET(self):
            try:
                url = urlsplit(self.path)
            except ValueError:
                self.send_error(400)
                return
            if self.command == "GET" and url.path in {"/operator/operations/events", "/operator/operations/result"}:
                self._live_operation_read(url)
                return
            kind = "scan" if self.command == "GET" and url.path == "/inventory" and parse_qs(url.query).get("refresh") == ["1"] else None
            self._with_live_operation(kind, self._do_GET)

        def _do_GET(self):
            try:
                url = urlsplit(self.path)
                path = url.path
            except ValueError:
                self.send_error(400)
                return
            if path == _SESSION_STATUS:
                if url.query or self.command != "GET":
                    self.send_error(404)
                    return
                # Check availability without refreshing the inactivity deadline.
                status = 204 if self._browser_session_valid(touch=False) else 401
                self._send(status, "text/plain; charset=utf-8", b"")
                return
            if push_enabled and policy_pages is not None and path == "/operator/web-push/decision-token":
                if url.query:
                    self.send_error(400)
                elif self._require_operator():
                    self._send(200, "application/json", json.dumps({"csrf": operator.csrf}).encode())
                return
            if push_enabled and path == "/operator/web-push/https":
                if not self._require_operator():
                    return
                content = web_push_ui.https_help(_t)
                self._send(200, "text/html; charset=utf-8", _subpage(_t("Web UI HTTPS setup", "HTTPS-Einrichtung der Weboberfläche"), content).encode())
                return
            if push_enabled and path == web_push_ui.PATH:
                if url.query:
                    self.send_error(400)
                elif self._require_operator():
                    content = web_push_ui.content(push_service.public_key, operator.csrf, _web_lang.get(), _t)
                    self._send(200, "text/html; charset=utf-8", _subpage(_t("Notifications", "Benachrichtigungen"), content).encode())
                return
            if agent_uninstall_enabled and path == web_agent_uninstall.SCRIPT_PATH:
                if url.query:
                    self.send_error(400)
                elif self._require_operator():
                    self._send(200, "application/javascript; charset=utf-8", web_agent_uninstall.SCRIPT)
                return
            if agent_install_enabled and path in {_AGENT_INSTALL, _AGENT_COPY_PATH, _AGENT_QEMU_HELP}:
                if url.query:
                    self.send_error(400)
                    return
                if not self._require_operator():
                    return
                if path == _AGENT_COPY_PATH:
                    self._send(200, "application/javascript; charset=utf-8", _AGENT_COPY_JS)
                    return
                if path == _AGENT_QEMU_HELP:
                    title = _t("Set up QEMU Guest Agent", "QEMU Guest Agent einrichten")
                    self._send(200, "text/html; charset=utf-8", _subpage(title, web_agent_install.qemu_help(_t)).encode())
                    return
                title = _t("Install a host agent", "Host-Agent installieren")
                body = web_agent_install.form(operator.csrf, _AGENT_INSTALL, _AGENT_QEMU_HELP, _AGENT_COPY_PATH, _t)
                self._send(200, "text/html; charset=utf-8", _subpage(title, body).encode(), allow_script=True)
                return
            if path == "/language" and self.command == "GET":
                choices = {"lang=en": ("en", "/"), "lang=de": ("de", "/"),
                           "lang=en&view=setup": ("en", "/setup"),
                           "lang=de&view=setup": ("de", "/setup"),
                           "lang=en&view=settings": ("en", "/operator/mcp-settings"),
                           "lang=de&view=settings": ("de", "/operator/mcp-settings")}
                selection = choices.get(url.query)
                if selection is None:
                    self.send_error(400)
                    return
                lang, location = selection
                self._send(303, "text/plain", b"", location=location,
                           cookies=(f"commander_web_lang={lang}; Path=/; Max-Age=31536000; SameSite=Lax",))
                return
            if local_enabled and path == "/login":
                if self.command != "GET" or url.query or bootstrap.state() != "ready":
                    self.send_error(404)
                    return
                if self._operator_valid():
                    self._send(303, "text/plain", b"", location="/")
                    return
                self._local_login_page()
                return
            if oidc is not None and path in {"/oidc/login", "/oidc/callback", "/oidc/session"}:
                self._oidc_get(path, url.query)
                return
            if bootstrap is not None and path == "/setup":
                try:
                    state = bootstrap.state()
                except WebBootstrapError:
                    self.send_error(503)
                    return
                if state != "setup":
                    self.send_error(404)
                    return
                address_fields = ai_client_pages.setup_address_fields(_web_lang.get()) if ai_client_pages is not None else ""
                form = (f'<p>{_t("Use the initial password only for this setup.", "Das Startpasswort gilt nur für diese Einrichtung.")}</p>'
                        '<form method="post" action="/setup">'
                        f'<input type="hidden" name="csrf" value="{escape(operator.setup_csrf)}">'
                        f'<p><label>{_t("Username", "Benutzername")} <input name="username" value="Admin" autocomplete="username" required></label></p>'
                        f'<p><label>{_t("Initial password", "Startpasswort")} <input type="password" name="start" required></label></p>'
                        f'<p><label>{_t("New password", "Neues Passwort")} <input type="password" name="new" autocomplete="new-password" required></label></p>'
                        f'<p><label>{_t("Repeat new password", "Neues Passwort wiederholen")} <input type="password" name="repeat" autocomplete="new-password" required></label></p>'
                        + address_fields
                        + f'<button type="submit">{_t("Set operator password", "Betreiberpasswort setzen")}</button></form>')
                self._send(200, "text/html; charset=utf-8", _subpage(f"{_t('Set up operator', 'Betreiber einrichten')}", _languages(setup=True) + form, setup=True).encode())
                return
            if operator is not None and tune_apply is not None and path == web_tune_docker.PATH + "/receipt":
                if self._require_operator():
                    self._tune_apply_receipt(url.query)
                return
            if operator is not None and path == web_tune_docker.PATH:
                if self._require_operator():
                    self._tune_docker_page(url.query)
                return
            if tune_enabled and path == web_tune.PATH:
                if self._require_operator():
                    self._tune_page(url.query)
                return
            if operator is not None and path == web_uninstall.PATH:
                if url.query:
                    self.send_error(400)
                else:
                    self._uninstall_page()
                return
            if turnback_enabled and path == web_turnback.PATH:
                if url.query:
                    self.send_error(400)
                else:
                    self._turnback_page()
                return
            if operator is not None and path == _AGENT_OVERVIEW:
                if url.query:
                    self.send_error(400)
                elif self._require_operator():
                    self._agent_overview_page()
                return
            if agent_update_enabled and path == _AGENT_UPDATE:
                if self._require_operator():
                    self._agent_update_page()
                return
            if (releases_enabled and path == "/operator/releases") or (operator is not None and path == web_tune_releases.PATH):
                if url.query:
                    self.send_error(400)
                    return
                self._release_page()
                return
            if operator is not None and path == web_ssh.PATH:
                if url.query:
                    self.send_error(400)
                else:
                    self._ssh_page()
                return
            if operator is not None and path in target_views:
                if editor_enabled:
                    self._get_editor(url.query, path=path)
                elif self._require_operator():
                    title = _t(*target_views[path][1])
                    self._send(200, "text/html; charset=utf-8", _subpage(title, f'<p>{_t("Target editing is not configured in this installation.", "Zielbearbeitung ist in dieser Installation nicht eingerichtet.")}</p>').encode())
                return
            if editor_enabled and path == "/operator/headers":
                self._get_editor(url.query)
                return
            if ai_client_pages is not None and path == _AI_COPY_PATH:
                if url.query:
                    self.send_error(400)
                elif self._require_operator():
                    self._send(200, "application/javascript; charset=utf-8", _AI_COPY_JS)
                return
            if ai_client_pages is not None and path in _AI_CLIENT_PAGES:
                if url.query:
                    self.send_error(400)
                elif self._require_operator():
                    self._ai_client_page(section=_AI_CLIENT_PAGES[path])
                return
            if policy_pages is not None and path == "/operator/approvals/content":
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
            if policy_pages is not None and path in {"/operator/policy", "/operator/approvals"}:
                if url.query:
                    self.send_error(400)
                elif self._require_operator():
                    self._policy_page(path)
                return
            if path == "/operator/approvals/issue" and policy_pages is None and bootstrap is not None and issue_approval is not None:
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
            if path == "/operator/history/measurements" and operator is not None:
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
            if path in {"/operator/history/trace", "/operator/history/detail"} and operator is not None:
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
            if path == "/operator/history" and operator is not None:
                if not self._require_operator():
                    return
                try:
                    query = parse_qs(url.query, strict_parsing=True, keep_blank_values=True, max_num_fields=11)
                    self._send(200, "text/html; charset=utf-8", history_page(query).encode())
                except ValueError:
                    self.send_error(400)
                return
            if path in {"/operator/audit", "/operator/approvals"} and operator is not None:
                if url.query:
                    self.send_error(400)
                    return
                if self._require_operator():
                    link = path == "/operator/approvals" and bootstrap is not None and issue_approval is not None
                    self._send(200, "text/html; charset=utf-8", _operator_page(path, audit_path, issue=link, identities=client_names()).encode())
                return
            if incoming_enabled and path == web_incoming_webhooks.PATH:
                if not self._require_operator():
                    return
                try:
                    query = parse_qs(url.query, strict_parsing=True, max_num_fields=1)
                    if query not in ({}, {"saved": ["1"]}):
                        raise ValueError
                    from . import web_ai_clients
                    defaults = getattr(web_ai_clients,"endpoint_defaults",lambda env:(
                        env.get("HOMELAB_COMMANDER_AI_LOCAL_MCP_URL",""),
                        env.get("HOMELAB_COMMANDER_AI_PUBLIC_MCP_URL","")))(os.environ)
                    addresses = defaults
                    copy_script = None
                    if ai_client_pages is not None:
                        endpoints = getattr(ai_client_pages.registry,"endpoints",None)
                        if endpoints is not None:
                            addresses = endpoints(ai_client_pages.operator,default=getattr(ai_client_pages,"defaults",defaults))
                        copy_script = getattr(web_ai_clients,"COPY_PATH",None)
                    content = web_incoming_webhooks.render(incoming_webhooks, operator.csrf, _t, saved=bool(query),
                                                          addresses=addresses, copy_script=copy_script)
                except (ValueError, KeyError, TypeError, OSError, GiteaError, ProxmoxError):
                    self._send(400, "text/plain; charset=utf-8", _t("Incoming webhook configuration unavailable", "Eingehende Webhook-Konfiguration nicht verfügbar").encode())
                    return
                self._send(200, "text/html; charset=utf-8", _subpage(_t("Incoming webhooks", "Eingehende Webhooks"), content).encode())
                return
            if outgoing_enabled and path == web_outgoing_webhooks.PATH:
                if not self._require_operator():
                    return
                try:
                    query = parse_qs(url.query, strict_parsing=True, max_num_fields=2)
                    if set(query) - {"notice", "page"} or any(len(v) != 1 for v in query.values()):
                        raise ValueError
                    page = int(query.get("page", ["0"])[0])
                    if not 0 <= page <= 100000:
                        raise ValueError
                    notice = query.get("notice", [""])[0]
                    content = web_outgoing_webhooks.render(outgoing_webhooks, operator.csrf, _t, notice=notice, page=page)
                except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, GiteaError, ProxmoxError):
                    self._send(400, "text/plain; charset=utf-8", _t("Outgoing webhook configuration unavailable", "Ausgehende Webhook-Konfiguration nicht verfügbar").encode())
                    return
                self._send(200, "text/html; charset=utf-8", _subpage(_t("Outgoing webhooks", "Ausgehende Webhooks"), content).encode())
                return
            if path in {web_triage.PATH, web_triage.START_PATH} and operator is not None:
                if not self._require_operator():
                    return
                try:
                    query = parse_qs(url.query, strict_parsing=True, keep_blank_values=True, max_num_fields=4)
                    # The existing archived-result read path remains available on
                    # older installations. New manual probes use an explicit
                    # trusted operator dispatcher, never the generic read tester.
                    triage_read = read
                    if triage_actions is not None:
                        try:
                            available = triage_actions[0]()
                            triage_read = triage_actions[1]
                        except (OSError, ValueError):
                            available = {"operations": []} if path == web_triage.START_PATH else current_catalog()
                    else:
                        available = {"operations": []} if path == web_triage.START_PATH else current_catalog()
                    routes = _web_routes(available)
                    if path == web_triage.START_PATH:
                        content = web_triage.render_start(query, available, routes, triage_read, _t, csrf=operator.csrf, actor_label=triage_actor_display())
                    else:
                        content = web_triage.render(query, routes, triage_read, _t, actor_label=triage_actor_display())
                except (ValueError, KeyError, TypeError, OSError, GiteaError, ProxmoxError, RestError):
                    self._send(400, "text/plain; charset=utf-8", _t("Triage results unavailable", "Triage-Ergebnisse nicht verfügbar").encode())
                    return
                title = _t("Start diagnosis", "Diagnose starten") if path == web_triage.START_PATH else _t("Results", "Ergebnisse")
                self._send(200, "text/html; charset=utf-8", _subpage(title, content).encode())
                return
            if path in {"/api/providers", "/webhooks"} and not url.query:
                self._category(path)
                return
            if path == "/operator/account" and operator is not None and not url.query:
                if self._require_operator():
                    self._account_page()
                return
            if path in {"/operator/mcp-settings", "/operator/settings"} and operator is not None and not url.query:
                if self._require_operator():
                    self._settings_page()
                return
            if (path in {"/inventory", "/api/read"} and catalog_reader is not None
                    and operator is not None and not self._require_operator()):
                return
            if path == "/inventory" and "infrascan.snapshot" not in _web_routes(current_catalog()):
                notice = _t("No inventory source is currently reported. Configure a source or check its connection.",
                            "Derzeit wird keine Inventarquelle gemeldet. Richten Sie eine Quelle ein oder prüfen Sie deren Verbindung.")
                self._send(200, "text/html; charset=utf-8", _subpage("InfraScan", f"<p>{notice}</p>").encode())
                return
            if path == _AGENT_OVERVIEW and not agent_overview_enabled:
                self._send(200, "text/html; charset=utf-8", _subpage(_t("Host Agents", "Host-Agenten"), f"<p>{_t('Host Agent data is not connected.', 'Host-Agentendaten sind nicht angebunden.')}</p>").encode())
                return
            if path == "/inventory":
                try:
                    if self.command != "GET" or len(url.query) > 1024:
                        raise ValueError
                    query = parse_qs(url.query, strict_parsing=True, keep_blank_values=True, max_num_fields=2)
                    if set(query) - {"q", "refresh"} or any(len(v) != 1 for v in query.values()):
                        raise ValueError
                    search = query.get("q", [""])[0].strip()
                    refresh = query.get("refresh", [""])[0]
                    if refresh not in {"", "1"}:
                        raise ValueError
                    if len(search) > 120:
                        raise ValueError
                except ValueError:
                    self.send_error(400)
                    return
                try:
                    from .infrascan import collect_inventory
                    snap = collect_inventory(read, refresh=bool(refresh))
                    if refresh:
                        web_progress.inventory(snap["sources"])
                        live_jobs.remember_inventory(snap["sources"])
                    parts = []
                    labels = {"complete": f"{_t('Complete', 'Vollständig')}", "partial": f"{_t('Partial', 'Teilweise')}", "unavailable": f"{_t('Unreachable', 'Nicht erreichbar')}"}
                    for src in snap["sources"]:
                        source_titles = {"installation.host": _t("Thelyn installation OS", "Thelyn-Installationssystem"),
                                         "host-agent.profiles": _t("Enrolled Host Agents", "Gekoppelte Host-Agenten")}
                        title = escape(source_titles.get(src["source"], str(src["source"]))) + " · " + escape(str(src.get("target", "Standardziel")))
                        def label(row):
                            return str(row.get("name") or row["id"])
                        matched = [row for row in src["items"] if not search or search.casefold() in
                                   " ".join((label(row), str(row.get("id", "")), str(row.get("state", "")),
                                             str(src.get("target", "")), str(src["source"]),
                                             json.dumps(row.get("evidence", {}), ensure_ascii=False))).casefold()]
                        def render(row):
                            state_labels = {"observed": _t("Observed", "Erfasst"),
                                            "stale": _t("Last known (stale)", "Letzter Stand (veraltet)"),
                                            "unknown": _t("Not reported", "Nicht gemeldet")}
                            state = state_labels.get(row.get("state"), str(row.get("state", "")))
                            detail = ""
                            if row.get("scope"):
                                scope = {"installation-os": _t("Installation OS, not the underlying hypervisor", "Installationssystem, nicht der zugrunde liegende Hypervisor"),
                                         "enrolled-agent": _t("Authenticated Agent profile", "Authentifiziertes Agentenprofil")}
                                detail += f'<p>{escape(scope.get(row["scope"], str(row["scope"])))}</p>'
                            if row.get("observed_at"):
                                stamp = escape(str(row["observed_at"]))
                                detail += f'<p>{_t("Observed at", "Erfasst am")}: <time data-local-time datetime="{stamp}">{stamp}</time></p>'
                            evidence = row.get("evidence", {})
                            fields = {
                                "operating_system": _t("Operating system", "Betriebssystem"),
                                "platform": _t("Architecture", "Architektur"),
                                "logical_cpus": _t("Logical CPUs", "Logische CPUs"),
                                "memory_bytes": _t("RAM", "Arbeitsspeicher"),
                                "root_total_bytes": _t("Root filesystem capacity", "Kapazität Root-Dateisystem"),
                                "runtimes": _t("Detected runtime executables", "Erkannte Laufzeit-Programme"),
                                "package_managers": _t("Detected package managers", "Erkannte Paketmanager"),
                            }
                            for key, name in fields.items():
                                if key not in evidence:
                                    continue
                                value = evidence[key]
                                if value is None:
                                    value = _t("Unknown", "Unbekannt")
                                elif key in ("memory_bytes", "root_total_bytes") and type(value) is int:
                                    value = f"{value / (1024 ** 3):.2f} GiB"
                                elif isinstance(value, list):
                                    value = ", ".join(str(item) for item in value) or _t("Not detected", "Nicht erkannt")
                                detail += f'<p>{name}: {escape(str(value))}</p>'
                            return "<li>" + escape(label(row)) + " · " + escape(state) + detail + "</li>"
                        entries = "".join(render(row) for row in matched)
                        status = labels.get(src["status"], f"{_t('Unknown', 'Unbekannt')}")
                        if src.get("truncated"):
                            status += f" · {_t('Results truncated', 'Ergebnis gekürzt')}"
                        aliases = [escape(str(alias)) for alias in src.get("aliases", [])]
                        alias_note = f"<p>{_t('Aliases:', 'Weitere Namen:')} " + ", ".join(aliases) + "</p>" if aliases else ""
                        count = (_t("{count} of {total} entries", "{count} von {total} Einträgen").format(count=len(matched), total=len(src["items"]))
                                 if search else _t("{count} entries", "{count} Einträge").format(count=len(matched)))
                        notice = ""
                        if src.get("reason") == "installation_host_evidence_unavailable":
                            notice = f'<p>{_t("Installation host is not observed. No container information is substituted.", "Das Installationssystem wurde nicht erfasst. Container-Daten werden nicht als Ersatz ausgegeben.")}</p>'
                        if src["source"] == "host-agent.profiles" and src["status"] == "complete" and not src["items"]:
                            notice = f'<p><a href="{_AGENT_OVERVIEW}">{_t("No Host Agents enrolled.", "Keine Host-Agenten gekoppelt.")}</a></p>'
                        if isinstance(src.get("refresh"), dict):
                            result = src["refresh"]
                            if result.get("status") == "in_progress":
                                notice += f'<p role="status">{_t("Profile refresh is already running.", "Profilaktualisierung läuft bereits.")}</p>'
                            else:
                                if result.get("status") != "completed":
                                    notice += f'<p role="status">{_t("Profile refresh is incomplete; some agents remain unprocessed.", "Profilaktualisierung ist unvollständig; einige Host-Agenten wurden nicht bearbeitet.")}</p>'
                                refresh_note = _t("Profiles refreshed: {updated} of {attempted}; {unconfirmed} not confirmed.",
                                                  "Profile aktualisiert: {updated} von {attempted}; {unconfirmed} nicht bestätigt.")
                                notice += f'<p role="status">{escape(refresh_note.format(updated=result.get("updated"), attempted=result.get("attempted"), unconfirmed=result.get("unconfirmed")))}</p>'
                                if result.get("additional"):
                                    notice += f'<p>{_t("Additional agents remain to be refreshed.", "Weitere Host-Agenten müssen noch aktualisiert werden.")}</p>'
                        parts.append(f"<section><h2>{title}</h2><p>{status} · {count}</p>{alias_note}{notice}<ul>{entries}</ul></section>")
                    refresh_button = (f'<button type="submit" name="refresh" value="1">{_t("Start scan", "Scan starten")}</button>'
                                      if snap["sources"] else "")
                    form = ('<section><form action="/inventory" method="get">'
                            f'<label>{_t("Search inventory", "Inventar durchsuchen")} <input name="q" maxlength="120" value="{escape(search)}"></label> '
                            f'<button type="submit">{_t("Search", "Suchen")}</button> {refresh_button} <a href="/inventory">{_t("Reset", "Zurücksetzen")}</a></form></section>')
                    body = _subpage(f"{_t('InfraScan inventory', 'InfraScan-Inventar')}", form + web_progress.inventory_summary(snap["sources"], _t, confirmed=live_jobs.last_inventory()) + ("".join(parts) or f"<p>{_t('No sources configured.', 'Keine Quellen konfiguriert.')}</p>")).encode()
                except (KeyError, ValueError, IndexError, TypeError, OSError, subprocess.SubprocessError):
                    self.send_error(502)
                    return
                self._send(200, "text/html; charset=utf-8", body)
                return
            if path == "/api/read":
                try:
                    if self.command != "GET" or len(url.query) > 4096:
                        raise ValueError
                    query = parse_qs(url.query, strict_parsing=True, max_num_fields=2,
                                     keep_blank_values=True)
                    if set(query) != {"operation", "parameters"} or any(
                            len(v) != 1 for v in query.values()):
                        raise ValueError
                    operation = query["operation"][0]
                    if operation not in _web_routes(current_catalog()):
                        raise ValueError
                    args = json.loads(query["parameters"][0] or "{}")
                    if not isinstance(args, dict):
                        raise ValueError
                    result = read(dict(operation=operation, parameters=args))
                    body = json.dumps(result, ensure_ascii=True).encode()
                except (KeyError, ValueError, IndexError, TypeError, OSError, subprocess.SubprocessError):
                    self.send_error(400)
                    return
                self._send(200, "application/json", body)
                return
            if path == "/":
                self._dashboard()
                return
            if path not in pages:
                self.send_error(404)
                return
            kind, body = pages[path]
            self._send(200, kind, body)

        do_HEAD = do_GET

        def _method(self):
            self._send(405, "text/plain; charset=utf-8", _t("Method not allowed", "Methode nicht erlaubt").encode(), allow="GET, HEAD")

        def _setup(self):
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 8192:
                    raise ValueError
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError
                form = parse_qs(raw.decode("utf-8"), strict_parsing=True, keep_blank_values=True,
                                max_num_fields=7, errors="strict")
                required = {"csrf", "start", "new", "repeat"}
                optional = {"username", "setup_local", "setup_local_manual"}
                if not required <= set(form) <= required | optional or any(len(v) != 1 for v in form.values()):
                    raise ValueError
                if not compare_digest(form["csrf"][0].encode("utf-8"), operator.setup_csrf.encode()):
                    self.send_error(403)
                    return
                if form["new"][0] != form["repeat"][0]:
                    raise ValueError
                username = form.get("username", ["operator"])[0]
                selected = form.get("setup_local", [""])[0]
                manual = form.get("setup_local_manual", [""])[0]
                if ai_client_pages is None and (selected or manual):
                    raise ValueError
                local_address = ai_client_pages.validate_setup_address(selected, manual) if ai_client_pages is not None else ""
                if not bootstrap.complete_setup(form["start"][0], form["new"][0], username):
                    self.send_error(403)
                    return
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            except WebBootstrapError:
                self.send_error(503)
                return
            location = "/"
            if local_address:
                try:
                    if not ai_client_pages.save_setup_address(local_address):
                        location = "/operator/mcp-settings#endpoint-settings"
                except (OSError, sqlite3.Error):
                    # Operator setup already succeeded; the address can be saved on Settings.
                    location = "/operator/mcp-settings#endpoint-settings"
            self._send(303, "text/plain; charset=utf-8", b"", location=location,
                       cookies=(operator.sessions.begin(username),))

        def _local_form(self, *, fields, optional=(), max_length=8192):
            if (len(self.headers.get_all("Content-Length", [])) != 1
                    or self.headers.get("Transfer-Encoding")
                    or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                raise ValueError
            length = int(self.headers["Content-Length"])
            if not 0 < length <= max_length:
                raise ValueError
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError
            values = parse_qs(raw.decode("utf-8"), strict_parsing=True, keep_blank_values=True,
                              max_num_fields=len(fields)+len(optional), errors="strict")
            if not set(fields) <= values.keys() <= set(fields) | set(optional) or any(len(v) != 1 for v in values.values()):
                raise ValueError
            return {k: v[0] for k, v in values.items()}

        def _local_login_page(self, *, invalid_credentials=False):
            form = ('<form method="post" action="/login">'
                    f'<input type="hidden" name="csrf" value="{escape(operator.setup_csrf)}">'
                    f'<p><label>{_t("Username", "Benutzername")} <input name="username" autocomplete="username" required></label></p>'
                    f'<p><label>{_t("Password", "Passwort")} <input type="password" name="password" autocomplete="current-password" required></label></p>'
                    f'<p><label class="remember-session"><input type="checkbox" name="remember" value="1"><span>{_t("Remember me", "Angemeldet bleiben")}</span></label></p>'
                    f'<button type="submit">{_t("Sign in", "Anmelden")}</button></form>')
            if oidc_linked():
                form += f'<p><a href="/oidc/login">{_t("Sign in with Pocket ID", "Mit Pocket ID anmelden")}</a></p>'
            if invalid_credentials:
                form = (f'<p class="login-error" role="alert">{_t("Incorrect username or password.", "Benutzername oder Passwort falsch.")}</p>' + form)
            self._send(403 if invalid_credentials else 200, "text/html; charset=utf-8", _subpage(_t("Sign in", "Anmelden"), form).encode())

        def _local_login(self):
            try:
                values = self._local_form(fields=("csrf", "username", "password"), optional=("remember",))
                if (not compare_digest(values["csrf"].encode(), operator.setup_csrf.encode())
                        or values.get("remember", "0") not in {"0", "1"}):
                    self.send_error(403)
                    return
                if not bootstrap.verify_operator(values["password"], values["username"]):
                    self._local_login_page(invalid_credentials=True)
                    return
            except (ValueError, UnicodeError, OSError, WebBootstrapError):
                self.send_error(403)
                return
            try:
                session = operator.sessions.begin(values["username"], values.get("remember") == "1")
            except (OSError, WebBootstrapError):
                self.send_error(503)
                return
            self._send(303, "text/plain", b"", location="/", cookies=(session,))

        def _local_logout(self):
            if not self._require_operator():
                return
            try:
                values = self._local_form(fields=("csrf",))
                if not compare_digest(values["csrf"].encode(), operator.csrf.encode()):
                    raise ValueError
            except (ValueError, UnicodeError, OSError):
                self.send_error(403)
                return
            try:
                cookies = [operator.sessions.logout(self.headers.get_all("Cookie", []))]
            except (OSError, WebBootstrapError):
                self.send_error(503)
                return
            if oidc is not None:
                cookies.append(oidc.logout(self.headers.get_all("Cookie", [])))
            self._send(303, "text/plain", b"", location=(self._browser_login_target() if self._browser_document() else None) or "/", cookies=cookies)

        def _oidc_get(self, path, query):
            try:
                if self.command != "GET" or bootstrap.state() != "ready":
                    self.send_error(404)
                    return
                if path == "/oidc/session" and not query:
                    if not self._require_operator():
                        return
                    form = ('<form method="post" action="/oidc/logout">'
                            f'<input type="hidden" name="csrf" value="{escape(operator.csrf)}">'
                            f'<button type="submit">{_t("Sign out of OIDC", "OIDC-Sitzung abmelden")}</button></form>')
                    self._send(200, "text/html; charset=utf-8", _subpage(f"{_t('Operator sign-in', 'Betreiber-Anmeldung')}", form).encode())
                    return
                if path == "/oidc/login" and not query:
                    url, flow_cookie = oidc.begin()
                    self._send(303, "text/plain", b"", location=url, cookies=(flow_cookie,))
                    return
                if path != "/oidc/callback" or len(query) > 8192:
                    self.send_error(400)
                    return
                values = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=4)
                # Some providers echo the granted scope. It is not used to authorize the session.
                if (not {"state", "code"} <= values.keys() <= {"state", "code", "iss", "scope"}
                        or any(len(v) != 1 for v in values.values())
                        or not values["state"][0] or not values["code"][0]
                        or values.get("iss", [oidc.issuer])[0] != oidc.issuer):
                    self.send_error(403)
                    return
                flow = cookie_value(self.headers.get_all("Cookie", []), FLOW_COOKIE)
                if isinstance(oidc, WebOIDC):
                    local_signed = local_enabled and bool(operator.sessions.username(self.headers.get_all("Cookie", []))
                                                         or operator.valid(self.headers.get_all("Authorization", [])))
                    session = oidc.finish(flow, values["state"][0], values["code"][0], allow_link=local_signed)
                else:
                    session = oidc.finish(flow, values["state"][0], values["code"][0])
            except Exception:
                # The provider or token library can raise several exception types.
                # Never echo details, since they can contain credentials or tokens.
                self.send_error(403)
                return
            self._send(303, "text/plain", b"", location="/",
                       cookies=(session, cookie(FLOW_COOKIE, "", 0)))

        def _oidc_link(self):
            if not self._require_operator():
                return
            try:
                values = self._local_form(fields=("csrf",))
                if not compare_digest(values["csrf"].encode(), operator.csrf.encode()):
                    raise ValueError
                url, flow_cookie = oidc.begin(link=True)
            except Exception:
                self.send_error(403)
                return
            self._send(303, "text/plain", b"", location=url, cookies=(flow_cookie,))

        def _oidc_logout(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 2048:
                    raise ValueError
                fields = parse_qs(self.rfile.read(length).decode(), strict_parsing=True, max_num_fields=1)
                if set(fields) != {"csrf"} or len(fields["csrf"]) != 1 or not compare_digest(
                        fields["csrf"][0].encode(), operator.csrf.encode()):
                    raise ValueError
            except (ValueError, UnicodeError, OSError):
                self.send_error(403)
                return
            headers = self.headers.get_all("Cookie", [])
            cleared = [oidc.logout(headers)]
            if local_enabled and operator.sessions.username(headers):
                cleared.append(operator.sessions.logout(headers))
            self._send(303, "text/plain", b"", location=(self._browser_login_target() if self._browser_document() else None) or "/", cookies=cleared)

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

        def _issue_agent_install(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 2048:
                    raise ValueError
                fields = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True,
                                  strict_parsing=True, max_num_fields=4)
                if (not {"csrf", "agent_id"} <= set(fields)
                        or set(fields) - {"csrf", "agent_id", "execution", "guest_id"}
                        or any(len(v) != 1 for v in fields.values())):
                    raise ValueError
                if not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                agent_id = fields["agent_id"][0]
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", agent_id):
                    raise ValueError
                execution, guest_id = web_agent_install.placement(fields)
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            try:
                command = issue_agent_install(agent_id)
                if not isinstance(command, str) or not command or len(command) > 131072:
                    raise ValueError
            except (OSError, ValueError, TypeError, GiteaError, subprocess.SubprocessError):
                self.send_error(503)
                return
            command = web_agent_install.command_for(command, execution, guest_id)
            title = web_agent_install.title_for(execution, _t)
            copied = _t("Copied.", "Kopiert.")
            manual = _t("Command selected. Copy it manually.", "Befehl markiert. Bitte manuell kopieren.")
            body = ('<dialog open aria-labelledby="agent-install-title" class="agent-install-dialog">'
                    f'<h2 id="agent-install-title">{title}</h2>'
                    f'<p>{_t("Copy the complete command and run it in the indicated terminal. Keep this page open until you have copied it.", "Kopieren Sie den vollständigen Befehl und führen Sie ihn im angegebenen Terminal aus. Lassen Sie diese Seite offen, bis Sie den Befehl kopiert haben.")}</p>'
                    f'<textarea id="agent-install-command" rows="12" cols="72" aria-label="{title}" readonly>{escape(command)}</textarea>'
                    f'<p><button type="button" id="agent-install-copy" aria-label="{_t("Copy command", "Befehl kopieren")}">⧉ {_t("Copy command", "Befehl kopieren")}</button></p>'
                    f'<p role="status" id="agent-copy-status" data-copied="{copied}" data-manual="{manual}"></p>'
                    f'<p>{_t("When installation finishes, open Host Agents and check whether your new agent is connected. Generating the command alone does not establish a connection.", "Öffnen Sie nach der Installation die Host-Agenten und prüfen Sie, ob Ihr neuer Agent verbunden ist. Das Erzeugen des Befehls allein stellt keine Verbindung her.")}</p>'
                    f'<p><a href="{_AGENT_OVERVIEW}">{_t("Open Host Agents", "Host-Agenten öffnen")}</a> · <a href="{_AGENT_INSTALL}">{_t("Close", "Schließen")}</a></p></dialog>'
                    f'<script src="{_AGENT_COPY_PATH}" defer></script>')
            self._send(200, "text/html; charset=utf-8", _subpage(title, body).encode(), allow_script=True)

        def _agent_overview_snapshot(self):
            from .host_client import HostClientError
            value = {"release_status": "unavailable", "last_success": None, "items": None}
            if agent_overview is not None:
                try:
                    value = agent_overview()
                except (HostClientError, OSError, ValueError):
                    pass
            self._agent_snapshot_cache = value
            return value

        def _agent_overview_page(self, result=None, snapshot=None, uninstall_result=None):
            title = _t("Host Agents", "Host-Agenten")
            csrf = escape(operator.csrf)
            snapshot = self._agent_overview_snapshot() if snapshot is None else snapshot
            rows = snapshot.get("items")
            body = ""
            if agent_install_enabled:
                body += f'<p><a href="{_AGENT_INSTALL}">{_t("Install a host agent", "Host-Agent installieren")}</a></p>'
            release_status = ("unconfigured" if snapshot.get("release_configured") is False
                              else snapshot.get("release_status"))
            if release_status != "unconfigured" and callable(getattr(agent_overview, "refresh", None)):
                body += (f'<form method="post" action="{_AGENT_OVERVIEW}/refresh">'
                         f'<input type="hidden" name="csrf" value="{csrf}">'
                         f'<button type="submit">{_t("Check now", "Jetzt prüfen")}</button></form>')
            if snapshot.get("last_success"):
                stamp = escape(snapshot["last_success"])
                body += f'<p>{_t("Last successful release check", "Letzte erfolgreiche Versionsprüfung")}: <time data-local-time datetime="{stamp}">{stamp}</time></p>'
            if release_status != "fresh":
                source_message = {
                    "unconfigured": _t("Release source is not configured.", "Keine Update-Quelle eingerichtet."),
                    "unavailable": _t("Release source is unavailable.", "Update-Quelle nicht erreichbar."),
                    "stale": _t("Last release check is stale.", "Letzte Versionsprüfung ist veraltet."),
                }.get(release_status, _t("Update availability not checked.", "Update-Verfügbarkeit nicht geprüft."))
                body += f'<p role="status">{source_message}</p>'
            if result is not None:
                status = result.get("status", "")
                message = {
                    "queued": _t("Update queued.", "Update angestoßen."),
                    "busy": _t("An update is already running.", "Ein Update läuft bereits."),
                    "not_available": _t("This update is no longer available for this agent.",
                                        "Dieses Update ist für diesen Agenten nicht mehr verfügbar."),
                }.get(status, _t("Update was not started.", "Das Update wurde nicht gestartet."))
                body += f'<p role="status">{message}</p>'
            if uninstall_result is not None:
                body += web_agent_uninstall.render_result(uninstall_result, _t)
            if agent_uninstall_enabled:
                for removed in snapshot.get("completed_uninstalls", []):
                    body += f'<p>{escape(removed["agent_id"])}: {_t("Uninstall confirmed", "Deinstallation bestätigt")}</p>'
            if rows is None:
                body += f'<p>{_t("Host Agent list is unavailable.", "Die Liste der Host-Agenten ist nicht erreichbar.")}</p>'
            elif not rows:
                body += f'<p>{_t("No Host Agents enrolled.", "Keine Host-Agenten gekoppelt.")}</p>'
            else:
                cards = []
                for item in rows:
                    agent_id = escape(item["agent_id"])
                    connection = {
                        "connected": _t("Connected", "Verbunden"),
                        "offline": _t("Offline", "Offline"),
                    }.get(item["connection"], _t("No health response", "Keine Statusantwort"))
                    installed = escape(item["installed"] or _t("Unknown", "Unbekannt"))
                    available = escape(item["available"] or _t("Unknown", "Unbekannt"))
                    if item.get("installation") == "incomplete":
                        state = _t("Installation incomplete: native package worker unavailable", "Installation unvollständig: Paketdienst nicht verfügbar")
                    elif item.get("installation") != "complete" and item["newer"] is False:
                        state = _t("Installation status unconfirmed", "Installationsstatus nicht bestätigt")
                    elif item["newer"] is True:
                        state = _t("Update available", "Update verfügbar")
                    elif item["newer"] is False:
                        state = _t("Up to date", "Aktuell")
                    elif snapshot.get("release_status") == "fresh" and item["installed"] and not item["available"]:
                        state = _t("No matching release", "Keine passende Version verfügbar")
                    elif release_status == "unconfigured":
                        state = _t("Release source not configured", "Keine Update-Quelle eingerichtet")
                    elif release_status == "unavailable":
                        state = _t("Release source unavailable", "Update-Quelle nicht erreichbar")
                    elif release_status == "stale":
                        state = _t("Last check stale", "Letzte Prüfung veraltet")
                    else:
                        state = _t("Not checked", "Nicht geprüft")
                    css = "connected" if item["connection"] == "connected" else "offline"
                    card = (f'<article class="agent-card"><div class="agent-card-heading"><h2>{agent_id}</h2>'
                            f'<span class="{css}">{connection}</span></div>'
                            '<dl class="agent-version-pair"><div>'
                            f'<dt>{_t("Installed version", "Installierte Version")}</dt><dd>{installed}</dd>'
                            f'</div><div><dt>{_t("Latest version", "Neueste Version")}</dt><dd>{available}</dd></div></dl>'
                            f'<p class="agent-update-status">{_t("Update status", "Update-Status")}: {state}</p>')
                    job_labels = {
                        "queued": _t("Queued", "Angestoßen"),
                        "awaiting_reconnect": _t("Waiting for agent", "Warte auf den Agenten"),
                        "succeeded": _t("Succeeded", "Erfolgreich"),
                        "failed_before_switch": _t("Did not switch", "Nicht gewechselt"),
                        "rolled_back": _t("Update failed; rollback confirmed", "Update fehlgeschlagen; Rückkehr bestätigt"),
                        "rollback_failed": _t("Update and rollback failed", "Update und Rückkehr fehlgeschlagen"),
                        "unconfirmed": _t("Unconfirmed", "Nicht bestätigt"),
                    }
                    job = item.get("update") or {}
                    if (agent_update_enabled and snapshot.get("updates_configured", True)
                            and item["connection"] == "connected" and item["newer"] is True
                            and job.get("status") not in {"queued", "awaiting_reconnect"}):
                        card += (f'<form method="post" action="{_AGENT_OVERVIEW}">'
                                 f'<input type="hidden" name="csrf" value="{csrf}">'
                                 f'<input type="hidden" name="agent_id" value="{agent_id}">'
                                 f'<input type="hidden" name="version" value="{available}">'
                                 f'<button type="submit">{_t("Update", "Aktualisieren")}</button></form>')
                    elif item["newer"] is True and snapshot.get("updates_configured") is False:
                        card += f'<p>{_t("Update execution source not configured.", "Update-Ausführungsquelle nicht eingerichtet.")}</p>'
                    if job.get("status") in job_labels:
                        job_version = escape(job["version"])
                        card += f'<p class="muted">{job_version}: {job_labels[job["status"]]}</p>'
                    profile = item.get("profile")
                    profile_status = {
                        "observed": _t("Observed", "Erfasst"),
                        "stale": _t("Last known (stale)", "Letzter Stand (veraltet)"),
                    }.get(item.get("profile_status"), _t("Not reported", "Nicht gemeldet"))
                    title_profile = _t("Host profile", "Host-Profil")
                    if profile:
                        unknown = _t("Unknown", "Unbekannt")

                        def fmt(value):
                            return escape(str(value)) if value is not None else unknown

                        def bytes_display(value):
                            return f"{value / (1024 ** 3):.2f} GiB" if value is not None else unknown

                        def listed(values):
                            return ", ".join(fmt(v) for v in values) if values else _t("Not detected", "Nicht erkannt")

                        os_info, cpu, memory = (profile[k] for k in ("os", "cpu", "memory"))
                        disks, network = profile["disks"], profile["network"]
                        entries = [
                            (_t("Observed at", "Erfasst am"), (f'<time data-local-time datetime="{fmt(item.get("profile_observed_at"))}">{fmt(item.get("profile_observed_at"))}</time>' if item.get("profile_observed_at") else unknown)),
                            (_t("Operating system", "Betriebssystem"), fmt(os_info["name"])),
                            (_t("Distribution / version", "Distribution / Version"),
                             f'{fmt(os_info["distribution"])} / {fmt(os_info["version"])}'),
                            (_t("Architecture", "Architektur"), fmt(profile["platform"])),
                            (_t("CPU", "Prozessor"), f'{fmt(cpu["model"])} ({fmt(cpu["logical_cpus"])} logical CPUs)'),
                            (_t("RAM", "Arbeitsspeicher"), bytes_display(memory["total_bytes"])),
                            (_t("Root filesystem capacity", "Kapazität Root-Dateisystem"), bytes_display(disks["root_total_bytes"])),
                            (_t("Block devices", "Blockgeräte"), "; ".join(
                                f'{fmt(d["name"])}: {bytes_display(d["size_bytes"])}' for d in disks["items"]
                            ) or unknown),
                            (_t("Network interfaces", "Netzwerkschnittstellen"), "; ".join(
                                f'{fmt(n["name"])}: {listed(n["addresses"])}' for n in network["interfaces"]
                            ) or unknown),
                            (_t("Package-manager executables", "Paketmanager-Programme"), listed(profile["package_managers"]["detected"])),
                            (_t("Runtime executables", "Laufzeit-Programme"), listed(profile["runtimes"]["detected"])),
                        ]
                        card += (f'<details class="agent-profile"><summary>{title_profile}: {profile_status}</summary><dl>'
                                 + "".join(f"<dt>{label}</dt><dd>{value}</dd>" for label, value in entries)
                                 + "</dl></details>")
                    else:
                        card += f'<p class="muted">{title_profile}: {profile_status}</p>'
                    if agent_uninstall_enabled:
                        card += web_agent_uninstall.render_row(item, csrf, _AGENT_OVERVIEW, _t)
                    cards.append(card + "</article>")
                body += f'<section class="agent-list">{"".join(cards)}</section>'
            if agent_uninstall_enabled:
                body += f'<script src="{web_agent_uninstall.SCRIPT_PATH}" defer></script>'
            self._send(200, "text/html; charset=utf-8", _subpage(title, body).encode(), allow_script=agent_uninstall_enabled)

        def _agent_update_page(self, result=None):
            title = _t("Update host agent", "Host-Agent aktualisieren")
            csrf = escape(operator.csrf)
            result_html = ""
            if result is not None:
                result_html = f'<pre>{escape(json.dumps(result, indent=2))}</pre>'
            body = (result_html
                    + f'<form method="post" action="{_AGENT_UPDATE}">'
                    + f'<input type="hidden" name="csrf" value="{csrf}">'
                    + f'<p><label>{_t("Agent ID", "Agent-ID")} <input name="agent_id" required maxlength="63"></label></p>'
                    + f'<p><label>{_t("Exact version", "Genaue Version")} <input name="version" required maxlength="64"></label></p>'
                    + f'<button type="submit">{_t("Start update", "Update starten")}</button></form>'
                    + f'<form method="post" action="{_AGENT_UPDATE}">'
                    + f'<input type="hidden" name="csrf" value="{csrf}">'
                    + f'<p><label>{_t("Agent ID", "Agent-ID")} <input name="agent_id" required maxlength="63"></label></p>'
                    + f'<p><label>{_t("Job ID", "Auftrags-ID")} <input name="job_id" required maxlength="32"></label></p>'
                    + f'<button type="submit">{_t("Check job status", "Auftragsstatus prüfen")}</button></form>')
            self._send(200, "text/html; charset=utf-8", _subpage(title, body).encode())

        def _agent_update_action(self, *, from_overview=False):
            from .agent_update import _AGENT_ID, _JOB_ID, _VERSION, matches
            from .host_client import HostClientError

            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 2048:
                    raise ValueError
                form = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True,
                                strict_parsing=True, max_num_fields=3)
                if (set(form) not in ({"csrf", "agent_id", "version"}, {"csrf", "agent_id", "job_id"})
                        or any(len(values) != 1 for values in form.values())):
                    raise ValueError
                if not compare_digest(form["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                agent_id = form["agent_id"][0]
                field = "version" if "version" in form else "job_id"
                value = form[field][0]
                if not matches(_AGENT_ID, agent_id) or not matches(_VERSION if field == "version" else _JOB_ID, value):
                    raise ValueError
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            if from_overview:
                snap = self._agent_overview_snapshot()
                if (field != "version" or not any(
                        row["agent_id"] == agent_id and row["connection"] == "connected"
                        and row["newer"] is True and row["available"] == value
                        for row in snap.get("items") or [])):
                    self._agent_overview_page({"status": "not_available"}, snapshot=snap)
                    return
            if invocation_policy is not None:
                from .policy_runtime import Outcome, PolicyStateError

                operation = "host-agent.update" if field == "version" else "host-agent.update_status"
                try:
                    decision = invocation_policy.evaluate(
                        update_policy_bindings[operation], {"agent_id": agent_id, field: value},
                        operator_deliberate=field == "version")
                except (PolicyStateError, KeyError, ValueError, OSError):
                    self.send_error(503)
                    return
                if decision is not Outcome.ALLOW:
                    self.send_error(403)
                    return
            try:
                result = agent_updates[0 if field == "version" else 1](agent_id, value)
            except (HostClientError, OSError, ValueError):
                self.send_error(503)
                return
            if (getattr(self,"_live_key",None) and field=="version"
                    and isinstance(result,dict) and matches(_JOB_ID,result.get("job_id",""))
                    and result.get("status") in {"queued","awaiting_reconnect","busy"}):
                # Respect the pre-existing independent read permission, just as
                # an operator pressing "Check job status" would.
                job_id=result["job_id"]
                allowed=invocation_policy is None
                if invocation_policy is not None:
                    try:
                        allowed=invocation_policy.evaluate(update_policy_bindings["host-agent.update_status"],
                            {"agent_id":agent_id,"job_id":job_id},operator_deliberate=False) is Outcome.ALLOW
                    except (PolicyStateError,KeyError,ValueError,OSError):
                        pass
                if allowed:
                    try:
                        confirmed=web_progress.wait_receipt(lambda:agent_updates[1](agent_id,job_id),
                            {"queued","awaiting_reconnect"})
                        if confirmed is not None:
                            result=confirmed
                    except (HostClientError,OSError,ValueError):
                        pass
            if from_overview:
                self._agent_overview_page(result)
            else:
                self._agent_update_page(result)

        def _refresh_agent_overview(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                count = int(self.headers["Content-Length"])
                if not 0 < count <= 1024:
                    raise ValueError
                fields = parse_qs(self.rfile.read(count).decode(), keep_blank_values=True,
                                  strict_parsing=True, max_num_fields=1)
                if (set(fields) != {"csrf"} or len(fields["csrf"]) != 1
                        or not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode())):
                    self.send_error(403)
                    return
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            from .host_client import HostClientError
            try:
                snapshot = agent_overview.refresh()
            except (HostClientError, OSError, ValueError):
                snapshot = {"release_status": "unavailable", "last_success": None, "items": None}
            self._agent_overview_page(snapshot=snapshot)

        def _web_push_save(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/json"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 8192:
                    raise ValueError
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError
                form = json.loads(raw)
                if not isinstance(form, dict) or not isinstance(form.get("csrf"), str):
                    raise ValueError
                if not compare_digest(form["csrf"].encode("utf-8"), operator.csrf.encode()):
                    self.send_error(403)
                    return
                if set(form) == {"csrf", "action", "subscription", "language"} and form["action"] == "subscribe":
                    result = push_service.subscribe(form["subscription"], form["language"])
                elif set(form) == {"csrf", "action", "endpoint"} and form["action"] == "status":
                    result = push_service.subscribed(form["endpoint"])
                elif set(form) == {"csrf", "action", "endpoint"} and form["action"] == "unsubscribe":
                    result = push_service.unsubscribe(form["endpoint"])
                else:
                    raise ValueError
            except (ValueError, KeyError, TypeError, RecursionError):
                self.send_error(400)
                return
            except (OSError, sqlite3.Error):
                self.send_error(503)
                return
            self._send(200, "application/json", json.dumps(result).encode())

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

        def _ai_client_page(self, *, issued=None, section="overview"):
            try:
                content=ai_client_pages.page(operator.csrf,_web_lang.get(),issued=issued,section=section)
            except (OSError,ValueError):
                self.send_error(503)
                return
            self._send(200,"text/html; charset=utf-8",
                       _subpage({"overview":_t("AI clients","KI-Clients"),
                                 "chat-applications":_t("Chat applications","Chat-Anwendungen"),
                                 "command-line":_t("Command line","Kommandozeile"),
                                 "api":"API"}[section],content).encode(), allow_script=True)

        def _ai_client_action(self, *, settings=False):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length",[]))!=1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type()!="application/x-www-form-urlencoded"):
                    raise ValueError
                count=int(self.headers["Content-Length"])
                if not 0<count<=8192:
                    raise ValueError
                fields=parse_qs(self.rfile.read(count).decode(),keep_blank_values=True,
                                strict_parsing=True,max_num_fields=8)
                if any(len(values)!=1 for values in fields.values()):
                    raise ValueError
                form={key:values[0] for key,values in fields.items()}
                if not compare_digest(form.pop("csrf","").encode(),operator.csrf.encode()):
                    self.send_error(403)
                    return
                if settings:
                    if form.get("command") != "save-endpoints":
                        raise ValueError("invalid MCP settings operation")
                elif form.get("command") == "save-endpoints":
                    # An older cached client page cannot write address settings.
                    # Keep its authenticated form target compatible as navigation only.
                    if set(form) != {"command", "local", "public"}:
                        raise ValueError("invalid MCP settings operation")
                    self._send(303, "text/plain; charset=utf-8", b"", location="/operator/mcp-settings#endpoint-settings")
                    return
                issued=ai_client_pages.apply(form)
            except (ValueError,OSError,UnicodeError,KeyError,TypeError):
                self.send_error(400)
                return
            if settings:
                self._send(303, "text/plain; charset=utf-8", b"", location="/operator/mcp-settings#endpoint-settings")
            elif issued is not None:
                self._ai_client_page(issued=issued)
            else:
                self._send(303,"text/plain; charset=utf-8",b"",location="/operator/ai-clients")

        def _tune_page(self, query):
            from .host_client import HostClientError
            try:
                fields = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=4)
                if set(fields) - {"target", "job", "offset", "candidate_offset"} or any(len(values) != 1 for values in fields.values()):
                    raise ValueError
                selected = fields.get("target", [None])[0]
                job = fields.get("job", [None])[0]
                offset = int(fields.get("offset", ["0"])[0])
                candidate_offset = int(fields.get("candidate_offset", ["0"])[0])
                if candidate_offset < 0 or (candidate_offset and not selected):
                    raise ValueError
                if offset < 0 or (offset and (job is None or not selected)):
                    raise ValueError
                if job is not None and (selected is None or not re.fullmatch(r"[a-f0-9]{32}", job)):
                    raise ValueError
            except ValueError:
                self.send_error(400)
                return
            targets = []
            report = None
            error = False
            try:
                targets = tune_actions[0]()
                if selected is None and targets:
                    selected = targets[0]
                if selected is not None:
                    if selected not in targets:
                        self.send_error(400)
                        return
                    report = tune_actions[1](selected, candidate_offset) if candidate_offset else tune_actions[1](selected)
            except (HostClientError, OSError, ValueError):
                error = True
            job_result = None
            if job is not None and selected in targets:
                try:
                    job_result = web_tune.job_status(selected, job, offset)
                except (HostClientError, OSError, ValueError):
                    pass
            worker_ready = tune_package_worker is None
            if tune_package_worker is not None and selected in targets:
                try:
                    worker_ready = tune_package_worker(selected)
                except (HostClientError, OSError, ValueError):
                    worker_ready = False
            body = web_tune.render(targets, selected, report, operator.csrf, _t, error=error,
                                   package_apply=tune_package_apply is not None, job_id=job, job_result=job_result,
                                   worker_available=worker_ready)
            self._send(200, "text/html; charset=utf-8", _subpage("Tune", body).encode())

        def _tune_check(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                count = int(self.headers["Content-Length"])
                if not 0 < count <= 2048:
                    raise ValueError
                raw = self.rfile.read(count)
                if len(raw) != count:
                    raise ValueError
                fields = parse_qs(raw.decode(), strict_parsing=True, keep_blank_values=True, max_num_fields=2)
                if set(fields) != {"csrf", "target"} or any(len(v) != 1 for v in fields.values()):
                    raise ValueError
                if not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            target = fields["target"][0]
            from .host_client import HostClientError
            try:
                if target not in tune_actions[0]():
                    self.send_error(400)
                    return
                tune_actions[2](target)
            except (HostClientError, OSError, ValueError):
                self.send_error(503)
                return
            self._send(303, "text/plain", b"", location=web_tune.PATH + "?" + urlencode({"target": target}))

        def _tune_package_submit(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                count = int(self.headers["Content-Length"])
                if not 0 < count <= 65536:
                    raise ValueError
                raw = self.rfile.read(count)
                if len(raw) != count:
                    raise ValueError
                fields = parse_qs(raw.decode(), strict_parsing=True, keep_blank_values=True, max_num_fields=65536)
                required = {"csrf", "target", "job", "mode"}
                if not required <= set(fields) or set(fields) - required - {"package"} or any(len(fields[k]) != 1 for k in required):
                    raise ValueError
                if not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                target, job, mode = (fields[k][0] for k in ("target", "job", "mode"))
                names = fields.get("package", [])
                from .host_client import _is_package_job
                if (mode not in ("refresh", "selected", "all")
                        or not _is_package_job({"operation": "package_job", "job_id": job,
                                                "action": "refresh" if mode == "refresh" else "apply",
                                                "all": mode == "all", "packages": names})):
                    raise ValueError
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            from .host_client import HostClientError
            try:
                if target not in tune_actions[0]():
                    self.send_error(400)
                    return
                tune_package_apply(target, job, mode, names)
            except (HostClientError, OSError, ValueError):
                # Acceptance can be unknown after an interrupted request. Keep
                # its exact ID available for status; never blindly resubmit.
                pass
            if getattr(self,"_live_key",None):
                try:
                    web_progress.wait_receipt(lambda:web_tune.job_status(target,job), {"queued","running"})
                except (HostClientError,OSError,ValueError):
                    pass
            self._send(303, "text/plain", b"", location=web_tune.PATH + "?" + urlencode({"target": target, "job": job}))

        def _tune_docker_page(self, query, result=None, selected=None):
            try:
                fields = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=1)
                if set(fields) - {"target"} or any(len(v) != 1 for v in fields.values()):
                    raise ValueError
                selected = fields.get("target", [selected])[0]
            except ValueError:
                self.send_error(400)
                return
            hosts, rows, failed = [], None, False
            try:
                if all(op in _web_routes(current_catalog()) for op in web_tune_docker.OPERATIONS):
                    hosts = [row["target"] for row in read({"operation": "docker.hosts", "parameters": {}})["hosts"]]
                    if selected is None and hosts:
                        selected = hosts[0]
                    if selected is not None:
                        if selected not in hosts:
                            self.send_error(400)
                            return
                        rows = read({"operation": "docker.update_inventory", "parameters": {"target": selected}})["items"]
            except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
                failed = True
            apply = None
            if tune_apply is not None and result is not None and tune_apply.supports(selected):
                from .tune_apply_jobs import TuneApplyError
                try:
                    params = web_tune_docker.selected_apply(selected, rows, result)
                    if params:
                        apply = (params, tune_apply.prepare(params))
                except (TuneApplyError, OSError, sqlite3.Error):
                    failed = True
            body = web_tune_docker.render(hosts, selected, rows, result, operator.csrf, _t, error=failed, apply=apply)
            self._send(200, "text/html; charset=utf-8", _subpage("Tune · Docker", body).encode())

        def _tune_docker_check(self):
            if not self._require_operator():
                return
            try:
                from .docker import FULL_ID
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                count = int(self.headers["Content-Length"])
                if not 0 < count <= 2048:
                    raise ValueError
                raw = self.rfile.read(count)
                if len(raw) != count:
                    raise ValueError
                fields = parse_qs(raw.decode(), strict_parsing=True, keep_blank_values=True, max_num_fields=3)
                if set(fields) != {"csrf", "target", "container_id"} or any(len(v) != 1 for v in fields.values()):
                    raise ValueError
                if not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                target, identity = fields["target"][0], fields["container_id"][0]
                if not FULL_ID.fullmatch(identity) or not all(op in _web_routes(current_catalog()) for op in web_tune_docker.OPERATIONS):
                    raise ValueError
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            try:
                hosts = read({"operation": "docker.hosts", "parameters": {}})["hosts"]
                if target not in {row["target"] for row in hosts}:
                    self.send_error(400)
                    return
                rows = read({"operation": "docker.update_inventory", "parameters": {"target": target}})["items"]
                if identity not in {row["id"] for row in rows}:
                    self.send_error(400)
                    return
                report = read({"operation": "docker.check_container_update",
                               "parameters": {"target": target, "container_id": identity}})
            except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
                self.send_error(503)
                return
            self._tune_docker_page("", result=report, selected=target)

        def _tune_apply_receipt(self, query):
            from .tune_apply_jobs import TuneApplyError
            try:
                fields = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=1)
                if set(fields) != {"receipt"} or len(fields["receipt"]) != 1:
                    raise ValueError
                result = tune_apply.status(fields["receipt"][0])
            except (ValueError, TuneApplyError):
                self.send_error(404)
                return
            except (OSError, sqlite3.Error):
                self.send_error(503)
                return
            self._send(200, "text/html; charset=utf-8",
                       _subpage("Tune · Docker", web_tune_docker.render_receipt(result, _t)).encode())

        def _tune_apply_submit(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 2048:
                    raise ValueError
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError
                fields = parse_qs(raw.decode(), strict_parsing=True, keep_blank_values=True, max_num_fields=2)
                if set(fields) != {"csrf", "receipt"} or any(len(v) != 1 for v in fields.values()):
                    raise ValueError
                if not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            from .tune_apply_jobs import TuneApplyError
            try:
                receipt = tune_apply.submit(fields["receipt"][0])
            except TuneApplyError:
                self.send_error(400)
                return
            except (OSError, sqlite3.Error):
                self.send_error(503)
                return
            if getattr(self,"_live_key",None):
                try:
                    web_progress.wait_receipt(lambda:tune_apply.status(receipt), {"queued","running"})
                except (TuneApplyError,OSError,sqlite3.Error):
                    pass
            self._send(303, "text/plain", b"", location=web_tune_docker.PATH + "/receipt?" + urlencode({"receipt": receipt}))

        def _triage_start(self):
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
                raw = self.rfile.read(count)
                if len(raw) != count:
                    raise ValueError
                fields = parse_qs(raw.decode("utf-8"), strict_parsing=True, keep_blank_values=True, max_num_fields=8)
                csrf = fields.pop("csrf", [])
                if len(csrf) != 1 or not compare_digest(csrf[0].encode("utf-8"), operator.csrf.encode()):
                    self.send_error(403)
                    return
                if triage_actions is None:
                    self.send_error(503)
                    return
                available = triage_actions[0]()
                routes = _web_routes(available)
                operation, params = web_triage.start_parameters(fields, web_triage.manual_choices(available, routes))
            except (ValueError, TypeError, KeyError, OSError, UnicodeError):
                self.send_error(400)
                return
            try:
                from uuid import UUID
                result = triage_actions[1]({"operation": operation, "parameters": params})
                result_id = result["result_id"]
                if not isinstance(result_id, str) or str(UUID(result_id)) != result_id:
                    raise ValueError
                if not isinstance(result.get("checks"), list):
                    raise ValueError
            except (ValueError, TypeError, KeyError, OSError, GiteaError, ProxmoxError, RestError):
                # Timeout/rejected response does not establish that no result was stored.
                # Never repeat a diagnostic automatically; the existing history remains available.
                self._send(303, "text/plain", b"", location=web_triage.START_PATH + "?error=1")
                return
            if result.get("history_status") == "stored" and routes.get("diagnosis.result") == "operation_query":
                self._send(303, "text/plain", b"", location=web_triage.START_PATH + "?" + urlencode({"result_id": result_id}))
                return
            content = web_triage.render_start({}, available, routes, triage_actions[1], _t, csrf=operator.csrf, result=result, actor_label=triage_actor_display())
            self._send(200, "text/html; charset=utf-8", _subpage(_t("Start diagnosis", "Diagnose starten"), content).encode())

        def do_POST(self):
            routes = {web_triage.START_PATH: "diagnosis",
                      web_tune_docker.PATH + "/apply": "update",
                      web_tune_docker.PATH + "/check": "update",
                      web_tune.PATH + "/job": "update",
                      web_tune.PATH + "/check": "update",
                      _AGENT_UPDATE: "update",
                      _AGENT_OVERVIEW: "update",
                      "/operator/releases/refresh": "update",
                      web_tune_releases.PATH + "/refresh": "update"}
            self._with_live_operation(routes.get(self.path), self._do_POST)

        def _do_POST(self):
            if operator is not None and self.path == web_triage.START_PATH:
                self._triage_start()
                return
            if operator is not None and tune_apply is not None and self.path == web_tune_docker.PATH + "/apply":
                self._tune_apply_submit()
                return
            if operator is not None and self.path == web_tune_docker.PATH + "/check":
                self._tune_docker_check()
                return
            if tune_enabled and tune_package_apply is not None and self.path == web_tune.PATH + "/job":
                self._tune_package_submit()
                return
            if tune_enabled and self.path == web_tune.PATH + "/check":
                self._tune_check()
                return
            if push_enabled and self.path == web_push_ui.PATH:
                self._web_push_save()
                return
            if operator is not None and self.path in {"/operator/mcp-settings/openbao", "/operator/mcp-settings/openbao/test", "/operator/mcp-settings/openbao/store"}:
                self._openbao_action(test=self.path.endswith("/test"), store=self.path.endswith("/store"))
                return
            if operator is not None and self.path == "/operator/mcp-settings/channel":
                self._save_release_channel()
                return
            if ai_client_pages is not None and self.path == "/operator/mcp-settings":
                self._ai_client_action(settings=True)
                return
            if ai_client_pages is not None and self.path=="/operator/ai-clients":
                self._ai_client_action()
                return
            if policy_pages is not None and self.path in {"/operator/policy", "/operator/approvals"}:
                self._policy_action(self.path)
                return
            if incoming_enabled and self.path == web_incoming_webhooks.PATH:
                if not self._require_operator():
                    return
                try:
                    if (len(self.headers.get_all("Content-Length", [])) != 1
                            or self.headers.get("Transfer-Encoding")
                            or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                        raise ValueError
                    length = int(self.headers["Content-Length"])
                    if not 0 < length <= 128 * 1024:
                        raise ValueError
                    raw = self.rfile.read(length)
                    if len(raw) != length:
                        raise ValueError
                    form = parse_qs(raw.decode("utf-8"), strict_parsing=True, keep_blank_values=True,
                                    max_num_fields=1024, errors="strict")
                    csrf = form.get("csrf", [])
                    if len(csrf) != 1 or not compare_digest(csrf[0].encode("utf-8"), operator.csrf.encode()):
                        self.send_error(403)
                        return
                    incoming_webhooks.save(form)
                except web_incoming_webhooks.ConfigConflict:
                    self.send_error(409)
                    return
                except (ValueError, KeyError, TypeError, OSError, GiteaError, ProxmoxError, RecursionError):
                    self.send_error(400)
                    return
                self._send(303, "text/plain; charset=utf-8", b"", location=web_incoming_webhooks.PATH + "?saved=1")
                return
            if outgoing_enabled and self.path == web_outgoing_webhooks.PATH:
                if not self._require_operator():
                    return
                try:
                    if (len(self.headers.get_all("Content-Length", [])) != 1
                            or self.headers.get("Transfer-Encoding")
                            or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                        raise ValueError
                    length = int(self.headers["Content-Length"])
                    if not 0 < length <= 128 * 1024:
                        raise ValueError
                    raw = self.rfile.read(length)
                    if len(raw) != length:
                        raise ValueError
                    form = parse_qs(raw.decode("utf-8"), strict_parsing=True, keep_blank_values=True,
                                    max_num_fields=1024, errors="strict")
                    csrf = form.get("csrf", [])
                    if len(csrf) != 1 or not compare_digest(csrf[0].encode("utf-8"), operator.csrf.encode()):
                        self.send_error(403)
                        return
                    notice = outgoing_webhooks.save(form)
                except web_outgoing_webhooks.ConfigConflict:
                    self.send_error(409)
                    return
                except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, GiteaError, ProxmoxError, RecursionError):
                    self.send_error(400)
                    return
                self._send(303, "text/plain; charset=utf-8", b"", location=web_outgoing_webhooks.PATH + "?" + urlencode({"notice": notice}))
                return
            if operator is not None and self.path == web_uninstall.PATH:
                self._uninstall_action()
                return
            if turnback_enabled and self.path == web_turnback.PATH:
                self._turnback_action()
                return
            if (agent_overview_enabled and callable(getattr(agent_overview, "refresh", None))
                    and self.path == _AGENT_OVERVIEW + "/refresh"):
                self._refresh_agent_overview()
                return
            if agent_uninstall_enabled and self.path == _AGENT_OVERVIEW + "/uninstall":
                from .host_client import HostClientError
                if not self._require_operator():
                    return
                try:
                    agent_id = web_agent_uninstall.parse_start(self, operator.csrf)
                    result = agent_uninstalls[0](agent_id)
                except PermissionError:
                    self.send_error(403)
                    return
                except (ValueError, KeyError, TypeError, OSError):
                    self.send_error(400)
                    return
                except HostClientError:
                    result = {"status": "unconfirmed"}
                self._agent_overview_page(uninstall_result=result)
                return
            if agent_overview_enabled and agent_update_enabled and self.path == _AGENT_OVERVIEW:
                self._agent_update_action(from_overview=True)
                return
            if agent_update_enabled and self.path == _AGENT_UPDATE:
                self._agent_update_action()
                return
            if agent_install_enabled and self.path == _AGENT_INSTALL:
                self._issue_agent_install()
                return
            if releases_enabled and self.path in {"/operator/releases/refresh", web_tune_releases.PATH + "/refresh"}:
                self._refresh_releases()
                return
            if self.path == "/operator/approvals/issue" and policy_pages is None and bootstrap is not None and issue_approval is not None:
                self._issue_approval()
                return
            if local_enabled and self.path == "/login":
                self._local_login()
                return
            if local_enabled and self.path == "/logout":
                self._local_logout()
                return
            if isinstance(oidc, WebOIDC) and local_enabled and self.path == "/operator/oidc/link":
                self._oidc_link()
                return
            if oidc is not None and self.path == "/oidc/logout":
                self._oidc_logout()
                return
            if bootstrap is not None and self.path == "/setup":
                self._setup()
                return
            if operator is not None and self.path == web_ssh.PATH:
                self._ssh_action()
                return
            if not editor_enabled or self.path not in {"/operator/headers", *target_views}:
                self._method()
                return
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 128 * 1024:
                    raise ValueError
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError
                form = parse_qs(raw.decode("utf-8"), strict_parsing=True, keep_blank_values=True,
                                max_num_fields=1024, errors="strict")
                csrf = form.get("csrf", [])
                if len(csrf) != 1 or not compare_digest(csrf[0].encode("utf-8"), operator.csrf.encode()):
                    self.send_error(403)
                    return
                kinds, _ = target_views.get(self.path, (None, None))
                if kinds is not None and not (len(form.get("kind", [])) == 1 and form["kind"][0] in kinds):
                    raise ValueError("Target kind does not belong to this connection view")
                kind, target = editor.save(form)
            except HeaderConflict:
                self.send_error(409)
                return
            except (ValueError, KeyError, TypeError, OSError):
                self.send_error(400)
                return
            intent = form.get("intent", [])
            if intent == ["test"]:
                location = self.path
            elif intent == ["delete"]:
                location = self.path + "?saved=1"
            else:
                location = self.path + "?" + urlencode({"kind": kind, "target": target, "saved": "1"})
            self._send(303, "text/plain; charset=utf-8", b"", location=location)

        do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_TRACE = do_CONNECT = _method

    if push_runtime is not None and push_service is not None and operator is not None:
        return PushHTTPServer((host, port), Handler, push_runtime=push_runtime)
    return ThreadingHTTPServer((host, port), Handler)


def main(*, policy_runtime=None, policy_operator=None, policy_resolve=None, continue_job=None, manage_clients=False) -> int:
    host = os.environ.get("HOMELAB_COMMANDER_WEB_HOST", "127.0.0.1")
    tune_apply = tune_sink = tune_package_apply = tune_package_sink = triage_actions = triage_sink = ssh_pages = ssh_sink = None
    try:
        from .webhook_defaults import configure as configure_webhooks
        configure_webhooks(os.environ)
        port = int(os.environ.get("HOMELAB_COMMANDER_WEB_PORT", "8080"))
        if not host or not 1 <= port <= 65535:
            raise ValueError
        access_mode = os.environ.get("HOMELAB_COMMANDER_WEB_ACCESS_MODE", "https")
        if access_mode not in {"http", "https"}:
            raise ValueError("invalid web access mode")
        credential = os.environ.get("COMMANDER_HTTP_CREDENTIAL_FILE")
        bootstrap_dir = os.environ.get("HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR")
        bootstrap = WebBootstrap(bootstrap_dir) if bootstrap_dir else None
        operator = BootstrapOperatorAuth(bootstrap, access_mode=access_mode) if bootstrap else (OperatorAuth(credential) if credential else None)
        editor = TargetHeaderEditor(os.environ) if operator else None
        oidc = None
        if bootstrap is not None:
            try:
                oidc = WebOIDC.from_env(os.environ, account=bootstrap)
            except (OIDCError, ValueError):
                print("homelab-commander: browser OIDC unavailable; local login remains active", file=sys.stderr)
        issuer_path = os.environ.get("HOMELAB_COMMANDER_WEB_APPROVAL_ISSUER_SOCKET")
        if issuer_path and not Path(issuer_path).is_absolute():
            raise ValueError
        issue_approval = (lambda request: issue_via_socket(issuer_path, request)) if issuer_path else None
        audit_path = os.environ.get("HOMELAB_COMMANDER_WEB_AUDIT_FILE")
        if audit_path and not Path(audit_path).is_absolute():
            raise ValueError
        from .agent_enrollment import issuer_from_env
        from .agent_overview import overview_action
        from .agent_update import update_actions
        from .agent_uninstall import uninstall_actions
        from .release_check import operations as release_operations
        from .web_core_reads import actions as core_reads
        catalog_ops = release_operations(os.environ)
        release_actions = {row[0]: row[2] for row in catalog_ops["read"]} if catalog_ops else None

        core = core_reads(os.environ)
        catalog_reader, dispatch = core if core is not None else (None, mcp_read)
        if core is not None and isinstance(operator, BootstrapOperatorAuth):
            operator.sessions.generation = lambda: dispatch({"session_generation": True})["generation"]
        catalog = _mcp_session({}, discover_only=True) if catalog_reader is None else {"operations": []}
        push_service = None
        if operator:
            try:
                push_service = web_push.from_env(os.environ)
            except (ImportError, OSError, ValueError, sqlite3.Error):
                print("homelab-commander: optional browser notifications unavailable", file=sys.stderr)
        policy_kwargs = {}
        default_runtime = policy_runtime is None
        if policy_runtime is None and operator is not None:
            from .policy_startup import from_environment, CE_OPERATOR
            policy_runtime = from_environment(os.environ, web=True)
            if policy_runtime is not None:
                policy_operator = CE_OPERATOR
                manage_clients = True
        if policy_runtime is not None:
            if operator is None or policy_operator is None:
                raise ValueError("authenticated operator runtime required")
            policy_kwargs = policy_runtime.web_kwargs(policy_operator, os.environ,
                resolve=policy_resolve,continue_job=continue_job,manage_clients=manage_clients)
            from .web_ssh import operator_pages
            ssh_pages, ssh_sink = operator_pages(policy_runtime, policy_operator, os.environ)
            if default_runtime:
                tune_apply, tune_sink = policy_runtime.tune_operator(policy_operator, os.environ)
                tune_package_apply, tune_package_sink = policy_runtime.tune_package_operator(policy_operator, os.environ)
        if operator is not None and policy_runtime is not None:
            if core is not None:
                from .web_core_reads import triage_actions as core_triage_actions
                triage_actions = core_triage_actions(os.environ)
            elif default_runtime:
                triage_actions, triage_sink = policy_runtime.triage_operator(policy_operator, os.environ)
        from .release_channels import actions as release_channel_actions
        channels = release_channel_actions(os.environ) if operator is not None else None
        bao_actions = None
        if operator is not None:
            try:
                from .openbao_settings import actions as openbao_settings_actions
            except ImportError:  # Optional until the backend is present.
                pass
            else:
                bao_actions = openbao_settings_actions(os.environ)
        push_runtime = bind_web_push(push_service, policy_kwargs.get("policy_pages"))
        with make_server(host, port, catalog, read=dispatch, operator=operator, editor=editor,
                         audit_path=audit_path, bootstrap=bootstrap, oidc=oidc, issue_approval=issue_approval,
                         issue_agent_install=issuer_from_env(os.environ) if operator else None,
                         agent_updates=update_actions(os.environ) if operator else None,
                         agent_uninstalls=uninstall_actions(os.environ) if operator else None,
                         release_actions=release_actions, channel_actions=channels, openbao_actions=bao_actions,
                         agent_overview=overview_action(os.environ) if operator else None,
                         catalog_reader=catalog_reader, push_service=push_service, push_runtime=push_runtime, incoming_webhooks=web_incoming_webhooks.IncomingWebhookEditor.from_env(os.environ) if operator else None, outgoing_webhooks=web_outgoing_webhooks.OutgoingWebhookEditor.from_env(os.environ) if operator else None, history_store_path=os.environ.get("HOMELAB_COMMANDER_HISTORY_DB"), tune_actions=web_tune.actions(os.environ) if operator else None, tune_apply=tune_apply, tune_package_apply=tune_package_apply, tune_package_worker=web_tune.worker_available if tune_package_apply else None, turnback=web_turnback.from_env(os.environ) if operator else None, uninstall=web_uninstall.from_env(os.environ) if operator else None, triage_actions=triage_actions, ssh_pages=ssh_pages, **policy_kwargs) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError, RestError, DockerError, GiteaError, ProxmoxError, TargetConfigError):
        print("homelab-commander: web listener or configuration unavailable", file=sys.stderr)
        return 2
    finally:
        if tune_apply is not None:
            tune_apply.close()
        if tune_sink is not None:
            tune_sink.close()
        if tune_package_sink is not None:
            tune_package_sink.close()
        if triage_sink is not None:
            triage_sink.close()
        if ssh_sink is not None:
            ssh_sink.close()
    return 0

CREDENTIAL_STORAGE_JS = """
(() => {
  const card = document.getElementById('credential-storage');
  const select = card?.querySelector('select[name="enabled"]');
  if (!select) return;
  const sync = () => {
    const external = select.value === '1';
    card.querySelectorAll('[data-credential-openbao]').forEach(node => { node.hidden = !external; });
    card.querySelectorAll('[data-credential-internal]').forEach(node => { node.hidden = external; });
    card.querySelectorAll('[data-credential-fields] input, [data-credential-fields] textarea').forEach(field => { field.disabled = !external; });
  };
  select.addEventListener('change', sync);
  window.addEventListener('pageshow', sync);
  sync();
})();
"""

MOBILE_NAV_JS = """
(() => {
    const language = document.documentElement.lang || undefined;
    const formatter = new Intl.DateTimeFormat(language, {
        year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'
    });
    for (const item of document.querySelectorAll('time[data-local-time]')) {
        const moment = new Date(item.dateTime);
        if (!Number.isNaN(moment.getTime())) item.textContent = formatter.format(moment);
    }
    for (const button of document.querySelectorAll('[data-copy-ssh]')) {
        button.addEventListener('click', async () => {
            const field = document.getElementById(button.dataset.copySsh);
            if (!field) return;
            try {
                await navigator.clipboard.writeText(field.value);
                button.textContent = '✓';
            } catch (_) {
                field.focus(); field.select();
                if (document.execCommand('copy')) button.textContent = '✓';
            }
        });
    }
    for (const button of document.querySelectorAll('[data-use-operation-example]')) {
        const form = button.closest('form');
        const protocol = form.querySelector('[name="protocol"]');
        const operations = form.querySelector('[name="resources"]');
        if (!protocol || !operations) continue;
        button.hidden = false;
        button.addEventListener('click', () => {
            const example = Array.from(form.querySelectorAll('[data-operation-example]'))
                .find(item => item.dataset.operationExample === protocol.value);
            if (!example) return;
            const sample = example.textContent;
            operations.value = sample;
            operations.dispatchEvent(new Event('input', {bubbles: true}));
        });
    }
    const opener = document.getElementById('mobile-nav-toggle');
    const nav = document.getElementById('primary-navigation');
    const closer = document.getElementById('mobile-nav-close');
    const scrim = document.getElementById('nav-scrim');
    if (!opener || !nav || !closer) return;
    const narrow = window.matchMedia('(max-width: 700px)');
    document.documentElement.setAttribute('data-mobile-nav', '');
    function open() {
        return opener.getAttribute('aria-expanded') === 'true';
    }
    function setOpen(expanded, restoreFocus = false, animate = false) {
        nav.toggleAttribute('data-user-toggle', animate);
        opener.setAttribute('aria-expanded', String(expanded));
        nav.toggleAttribute('data-open', expanded);
        if (scrim) scrim.hidden = !expanded;
        if (expanded) (nav.querySelector('a') || closer).focus();
        else if (restoreFocus) opener.focus();
    }
    opener.addEventListener('click', () => setOpen(!open(), false, true));
    closer.addEventListener('click', () => setOpen(false, true, true));
    if (scrim) scrim.addEventListener('click', () => setOpen(false, true, true));
    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && narrow.matches && open()) {
            event.preventDefault();
            setOpen(false, true, true);
        }
    });
    nav.addEventListener('click', (event) => {
        const link = event.target.closest('a');
        if (link && narrow.matches && open()) {
            setOpen(false, link.getAttribute('href').startsWith('#'));
        }
    });
    narrow.addEventListener('change', () => setOpen(false));
    window.addEventListener('pageshow', event => { if (event.persisted) setOpen(false); });
    setOpen(false);

})();
"""

STYLE = """
#credential-storage [hidden] { display: none !important; }
#credential-storage:has(select[name="enabled"] option[value="0"]:checked) .credential-openbao,
#credential-storage:has(select[name="enabled"] option[value="1"]:checked) .credential-internal { display: none; }
:root { color-scheme: dark; font-family: system-ui, sans-serif; background: #0c1017; color: #edf2f7; }
* { box-sizing: border-box; }
body { margin: 0; line-height: 1.55; }
a { color: #b8cdfa; }
a:focus-visible, button:focus-visible, summary:focus-visible, input:focus-visible, select:focus-visible, textarea:focus-visible { outline: 3px solid #a9c7ff; outline-offset: 3px; }
.skip { position: absolute; left: -10000px; top: 1rem; z-index: 2; background: #1b283b; padding: .7rem; }
.skip:focus { left: 1rem; }
.layout { display: grid; grid-template-columns: 15rem minmax(0, 1fr); min-height: 100vh; }
aside { background: #111824; border-right: 1px solid #2c394a; padding: 2rem 1.25rem; }
.brand { display: flex; gap: .8rem; font-size: 1.05rem; line-height: 1.3; }
.brand > span { color: #87aef6; font-size: 1.6rem; }
.brand strong, .brand small { display: block; }
.brand small, .sidebar-note { color: #b0bfd1; font-size: .8rem; margin-top: .3rem; }
nav { display: grid; gap: .3rem; margin-top: 2.5rem; }
nav a { padding: .65rem .8rem; text-decoration: none; border-radius: .5rem; }
nav a:hover, nav a:focus-visible { background: #26354b; }
.sidebar-note { margin: 3rem .8rem 0; }
main { width: min(100%, 66rem); padding: 3rem clamp(1.1rem, 5vw, 4rem); }
h1, h2, p { margin-top: 0; }
h1 { font-size: clamp(2rem, 5vw, 3rem); line-height: 1.1; margin-bottom: .7rem; }
h2 { font-size: 1.35rem; margin-bottom: 0; }
header > p:last-child, section > p { color: #c0ccda; }
.eyebrow { color: #a9c7ff; font-size: .7rem; font-weight: 700; letter-spacing: .12em; margin-bottom: .5rem; }
.notice { background: #192a3b; border: 1px solid #43617b; border-radius: .7rem; padding: 1rem 1.2rem; margin: 2rem 0; }
section { scroll-margin-top: 1rem; background: #151d29; border: 1px solid #303d4e; border-radius: .8rem; padding: 1.5rem; margin-bottom: 1rem; }
.section-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: start; gap: .8rem; margin-bottom: 1rem; }
.badge { color: #d6e0eb; background: #303c4b; border-radius: 2rem; font-size: .75rem; padding: .25rem .7rem; }
button { font: inherit; border: 1px solid #526070; border-radius: .45rem; padding: .6rem .9rem; }
button:disabled { color: #c3ccd6; background: #29323e; cursor: not-allowed; }
footer { color: #aab9cb; font-size: .8rem; margin-top: 2rem; }
@media (max-width: 700px) { .layout { display: block; } aside { border-right: 0; border-bottom: 1px solid #2c394a; padding: 1.25rem; } nav { display: flex; flex-wrap: wrap; gap: .2rem; margin-top: 1rem; } nav a { padding: .45rem .6rem; } .sidebar-note { margin: 1rem .6rem 0; } main { padding-top: 2rem; } section { padding: 1.15rem; } }
li { overflow-wrap: anywhere; }
input, select, textarea { max-width: 100%; }
.agent-install-dialog { width: min(44rem, calc(100% - 2rem)); max-width: calc(100% - 2rem); overflow-wrap: anywhere; }
.agent-install-dialog textarea { display: block; width: 100%; min-width: 0; }
@media (max-width: 480px) {
  main { overflow-wrap: anywhere; }
  form label { display: block; min-width: 0; margin-bottom: .45rem; }
  form input:not([type="hidden"]), form select, form textarea { display: block; width: 100%; font-size: 1rem; }
  pre { white-space: pre-wrap; overflow-wrap: anywhere; }
}
.audit-entries li { padding: .5rem 0; border-bottom: 1px solid #303d4e; }
.audit-entries time { color: #b0bfd1; font-variant-numeric: tabular-nums; }
#providers { margin-bottom: .8rem; }
.mobile-nav-control { display: none; }
"""

STYLE += """
.agent-list { display:grid; gap:1rem; }
.agent-card { min-width:0; border:1px solid currentColor; border-radius:.75rem; padding:1rem; }
.agent-card-heading { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:.4rem 1rem; overflow-wrap:anywhere; }
.agent-card-heading h2 { margin:0; font-size:1.15rem; }
.agent-version-pair { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:.8rem; margin:.8rem 0; overflow-wrap:anywhere; }
.agent-version-pair dt { font-weight:normal; opacity:.85; }
.agent-version-pair dd { margin:0; font-weight:600; }
.agent-update-status { margin:.5rem 0; }
.agent-uninstall { margin-top:.8rem; }
.agent-uninstall-modal { width:min(30rem,calc(100% - 2rem)); max-height:calc(100% - 2rem); overflow:auto; }
.agent-uninstall-modal::backdrop { background:rgba(0,0,0,.55); }
.agent-profile { border-top:1px solid currentColor; border-color:color-mix(in srgb,currentColor 25%,transparent); padding-top:.7rem; margin-top:.8rem; }
"""
STYLE += web_shell.STYLE_OVERHAUL

if __name__ == "__main__":
    sys.exit(main())
