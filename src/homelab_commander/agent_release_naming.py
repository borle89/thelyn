"""Branded release assets and the immutable v1 installation/wire names.

Published releases cannot be renamed. Their old asset names are accepted only
when resolving exact existing release metadata; all newly built assets use Thelyn.
The installed-file basename and update inventory are the v1 contract, independent
of a downloadable asset's name. Old agents and privileged workers require them.
"""

AGENT_RUNTIME_NAME = "rootine-host-agent"
UPDATER_RUNTIME_NAME = "rootine-agent-updater"

def agent_asset_names(platform, updater=False):
    """Return canonical and historical asset names for the same exact platform."""
    component = "agent-updater" if updater else "host-agent"
    return (f"thelyn-{component}-{platform}", f"rootine-{component}-{platform}")

def select_agent_asset(names, platform, updater=False):
    """Require an unambiguous exact asset, including for previously published versions."""
    candidates = set(agent_asset_names(platform, updater)).intersection(names)
    if len(candidates) != 1:
        raise ValueError("missing or ambiguous agent release asset")
    return candidates.pop()
