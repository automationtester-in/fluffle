"""Git environment for commands that run inside a checkout Fluffle does not own."""

from __future__ import annotations

import os


def git_checkout_environment() -> dict[str, str]:
    """The current environment without repository-locating variables inherited from a hook or wrapper.

    Otherwise `git -C <path>` can still act on another checkout through GIT_DIR or GIT_WORK_TREE.
    """
    env = os.environ.copy()
    for name in tuple(env):
        if (
            name.startswith("GIT_DIR")
            or name.startswith("GIT_WORK_TREE")
            or name
            in {
                "GIT_INDEX_FILE",
                "GIT_COMMON_DIR",
                "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_PREFIX",
                "GIT_CEILING_DIRECTORIES",
                "GIT_DISCOVERY_ACROSS_FILESYSTEM",
            }
        ):
            env.pop(name)
    return env
