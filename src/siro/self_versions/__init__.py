"""SIRO's time machine (evolution stage E0): versioned snapshots of her changeable self.

A version holds her memory database and the files that make up how she behaves (computer
playbooks now, the behaviour genome later). Any version can be restored, and every restore
first saves the current state, so no rollback can lose anything. ``config/constitution.md``
is the owner-only anchor: it is recorded with each version but never written by this module.

Switch: SIRO_SELF_VERSIONS=0 turns off the HTTP routes and the daily automatic snapshot.
"""

from siro.self_versions.store import SelfVersions, VersionInfo

__all__ = ["SelfVersions", "VersionInfo"]
