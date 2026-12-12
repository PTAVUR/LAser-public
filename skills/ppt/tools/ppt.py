"""PPT tools exposed through the hidden built-in ``ppt`` skill.

The implementation stays in ``app.tools.pptx`` because it needs the rest of
the app (sandbox, output layout, reference analysis, renderer).  This module
only re-exports the tool list so the skill loader can register it like any
other skill.
"""
from app.tools.pptx import TOOLS

__all__ = ["TOOLS"]
