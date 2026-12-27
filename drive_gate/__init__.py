# -*- coding: utf-8 -*-
"""drive-gate：把有出处的物理量送到车上，把 LLM 留在只能说话的位置。

导入名 `drive_gate`，命令行 `drive-gate`。车辆档案随包发布（`drive_gate/vehicles/`）。
"""
from __future__ import annotations

__version__ = "0.2.0"

from . import (  # noqa: E402
    advisor,
    auto_profile,
    attribution,
    context,
    onboard,
    prior,
    profile,
    recorder,
    rlog,
    segments,
    shadow,
)

__all__ = ["__version__", "profile", "shadow", "advisor", "context", "onboard", "prior", "attribution",
           "auto_profile", "segments", "rlog", "recorder"]
