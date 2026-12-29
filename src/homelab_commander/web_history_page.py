"""History page rendering, independent of HTTP server construction."""
from __future__ import annotations
from html import escape
import os
import sqlite3
import subprocess
from urllib.parse import urlencode
from . import web_outgoing_webhooks


def render_history(
    query,
    *,
    client_names,
    history_store_path,
    current_catalog,
    audit_path,
    read,
    outgoing_enabled,
    _actor_markup,
    _subpage,
    _t,
    _web_routes,
):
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
