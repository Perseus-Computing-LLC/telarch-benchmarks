# BEAM upstream file used by the offline tests

`compute_metrics.py` is BEAM's `src/evaluation/compute_metrics.py` at commit
b2da22eac88bb0874c64665f13457eb99835774a (https://github.com/mohammadtavakoli78/BEAM), unchanged.
Its SHA-256 equals the pin in `telarch_evals/sources.py` (`beam/compute_metrics.py`), and
`test_beam_event_ordering.py` checks that before it uses the file. It lets the tests run BEAM's own
event-ordering evaluator through `BeamOfficial` without network access. BEAM is MIT licensed; its
license is in `LICENSE` next to this file.
