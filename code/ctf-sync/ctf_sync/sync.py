"""Challenge sync: GitLab ctf-challenges repo -> in-cluster image builds -> CTFd.

Each run:
  1. `git ls-remote` the challenges repo; exit early if the commit equals the last fully
     synced one (stored on the repo PVC). FORCE_SYNC=true skips this check.
  2. Fetch the repo into the PVC (incremental, shallow).
  3. Read `active.yaml` from the repo root. Each listed challenge directory is classified by
     its `challenge.yml`:
       - no `deploy:` block -> static challenge (synced via `ctfcli`)
       - has `deploy:` block -> containerized challenge (built via buildkitd, registered as
         `dynamic_iac` in CTFd / chall-manager); `deploy.compose` makes it a multi-container
         challenge from a docker-compose file (see compose.py)
  4. Sync changed static challenges (tracked by git tree hash).
  5. Build + push missing container images (content-addressed tags) and register/update each
     containerized challenge as `dynamic_iac`.

The last synced commit is only recorded when everything succeeded, so failures retry on the
next run.
"""
import base64
import hashlib
import json
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, fields
from pathlib import Path

import requests
import yaml

from .common import CtfdApi, env, log, wait_for_ctfd
from .compose import ComposeError, Service, parse_compose

REPO_DIR = Path(env("REPO_DIR", "/data/repo"))
STATE_FILE = Path(env("STATE_FILE", "/data/last-synced-commit"))
ACTIVE_MANIFEST = env("ACTIVE_MANIFEST", "active.yaml")

IMAGE_PREFIX = env("IMAGE_PREFIX", "registry.ctf-build.svc.cluster.local/challenges")
REGISTRY_API = env("REGISTRY_API", "http://registry.ctf-build.svc.cluster.local").rstrip("/")
BUILDKIT_ADDR = env("BUILDKIT_HOST", "tcp://buildkitd.ctf-build.svc.cluster.local:1234")
BUILD_CONCURRENCY = int(env("BUILD_CONCURRENCY", "4"))
STATIC_CONCURRENCY = int(env("STATIC_CONCURRENCY", "4"))
# Per-directory git tree hashes of static challenges that were synced successfully.
STATIC_STATE = Path(env("STATIC_STATE_FILE", "/data/static-challenges.json"))


@dataclass
class Challenge:
    path: str
    context: str = "src"
    dockerfile: str = "Dockerfile"
    port: int = 80
    protocol: str = "http"
    command: list[str] | None = None
    dynamic_flag: bool = False
    flag_prefix: str = ""
    flag_env: str = "FLAG"
    timeout: int = 900
    compose: str = ""  # docker-compose file, relative to the challenge dir (multi-container)
    expose: str = ""   # compose service players connect to
    mana_cost: int = 1  # counts towards the per-player/team cap (INSTANCES_PER_SOURCE)
    shared: bool = False
    destroy_on_flag: bool = True
    # filled in at runtime
    meta: dict = field(default_factory=dict)
    name: str = ""
    slug: str = ""
    image: str = ""
    flag: str = ""
    services: list[Service] = field(default_factory=list)
    error: str = ""

    @property
    def dir(self) -> Path:
        return REPO_DIR / self.path

    @property
    def builds(self) -> list["BuildJob"]:
        """Images this challenge needs built: one per compose service with `build`, or the
        single Dockerfile of a plain containerized challenge."""
        if self.compose:
            return [BuildJob(self, self.dir / s.context, s.dockerfile, s.image)
                    for s in self.services if s.context]
        return [BuildJob(self, self.dir / self.context, self.dockerfile, self.image)]


# Set at runtime, never from challenge.yml's deploy block.
RUNTIME_FIELDS = {"path", "meta", "name", "slug", "image", "flag", "services", "error"}
DEPLOY_FIELDS = {f.name for f in fields(Challenge)} - RUNTIME_FIELDS


@dataclass
class BuildJob:
    challenge: Challenge
    context_dir: Path
    dockerfile: str
    image: str


# --------------------------------------------------------------------------- git

def git_auth_args() -> list[str]:
    token = env("GITLAB_TOKEN", "")
    if not token:
        return []
    user = env("GITLAB_USERNAME", "oauth2")
    basic = base64.b64encode(f"{user}:{token}".encode()).decode()
    # Header instead of credentials in the URL, so the token never lands in .git/config on the PVC.
    return ["-c", f"http.extraHeader=Authorization: Basic {basic}"]


def git(*args: str, cwd: Path | None = None, capture: bool = False) -> str:
    r = subprocess.run(["git", *git_auth_args(), *args], cwd=cwd, text=True,
                       capture_output=True)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip()
        raise RuntimeError(f"git {' '.join(args)} failed (exit {r.returncode}): {msg}")
    return r.stdout.strip() if capture else ""


def remote_head(repo_url: str, branch: str) -> str:
    ref = f"refs/heads/{branch}" if branch else "HEAD"
    out = git("ls-remote", repo_url, ref, capture=True)
    if not out:
        sys.exit(f"[!] {ref} not found on {repo_url}")
    return out.split()[0]


def update_checkout(repo_url: str, branch: str) -> str:
    same_repo = False
    if (REPO_DIR / ".git").is_dir():
        try:
            same_repo = git("remote", "get-url", "origin", cwd=REPO_DIR, capture=True) == repo_url
        except RuntimeError:
            same_repo = False

    if same_repo:
        git("fetch", "--depth=1", "origin", branch or "HEAD", cwd=REPO_DIR)
        git("reset", "--hard", "FETCH_HEAD", cwd=REPO_DIR)
        git("clean", "-ffdx", cwd=REPO_DIR)
    else:
        if REPO_DIR.exists():
            shutil.rmtree(REPO_DIR)
        if STATIC_STATE.exists():
            STATIC_STATE.unlink()
        git("clone", "--depth=1", *(["--branch", branch] if branch else []), repo_url, str(REPO_DIR))
    return git("rev-parse", "HEAD", cwd=REPO_DIR, capture=True)


# --------------------------------------------------------------------------- challenges

def load_active_challenges() -> tuple[list[str], list[Challenge]]:
    """Read active.yaml and split active challenges into (static_dirs, dynamic_challenges)."""
    manifest_path = REPO_DIR / ACTIVE_MANIFEST
    if not manifest_path.is_file():
        sys.exit(f"[!] Missing {ACTIVE_MANIFEST} at repository root")

    manifest = yaml.safe_load(manifest_path.read_text()) or {}
    entries = manifest.get("challenges") or []

    static_dirs: list[str] = []
    dynamic: list[Challenge] = []

    for entry in entries:
        rel_path = entry.strip("/") if isinstance(entry, str) else str(entry.get("path", "")).strip("/")
        if not rel_path:
            continue
        yml = REPO_DIR / rel_path / "challenge.yml"
        if not yml.is_file():
            log(f"[!] Missing {yml}, skipping")
            continue

        meta = yaml.safe_load(yml.read_text()) or {}
        deploy = meta.get("deploy")
        if not deploy:
            static_dirs.append(rel_path)
            continue

        c = Challenge(path=rel_path, meta=meta)
        if not isinstance(deploy, dict):
            c.name, c.error = meta.get("name") or rel_path, "deploy must be a mapping"
            log(f"[!] {rel_path}: {c.error}")
            dynamic.append(c)
            continue
        for k, v in deploy.items():
            if k in DEPLOY_FIELDS:
                setattr(c, k, v)
            else:
                log(f"[*] {rel_path}: deploy.{k} is not a deploy setting, ignored")
        c.name = meta.get("name") or rel_path
        if not meta.get("name"):
            c.error = "challenge.yml has no name"
            log(f"[!] {rel_path}: {c.error}")
            dynamic.append(c)
            continue
        if c.command is not None and not (isinstance(c.command, list)
                                          and all(isinstance(x, str) for x in c.command)):
            # The scenario only ever used a list of strings (anything else failed its decode and
            # was dropped); keep that, but say so.
            log(f"[*] {c.name}: deploy.command must be a list of strings (quote numbers), ignored")
            c.command = None
        if c.expose and not c.compose:
            log(f"[*] {c.name}: deploy.expose is ignored without deploy.compose")
        if c.compose:
            for k in ("command", "port", "context", "dockerfile"):
                if k in deploy:
                    log(f"[*] {c.name}: deploy.{k} is ignored with deploy.compose (set it in the compose file)")
        c.slug = re.sub(r"[^a-z0-9]+", "-", Path(rel_path).name.lower()).strip("-")
        flags = meta.get("flags") or []
        if flags and not c.dynamic_flag:
            c.flag = flags[0] if isinstance(flags[0], str) else flags[0].get("content", "")
        # Any error fails only this challenge, never the whole sync run.
        try:
            if c.compose:
                load_compose(c)
            else:
                c.image = f"{IMAGE_PREFIX}/{c.slug}:{content_tag(c.path, c.context, c.dockerfile, c.flag)}"
            check_contained(c)
        except Exception as e:  # noqa: BLE001
            c.error = f"{c.compose or c.context}: {e if isinstance(e, ComposeError) else repr(e)}"
            log(f"[!] {c.name}: {c.error}")
        dynamic.append(c)

    return sorted(set(static_dirs)), dynamic


def check_contained(c: Challenge) -> None:
    """Build contexts and Dockerfiles must resolve inside the challenge directory: a committed
    symlink (`web -> /`) would otherwise send the sync pod's files (tokens!) to buildkit."""
    root = c.dir.resolve()
    for j in c.builds:
        if j.context_dir.is_symlink():
            # git hashes the link, not its target, so edits behind it would never rebuild.
            raise ComposeError(f"build context {j.context_dir.relative_to(c.dir)} is a symlink")
        for path in (j.context_dir, j.context_dir / j.dockerfile):
            if not path.resolve().is_relative_to(root):
                raise ComposeError(f"{path.relative_to(c.dir)} resolves outside the challenge directory")


def load_compose(c: Challenge) -> None:
    """Fills c.services from the compose file; c.image/c.port become the exposed service's."""
    compose_path = posixpath.normpath(str(c.compose))
    if compose_path == ".." or compose_path.startswith("../") or posixpath.isabs(compose_path) \
            or not (c.dir / compose_path).resolve().is_relative_to(c.dir.resolve()):
        raise ComposeError("deploy.compose must be inside the challenge directory")
    c.services, warnings = parse_compose((c.dir / compose_path).read_text(), compose_path, c.expose)
    for w in warnings:
        log(f"[*] {c.name}: {w}")
    for s in c.services:
        if s.context:
            s.image = f"{IMAGE_PREFIX}/{c.slug}-{s.name}:{content_tag(c.path, s.context, s.dockerfile, c.flag)}"
    by_name = {s.name: s for s in c.services}
    for s in c.services:
        if s.image_of:
            s.image = by_name[s.image_of].image
    exposed = c.services[0]
    c.image, c.port = exposed.image, exposed.port


def content_tag(path: str, context: str, dockerfile: str, flag: str) -> str:
    """Tag derived from the build inputs: identical inputs -> identical tag -> no rebuild."""
    # Path() drops "." segments, so context "." resolves to the challenge dir itself.
    tree = git("rev-parse", f"HEAD:{(Path(path) / context).as_posix()}", cwd=REPO_DIR, capture=True)
    h = hashlib.sha256(f"{tree}\0{dockerfile}\0{flag}".encode()).hexdigest()
    return h[:16]


# --------------------------------------------------------------------------- registry / build

def image_exists(image: str) -> bool:
    repo, tag = image.split("/", 1)[1].rsplit(":", 1)
    r = requests.head(
        f"{REGISTRY_API}/v2/{repo}/manifests/{tag}",
        headers={"Accept": "application/vnd.oci.image.index.v1+json, "
                           "application/vnd.oci.image.manifest.v1+json, "
                           "application/vnd.docker.distribution.manifest.v2+json"},
        timeout=10,
    )
    return r.status_code == 200


def build(job: BuildJob) -> tuple[BuildJob, bool, str]:
    c = job.challenge
    ctx = job.context_dir
    tmp = None
    try:
        # Backwards-compat: if a Dockerfile COPYs flag.txt that isn't committed, inject it.
        df = ctx / job.dockerfile
        if c.flag and not (ctx / "flag.txt").exists() and "flag.txt" in df.read_text(errors="ignore"):
            tmp = Path(tempfile.mkdtemp(prefix=f"ctx-{c.slug}-"))
            shutil.copytree(ctx, tmp, dirs_exist_ok=True, symlinks=True)
            (tmp / "flag.txt").write_text(c.flag + "\n")
            ctx = tmp
        r = subprocess.run(
            ["buildctl", "--addr", BUILDKIT_ADDR, "build",
             "--frontend", "dockerfile.v0",
             "--local", f"context={ctx}",
             "--local", f"dockerfile={ctx}",
             "--opt", f"filename={job.dockerfile}",
             "--output", f"type=image,name={job.image},push=true",
             "--progress", "plain"],
            capture_output=True, text=True,
        )
        return job, r.returncode == 0, r.stdout + r.stderr
    except Exception as e:  # noqa: BLE001 - e.g. a missing Dockerfile fails only this challenge
        return job, False, repr(e)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def build_missing(challenges: list[Challenge]) -> list[Challenge]:
    """Builds missing images in parallel. Returns challenges whose images are all available."""
    valid = [c for c in challenges if not c.error]
    failed: set[str] = set()
    todo = []
    for c in valid:
        for j in c.builds:
            if c.path in failed:
                break
            try:
                present = image_exists(j.image)
            except Exception as e:  # noqa: BLE001 - a registry hiccup fails only this challenge
                failed.add(c.path)
                log(f"[!] {c.name}: checking {j.image} failed: {e!r}")
                continue
            if present:
                log(f"[=] {c.name}: {j.image} up to date")
            else:
                todo.append(j)

    if todo:
        log(f"[*] Building {len(todo)} image(s), {BUILD_CONCURRENCY} at a time...")
        with ThreadPoolExecutor(BUILD_CONCURRENCY) as pool:
            for j, ok, output in pool.map(build, todo):
                if ok:
                    log(f"[+] Built {j.image}")
                else:
                    failed.add(j.challenge.path)  # its other builds still finish; harmless
                    tail = "\n".join(output.splitlines()[-40:])
                    log(f"[!] Build FAILED for {j.challenge.name} ({j.image}):\n{tail}\n---")
    return [c for c in valid if c.path not in failed]


# --------------------------------------------------------------------------- CTFd

def register(api: CtfdApi, c: Challenge, existing: dict | None) -> None:
    meta = c.meta
    additional = {"image": c.image, "port": str(c.port), "protocol": c.protocol,
                  "host": env("CHALLENGE_HOST")}
    if c.services:
        additional["services"] = json.dumps([s.to_scenario() for s in c.services])
    elif c.command:
        additional["command"] = json.dumps(c.command)
    if c.dynamic_flag:
        additional["dynamic_flag"] = "true"
        additional["flag_prefix"] = c.flag_prefix or c.slug.replace("-", "_")
        additional["flag_env"] = c.flag_env or "FLAG"
    value = int(meta.get("value", 100))
    payload = {
        "name": c.name,
        "category": meta.get("category", "Misc"),
        "description": meta.get("description", ""),
        "attribution": meta.get("attribution", meta.get("author", "")),
        "value": value, "initial": value, "minimum": value, "decay": 100, "function": "linear",
        "state": meta.get("state", "visible"),
        "type": "dynamic_iac",
        "scenario": "localhost:5000/scenarios/k8s-monopod:latest",
        "timeout": int(c.timeout),
        "destroy_on_flag": bool(c.destroy_on_flag),
        "shared": bool(c.shared),
        "mana_cost": int(c.mana_cost),
        "additional": json.dumps(additional),
    }

    if existing and existing.get("type") != "dynamic_iac":
        log(f"[*] Converting '{c.name}' (id={existing['id']}) from {existing.get('type')} to dynamic_iac")
        api.delete(f"/challenges/{existing['id']}")
        existing = None

    if existing:
        try:
            api.patch(f"/challenges/{existing['id']}", json=payload)
            log(f"[+] Updated '{c.name}' (id={existing['id']}) -> {c.image}")
            return
        except RuntimeError as e:
            log(f"[*] Update failed ({e}); re-creating '{c.name}'")
            api.delete(f"/challenges/{existing['id']}")

    cid = api.post("/challenges", json=payload)["id"]
    log(f"[+] Created '{c.name}' (id={cid}) -> {c.image}")

    if not c.dynamic_flag:
        for fl in meta.get("flags") or []:
            fl = {"content": fl} if isinstance(fl, str) else fl
            api.post("/flags", json={"challenge_id": cid, "type": fl.get("type", "static"),
                                     "content": fl.get("content", ""), "data": fl.get("data", "")})
    for tg in meta.get("tags") or []:
        api.post("/tags", json={"challenge_id": cid,
                                "value": tg.get("value") if isinstance(tg, dict) else str(tg)})
    for ht in meta.get("hints") or meta.get("hint") or []:
        ht = {"content": ht} if isinstance(ht, str) else ht
        body = {"challenge_id": cid, "content": ht.get("content", ""), "cost": int(ht.get("cost", 0))}
        if ht.get("title"):
            body["title"] = ht["title"]
        api.post("/hints", json=body)
    for fpath in meta.get("files") or []:
        f = c.dir / fpath
        if f.exists():
            with f.open("rb") as fp:
                api._req("POST", "/files", files={"file": (f.name, fp)},
                         data={"challenge_id": cid, "type": "challenge"})


def import_static(api: CtfdApi, static_dirs: list[str], force: bool) -> list[str]:
    """ctfcli install/sync for static challenges whose directory changed. Returns failed dirs."""
    # ctfcli initializes this directory in each worker; create it before parallel sync.
    (REPO_DIR / "pages").mkdir(exist_ok=True)
    ctf_dir = REPO_DIR / ".ctf"
    ctf_dir.mkdir(exist_ok=True)
    (ctf_dir / "config").write_text(
        f"[config]\nurl = {api.url}\naccess_token = {api.token}\n\n[challenges]\n"
    )

    state = {} if force or not STATIC_STATE.exists() else json.loads(STATIC_STATE.read_text())
    trees = {d: git("rev-parse", f"HEAD:{d}", cwd=REPO_DIR, capture=True) for d in static_dirs}
    changed = [d for d, t in trees.items() if state.get(d) != t]
    log(f"[*] Static challenges: {len(trees)} total, {len(changed)} changed")
    if not changed:
        return []

    existing = {c["name"] for c in api.get("/challenges?view=admin")}

    def apply(d: str) -> tuple[str, bool, str]:
        name = (yaml.safe_load((REPO_DIR / d / "challenge.yml").read_text()) or {}).get("name")
        action = "sync" if name in existing else "install"
        r = subprocess.run(["ctf", "challenge", action, d], cwd=REPO_DIR, capture_output=True, text=True)
        return d, r.returncode == 0, f"{action}: {(r.stdout + r.stderr).strip()[-1500:]}"

    failed = []
    with ThreadPoolExecutor(STATIC_CONCURRENCY) as pool:
        for d, ok, out in pool.map(apply, changed):
            if ok:
                state[d] = trees[d]
                log(f"[+] {d} ({out.split(':', 1)[0]})")
            else:
                failed.append(d)
                log(f"[!] {d} failed -> {out}")

    # Only successful dirs are recorded, so failures are retried next run.
    STATIC_STATE.write_text(json.dumps({d: t for d, t in state.items() if d in trees}, indent=1))
    return failed


def hide_inactive(api: CtfdApi, active_names: set[str]) -> list[str]:
    """Hide any CTFd challenge not present in active.yaml (preserves solves if re-enabled)."""
    failed: list[str] = []
    for ch in api.get("/challenges?view=admin") or []:
        name = ch.get("name", "")
        if name not in active_names and ch.get("state") != "hidden":
            try:
                api.patch(f"/challenges/{ch['id']}", json={"state": "hidden"})
                log(f"[-] Hid inactive challenge '{name}' (id={ch['id']})")
            except RuntimeError as e:
                log(f"[!] Hiding '{name}' (id={ch['id']}) failed: {e}")
                failed.append(name)
    return failed


# --------------------------------------------------------------------------- main

def main() -> None:
    ctfd_url = env("CTFD_URL").rstrip("/")
    repo_url = env("CHALLENGES_REPO_URL")
    branch = env("CHALLENGES_BRANCH", "")  # empty = the repo's default branch
    force = env("FORCE_SYNC", "false").lower() in ("1", "true", "yes")

    token = env("CTFD_TOKEN", "")
    if not token:
        log("[!] CTFD_TOKEN not set (Secret ctfd-admin-token missing?); bootstrap hasn't run yet.")
        sys.exit(1)
    if not env("GITLAB_TOKEN", ""):
        log("[!] GITLAB_TOKEN not set; nothing to sync.")
        return

    head = remote_head(repo_url, branch)
    last = STATE_FILE.read_text().strip() if STATE_FILE.exists() else ""
    if head == last and not force:
        log(f"[=] {branch or 'HEAD'}@{head[:10]} already synced, nothing to do.")
        return

    wait_for_ctfd(ctfd_url)
    api = CtfdApi(ctfd_url, token)
    if not api.token_valid():
        sys.exit("[!] CTFd rejected the admin token; re-run the bootstrap (ArgoCD sync).")

    commit = update_checkout(repo_url, branch)
    log(f"[*] Syncing {branch or 'HEAD'}@{commit[:10]} (previous: {last[:10] or 'none'})")

    static_dirs, dynamic = load_active_challenges()
    log(f"[*] Active manifest: {len(static_dirs)} static, {len(dynamic)} containerized")

    failed = import_static(api, static_dirs, force)

    ready = build_missing(dynamic)

    existing = {c["name"]: c for c in api.get("/challenges?view=admin")}
    failed += [c.name for c in dynamic if c not in ready]
    for c in ready:
        try:
            register(api, c, existing.get(c.name))
        except Exception as e:  # noqa: BLE001 - one challenge never stops the others
            log(f"[!] Registering '{c.name}' failed: {e}")
            failed.append(c.name)

    active_names = {c.name for c in dynamic}
    for d in static_dirs:
        name = (yaml.safe_load((REPO_DIR / d / "challenge.yml").read_text()) or {}).get("name")
        if name:
            active_names.add(name)
    failed += hide_inactive(api, active_names)

    if failed:
        sys.exit(f"[!] {len(failed)} challenge(s) failed: {', '.join(failed)}. Will retry next run.")
    STATE_FILE.write_text(commit + "\n")
    log(f"[+] Sync of {commit[:10]} complete.")


if __name__ == "__main__":
    main()
