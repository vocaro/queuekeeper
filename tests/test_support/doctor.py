"""The agent homes used by tests of project and plugin diagnostics."""
import os
from unittest.mock import patch
import uuid

import host_isolation

USES = ()


def without_agent_host(case):
    """Keep doctor from checking the account's agent skill links for the rest of this test."""
    nowhere = str(host_isolation.ROOT / f"no-agent-host-{uuid.uuid4()}")
    case.enterContext(patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": nowhere, "CODEX_HOME": nowhere}))
