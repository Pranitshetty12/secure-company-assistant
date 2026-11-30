"""Development tools: they use the demo secrets unless told otherwise."""

import os

os.environ.setdefault("SCA_DEV", "1")
