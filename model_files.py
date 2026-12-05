"""Model file lookup across subfolders, with details read from a workflow.

A file node in the template describes its default file in two properties:
ComfyUI's standard ``models`` entry (name, url, directory), which also drives
ComfyUI's own download offer, and ``bno84.model`` (label, use, license).
That template is the only place these details are written.

Kept free of ComfyUI imports so it can be tested on its own.
"""

import os
from pathlib import Path, PurePosixPath

DETAILS = "bno84.model"
# Comfy on Civitai only: where its workers download a run's model files, in a
# pool subfolder such as RamDisk/ or Default/. A local ComfyUI never places
# files here; its loaders use models/ as usual.
HOST_MODELS = "/mnt/resources"


def filename(name):
    """The file name without its subfolder, for either path separator."""
    return PurePosixPath(name.replace("\\", "/")).name


def host_file(name, root=None):
    """A model file a host placed for this run, given by absolute path, or None.

    Comfy on Civitai downloads the file a node's ``models`` link names and
    replaces the node's value with its path, e.g.
    ``/mnt/resources/Default/urn:air:other:checkpoint:huggingface:…``.
    Only existing files named by an AIR (``urn:air:``) inside the host's
    staging folder count, so a prompt cannot point a loader at any other file
    on disk. '..' is normalised away first, so it cannot lead out of root.
    Symlinks are not followed: only the host can place them there.
    """
    root = HOST_MODELS if root is None else root
    path = Path(name)
    if not root or not path.is_absolute() or not path.name.startswith("urn:air:"):
        return None
    staging = Path(os.path.normpath(root))
    return name if staging in Path(os.path.normpath(path)).parents and path.is_file() else None


def resolve(name, available, host_files=False):
    """Return the installed entry for name, or None.

    With host_files, a host-placed file (see ``host_file``) is used as given.
    Only a run's own lookups enable it, so no server route can probe for files.
    Otherwise an exact match wins. Otherwise the first entry with the same file name in
    another subfolder is used, so a template's default file is found wherever
    it was saved, e.g. ``loras/x.safetensors`` for ``x.safetensors``.
    """
    if (host_files and host_file(name)) or name in available:
        return name
    wanted = filename(name)
    return next((entry for entry in available if filename(entry) == wanted), None)


def workflow_models(workflow):
    """The default model each described file node names, including inside subgraphs.

    The download normally comes from ComfyUI's ``models`` entry. A file a host
    must not fetch keeps it in ``bno84.model``'s ``download`` instead: Comfy on
    Civitai fetches every linked file whose name a node's value matches, and an
    audio encoder it can't fetch fails the whole run, even unused.
    """
    graphs = [workflow, *workflow.get("definitions", {}).get("subgraphs", [])]
    models = []
    for graph in graphs:
        for node in graph["nodes"]:
            properties = node.get("properties") or {}
            details = properties.get(DETAILS)
            if not isinstance(details, dict):
                continue
            model = (properties.get("models") or [details.get("download")])[0]
            if model:
                models.append({
                    "type": node["type"], "folder": model["directory"], "filename": model["name"],
                    "url": model["url"], **{k: v for k, v in details.items() if k != "download"},
                })
    return models


def file_choices(node_type, available, required, models):
    """Installed files plus the default files ComfyUI should accept for this node type.

    ComfyUI's frontend reports any model value that is not an exact dropdown
    entry as a missing required model on load. So a default found only in a
    subfolder is listed under its bare name, since it resolves when used. An
    optional default is listed even when absent: not having it is fine. A
    required default that is truly absent stays unlisted, so ComfyUI warns
    about it on load and can offer the template's download link.
    """
    defaults = [
        model["filename"] for model in models
        if model["type"] == node_type and (not required or resolve(model["filename"], available))
    ]
    return sorted({*available, *defaults})


def missing_message(folder, name, models):
    where = f"ComfyUI/models/{folder}/"
    model = next((m for m in models if m["folder"] == folder and m["filename"] == filename(name)), None)
    if model is None:
        return f"{name} was not found in {where} or its subfolders. Install it there or choose another file."
    license = f" Its license is {model['license']}." if model.get("license") else ""
    return (
        f"{model['label']} is not installed: {model['filename']} was not found in {where} or its subfolders. "
        f"Download it from {model['url']}, save it in {where}, and queue again.{license} {model.get('use', '')}"
    ).strip()
