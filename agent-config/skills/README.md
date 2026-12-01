# Skills live here: one directory per skill, each containing
# SKILL.md (+ bundled scripts/references). Activated by "skills": ["skills"]
# in settings.json and `servitorctl sync` — a running session keeps the skill
# it booted with (config reaches a session only at spawn).
#
# A skill is read-only to the session: it is an overlay lower. Anything a
# session learns goes to its outbox for a human to promote (see
# job-apply/references/learning.md), never into the installed copy.
