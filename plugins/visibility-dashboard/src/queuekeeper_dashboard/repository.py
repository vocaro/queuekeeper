"""Moved to queuekeeper_sections.repository, which every dashboard draws from. This name works until 2027-03-26."""
from queuekeeper import forwarding

forwarding.forward(__name__, "queuekeeper_sections.repository", moved="2026-12-26", until="2027-03-26")
