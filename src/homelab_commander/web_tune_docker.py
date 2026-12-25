"""Render Docker registry evidence without offering an unsupported apply action."""
from html import escape

PATH = "/operator/tune/docker"
OPERATIONS = ("docker.hosts", "docker.update_inventory", "docker.check_container_update")


def _text(value):
    return escape(str(value if value is not None else "—"))


def selected_apply(target, rows, result):
    """Prepare full selected service identity from trusted readback, not form args."""
    from .compose_update import valid_update
    from .docker_images import reference_for
    from .docker import DockerError
    if not isinstance(result, dict) or result.get("status") != "digest_differs" or result.get("kind") != "compose_service":
        return None
    if not isinstance(rows, list) or not any(row.get("id") == result.get("container_id")
                                             and row.get("project") == result.get("project")
                                             and row.get("service") == result.get("service") for row in rows):
        return None
    try:
        canonical, pinned = reference_for(result.get("reference"))
        if pinned:
            return None
        image, _ = reference_for(canonical.rsplit(":", 1)[0] + "@" + str(result.get("registry_digest")))
    except DockerError:
        return None
    params = {"project": result.get("project"), "service": result.get("service"),
              "expected_containers": [row["id"] for row in rows if row.get("kind") == "compose_service"
                                      and row.get("project") == result.get("project")
                                      and row.get("service") == result.get("service")],
              "expected_image_id": result.get("installed_image_id"), "reference": image}
    return {"target": target, **params} if valid_update(params) else None


def render_receipt(data, translate):
    t = translate
    receipt = data["receipt"]
    status = data["status"]
    body = (f'<p><a href="{PATH}">{t("Back to Docker checks", "Zurück zu Docker-Prüfungen")}</a></p>'
            f'<h2>{t("Selected service update", "Ausgewähltes Dienstupdate")}</h2>'
            f'<p>{t("Receipt", "Vorgang")}: {_text(receipt)}</p>'
            f'<p role="status">{t("Status", "Status")}: {_text(status)}</p>'
            f'<p><a href="{PATH}/receipt?receipt={_text(receipt)}">{t("Refresh status", "Status aktualisieren")}</a></p>')
    result = data.get("result")
    if isinstance(result, dict):
        body += "<dl>"
        for key in ("project", "service", "reference", "previous_image_id", "requested_image_id",
                    "outcome", "reason", "unrelated_services_unchanged", "mounts_preserved"):
            if key in result:
                body += f"<dt>{_text(key)}</dt><dd>{_text(result[key])}</dd>"
        body += "</dl>"
    if status == "unconfirmed":
        body += f'<p>{t("Inspect the service before any further action. This receipt will not be replayed.", "Dienst prüfen, bevor weitere Aktionen erfolgen. Dieser Vorgang wird nicht wiederholt.")}</p>'
    return body


def render(hosts, selected, rows, result, csrf, translate, *, error=False, apply=None):
    t = translate
    body = (f'<h2>{t("Docker image checks", "Docker-Image-Prüfungen")}</h2>'
            f'<p>{t("Check one deployed container against its current registry tag. No image is pulled and no container is changed.", "Prüft einen vorhandenen Container gegen seinen aktuellen Registry-Tag. Kein Image wird geladen und kein Container geändert.")}</p>')
    if error:
        body += f'<p role="status">{t("Docker evidence unavailable.", "Docker-Nachweis nicht verfügbar.")}</p>'
    if not hosts:
        return body + f'<p>{t("No configured Docker hosts available.", "Keine konfigurierten Docker-Hosts verfügbar.")}</p>'
    body += f'<form method="get" action="{PATH}"><label>{t("Docker host", "Docker-Host")} <select name="target">'
    for host in hosts:
        body += f'<option value="{_text(host)}"{" selected" if host == selected else ""}>{_text(host)}</option>'
    body += f'</select></label> <button type="submit">{t("Select Docker host", "Docker-Host auswählen")}</button></form>'
    if isinstance(result, dict):
        status = {"same_digest": t("Same repository digest", "Gleicher Repository-Digest"),
                  "digest_differs": t("Registry digest differs; platform comparison may be needed", "Registry-Digest weicht ab; Plattformvergleich kann nötig sein"),
                  "pinned": t("Image is pinned by digest", "Image ist per Digest festgelegt"),
                  "local_digest_unknown": t("Installed repository digest unknown", "Installierter Repository-Digest unbekannt"),
                  "unavailable": t("Registry or image evidence unavailable", "Registry- oder Image-Nachweis nicht verfügbar"),
                  "unsupported": t("No resolvable image reference", "Keine auflösbare Image-Referenz")}.get(
                      result.get("status"), t("Unknown", "Unbekannt"))
        body += (f'<h3>{t("Last manual image check", "Letzte manuelle Image-Prüfung")}</h3>'
                 f'<p role="status">{status}</p><dl>'
                 f'<dt>{t("Reference", "Referenz")}</dt><dd>{_text(result.get("reference"))}</dd>'
                 f'<dt>{t("Installed image ID", "Installierte Image-ID")}</dt><dd>{_text(result.get("installed_image_id"))}</dd>'
                 f'<dt>{t("Installed repository digests", "Installierte Repository-Digests")}</dt>'
                 f'<dd>{_text(", ".join(result.get("installed_digests") or []))}</dd>'
                 f'<dt>{t("Registry digest", "Registry-Digest")}</dt><dd>{_text(result.get("registry_digest"))}</dd></dl>')
    if apply is not None:
        params, receipt = apply
        body += (f'<section><h3>{t("Apply one selected Compose service", "Ausgewählten Compose-Dienst aktualisieren")}</h3>'
                 f'<p>{_text(params["project"])} / {_text(params["service"])} · {_text(len(params["expected_containers"]))} '
                 f'{t("replicas", "Replikate")}</p><p>{_text(params["reference"])}</p>'
                 f'<p>{t("This deliberately replaces only this service. The original Compose file is not changed.", "Nur dieser Dienst wird gezielt ersetzt. Die ursprüngliche Compose-Datei bleibt unverändert.")}</p>'
                 f'<form method="post" action="{PATH}/apply"><input type="hidden" name="csrf" value="{_text(csrf)}">'
                 f'<input type="hidden" name="receipt" value="{_text(receipt)}">'
                 f'<button type="submit">{t("Apply exact image", "Exaktes Image anwenden")}</button></form></section>')
    if isinstance(rows, list):
        if not rows:
            body += f'<p>{t("No deployed containers.", "Keine vorhandenen Container.")}</p>'
        body += f'<h3>{t("Deployed containers", "Vorhandene Container")}</h3>'
        for row in rows:
            identity = " / ".join(str(x) for x in (row.get("project"), row.get("service")) if x)
            identity = identity or t("Standalone container", "Einzelcontainer")
            body += (f'<section><h4>{_text(", ".join(row["names"]))}</h4>'
                     f'<p>{_text(identity)} · {_text(row["state"])}</p>'
                     f'<form method="post" action="{PATH}/check">'
                     f'<input type="hidden" name="csrf" value="{_text(csrf)}">'
                     f'<input type="hidden" name="target" value="{_text(selected)}">'
                     f'<input type="hidden" name="container_id" value="{_text(row["id"])}">'
                     f'<button type="submit">{t("Check image", "Image prüfen")}</button></form></section>')
    if apply is None:
        if result is None:
            body += f'<p>{t("Check a deployed container first. No update is installed by a check.", "Prüfen Sie zuerst einen vorhandenen Container. Eine Prüfung installiert kein Update.")}</p>'
        else:
            body += f'<p>{t("Exact image application is not available for this result.", "Für dieses Ergebnis ist kein exaktes Image-Update verfügbar.")}</p>'
    else:
        body += f'<p>{t("Standalone container application is not available here.", "Gezielte Updates einzelner Standalone-Container sind hier nicht verfügbar.")}</p>'
    return body
