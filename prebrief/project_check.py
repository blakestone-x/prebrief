"""Compare declared workspace groups with the labels Prebrief would actually use."""

import os
import stat
from collections import Counter

from . import store


def check_groups(groups: list[list[str]]) -> dict:
    """Count labels shared across groups and groups split across labels.

    This checks effective identity, not marker validity. No folder or label
    names are included in the report.
    """
    if not isinstance(groups, list) or any(not isinstance(g, list) or not g for g in groups):
        raise ValueError("expected nonempty folder groups")
    if sum(map(len, groups)) < 2:
        raise ValueError("expected at least two folders")

    seen = set()
    memberships = Counter()
    splits = 0
    for group in groups:
        labels = set()
        for folder in group:
            if not isinstance(folder, str) or not folder.strip():
                raise ValueError("expected a nonblank folder path")
            try:
                info = os.stat(folder)
                absolute = os.path.abspath(folder)
                # Normalizing link/.. can silently select another directory.
                if folder != absolute and not os.path.samestat(info, os.stat(absolute)):
                    raise ValueError
            except (OSError, ValueError):
                raise ValueError("could not inspect a folder") from None
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("expected a directory")
            # Same identity test as samefile, but keep the supplied spelling
            # for the resolver: a symlink's basename can change the label.
            identity = (info.st_dev, info.st_ino)
            if identity in seen:
                raise ValueError("repeated folder")
            seen.add(identity)
            labels.add(store.project_from_path(absolute))
        memberships.update(labels)  # Count each label just once per group.
        splits += len(labels) > 1

    return {
        "folders": len(seen),
        "groups": len(groups),
        "labels": len(memberships),
        "collisions": sum(count > 1 for count in memberships.values()),
        "splits": splits,
        "environment_override": bool(os.environ.get("PREBRIEF_PROJECT")),
    }
