"""SIRO's hands (evolution stage E1): she operates ordinary Windows apps herself.

She reads an app through its UI Automation structure (``tools/siro-hands``, Rust), not through
screenshots, so a step is fast, stays on this PC and the local model can decide it. Each run is
observe -> decide -> safety check -> act -> verify, and every run is logged for the later
self-evaluation stage. Irreversible actions (delete, send, pay, ...) stop and ask the owner.

Switch: SIRO_HANDS=0 removes the ``computer.use`` tool.
"""
