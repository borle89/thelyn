"""Browser-only placement of the existing one-time host agent command."""
from html import escape
import re
from shlex import quote

DIRECT = "direct"
QEMU = "qemu"
LXC = "lxc"


def placement(fields):
    """Validate form input before issuing a one-time enrollment code."""
    mode = fields.get("execution", [DIRECT])[0]
    guest_id = fields.get("guest_id", [""])[0]
    if mode == DIRECT and guest_id == "":
        return mode, None
    if mode not in {QEMU, LXC} or not re.fullmatch(r"[1-9][0-9]{2,8}", guest_id):
        raise ValueError("invalid agent installation placement")
    return mode, int(guest_id)


def command_for(command, mode, guest_id):
    """Quote the complete original script as a single guest shell argument."""
    if mode == DIRECT:
        return command
    prefix = "qm guest exec" if mode == QEMU else "pct exec"
    return f"{prefix} {guest_id} -- /bin/sh -c {quote(command)}"


def title_for(mode, t):
    if mode == DIRECT:
        return t("Run this command inside the target Linux host, with appropriate privileges",
                 "Führen Sie diesen Befehl im Ziel-Linux-System mit den nötigen Rechten aus")
    return t("Run this command on the Proxmox node hosting the selected guest",
             "Führen Sie diesen Befehl auf dem Proxmox-Knoten des gewählten Gasts aus")


def form(csrf, path, help_path, script_path, t):
    return (
        f'<form method="post" action="{path}">'
        f'<input type="hidden" name="csrf" value="{escape(csrf)}">'
        f'<p><label>{t("Agent name", "Agentenname")} <input name="agent_id" maxlength="63" required></label></p>'
        f'<p><label>{t("Run on", "Ausführen auf")} <select name="execution" id="agent-install-execution">'
        f'<option value="direct">{t("Direct / Host", "Direkt / Host")}</option>'
        '<option value="qemu">Proxmox-VM</option><option value="lxc">Proxmox-LXC</option>'
        '</select></label></p>'
        f'<p id="agent-install-guest" hidden><label><span id="agent-install-guest-label">VM/CT-ID</span> '
        '<input type="number" id="agent-install-guest-id" name="guest_id" min="100" max="999999999" step="1" disabled>'
        '</label></p>'
        f'<p id="agent-install-qemu" role="note" hidden><mark>{t("QEMU Guest Agent must be enabled in Proxmox and running in the guest.", "Der QEMU Guest Agent muss in Proxmox aktiviert sein und im Gast laufen.")}</mark> '
        f'<a href="{help_path}">{t("Set up QEMU Guest Agent", "QEMU Guest Agent einrichten")}</a></p>'
        f'<button type="submit">{t("Generate install command", "Installationsbefehl erzeugen")}</button></form>'
        f'<script src="{script_path}" defer></script>'
    )


JS = b"""'use strict';
const mode = document.getElementById('agent-install-execution');
if (mode) {
    const row = document.getElementById('agent-install-guest');
    const label = document.getElementById('agent-install-guest-label');
    const field = document.getElementById('agent-install-guest-id');
    const hint = document.getElementById('agent-install-qemu');
    function syncPlacement() {
        const direct = mode.value === 'direct';
        row.hidden = direct;
        field.disabled = direct;
        field.required = !direct;
        label.textContent = mode.value === 'qemu' ? 'VM-ID' : 'CT-ID';
        hint.hidden = mode.value !== 'qemu';
    }
    mode.addEventListener('change', syncPlacement);
    syncPlacement();
}
"""


def qemu_help(t):
    return (
        "<ol>"
        f"<li>{t('Select your VM in Proxmox, then Options → QEMU Guest Agent and enable it.', 'Wählen Sie die VM in Proxmox und aktivieren Sie unter Optionen → QEMU Guest Agent den Gast-Agenten.')}</li>"
        f"<li>{t('Inside a supported Linux guest, install the distribution package and start the service. Debian/Ubuntu example:', 'Installieren Sie im unterstützten Linux-Gast das Paket und starten Sie den Dienst. Beispiel Debian/Ubuntu:')}"
        "<pre>sudo apt update\nsudo apt install qemu-guest-agent\nsudo systemctl start qemu-guest-agent</pre></li>"
        f"<li>{t('If the communication channel is not available yet, stop and start the VM when safe. From its Proxmox node verify the Guest Agent before using the installation wrapper:', 'Ist der Kommunikationskanal noch nicht verfügbar, fahren Sie die VM zu einem geeigneten Zeitpunkt herunter und starten Sie sie erneut. Prüfen Sie den Gast-Agenten vor dem Installationsbefehl auf dem Proxmox-Knoten:')}"
        "<pre>qm agent &lt;VMID&gt; ping</pre></li>"
        "</ol>"
        f'<p>{t("The Thelyn Host Agent does not depend on QEMU Guest Agent when installed directly.", "Bei der direkten Installation benötigt der Thelyn Host Agent keinen QEMU Guest Agent.")}</p>'
        f'<p><a href="https://pve.proxmox.com/pve-docs/pve-admin-guide.html">{t("Proxmox VE Administration Guide", "Proxmox-VE-Administrationshandbuch")}</a></p>'
    )
