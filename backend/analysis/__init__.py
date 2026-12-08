"""Pure prose-quality detection and editor patching helpers."""

from __future__ import annotations

from .audit import AUDIT_TYPES, AuditReport, format_report, report_to_dict, run_audit
from .conditions import ConditionInputs, ConditionResult, condition_report, condition_vocabulary
from .conditions import describe as describe_condition
from .conditions import evaluate as evaluate_condition
from .conditions import validate as validate_condition
from .detectors.anti_echo import EchoResult
from .detectors.negated_narration import NegationFinding, NegationResult, detect_negated_narration
from .detectors.opening_monotony import FlaggedOpener, MonotonyResult
from .detectors.phrase_repetition import PhraseResult, detect_phrase_reuse
from .detectors.slop_detector import DetectionResult, regex_breadth_problem
from .detectors.structural_repetition import StructuralResult
from .detectors.template_repetition import FlaggedTemplate, TemplateResult
from .patching import PatchError, PatchErrorKind, apply_id_patches, filter_audit_report_to_text
from .speech import speech_input, speech_segments
from .targets import StaleSourceError, Target, build_targets, format_numbered_report, target_ids_for
from .text.markup import classify_axes, held_quote_narration, narration_only, protected_runs, spoken_lines
from .text.roleplay import AxisStyle, Dialogue, Narration
from .text.roleplay_segmentation import split_narration_sentences
