#!/usr/bin/env python3
"""Publish a box to a self-hosted static Vagrant registry.

The box is uploaded with rsync over ssh (the ssh agent must hold a key for a user with write
access), then the <org>/<box>/metadata.json catalog is updated and registry-index is run on the
registry host. Layout: <org>/<box>/versions/<version>/providers/<provider>/<arch>/vagrant.box
"""

# pylint: disable=invalid-name,missing-function-docstring

import sys
import os
import re
import json
import shlex
import shutil
import hashlib
import argparse
import datetime
import pathlib
import subprocess
import questionary
import packaging.version

KNOWN_PROVIDERS = ["virtualbox", "libvirt"]


def normalize_routeros_version(version_str):
    """
    Normalize RouterOS version to ensure proper semantic versioning and return a Version object.

    RouterOS versions can be in formats like:
    - "7.12" -> "7.12.0"
    - "6.49.1" -> "6.49.1"
    - "7.12.1" -> "7.12.1"

    This ensures consistent version comparison.
    """
    parts = version_str.split(".")
    # Ensure we have at least major.minor.patch format
    while len(parts) < 3:
        parts.append("0")

    return packaging.version.Version(".".join(parts))


def version_key(version):
    """Sort key for catalog versions, same as registry-index on the registry host."""
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in re.split(r"[.\-+]", version)]


def ask_for_confirmation(prompt, batch_mode, default):
    if batch_mode:
        print(prompt)
        print(
            "Batch mode is on. Autoselecting default option ({})".format({True: "yes", False: "no"}[default])
        )
        confirmed = default
    else:
        confirmed = questionary.confirm(prompt, default=True).ask()
        if confirmed is None:  # Handle Ctrl+C
            confirmed = False
    if not confirmed:
        sys.exit(1)


def inc_version_release(new_base_version, current_version, separator):
    current_base_version, current_subversion = current_version.rsplit(separator, maxsplit=1)
    if current_base_version == new_base_version:
        new_version = current_base_version + separator + str(int(current_subversion) + 1)
    elif normalize_routeros_version(new_base_version) > normalize_routeros_version(current_base_version):
        new_version = new_base_version + separator + "0"
    else:
        sys.exit(
            f"Version to be released ({new_base_version}) is lower than currently "
            f"released ({current_base_version})"
        )
    return new_version


def detect_box_info(box_file):
    """Detect box name, provider, and base version from filename.

    Supports patterns: box-name_provider_version or box-name_version
    Returns (name, provider, version) with None for undetected values.
    """
    parts = pathlib.Path(box_file).stem.split("_")

    detected_version = None
    detected_provider = None

    if parts and all(c.isdigit() or c in ".-" for c in parts[-1]):
        detected_version = parts.pop()

    if parts and parts[-1] in KNOWN_PROVIDERS:
        detected_provider = parts.pop()

    detected_name = "_".join(parts) if parts else None

    return detected_name, detected_provider, detected_version


def select_box_file(batch_mode):
    box_files = sorted(pathlib.Path().rglob("*.box"))
    if len(box_files) == 0:
        sys.exit("Can't find any *.box files in current directory and subdirectories")
    if len(box_files) == 1:
        return str(box_files[0])
    if batch_mode:
        sys.exit("More than one box file has been found. Will not display selection " "dialog in batch mode")
    selected = questionary.select("Select a box file to publish", choices=[str(i) for i in box_files]).ask()
    if selected is None:
        sys.exit(1)
    return str(selected)


def check_prerequisites():
    if shutil.which("rsync") is None:
        sys.exit("rsync is not installed")
    if subprocess.call(["ssh-add", "-l"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) != 0:
        sys.exit("ssh agent is not running or has no keys. Start it and load a key with 'ssh-add'")


def get_box_description(batch_mode, is_new_box):
    box_description = ""
    if os.path.isfile("box_description.md"):
        print("Reading box description from 'box_description.md'")
        with open("box_description.md", "r") as desc_f:
            box_description = desc_f.read().strip("\n")

    # For a newly created box there has to be a description
    if is_new_box:
        if not box_description:
            if batch_mode:
                sys.exit(
                    "'box_description.md' is missing. Will not create a new box "
                    "without a description in batch mode"
                )
            box_description = questionary.text(
                "Please enter box description", default=box_description, multiline=True
            ).ask()
            if box_description is None:
                sys.exit(1)
    return box_description


def ssh(options, command, **kwargs):
    return subprocess.run(["ssh", options.ssh_target, command], check=True, **kwargs)


def read_catalog(options, catalog_path):
    """Returns the box catalog or None if the box doesn't exist yet."""
    path = shlex.quote(catalog_path)
    result = ssh(options, f"if [ -f {path} ]; then cat {path}; fi", stdout=subprocess.PIPE, text=True)
    if not result.stdout.strip():
        return None
    return json.loads(result.stdout)


def get_current_version(catalog, provider):
    """The newest active version that has the provider."""
    versions = [
        v["version"]
        for v in (catalog or {}).get("versions", [])
        if v.get("status", "active") == "active" and any(p["name"] == provider for p in v.get("providers", []))
    ]
    return max(versions, key=version_key) if versions else ""


def get_version_description(box_file, batch_mode):
    description_md = pathlib.Path(box_file).with_suffix(".md")
    if description_md.exists():
        print(f"Reading version description from '{str(description_md)}'")
        with open(str(description_md), "r") as desc_f:
            version_description = desc_f.read().strip("\n")
    else:
        version_description = datetime.datetime.now().strftime("**%d.%m.%Y update**")

    if not batch_mode:
        version_description = questionary.text(
            "Please enter a version description", default=version_description, multiline=True
        ).ask()
        if version_description is None:
            sys.exit(1)

    return version_description


def sha256sum(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def update_catalog(catalog, tag, box_description, version, version_description, provider_entry):
    """Returns a new catalog with the provider entry added to the version (replacing any existing
    entry for the same provider and architecture)."""
    catalog = json.loads(json.dumps(catalog or {"name": tag, "description": "", "versions": []}))
    if box_description:
        catalog["description"] = box_description

    versions = catalog.setdefault("versions", [])
    entry = next((v for v in versions if v["version"] == version), None)
    if entry is None:
        entry = {"version": version, "status": "active", "description": version_description, "providers": []}
        versions.append(entry)
    else:
        entry["status"] = "active"
        entry["description"] = version_description

    providers = [
        p for p in entry.get("providers", [])
        if (p["name"], p.get("architecture", "unknown")) != (provider_entry["name"], provider_entry["architecture"])
    ]
    providers.append(dict(provider_entry))
    # One default per provider name: the only architecture, otherwise amd64 (same as hcp-import)
    for p in providers:
        archs = [x.get("architecture", "unknown") for x in providers if x["name"] == p["name"]]
        p["default_architecture"] = len(archs) == 1 or p.get("architecture") == "amd64"
    entry["providers"] = sorted(providers, key=lambda p: (p["name"], p.get("architecture", "unknown")))

    catalog["versions"] = sorted(versions, key=lambda v: version_key(v["version"]), reverse=True)
    return catalog


def publish_box(options, box_file, catalog_path, box_path, catalog):  # pylint: disable=too-many-arguments
    rsync_cmd = [
        "rsync", "-av", "--progress", "--mkpath", "--chmod=D2775,F664",
        box_file, f"{options.ssh_target}:{box_path}",
    ]
    path = shlex.quote(catalog_path)
    tmp_path = shlex.quote(catalog_path + ".tmp")
    write_cmd = f"umask 002 && cat > {tmp_path} && mv {tmp_path} {path}"
    index_cmd = "registry-index"
    catalog_json = json.dumps(catalog, indent=2) + "\n"

    if options.dry_run:
        print("Dry-run mode is on. Skipping upload. Commands to be called:")
        print("  " + shlex.join(rsync_cmd))
        print("  " + shlex.join(["ssh", options.ssh_target, write_cmd]))
        print("  " + shlex.join(["ssh", options.ssh_target, index_cmd]))
        print("New catalog:")
        print(catalog_json)
        return

    subprocess.run(rsync_cmd, check=True)
    ssh(options, write_cmd, input=catalog_json, text=True)
    ssh(options, index_cmd)


def parse_arguments():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "box_ver",
        nargs="?",
        default="",
        help="Box base version (optional, yyyymmdd will be used by default, where yyyy "
        "is current year, mm is current month, dd is current day)",
    )
    parser.add_argument("-f", "--box-file", default="", help="Path to a box file to publish")
    parser.add_argument(
        "-u",
        "--org",
        default="cheretbe",
        help="Registry organization (default: cheretbe)",
    )
    parser.add_argument(
        "-n",
        "--box-name",
        default="",
        help="Box name. Will try autodetection from box file name if not set",
    )
    parser.add_argument(
        "-s",
        "--version-separator",
        default=".",
        help="Separator. A character, that separates box base version from a box " "release (default: '.')",
    )
    parser.add_argument(
        "-b",
        "--batch",
        action="store_true",
        default=False,
        help="Batch mode (disables all interactive prompts)",
    )
    parser.add_argument(
        "-p",
        "--provider",
        choices=KNOWN_PROVIDERS,
        default=None,
        help="Box provider (virtualbox or libvirt). Will try autodetection from box file name if not set.",
    )
    parser.add_argument("--arch", default="amd64", help="Box architecture (default: amd64)")
    parser.add_argument(
        "--ssh-target",
        default=os.environ.get("VAGRANT_REGISTRY_SSH_TARGET", ""),
        help="Registry host as [user@]host (env: VAGRANT_REGISTRY_SSH_TARGET)",
    )
    parser.add_argument(
        "--registry-dir",
        default=os.environ.get("VAGRANT_REGISTRY_DIR", ""),
        help="Registry data directory on the host (env: VAGRANT_REGISTRY_DIR)",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("VAGRANT_REGISTRY_URL", ""),
        help="Public registry base URL used in catalogs (env: VAGRANT_REGISTRY_URL)",
    )
    parser.add_argument(
        "-d",
        "--dry-run",
        action="store_true",
        default=False,
        help="Dry run mode (reads the current catalog, but doesn't upload or change anything)",
    )
    options = parser.parse_args()
    for option, env in (
        ("ssh_target", "VAGRANT_REGISTRY_SSH_TARGET"),
        ("registry_dir", "VAGRANT_REGISTRY_DIR"),
        ("base_url", "VAGRANT_REGISTRY_URL"),
    ):
        if not getattr(options, option):
            parser.error(f"--{option.replace('_', '-')} option or {env} environment variable is required")
    options.registry_dir = options.registry_dir.rstrip("/")
    options.base_url = options.base_url.rstrip("/")
    return options


def main():  # pylint: disable=too-many-locals
    # Keeps our messages in order with rsync/ssh output when stdout is piped
    sys.stdout.reconfigure(line_buffering=True)
    options = parse_arguments()
    check_prerequisites()

    if options.box_file == "":
        options.box_file = select_box_file(batch_mode=options.batch)
    print(f"Box file name: {options.box_file}")
    if not pathlib.Path(options.box_file).is_file():
        sys.exit(f"File doesn't exist: {options.box_file}")

    detected_name, detected_provider, detected_version = detect_box_info(options.box_file)

    box_name = options.box_name or detected_name
    box_version = options.box_ver or detected_version
    box_provider = options.provider or detected_provider

    if not box_name:
        if options.batch:
            sys.exit("Could not detect box name from file name in batch mode. Use --box-name option.")
        box_name = questionary.text("Box name:").ask()
        if box_name is None:
            sys.exit(1)

    if not box_version:
        box_version = datetime.datetime.now().strftime("%Y%m%d")
        if options.batch:
            print(f"Box version not specified or detected, using {box_version}")
        else:
            box_version = questionary.text("Box version:", default=box_version).ask()
            if box_version is None:
                sys.exit(1)

    if not box_provider:
        if options.batch:
            sys.exit("Could not detect provider from box file name in batch mode. Use --provider option.")
        box_provider = questionary.select(
            "Select box provider", choices=KNOWN_PROVIDERS, default=KNOWN_PROVIDERS[0]
        ).ask()
        if box_provider is None:
            sys.exit(1)

    tag = f"{options.org}/{box_name}"
    print(f"Publishing '{tag}' {box_version}")

    catalog_path = f"{options.registry_dir}/{tag}/metadata.json"
    print(f"Reading current catalog from {options.ssh_target}:{catalog_path}")
    catalog = read_catalog(options, catalog_path)
    is_new_box = catalog is None
    current_version = get_current_version(catalog, box_provider)
    if current_version:
        print(f"Currently released version of '{tag}' ({box_provider}): {current_version}")
        new_version = inc_version_release(
            new_base_version=box_version,
            current_version=current_version,
            separator=options.version_separator,
        )
    else:
        print(f"There is no currently released version of '{tag}' ({box_provider})")
        new_version = box_version + options.version_separator + "0"

    box_description = get_box_description(batch_mode=options.batch, is_new_box=is_new_box)

    version_description = get_version_description(options.box_file, options.batch)

    current_version_info = ""
    if current_version:
        current_version_info = f", replacing currently released version {current_version}"
    elif is_new_box:
        current_version_info = f", creating a new box\nNew box description: {box_description}"
    print(
        f"This will release '{options.box_file}' as {options.base_url}/{tag} "
        f"version {new_version} ({box_provider}/{options.arch})"
        + current_version_info
        + f"\nVersion description: {version_description}"
    )
    ask_for_confirmation(prompt="Do you want to continue?", batch_mode=options.batch, default=True)

    rel_box_path = f"{tag}/versions/{new_version}/providers/{box_provider}/{options.arch}/vagrant.box"
    print("Calculating SHA256 checksum")
    provider_entry = {
        "name": box_provider,
        "architecture": options.arch,
        "url": f"{options.base_url}/{rel_box_path}",
        "checksum_type": "sha256",
        "checksum": sha256sum(options.box_file),
    }
    new_catalog = update_catalog(
        catalog, tag, box_description, new_version, version_description, provider_entry
    )

    publish_box(
        options,
        box_file=options.box_file,
        catalog_path=catalog_path,
        box_path=f"{options.registry_dir}/{rel_box_path}",
        catalog=new_catalog,
    )


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(f"'{shlex.join(e.cmd[:2])} ...' failed with exit code {e.returncode}")
