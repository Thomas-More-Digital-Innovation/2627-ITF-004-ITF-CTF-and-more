"""Multi-container challenges from a docker-compose file.

A containerized challenge (one with a `deploy:` block in challenge.yml) can point to a compose
file instead of a single Dockerfile:

    deploy:
      compose: docker-compose.yml   # relative to the challenge directory
      expose: web                   # service players connect to; optional if only one has `ports`
      protocol: http                # http | tcp | ssh, as for single-container challenges
      dynamic_flag: true            # see below for which services get the flag

Each instance runs all services as containers of ONE pod. Every service name resolves to
127.0.0.1 (hostAliases), so `db:5432` works as it does under compose. Consequences:
  - two services cannot listen on the same port;
  - services start together: `depends_on` is ignored, so a service must retry until the
    services it needs are up;
  - every service must keep running: an exited container is restarted and makes the pod
    unready, which takes the exposed port offline. One-shot services (a seed or migration job)
    therefore don't work: seed from the app or the db image instead. `restart: "no"` and
    `on-failure` are rejected, but a one-shot service without `restart:` cannot be detected;
  - service names must not be all digits (resolvers read `123` as an IP address);
  - Kubernetes expands `$(NAME)` in command and args when NAME is an env var of the container
    (e.g. `$(FLAG)`); compose leaves it to the shell. Avoid `$(VAR)`-style shell substitution
    of such names. (In env values it stays literal for FLAG, which is always set last.);
  - the exposed service gets 50m / 64Mi requested and 500m / 512Mi as limit, the others
    25m / 32Mi and 250m / 512Mi (the memory limit is not halved: MySQL/MariaDB need ~400Mi idle);
  - only TCP ports.

With dynamic_flag, the flag env var (FLAG) goes only to the services that list it in their
`environment` (any placeholder value, e.g. `FLAG: placeholder`), so a web service does not leak
a flag the db holds; when no service lists it, every service gets it.

Services with only `image:` are pulled by the nodes from their (public) registry when an instance
starts; the sync does not check that they exist, so a typo shows up as ImagePullBackOff.

Supported per service: build (string or context/dockerfile), image, command, entrypoint,
environment, ports, expose, restart (always / unless-stopped only). Ignored: depends_on,
container_name, healthcheck.
A service with `image: X` and no `build` runs the image another service builds with
`build` + `image: X`, as under compose. Extension fields (`x-*`, e.g. YAML anchors for shared
config) are ignored. Anything else
(volumes, networks, privileged, cap_add, ...) is rejected, as are top-level volumes/networks, so
a challenge never silently runs differently than its compose file says. `${VAR}` interpolation
is not done, so values using it (`${VAR}`, `$VAR`) are rejected; `$$` is a literal `$`, as in
compose (Kubernetes reduces `$$` to `$` the same way). Scalars are read as compose (YAML 1.2) reads them: `- 22:22` is the string "22:22",
not the YAML 1.1 base-60 integer 1342, and `on`/`yes` stay strings.
"""
import posixpath
import re
import shlex
from dataclasses import dataclass, field

import yaml

MAX_SERVICES = 4

SUPPORTED_KEYS = {"build", "image", "command", "entrypoint", "environment", "ports", "expose", "restart"}
IGNORED_KEYS = {"depends_on", "container_name", "healthcheck"}
KEEP_RUNNING = {"always", "unless-stopped"}
TOP_LEVEL_KEYS = {"services", "version", "name", "volumes", "networks"}
DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")


class ComposeError(ValueError):
    pass


class _Loader(yaml.SafeLoader):
    """SafeLoader with YAML 1.2 ints and bools, as docker compose reads them. YAML 1.1 (PyYAML)
    reads an unquoted port mapping like `22:22` as the base-60 int 1342, and on/yes as true."""


_INT, _BOOL, _TIME = "tag:yaml.org,2002:int", "tag:yaml.org,2002:bool", "tag:yaml.org,2002:timestamp"
_VALUE = "tag:yaml.org,2002:value"  # YAML 1.1 `=`, which SafeLoader cannot even construct
_Loader.yaml_implicit_resolvers = {  # YAML 1.2 has no implicit timestamps either
    first: [(tag, rx) for tag, rx in resolvers if tag not in (_INT, _BOOL, _TIME, _VALUE)]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver(_INT, re.compile(r"^[-+]?(0|[1-9][0-9]*)$"), list("-+0123456789"))
_Loader.add_implicit_resolver(_BOOL, re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF"))


def _extension(key) -> bool:
    return isinstance(key, str) and key.startswith("x-")


@dataclass
class Service:
    name: str
    image: str = ""            # image to run; for built services filled in by the sync
    context: str = ""          # build context relative to the challenge dir; "" = prebuilt image
    dockerfile: str = "Dockerfile"
    command: list[str] | None = None   # Kubernetes command = compose entrypoint
    args: list[str] | None = None      # Kubernetes args = compose command
    env: dict[str, str] = field(default_factory=dict)
    port: int = 0              # only set on the exposed service
    image_of: str = ""         # runs the image built by this other service (compose image reuse)

    def to_scenario(self) -> dict:
        """The form the k8s-monopod scenario reads from `additional.services`."""
        out: dict = {"name": self.name, "image": self.image}
        if self.command:
            out["command"] = self.command
        if self.args:
            out["args"] = self.args
        if self.env:
            out["env"] = self.env
        if self.port:
            out["port"] = self.port
        return out


def _scalar(v) -> str:
    return str(v).lower() if isinstance(v, bool) else str(v)


def _no_interpolation(value: str, what: str, env: bool = False) -> str:
    """Rejects compose variable references ($VAR, ${VAR}); `$$` is an escaped `$`. In env values
    also `$(`: Kubernetes expands `$(NAME)` there when NAME is an earlier env var."""
    i = 0
    while i < len(value):
        if value[i] == "$":
            nxt = value[i + 1:i + 2]
            if nxt == "$":
                i += 2
                continue
            if env and nxt == "(":
                raise ComposeError(f"{what}: $( in environment values is expanded by Kubernetes; "
                                   "write $$( for a literal $(")
            if nxt == "{" or nxt == "_" or nxt.isalpha():
                raise ComposeError(f"{what}: variable interpolation ({value[i:i + 12]!r}...) is not "
                                   "supported; write $$ for a literal $")
        i += 1
    return value


def _cmd(value, what: str) -> list[str]:
    if isinstance(value, str):
        try:
            cmd = shlex.split(value)
        except ValueError as e:
            raise ComposeError(f"{what}: {e}")
    elif isinstance(value, list) and all(isinstance(v, (str, int, float)) for v in value):
        cmd = [_scalar(v) for v in value]
    else:
        raise ComposeError(f"{what}: expected a string or a list of strings")
    if not cmd:
        # Compose clears the image's value with an empty one; Kubernetes treats empty as unset.
        raise ComposeError(f"{what}: an empty value is not supported")
    return [_no_interpolation(c, what) for c in cmd]


def _env(value, svc: str) -> dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, dict):
        items = value.items()
    elif isinstance(value, list):
        items = []
        for entry in value:
            if not isinstance(entry, str) or "=" not in entry:
                raise ComposeError(f"service '{svc}': environment entry {entry!r} needs KEY=value")
            items.append(entry.split("=", 1))
    else:
        raise ComposeError(f"service '{svc}': environment must be a mapping or a list")
    env = {}
    for k, v in items:
        if v is None:
            raise ComposeError(f"service '{svc}': environment {k} has no value "
                               "(values from the host environment are not supported)")
        if not isinstance(v, (str, int, float, bool)):
            raise ComposeError(f"service '{svc}': environment {k} must be a single value")
        if not str(k) or "=" in str(k):
            raise ComposeError(f"service '{svc}': environment name {str(k)!r} is invalid")
        env[str(k)] = _no_interpolation(_scalar(v), f"service '{svc}': environment {k}", env=True)
    return env


def _container_ports(svc: str, spec: dict) -> list[int]:
    """Container-side ports from `ports` ("80", "8080:80", "127.0.0.1:8080:80/tcp", {target: 80})
    and `expose`."""
    entries = []
    for key in ("ports", "expose"):
        value = spec.get(key) or []
        if not isinstance(value, list):
            raise ComposeError(f"service '{svc}': {key} must be a list")
        entries += value
    ports = []
    for entry in entries:
        if isinstance(entry, dict):
            raw, proto = entry.get("target"), str(entry.get("protocol", "tcp"))
        else:
            raw, _, proto = _no_interpolation(str(entry), f"service '{svc}': port").partition("/")
            raw = raw.split(":")[-1]
        if (proto or "tcp").lower() != "tcp":
            raise ComposeError(f"service '{svc}': port {entry!r}: only TCP is supported")
        try:
            port = int(raw)
        except (TypeError, ValueError):
            raise ComposeError(f"service '{svc}': cannot read port {entry!r} (ranges are not supported)")
        if not 0 < port < 65536:
            raise ComposeError(f"service '{svc}': port {port} out of range")
        ports.append(port)
    return ports


def _image_ref(ref: str) -> str:
    """Normalized image reference, so `myapp`, `myapp:latest` and `docker.io/library/myapp` match."""
    for prefix in ("docker.io/library/", "index.docker.io/library/", "docker.io/", "index.docker.io/", "library/"):
        if ref.startswith(prefix):
            ref = ref[len(prefix):]
            break
    last = ref.rsplit("/", 1)[-1]
    return ref if ":" in last or "@" in last else ref + ":latest"


def _escapes(path: str) -> bool:
    """True if a normalized relative path leaves its base directory (`..data` does not)."""
    return path == ".." or path.startswith("../") or posixpath.isabs(path)


def _build(svc: str, value, compose_dir: str) -> tuple[str, str]:
    if isinstance(value, str):
        ctx, dockerfile = value, "Dockerfile"
    elif isinstance(value, dict):
        extra = set(value) - {"context", "dockerfile"}
        if extra:
            raise ComposeError(f"service '{svc}': build.{sorted(extra)[0]} is not supported")
        ctx, dockerfile = value.get("context") or ".", value.get("dockerfile") or "Dockerfile"
    else:
        raise ComposeError(f"service '{svc}': build must be a path or a mapping")
    ctx = posixpath.normpath(posixpath.join(compose_dir, str(ctx)))
    if _escapes(ctx):
        raise ComposeError(f"service '{svc}': build context must stay inside the challenge directory")
    # The sync builds with the context as Dockerfile directory and hashes only the context.
    dockerfile = posixpath.normpath(str(dockerfile))
    if _escapes(dockerfile):
        raise ComposeError(f"service '{svc}': build.dockerfile must be inside the build context")
    _no_interpolation(ctx, f"service '{svc}': build.context")
    _no_interpolation(dockerfile, f"service '{svc}': build.dockerfile")
    return ctx, dockerfile


def parse_compose(text: str, compose_path: str = "docker-compose.yml",
                  expose: str = "") -> tuple[list[Service], list[str]]:
    """Parses a compose file. `compose_path` is relative to the challenge dir and only used to
    resolve build contexts. Returns (services, warnings); the exposed service has `port` set."""
    try:
        doc = yaml.load(text, Loader=_Loader) or {}
    except yaml.YAMLError as e:
        raise ComposeError(f"invalid YAML: {e}")
    if not isinstance(doc, dict):
        raise ComposeError("compose file must be a mapping")
    unknown = {k for k in doc if not _extension(k)} - TOP_LEVEL_KEYS
    if unknown:
        raise ComposeError(f"top-level '{sorted(unknown)[0]}' is not supported")
    for key in ("volumes", "networks"):
        if doc.get(key):
            raise ComposeError(f"top-level {key} are not supported (all services share one pod)")

    specs = doc.get("services") or {}
    if not isinstance(specs, dict) or not specs:
        raise ComposeError("no services defined")
    # Keys may be YAML ints (`123:`); names are compared and looked up as strings from here on.
    named = {str(k): v for k, v in specs.items()}
    if len(named) != len(specs):
        raise ComposeError("two services have the same name (e.g. 1 and '1')")
    specs = named
    expose = str(expose) if expose not in (None, "") else ""
    if len(specs) > MAX_SERVICES:
        raise ComposeError(f"{len(specs)} services, at most {MAX_SERVICES} are allowed")

    compose_dir = posixpath.dirname(compose_path)
    warnings: list[str] = []
    services: list[Service] = []
    built: dict[str, str] = {}  # image name given with `build` -> service that builds it
    ports: dict[str, list[int]] = {}
    seen_ports: dict[int, str] = {}

    for name, spec in specs.items():
        spec = spec or {}
        if not DNS_LABEL.fullmatch(name) or name.isdigit():
            raise ComposeError(f"service name '{name}' must be lowercase letters, digits and '-' "
                               "(it becomes a container name and a hostname)")
        if not isinstance(spec, dict):
            raise ComposeError(f"service '{name}' must be a mapping")
        unsupported = {k for k in spec if not _extension(k)} - SUPPORTED_KEYS - IGNORED_KEYS
        if unsupported:
            raise ComposeError(f"service '{name}': '{sorted(unsupported)[0]}' is not supported")
        if "restart" in spec and str(spec["restart"]) not in KEEP_RUNNING:
            raise ComposeError(f"service '{name}': restart {spec['restart']!r} is not supported: every "
                               "service must keep running (an exited container takes the instance offline)")
        for key in sorted(set(spec) & IGNORED_KEYS):
            warnings.append(f"service '{name}': '{key}' is ignored")

        svc = Service(name=name, env=_env(spec.get("environment"), name))
        if "build" in spec:
            svc.context, svc.dockerfile = _build(name, spec["build"], compose_dir)
            if spec.get("image"):
                built[_image_ref(str(spec["image"]))] = name
        elif spec.get("image"):
            svc.image = _no_interpolation(str(spec["image"]), f"service '{name}': image")
        else:
            raise ComposeError(f"service '{name}' needs build or image")
        if spec.get("entrypoint") is not None:
            svc.command = _cmd(spec["entrypoint"], f"service '{name}': entrypoint")
        if spec.get("command") is not None:
            svc.args = _cmd(spec["command"], f"service '{name}': command")

        ports[name] = _container_ports(name, spec)
        for p in set(ports[name]):
            if p in seen_ports:
                raise ComposeError(f"services '{seen_ports[p]}' and '{name}' both use port {p}; "
                                   "they share one network namespace")
            seen_ports[p] = name
        services.append(svc)

    for s in services:
        if not s.context and _image_ref(s.image) in built:
            s.image, s.image_of = "", built[_image_ref(s.image)]

    if expose:
        if expose not in ports:
            raise ComposeError(f"expose: no service named '{expose}'")
    else:
        published = [n for n in ports if (specs[n] or {}).get("ports")]
        if len(published) != 1:
            raise ComposeError("set deploy.expose: the exposed service is ambiguous "
                               f"({len(published)} services have ports)")
        expose = published[0]
    if not ports[expose]:
        raise ComposeError(f"exposed service '{expose}' declares no port")
    if len(set(ports[expose])) > 1:
        warnings.append(f"service '{expose}': only port {ports[expose][0]} is exposed")
    for n in ports:
        if n != expose and (specs[n] or {}).get("ports"):
            warnings.append(f"service '{n}': ports are not published, only '{expose}' is reachable")
    next(s for s in services if s.name == expose).port = ports[expose][0]
    # Exposed service first: it is the "primary" container (its image seeds the dynamic flag).
    services.sort(key=lambda s: s.name != expose)
    return services, warnings
