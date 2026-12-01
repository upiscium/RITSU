"""Privileged helper: the only code that runs ``docker compose`` (#24).

Fixed verbs, validated arguments, managed stacks only. The web-facing process
talks to it through ``src.admin.helper_client`` and never runs docker itself.
"""
