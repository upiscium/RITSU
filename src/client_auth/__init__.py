"""Client accounts, tokens and static tool-level allow/deny (#23, DES-RITSU-M05).

Pure decision logic for the gateway (#22): ``authenticate``, ``authorize`` and
``visible_tools``. There is no per-request approval flow (``needs_approval``) and
no reuse of the retired Policy Gate. Rules are static data.
"""
