"""Offline test environment with disposable synthetic adapter configuration."""
import atexit
import tempfile
from pathlib import Path

_synthetic_config = tempfile.TemporaryDirectory(prefix="open-agent-memory-fixture-")
atexit.register(_synthetic_config.cleanup)
_synthetic_path = Path(_synthetic_config.name)
(_synthetic_path / "client_secret.json").write_text("{}", encoding="utf-8")

import okf_memory.drive_adapter as _adapter
import okf_memory.live_trial as _trial
import okf_memory.phase3_live_trial as _phase3
_old_defaults = _adapter.BoundedGWSDriveAdapter.__init__.__defaults__
_adapter.BoundedGWSDriveAdapter.__init__.__defaults__ = (str(_synthetic_path),) + _old_defaults[1:]
_trial.ISOLATED_CONFIG_DIR = str(_synthetic_path)
_trial.ISOLATED_CONFIG_DIR_DESKTOP = str(_synthetic_path)
_trial.ISOLATED_CONFIG_DIR_VERIFICATION = str(_synthetic_path)
_phase3.ISOLATED_CONFIG_DIR = str(_synthetic_path)

_trial.ALLOWED_ISOLATED_CONFIG_DIRS = {str(_synthetic_path.resolve())}
_context_defaults = _trial.FictionalLiveTrialContext.__init__.__defaults__
_trial.FictionalLiveTrialContext.__init__.__defaults__ = (
    _context_defaults[0], str(_synthetic_path), *_context_defaults[2:]
)
