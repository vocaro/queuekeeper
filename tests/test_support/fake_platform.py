"""A mobile platform of the tests' own, for what the shared mobile code does for any platform without Apple or
Android."""
from queuekeeper_mobile import platforms

USES = ("queuekeeper_mobile",)


class Fake(platforms.Platform):
    """A platform whose physical devices are named FAKE-N and whose simulators sim:N, case and all."""
    name = "fake"
    paired = ("FakePhone",)
    identifier_name = "fake serial"

    def __init__(self):
        self.silenced, self.restored, self.watched = [], [], []

    def physical(self, identifier):
        return isinstance(identifier, str) and identifier.startswith("FAKE-")

    def virtual(self, identifier):
        return isinstance(identifier, str) and identifier.startswith("sim:")

    def named(self, text, root=None):
        return {word for word in text.split() if word.startswith("FAKE-") and word[5:].isdigit()}

    def silence(self, record, key, entry, value, *, owner, revision, said):
        self.silenced.append(key)
        return record.notifications(key, owner=owner, revision=revision,
                                    value={"silence": "requested", "restore": "pending", "confirmed": True})

    def restore(self, key, entry, said):
        self.restored.append(key)
        return {"restore": "done", "restoreDetail": "put back"}

    def watch(self, identifier):
        self.watched.append(identifier)
        return platforms.Unwatched("the fake platform reads no log")

    def listing_here(self):
        return {"FAKE-1": {"way": "cable", "transport": "usb", "kind": "fake", "model": None, "name": None}}
