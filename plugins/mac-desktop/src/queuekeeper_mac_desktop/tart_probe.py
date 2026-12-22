"""What a strict Tart guest's `baseline-probe` answer must be, at qualification and before every attempt.

Only the standard is shared. Each phase runs its own live probe, supplies its own network expectation and words its own
refusal. Fresh-provisioning observations have their own schema in tart_runner.
"""
from . import tart_host as tart


def expected_fields(recipe, *, network):
    """The whole answer the approved recipe allows. network is what the calling phase requires of the guest."""
    contract = recipe["contract"]
    return {"runnerVersion": recipe["runnerVersion"], "runnerProtocol": contract["runnerProtocol"],
            "accountState": recipe["accountState"], "guiGrants": recipe["guiGrants"], "gui": contract["gui"],
            "network": network, "hostShares": False, "personalAccounts": False, "reusableSigningKeys": False,
            "testIdentity": True}


def meets(observed, expected):
    """Whether observed has exactly expected's fields and values. A missing, unknown or retyped one fails."""
    # Compared as JSON, which tells false, 0 and null apart where Python's == does not.
    return tart.plan_id(observed) == tart.plan_id(expected)
