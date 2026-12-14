"""
The twin's neutral network model
================================
What TeraFlowSDN holds, from any vendor, as kinds of equipment and media, and as an NS-3 scenario.
Read only, standard library only.

  records.py    TeraFlowSDN's own records          equipment.py  how a kind or a product is simulated
  plan.py       the operator's site plan           kinds.py      TeraFlowSDN's types, drivers, link types
  radio.py      what a radio carries, what NS-3 takes
  reader.py     the three of them -> model.py      paths.py      the way a service takes
  changes.py    a what-if on a copy of the model   scenario.py   the model -> NS-3
  report.py     NS-3's report -> the model's names evaluate.py   the evaluation interface
"""
