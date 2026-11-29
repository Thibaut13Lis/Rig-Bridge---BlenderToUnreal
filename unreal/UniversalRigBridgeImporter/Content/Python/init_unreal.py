"""Universal Rig Bridge importer - editor startup hook.

The PythonScriptPlugin runs ``init_unreal.py`` from every plugin's
``Content/Python`` folder at editor start, which is how
**Tools > Universal Rig Bridge** appears without any manual step.
"""

from __future__ import annotations

import traceback

try:
    import unreal

    import urb_tool

    urb_tool.register_menus()
except Exception:  # noqa: BLE001 - never break editor startup
    try:
        import unreal

        unreal.log_warning(f"[URB] startup hook failed:\n{traceback.format_exc()}")
    except Exception:  # noqa: BLE001
        pass
