"""Proactive suggestions (S6), in shadow mode only: it records what it would have said, and says nothing.

    sources (sources.py) → signals → rules (rules.py) → two scores (scoring.py) → simulated limits (shadow.py)

There is no model in here, no notification and no action, and nothing leaves Sutra. Turning
suggestions on is a later step, decided from ``metrics.report``; until then "shadow" is the only
mode besides "off", and any other value means off.
"""
