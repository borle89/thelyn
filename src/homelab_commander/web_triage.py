"""Operator views and manual start workflow for existing read-only Triage probes."""
from html import escape
from urllib.parse import urlencode
from uuid import UUID

from .web_triage_labels import evidence, label, local_stamp

PATH = "/operator/triage"
START_PATH = PATH + "/start"
MANUAL_PROBES = ("commander", "linux_host", "linux_service", "linux_guest",
                 "compose_service", "docker_engine", "proxmox_api", "gitea_api",
                 "rest_api", "webhook_destination", "http_service", "webhook_ingress", "dns_chain")


def e(value):
    return escape(str(value if value is not None else "—"), quote=True)


def actor_display(names, translate):
    """Use the shared current AI-client labels; retain the archived identity."""
    def display(identity):
        if identity == "ce-operator:1":
            return translate("Operator","Betreiber")
        if not isinstance(identity,str) or not identity.startswith("ai:"):
            return identity
        if names is None:
            return translate("Client name unavailable","Clientname nicht verfügbar")
        metadata=names.get(identity)
        if metadata is None:
            return translate("Unknown client","Unbekannter Client")
        current, active = metadata
        return current if active else current + translate(" (revoked)"," (widerrufen)")
    return display


def render_result(result, translate, *, actor_label=None):
    t = translate
    actor = result.get("actor")
    displayed_actor = actor_label(actor) if actor_label else actor
    # Stable identity is retained in the archived machine result; label is presentation-only.
    content = (f'<section><h2>{e(result.get("target"))} / {e(label(result.get("service"),t))}</h2>'
               f'<p>{t("Diagnosis type", "Diagnosetyp")}: {e(label(result.get("system"),t))}</p>'
               f'<p>{t("Status", "Status")}: {e(label(result.get("result_status"),t))}</p>'
               f'<p>{t("Started", "Beginn")}: {local_stamp(result.get("started_at"))} · '
               f'{t("Completed", "Abschluss")}: {local_stamp(result.get("completed_at"))}</p>'
               f'<p>{t("Actor", "Akteur")}: {e(displayed_actor)}</p>')
    if displayed_actor != actor and actor:
        content += f'<details><summary>{t("Identity details", "Identitätsdetails")}</summary><p>{e(actor)}</p></details>'
    content += '<ul>'
    for check in result.get("checks", []):
        content += (f'<li><strong>{e(label(check.get("check"),t))}: {e(label(check.get("status"),t))}</strong> · '
                    f'{t("checked", "geprüft") if check.get("checked") is True else t("not checked", "nicht geprüft")} '
                    f'{e(evidence(check.get("evidence"),t))}</li>')
    failure = result.get("first_failure")
    content += (f'</ul><p>{t("First confirmed failure", "Erster bestätigter Fehler")}: '
                f'{e(evidence(failure.get("evidence"),t)) if failure else t("none observed", "keiner beobachtet")}</p>'
                f'<p>{t("Next step", "Nächster Schritt")}: {e(evidence(result.get("next_step"),t))}</p></section>')
    return content


def render(query, routes, read, translate, *, actor_label=None):
    t = translate
    if not {"diagnosis.history", "diagnosis.result"} <= set(routes):
        return f'<p>{t("Triage result storage is not connected.", "Triage-Ergebnisspeicher ist nicht angebunden.")}</p>'

    def call(operation, params):
        if routes.get(operation) != "operation_query":
            raise ValueError
        return read({"operation": operation, "parameters": params})

    if any(len(values) != 1 for values in query.values()):
        raise ValueError
    args = {key: values[0] for key, values in query.items()}
    content = "<p>" + t("Completed manual diagnoses; viewing a result never runs another diagnostic probe.",
                          "Abgeschlossene manuelle Diagnosen; die Ergebnisansicht startet keine weitere Messung.") + "</p>"
    if "result_id" in args:
        result_id = args["result_id"]
        if set(args) != {"result_id"} or str(UUID(result_id)) != result_id:
            raise ValueError
        result = call("diagnosis.result", {"result_id": result_id}).get("result")
        content += f'<p><a href="{PATH}">{t("Back to results", "Zurück zu den Ergebnissen")}</a></p>'
        if result is None:
            return content + f'<p>{t("Result unavailable.", "Ergebnis nicht verfügbar.")}</p>'
        return content + render_result(result, t, actor_label=actor_label)

    if set(args) - {"target", "system", "status", "offset"}:
        raise ValueError
    filters = {name: args[name] for name in ("target", "system", "status") if args.get(name)}
    if "status" in filters and filters["status"] not in {"healthy", "incomplete", "failing"}:
        raise ValueError
    offset = int(args.get("offset", "0"))
    if offset < 0:
        raise ValueError
    data = call("diagnosis.history", filters | {"limit": 25, "offset": offset})
    content += (f'<form method="get" action="{PATH}">'
                f'<label>{t("Target", "Ziel")} <input name="target" value="{e(filters.get("target", ""))}"></label>'
                f'<label>{t("System", "System")} <select name="system"><option value="">{t("All", "Alle")}</option>')
    systems = list(MANUAL_PROBES)
    if filters.get("system") and filters["system"] not in systems:
        systems.append(filters["system"])
    for system in systems:
        content += f'<option value="{e(system)}"' + (" selected" if system == filters.get("system") else "") + f'>{e(label(system,t))}</option>'
    content += f'</select></label><label>{t("Status", "Status")} <select name="status"><option value="">{t("All", "Alle")}</option>'
    for status in ("healthy", "incomplete", "failing"):
        content += f'<option value="{status}"' + (" selected" if status == filters.get("status") else "") + f'>{e(label(status,t))}</option>'
    content += f'</select></label><button>{t("Filter", "Filtern")}</button></form><section><ul>'
    for row in data.get("results", []):
        link = PATH + "?" + urlencode({"result_id": row["result_id"]})
        actor = row.get("actor")
        content += (f'<li><a href="{e(link)}">{e(row.get("target"))} / {e(label(row.get("service"),t))}</a> · '
                    f'{e(label(row.get("result_status"),t))} · {local_stamp(row.get("completed_at"))} · '
                    f'{e(actor_label(actor) if actor_label else actor)}</li>')
    if not data.get("results"):
        content += f'<li>{t("No matching completed results.", "Keine passenden abgeschlossenen Ergebnisse.")}</li>'
    content += '</ul></section>'
    if offset:
        link = PATH + "?" + urlencode(filters | {"offset": max(0, offset - 25)})
        content += f'<a href="{e(link)}">{t("Previous", "Zurück")}</a> '
    if data.get("next_offset") is not None:
        link = PATH + "?" + urlencode(filters | {"offset": data["next_offset"]})
        content += f'<a href="{e(link)}">{t("Next", "Weiter")}</a>'
    return content


def manual_choices(catalog, routes):
    """Offer only discovered read operations, with targets from the same catalog."""
    result = {}
    for entry in catalog.get("operations", []):
        operation = entry.get("id")
        if not isinstance(operation, str) or operation.removeprefix("diagnosis.") not in MANUAL_PROBES:
            continue
        if not operation.startswith("diagnosis.") or entry.get("tool") != "operation_query" or entry.get("read_only") is not True:
            continue
        schema = entry.get("parameters", {})
        props = schema.get("properties", {})
        required = set(schema.get("required", []))
        if "target" not in required or not set(props) <= {"target","unit","service","kind","vmid"}:
            continue
        if not required <= set(props):
            continue
        targets = entry.get("targets", props.get("target", {}).get("enum", []))
        if not isinstance(targets, list):
            targets = []
        targets = sorted({item for item in targets if isinstance(item, str) and item})
        result[operation] = {"targets":targets, "props":props, "required":required}
    return result


def start_parameters(form, choices):
    if any(not isinstance(value, list) or len(value) != 1 for value in form.values()):
        raise ValueError
    values = {key: value[0] for key,value in form.items()}
    operation = values.pop("operation", None)
    if operation not in choices:
        raise ValueError
    opts = choices[operation]
    if set(values) - set(opts["props"]):
        raise ValueError
    values = {key:value for key,value in values.items() if value or key in opts["required"]}
    if not opts["required"] <= set(values):
        raise ValueError
    if values["target"] not in opts["targets"]:
        raise ValueError
    # Existing operation validation remains authoritative; convert only the
    # HTML integer field and require exactly the advertised form schema.
    for key, value in values.items():
        spec = opts["props"][key]
        if spec.get("type") == "integer":
            if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
                raise ValueError
            values[key] = int(value)
        if spec.get("enum") is not None and values[key] not in spec["enum"]:
            raise ValueError
    return operation, values


def render_start(query, catalog, routes, read, translate, *, csrf, actor_label=None, result=None):
    t = translate
    if set(query) - {"result_id", "error"} or any(len(values) != 1 for values in query.values()):
        raise ValueError
    content = f'<p>{t("Choose a manual diagnosis. Viewing an archived result does not run it again.", "Wählen Sie eine manuelle Diagnose. Das Anzeigen eines gespeicherten Ergebnisses startet sie nicht erneut.")}</p>'
    if query.get("error"):
        content += f'<p role="status">{t("The diagnosis result could not be confirmed. Check saved results before starting again.", "Das Diagnoseergebnis konnte nicht bestätigt werden. Prüfen Sie die gespeicherten Ergebnisse, bevor Sie erneut starten.")}</p>'
    choices = manual_choices(catalog, routes)
    if not choices:
        content += f'<p role="status">{t("No manual diagnostics available.", "Keine manuellen Diagnosen verfügbar.")}</p>'
    for operation, opts in choices.items():
        content += f'<section><h2>{e(label(operation.removeprefix("diagnosis."),t))}</h2>'
        if not opts["targets"]:
            content += f'<p>{t("No configured targets available for this diagnosis.", "Keine konfigurierten Ziele für diese Diagnose verfügbar.")}</p></section>'
            continue
        content += (f'<form method="post" action="{START_PATH}">'
                    f'<input type="hidden" name="csrf" value="{e(csrf)}">'
                    f'<input type="hidden" name="operation" value="{e(operation)}">'
                    f'<label>{t("Target", "Ziel")} <select name="target" required>')
        for target in opts["targets"]:
            content += f'<option value="{e(target)}">{e(target)}</option>'
        content += '</select></label>'
        fields = {"unit":t("Systemd service", "Systemd-Dienst"), "service":t("Compose service", "Compose-Dienst"),
                  "kind":t("Guest type", "Gasttyp"), "vmid":t("VM/CT ID", "VM-/CT-ID")}
        for key, caption in fields.items():
            if key not in opts["props"]:
                continue
            spec = opts["props"][key]
            required = " required" if key in opts["required"] else ""
            content += f'<label>{caption} '
            if spec.get("enum"):
                content += f'<select name="{key}"{required}>'
                for value in spec["enum"]:
                    content += f'<option value="{e(value)}">{e(value)}</option>'
                content += "</select>"
            else:
                input_type = "number" if spec.get("type") == "integer" else "text"
                content += f'<input name="{key}" type="{input_type}"{required}>'
            content += "</label>"
        content += f'<button type="submit">{t("Start diagnosis", "Diagnose starten")}</button></form></section>'
    if query.get("result_id"):
        content += f'<h2>{t("Started diagnosis result", "Ergebnis der gestarteten Diagnose")}</h2>'
        content += render({"result_id":query["result_id"]}, routes, read, t, actor_label=actor_label)
    elif result is not None:
        content += f'<p role="status">{t("Diagnosis completed, but its saved result could not be confirmed.", "Diagnose abgeschlossen, aber das gespeicherte Ergebnis konnte nicht bestätigt werden.")}</p>'
        content += render_result(result,t,actor_label=actor_label)
    return content
