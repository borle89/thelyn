"""Presentation-only labels for verified actors; never used for authorization."""


def actor_label(identity, metadata, translate):
    """Resolve an actor using a callable returning (label, active) or None.

    This interface also serves notification renderers without exposing credentials.
    """
    if identity == "ce-operator:1" or (isinstance(identity, str) and identity.startswith("operator:")):
        return translate("Operator", "Betreiber")
    if isinstance(identity, str) and identity.startswith(("ai:", "oidc:")):
        try:
            entry = metadata(identity) if metadata is not None else None
        except (OSError, ValueError):
            entry = None
        if entry:
            label, active = entry
            return label if active else label + translate(" (revoked)", " (widerrufen)")
        return translate("Unidentified connection", "Nicht zugeordnete Verbindung")
    return identity or "–"
