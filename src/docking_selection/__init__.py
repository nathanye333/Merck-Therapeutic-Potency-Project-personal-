"""Candidate selection, docking ranking, and DOCKSTRING dataset helpers (Part 2).

Modules are imported explicitly (``from docking_selection.selector import
PortfolioSelector``); importing the package itself loads nothing heavy and never
requires the controller, DOCKSTRING, or a POSIX platform.

* ``fingerprints`` / ``reference_set`` / ``provenance``: shared primitives.
* ``dockability``: cheap pre-flight that mirrors DOCKSTRING's own rejections.
* ``selector``: portfolio selection of the molecules worth a docking slot.
* ``ranking`` / ``metrics`` / ``analysis`` / ``bridge``: post-docking ranking, elite
  archive, and the per-round facts the Critic and Planner consume.
* ``dockstring_data``: the DOCKSTRING dataset (seeds, thresholds, baselines, consistency).
"""

__version__ = "0.1.0"
