"""simctl inventories of the runtime fixture's real image files."""
import json
import shutil
from pathlib import Path
import tempfile

USES = ()


def held(store):
    for image in sorted(store.glob("*.asset/AssetData/Restore/*.dmg")):
        with image.open("rb") as file:
            yield image, json.loads(file.readline())


def inventories(store):
    images = list(held(store))
    runtimes = {"runtimes": [{"name": record["name"], "buildversion": record["build"], "isAvailable": True}
                             for _, record in images]}
    disks = {record["build"]: {
        "build": record["build"], "identifier": record["build"], "kind": "Patchable Cryptex Disk Image",
        "path": str(image.parents[1]), "sizeBytes": image.stat().st_size + bool(record.get("unreadable")),
        "state": "Ready", "version": record["name"].split()[-1], "supportedArchitectures": ["arm64"],
        "platformIdentifier": "com.apple.platform.iphonesimulator",
        "runtimeBundlePath": f"/Library/Developer/CoreSimulator/Volumes/{record['build']}/{record['name']}.simruntime",
        "runtimeIdentifier": "com.apple.CoreSimulator.SimRuntime." + record["name"].replace(" ", "-").replace(".", "-"),
        "lastUsedAt": record.get("lastUsedAt"),
    } for image, record in images}
    return runtimes, disks


def write_inventory(store):
    """Publish both listings after an image changes; readers see a complete old or new snapshot."""
    for name, value in zip(("runtimes.json", "images.json"), inventories(store)):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=store, prefix=f".{name}.",
                                         delete=False) as file:
            path = Path(file.name)
            json.dump(value, file)
        try:
            path.replace(store / name)
        finally:
            path.unlink(missing_ok=True)


def delete_image(store, build):
    images = [image for image, record in held(store) if record["build"] == build]
    if not images:
        raise LookupError(build)
    shutil.rmtree(images[0].parents[2])
    write_inventory(store)
