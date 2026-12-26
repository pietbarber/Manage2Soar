"""Instruction app: syllabus, training records and member qualifications.

Signal receivers are imported from ``InstructorsConfig.ready``, not here.
"""

# Ensure signals are connected in test and runtime environments
import logging

logger = logging.getLogger(__name__)

# Signal imports moved to apps.py ready() method to avoid circular imports
