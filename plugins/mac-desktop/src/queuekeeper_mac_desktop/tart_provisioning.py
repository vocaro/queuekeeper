"""Private host evidence for a freshly restored and supervised CLI baseline."""
import hashlib

from queuekeeper import offload_host as host
from . import tart_host as tart, tart_bootstrap, tart_runner, tart_desktop_service, tart_first_boot


def policy(recipe):
    # The operator names the candidate after restore. The separate, opt-in
    # observation policy is approved at staging and execution, not restore.
    # All material and restore approvals stay pinned to the original recipe.
    restored_recipe = {key: value for key, value in recipe.items() if key not in ("template", "previousService")}
    restored_recipe["contract"] = {key: value for key, value in recipe["contract"].items()
                                   if key != "systemKeychain"}
    return tart.plan_id(restored_recipe)


def materials_valid(materials):
    return (tart_bootstrap.valid_public(materials)
            and set(tart_bootstrap.FILES.values()) | {tart_bootstrap.DAEMON_NAME} <= set(materials)
            and (not set(materials) & set(tart_bootstrap.DESKTOP_FILES.values())
                 or set(tart_bootstrap.DESKTOP_FILES.values()) <= set(materials)))


def restored(plan, identity):
    return {"parentId": plan["parentId"], "policyId": plan["provisioningPolicy"],
            "installationId": tart.plan_id(plan["installation"]),
            "events": [{"phase": "restored", "before": None, "after": identity}]}


def advance(origin, phase, before, after, **evidence):
    history = origin["freshProvisioning"]
    return dict(origin, freshProvisioning=dict(history, events=[
        *history["events"], {"phase": phase, "before": before, "after": after, **evidence}]))


def replaced_service(origin, before, after, materials, recipe):
    """The record of a candidate whose protected service was replaced by `recipe`'s, which it is bound to from here on."""
    updated = advance(origin, "service-replaced", before, after, materials=materials,
                      previousPolicyId=origin["freshProvisioning"]["policyId"])
    updated["freshProvisioning"]["policyId"] = policy(recipe)
    return dict(updated, bootstrapArtifacts=materials)


def verify(origin, parent, recipe, installation, identity, *, staged=False):
    """The receiving host validates its private record against the actual stopped generation."""
    try:
        image = origin["image"]
        history = origin["freshProvisioning"]
        if (image["sha256"] != recipe["ipsw"]["sha256"] or image["path"] != recipe["ipsw"]["path"]
                or image["build"] != recipe["osBuild"]
                or image["os"].removesuffix(".0") != recipe["contract"]["os"][6:].removesuffix(".0")
                or set(history) != {"parentId", "policyId", "installationId", "events"}
                or history["parentId"] != parent or history["policyId"] != policy(recipe)
                or history["installationId"] != tart.plan_id(installation)):
            raise ValueError()
        previous = None
        materials = None
        ready = False
        for index, event in enumerate(history["events"]):
            phase = event["phase"]
            keys = {"phase", "before", "after"}
            if event["before"] != previous or not host.provisioning_id(event["after"]):
                raise ValueError()
            if index == 0:
                if phase != "restored" or set(event) != keys:
                    raise ValueError()
            elif phase == "attended":
                expected = keys | {"materials"}
                if recipe.get("firstBoot") in ("provisioned", "provisioned-desktop"):
                    expected |= {"firstBoot"}
                    first_boot = event.get("firstBoot")
                    if (index != 1 or not isinstance(first_boot, dict) or set(first_boot) != {"version", "sourceSha256"}
                            or first_boot["version"] not in (tart_first_boot.HISTORICAL_VERSION, tart_first_boot.MANUAL_ROTATION_VERSION,
                                                              tart_first_boot.FIRST_BOOT_VERSION)
                            or not host.provisioning_id(first_boot["sourceSha256"])
                            or tart_bootstrap.CLI_INSTALLER not in event["materials"]):
                        raise ValueError()
                    desktop = recipe.get("firstBoot") == "provisioned-desktop"
                    if (desktop != (tart_bootstrap.DESKTOP_FIRST_BOOT in event["materials"])
                            or desktop and first_boot["version"] == tart_first_boot.HISTORICAL_VERSION):
                        raise ValueError()
                    automatic = first_boot["version"] == tart_first_boot.FIRST_BOOT_VERSION
                    rotation = first_boot["version"] != tart_first_boot.HISTORICAL_VERSION
                    if automatic != (tart_bootstrap.AUTO_LOGIN_MARKER in event["materials"]):
                        raise ValueError()
                    if rotation != (tart_bootstrap.ROTATION_SOURCE in event["materials"]):
                        raise ValueError()
                    expected_policy = (tart_bootstrap.AUTO_LOGIN_POLICY if automatic else
                                       tart_bootstrap.ROTATION_POLICY if rotation else None)
                    if origin.get("setupCredentialPolicy") != expected_policy:
                        raise ValueError()
                    if rotation:
                        binding = tart_bootstrap.rotation_generation(event["before"])
                        if event["materials"].get(tart_bootstrap.ROTATION_GENERATION) != {
                                "sha256": hashlib.sha256(binding).hexdigest(), "size": len(binding)}:
                            raise ValueError()
                elif {tart_bootstrap.DESKTOP_FIRST_BOOT, tart_bootstrap.AUTO_LOGIN_MARKER} & set(event["materials"]):
                    raise ValueError()
                if set(event) != expected or not materials_valid(event["materials"]):
                    raise ValueError()
                materials = event["materials"]
                ready = False
            elif phase == "service-replaced":
                # Only the service and its installer may differ from what the first boot delivered.
                service = set(tart_bootstrap.DESKTOP_FILES.values())
                if (set(event) != keys | {"materials", "previousPolicyId"} or not materials
                        or not host.provisioning_id(event["previousPolicyId"])
                        or "desktopService" not in recipe or not materials_valid(event["materials"])
                        or not service <= set(materials) or set(event["materials"]) != set(materials)
                        or any(event["materials"][name] != materials[name] for name in set(materials) - service)):
                    raise ValueError()
                materials = event["materials"]
                ready = False
            # stage-interrupted is a stage that never reported, recorded by its recovery. It approves nothing.
            elif phase in ("stage-check", "stage-interrupted", "staged"):
                if not materials:
                    raise ValueError()
                if phase == "staged":
                    import json
                    if set(event) != keys | {"observations"}:
                        raise ValueError()
                    scope = "fileKeychains" in event["observations"]
                    # A stage from before a service was replaced names the runner of its time, and approves nothing now.
                    version = event["observations"]["runnerVersion"]
                    if version not in tart_runner.PACKAGED_RUNNER_VERSIONS:
                        raise ValueError()
                    tart_runner.fresh_probe(json.dumps(dict(event["observations"], mode=host.FRESH_MODE)),
                                            desktop="desktop" in recipe, version=version,
                                            system_keychain=scope)
                    ready = (version == recipe["runnerVersion"]
                             and scope == bool(recipe["contract"].get("systemKeychain")))
                else:
                    if set(event) != keys:
                        raise ValueError()
                    ready = False
            else:
                raise ValueError()
            previous = event["after"]
        if previous != identity or (staged and not ready):
            raise ValueError()
        if materials != origin.get("bootstrapArtifacts"):
            raise ValueError()
        if materials is not None:
            tart_desktop_service.verify_materials(recipe, materials)
        return tart.plan_id({"image": image, "history": history, "generation": identity}), materials
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("fresh-provisioning history is missing, changed or incomplete; restore and prepare a new approved candidate") from None
