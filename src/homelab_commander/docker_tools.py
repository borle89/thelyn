"""MCP tool declarations for the configured Docker and Compose adapter."""
import json

from .compose import Compose, SERVICE_NAME
from .compose_plan import service_config_plan
from .compose_update import valid_update
from .docker import CONTAINER, FULL_ID, Docker, valid_exec_argv
from . import docker_images
from .docker_images import pull_image


def _schema(field=None):
    properties = {} if field is None else {field: {"type": "string"}}
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _valid(args, field, pattern):
    return set(args) == {field} and isinstance(args[field], str) and pattern.fullmatch(args[field]) is not None


def docker_tools(tool_type, *, compose_enabled=False):
    definitions = [
        tool_type(name="docker_list_containers", description="List local Docker containers.",
                  input_schema=_schema(), handler=lambda _: json.dumps(Docker().list_containers())),
    ]
    for verb, description in (
        ("inspect", "Read the status and health of one container"),
        ("stats", "Read a single CPU, memory and process-count sample for one container"),
        ("start", "Start one existing container"),
        ("stop", "Gracefully stop one existing container"),
        ("pause", "Pause the processes of one running container"),
        ("unpause", "Resume the processes of one paused container"),
        ("restart", "Restart one existing container and check its running state"),
    ):
        def handle(args, selected=verb):
            return json.dumps(getattr(Docker(), selected)(args["container"]))
        definitions.append(tool_type(name=f"docker_{verb}_container", description=description,
                                     input_schema=_schema("container"), handler=handle,
                                     read_only=verb in {"inspect", "stats"},
                                     validate_arguments=lambda args: _valid(args, "container", CONTAINER)))
    definitions.extend((
        tool_type(name="docker_exec_container", description="Execute a command inside one running Docker container.",
                  input_schema={"type": "object", "properties": {"container": {"type": "string"},
                                "argv": {"type": "array", "minItems": 1, "items": {"type": "string"}}},
                                "required": ["container", "argv"], "additionalProperties": False},
                  handler=lambda args: json.dumps(Docker().exec_container(**args)), read_only=False,
                  validate_arguments=lambda args: set(args) == {"container", "argv"}
                  and _valid({"container": args.get("container")}, "container", CONTAINER)
                  and valid_exec_argv(args.get("argv"))),
        tool_type(name="docker_container_logs", description="Read recent stdout and stderr for one selected container.",
                  input_schema={"type": "object", "properties": {"container": {"type": "string"},
                                "lines": {"type": "integer", "minimum": 1}}, "required": ["container"],
                                "additionalProperties": False},
                  handler=lambda args: json.dumps(Docker().logs(**args)),
                  validate_arguments=lambda args: set(args) in ({"container"}, {"container", "lines"})
                  and _valid({"container": args.get("container")}, "container", CONTAINER)
                  and type(args.get("lines", 100)) is int and args.get("lines", 100) >= 1),
        tool_type(name="docker_list_networks", description="List Docker network names, IDs, drivers and scopes.",
                  input_schema=_schema(), handler=lambda _: json.dumps(Docker().networks())),
        tool_type(name="docker_inspect_network", description="Read one network's driver, scope, isolation setting and attached container IDs.",
                  input_schema=_schema("network"), handler=lambda args: json.dumps(Docker().inspect_network(args["network"])),
                  validate_arguments=lambda args: _valid(args, "network", CONTAINER)),
        tool_type(name="docker_list_volumes", description="List Docker volumes without exposing mounts or driver options.",
                  input_schema=_schema(), handler=lambda _: json.dumps(Docker().volumes())),
    ))
    definitions.extend((
        tool_type(name="docker_rename_container",
                  description="Rename one Docker container by full ID and expected current name.",
                  input_schema={"type": "object", "properties": {
                      "container_id": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                      "expected_name": {"type": "string"}, "new_name": {"type": "string"}},
                      "required": ["container_id", "expected_name", "new_name"],
                      "additionalProperties": False},
                  handler=lambda args: json.dumps(Docker().rename(**args)), read_only=False,
                  validate_arguments=lambda args: set(args) == {"container_id", "expected_name", "new_name"}
                  and isinstance(args["container_id"], str) and FULL_ID.fullmatch(args["container_id"]) is not None
                  and all(isinstance(args[key], str) and CONTAINER.fullmatch(args[key]) is not None
                          for key in ("expected_name", "new_name"))),
        tool_type(name="docker_create_network",
                  description="Create or reuse one named local Docker bridge with the requested internal setting.",
                  input_schema={"type": "object", "properties": {
                      "name": {"type": "string"}, "driver": {"type": "string", "enum": ["bridge"]},
                      "internal": {"type": "boolean"}}, "required": ["name", "internal"],
                      "additionalProperties": False},
                  handler=lambda args: json.dumps(Docker().create_network(**args)), read_only=False,
                  validate_arguments=lambda args: {"name", "internal"} <= set(args) <= {"name", "driver", "internal"}
                  and _valid({"name": args["name"]}, "name", CONTAINER)
                  and type(args["internal"]) is bool and args.get("driver", "bridge") == "bridge"),
        tool_type(name="docker_get_container_resources",
                  description="Read configured memory, swap and CPU limits for one Docker container.",
                  input_schema=_schema("container"),
                  handler=lambda args: json.dumps(Docker().configured_resources(args["container"])),
                  validate_arguments=lambda args: _valid(args, "container", CONTAINER)),
        tool_type(name="docker_update_container_resources",
                  description="Update one container's explicit memory and/or fractional CPU limit.",
                  input_schema={"type": "object", "properties": {
                      "container_id": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                      "memory_bytes": {"type": "integer", "minimum": 6291456},
                      "nano_cpus": {"type": "integer", "minimum": 1000000},
                      "memory_swap_bytes": {"type": "integer",
                          "description": "Memory plus swap total in bytes, or -1 for unlimited swap"}},
                      "required": ["container_id"], "additionalProperties": False},
                  handler=lambda args: json.dumps(Docker().update_resources(**args)), read_only=False,
                  validate_arguments=lambda args: "container_id" in args
                  and set(args) <= {"container_id", "memory_bytes", "nano_cpus", "memory_swap_bytes"} and len(args) > 1
                  and ("memory_swap_bytes" not in args or "memory_bytes" in args)
                  and isinstance(args["container_id"], str) and FULL_ID.fullmatch(args["container_id"]) is not None
                  and all(type(value) is int for key, value in args.items() if key != "container_id")),
        tool_type(name="docker_change_network", description="Attach or detach one container to an existing Docker network.",
                  input_schema={"type": "object", "properties": {"network": {"type": "string"},
                                "container": {"type": "string"}, "action": {"enum": ["connect", "disconnect"]}},
                                "required": ["network", "container", "action"], "additionalProperties": False},
                  handler=lambda args: json.dumps(Docker().change_network(**args)), read_only=False,
                  validate_arguments=lambda args: set(args) == {"network", "container", "action"}
                  and all(isinstance(args[key], str) and CONTAINER.fullmatch(args[key]) for key in ("network", "container"))
                  and args["action"] in ("connect", "disconnect")),
        tool_type(name="docker_inspect_volume",
                  description="Read one volume's driver, scope and attached local container IDs.",
                  input_schema=_schema("volume"),
                  handler=lambda args: json.dumps(Docker().inspect_volume(args["volume"])),
                  validate_arguments=lambda args: _valid(args, "volume", CONTAINER)),
        tool_type(name="docker_create_volume", description="Ensure a named Docker volume exists. An existing volume is reused without clearing data.",
                  input_schema=_schema("name"), handler=lambda args: json.dumps(Docker().create_volume(**args)),
                  read_only=False, validate_arguments=lambda args: _valid(args, "name", CONTAINER)),
    ))
    def maintenance_tool(name, description, fields, operation, *, read_only=False):
        keys = set(fields)
        return tool_type(name=name, description=description,
                         input_schema={"type": "object", "properties": {
                             key: {"type": "string"} for key in fields},
                             "required": list(fields), "additionalProperties": False},
                         handler=lambda args: json.dumps(operation(Docker(), **args)),
                         read_only=read_only,
                         validate_arguments=lambda args: set(args) == keys and
                         all(isinstance(value, str) and value for value in args.values()))

    definitions.extend((
        maintenance_tool("docker_engine_info", "Read Docker Engine version and resource counts.",
                         (), docker_images.engine_info, read_only=True),
        maintenance_tool("docker_inspect_image", "Read metadata of one image by full ID.",
                         ("image_id",), docker_images.inspect_image, read_only=True),
        maintenance_tool("docker_tag_image", "Tag one image by full ID.",
                         ("image_id", "reference"), docker_images.tag_image),
        maintenance_tool("docker_remove_image", "Remove one image by full ID without force or parent pruning.",
                         ("image_id",), docker_images.remove_image),
        maintenance_tool("docker_remove_network", "Remove one empty network by full ID.",
                         ("network_id",), docker_images.remove_network),
        maintenance_tool("docker_remove_volume", "Delete one named unattached volume and its data.",
                         ("name",), docker_images.remove_volume),
    ))
    definitions.append(tool_type(name="docker_pull_image",
        description="Pull one tagged or digested image without starting a container.",
        input_schema=_schema("reference"), handler=lambda args: json.dumps(pull_image(Docker(), args["reference"])),
        read_only=False, validate_arguments=lambda args: set(args) == {"reference"}
        and isinstance(args["reference"], str)))
    definitions.extend((
        tool_type(name="docker_list_images", description="List local Docker image IDs, tags and manifest digests.",
                  input_schema=_schema(), handler=lambda _: json.dumps(Docker().images())),
        tool_type(name="docker_create_container",
                  description="Create a stopped container from a local image, with optional existing network and named volume.",
                  input_schema={"type": "object", "properties": {"name": {"type": "string"}, "image_id": {"type": "string"},
                                "network": {"type": "string"}, "volume": {"type": "string"},
                                "destination": {"type": "string"}, "read_only": {"type": "boolean"},
                                "command": {"type": "array", "items": {"type": "string"}},
                                "environment": {"type": "object", "additionalProperties": {"type": "string"}},
                                "restart_policy": {"enum": ["no", "on-failure", "always", "unless-stopped"]},
                                "ports": {"type": "array", "items": {"type": "object",
                                    "properties": {"container": {"type": "integer"}, "host": {"type": "integer"},
                                        "protocol": {"enum": ["tcp", "udp", "sctp"]}, "ip": {"type": "string"}},
                                    "required": ["container", "host"], "additionalProperties": False}},
                                "volumes": {"type": "array", "items": {"type": "object",
                                    "properties": {"name": {"type": "string"}, "destination": {"type": "string"},
                                        "read_only": {"type": "boolean"}},
                                    "required": ["name", "destination"], "additionalProperties": False}},
                                "healthcheck": {"type": "object",
                                    "properties": {"command": {"type": "array", "items": {"type": "string"}},
                                        "interval_seconds": {"type": "integer"}, "timeout_seconds": {"type": "integer"},
                                        "start_period_seconds": {"type": "integer"}, "retries": {"type": "integer"}},
                                    "required": ["command"], "additionalProperties": False}},
                                "required": ["name", "image_id"], "additionalProperties": False},
                  handler=lambda args: json.dumps(Docker().create_container(**args)), read_only=False,
                  validate_arguments=lambda args: {"name", "image_id"} <= set(args)
                  <= {"name", "image_id", "network", "volume", "destination", "read_only",
                      "command", "environment", "restart_policy", "ports", "volumes", "healthcheck"}),
    ))
    if compose_enabled:
        definitions.extend([
            tool_type(name="compose_stack_status",
                      description="Validate the Compose file and compare configured and deployed services.",
                      input_schema=_schema(),
                      handler=lambda _: json.dumps(Compose(Docker()).stack_status()),
                      validate_arguments=lambda args: not args),
            tool_type(name="compose_apply_stack",
                      description="Apply the configured Compose stack and restore previous running images if an update fails.",
                      input_schema={"type": "object", "properties": {"images": {
                          "type": "object", "additionalProperties": {"type": "string"}},
                          "refresh": {"type": "boolean"}}, "additionalProperties": False},
                      handler=lambda args: json.dumps(Compose(Docker()).apply_stack(args.get("images"), args.get("refresh", False))),
                      read_only=False, validate_arguments=lambda args: set(args) <= {"images", "refresh"}
                      and isinstance(args.get("images", {}), dict)
                      and isinstance(args.get("refresh", False), bool)),
            tool_type(name="compose_remove_stack",
                      description="Tear down the configured Compose stack without deleting volumes or images.",
                      input_schema=_schema(),
                      handler=lambda _: json.dumps(Compose(Docker()).remove_stack()),
                      read_only=False, validate_arguments=lambda args: not args),
            tool_type(name="compose_list_services", description="List deployed services of the configured Compose project.",
                      input_schema=_schema(), handler=lambda _: json.dumps(Compose(Docker()).list_services())),
            tool_type(name="compose_service_detail",
                      description="Read observed replicas and states of one deployed Compose service.",
                      input_schema=_schema("service"),
                      handler=lambda args: json.dumps(Compose(Docker()).service_detail(args["service"])),
                      validate_arguments=lambda args: _valid(args, "service", SERVICE_NAME)),
            tool_type(name="compose_change_service_running",
                      description="Start or stop the existing replicas of one deployed Compose service.",
                      input_schema={"type": "object", "properties": {
                          "service": {"type": "string"}, "action": {"enum": ["start", "stop"]}},
                          "required": ["service", "action"], "additionalProperties": False},
                      handler=lambda args: json.dumps(Compose(Docker()).change_service_running(**args)),
                      read_only=False,
                      validate_arguments=lambda args: set(args) == {"service", "action"}
                      and _valid({"service": args["service"]}, "service", SERVICE_NAME)
                      and args["action"] in ("start", "stop")),
            tool_type(name="compose_update_service",
                      description="Manually update one selected local Compose service to an immutable digest; verify replica identities, mounted data and unrelated services.",
                      input_schema={"type": "object", "properties": {
                          "project": {"type": "string"}, "service": {"type": "string"},
                          "expected_containers": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string"}},
                          "expected_image_id": {"type": "string"}, "reference": {"type": "string"}},
                          "required": ["project", "service", "expected_containers", "expected_image_id", "reference"],
                          "additionalProperties": False},
                      handler=lambda args: json.dumps(Compose(Docker()).update_service(**args)),
                      read_only=False, validate_arguments=valid_update),
            tool_type(name="compose_plan_service_config",
                      description="Compare rendered image reference and replica count with one deployed service.",
                      input_schema=_schema("service"),
                      handler=lambda args: json.dumps(service_config_plan(Compose(Docker()), args["service"])),
                      validate_arguments=lambda args: _valid(args, "service", SERVICE_NAME)),
            tool_type(name="compose_restart_service",
                      description="Restart existing replicas of one service, without applying changed Compose files.",
                      input_schema=_schema("service"),
                      handler=lambda args: json.dumps(Compose(Docker()).restart_service(args["service"])),
                      read_only=False, validate_arguments=lambda args: _valid(args, "service", SERVICE_NAME)),
        ])
    definitions.append(tool_type(
        name="docker_remove_container",
        description="Remove one stopped container by full ID; volumes remain. The container's writable layer is removed.",
        input_schema=_schema("container_id"),
        handler=lambda args: json.dumps(Docker().remove_container(**args)),
        read_only=False,
        validate_arguments=lambda args: _valid(args, "container_id", FULL_ID),
    ))
    return tuple(definitions)
