import os

# Fixture repositories must not inherit a developer's commit signing.
os.environ["GIT_CONFIG_COUNT"] = "1"
os.environ["GIT_CONFIG_KEY_0"] = "commit.gpgSign"
os.environ["GIT_CONFIG_VALUE_0"] = "false"
