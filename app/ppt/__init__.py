"""LAser PPT content layer (DeckSpec, style, QA)."""
from .content import DeckContentError, build_deck
from .qa import audit_deck, layout_score, visual_audit
from .reference import analyze_reference
from .style import opendesign_profile, reference_profile, resolve_style

__all__ = [
    "DeckContentError",
    "build_deck",
    "audit_deck",
    "layout_score",
    "visual_audit",
    "analyze_reference",
    "opendesign_profile",
    "reference_profile",
    "resolve_style",
]
