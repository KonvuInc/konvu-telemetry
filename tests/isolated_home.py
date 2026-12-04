"""Point every test at a throwaway telemetry home, so no test can rewrite the real ~/.konvu/telemetry ledger."""

import atexit
import os
import shutil
import tempfile

_HOME = tempfile.mkdtemp(prefix="konvu-telemetry-tests-")
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)
os.environ["KONVU_LIVE_USAGE_HOME"] = _HOME
