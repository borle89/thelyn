# Development guide

Thelyn Community Edition contains a Python Core and Web interface, plus a native
Go Host Agent. You can explore and test the source without connecting a target.
For installation and operator workflows, start with the [quickstart](QUICKSTART.md).

## Run the tests

Use Python 3.11 or newer. From a local checkout, create an isolated environment
and install the package with its optional integration dependencies:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[agent-link,web-oidc,web-push]'
python -m unittest discover -s tests -q
```

Tests use synthetic services, temporary directories and test fixtures. Some
installer and packaging tests require system tools such as a C compiler and
OpenSSL. Review skip and failure messages before interpreting results.
For the native agent, use Go 1.22 or newer and run:

```sh
cd hostagent
go test ./...
```

For hands-on operation, use a separate test installation following the
[quickstart](QUICKSTART.md).

## Source map

Python code lives in [src/homelab_commander](../src/homelab_commander); CLI entry
points and dependencies are defined in [pyproject.toml](../pyproject.toml).
Start with the feature you want to understand:

| Feature | Entry points and responsibilities |
| --- | --- |
| MCP and operator operations | [server.py](../src/homelab_commander/server.py) dispatches registered operations. [registered_invocation.py](../src/homelab_commander/registered_invocation.py) connects argument validation, policies, approvals, execution and result evidence. |
| Web interface | [web_ui.py](../src/homelab_commander/web_ui.py) composes the HTTP server. Domain routes live in [web_auth_routes.py](../src/homelab_commander/web_auth_routes.py), [web_approval_routes.py](../src/homelab_commander/web_approval_routes.py), [web_history_routes.py](../src/homelab_commander/web_history_routes.py), [web_inventory_routes.py](../src/homelab_commander/web_inventory_routes.py), and [web_tune_routes.py](../src/homelab_commander/web_tune_routes.py). |
| SSH and Host Agent | [host_client.py](../src/homelab_commander/host_client.py) handles host transports and gateway client wiring, [host_agent_gateway.py](../src/homelab_commander/host_agent_gateway.py) manages enrolled sessions, and [host_agent_protocol.py](../src/homelab_commander/host_agent_protocol.py) validates protocol messages. The native implementation lives in [hostagent](../hostagent). |
| Agent installation and updates | [host_agent_install.py](../src/homelab_commander/host_agent_install.py) renders installer scripts. [agent_release_source.py](../src/homelab_commander/agent_release_source.py) resolves release artifacts, [agent_release_metadata.py](../src/homelab_commander/agent_release_metadata.py) verifies metadata, and [agent_update.py](../src/homelab_commander/agent_update.py) coordinates update jobs. |
| Docker and InfraScan | [docker.py](../src/homelab_commander/docker.py) handles Docker operations and transport; [docker_creation.py](../src/homelab_commander/docker_creation.py) builds and verifies container creation. [infrascan.py](../src/homelab_commander/infrascan.py) reads and normalizes inventory; [infrascan_paging.py](../src/homelab_commander/infrascan_paging.py) handles pagination and aggregation. |
| Tune | [tune_candidates.py](../src/homelab_commander/tune_candidates.py) caches update candidates, [tune_apply_jobs.py](../src/homelab_commander/tune_apply_jobs.py) tracks package jobs, and [tune_docker.py](../src/homelab_commander/tune_docker.py) handles Docker updates. |
| API integrations and events | [api_tools.py](../src/homelab_commander/api_tools.py) supplies API operations. [webhooks.py](../src/homelab_commander/webhooks.py) handles incoming webhooks and [platform_webhooks.py](../src/homelab_commander/platform_webhooks.py) handles outgoing events. |

For a focused test run, choose the relevant file. For example:

```sh
python -m unittest discover -s tests -p 'test_registered_invocation_contract.py'
python -m unittest discover -s tests -p 'test_web_route_isolation.py'
python -m unittest discover -s tests -p 'test_inventory_docker_refactor_contracts.py'
python -m unittest discover -s tests -p 'test_host_agent_refactor_contracts.py'
python -m unittest discover -s tests -p 'test_tune_candidate_paging.py'
```

The [tests directory](../tests) contains additional coverage by feature.
Use GitHub Issues to report bugs, suggest improvements or ask questions.
