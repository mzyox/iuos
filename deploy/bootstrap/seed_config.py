"""Load native bootstrap settings and resolve the configured service credentials."""

from os import environ
import subprocess
import tomllib

from iuos.app.config import connection_source, read_connection_credentials


def rebuild_resource_hierarchy(project=None):
    """Refresh the native resource index used by frePPLe's manufacturing order form."""
    project = project or environ.get("IUOS_NATIVE_COMPOSE_PROJECT") or "iuos-native"
    containers = subprocess.check_output(
        ["docker", "ps", "--filter", f"label=com.docker.compose.project={project}", "--format",
         '{{.ID}} {{.Label "com.docker.compose.service"}}'], text=True, timeout=30).splitlines()
    matches = [row.partition(" ")[0] for row in containers if row.partition(" ")[2] in ("frepple", "aps")]
    if len(matches) != 1:
        raise ValueError(f"Expected one running frePPLe container in Compose project {project}")
    command = "from freppledb.input.models import Resource; Resource.rebuildHierarchy(database='default')"
    subprocess.run(["docker", "exec", matches[0], "frepplectl", "shell", "-c", command], check=True, timeout=60)


def load_seed_config(path):
    with path.open("rb") as stream:
        config = tomllib.load(stream)
    credentials, explicit = connection_source(path.resolve(), config["runtime"])
    fallbacks = read_connection_credentials(config, credentials, required=explicit)
    profile = {}
    for name in ("erpnext", "frepple", "fuxa", "openplc"):
        if name not in config:
            continue
        section = config[name]
        values = {"base_url": section["base_url"]}
        for key in ("api_key", "api_secret", "username", "password"):
            if env_name := section.get(f"{key}_env"):
                values[key] = environ.get(env_name) or fallbacks.get(env_name, "")
        profile[name] = values
    return config, profile
