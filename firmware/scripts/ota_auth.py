"""PlatformIO post-script for env:atoms3-ota: OTA password and host from include/config.h.

The password stays in the git-ignored config.h instead of platformio.ini. It runs as a post
script because the espressif32 platform sets the espota flags itself; this then adds --auth and
drops --debug, which would print the password in the upload log.
"""

import re
from pathlib import Path

Import("env")  # type: ignore[name-defined]  # noqa: F821  (provided by PlatformIO)

config = Path(env.subst("$PROJECT_INCLUDE_DIR")) / "config.h"  # type: ignore[name-defined]  # noqa: F821
text = config.read_text() if config.exists() else ""


def define(name):
    found = re.search(rf'^\s*#define\s+{name}\s+"([^"]*)"', text, re.M)
    return found.group(1) if found else None


password = define("OTA_PASSWORD")
if not password:
    raise SystemExit("OTA_PASSWORD is missing from include/config.h (see config.example.h).")
flags = [f for f in env.get("UPLOADERFLAGS", []) if f != "--debug"]  # type: ignore[name-defined]  # noqa: F821
env.Replace(UPLOADERFLAGS=flags + ["--auth=" + password])  # type: ignore[name-defined]  # noqa: F821

host = define("OTA_HOSTNAME")
# Only replace the default from platformio.ini, not an address given with --upload-port.
if host and env.subst("$UPLOAD_PORT") == "espresso-scale.local":  # type: ignore[name-defined]  # noqa: F821
    env.Replace(UPLOAD_PORT=host + ".local")  # type: ignore[name-defined]  # noqa: F821
