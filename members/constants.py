"""Unused list of membership status names.

A ``constants`` package sits beside this file and Python resolves
``members.constants`` to the package, so this module is not what that import
returns. The package's ``ALLOWED_MEMBERSHIP_STATUSES``, defined in
``members.constants.membership``, is a different and longer list.
"""

ALLOWED_MEMBERSHIP_STATUSES = [
    "Full Member",
    "Student Member",
    "Family Member",
    "Service Member",
    "Founding Member",
    "Honorary Member",
    "Emeritus Member",
    "SSEF Member",
    "Temporary Member",
    "Introductory Member",
]
