"""The template_source collector. Scaffolded by `lawc new-source`; see docs/collectors.md.

Work through docs/sources/README.md (the onboarding checklist) before filling this in:
access and rights first, then the collection design, then the code.

Six points come before the first text is published (section 5 there):

1. List every mark in a large sample of the files, with a decision for each (`second_reading.py`).
2. An unknown mark fails its document: the program does this.
3. A second reading checks the reader, without its code (`second_reading.py`).
4. A deletion, a table, a formula, an annex and a file with two wordings are among the fixtures, and
   a person compared them with the official version.
5. A small batch is published first.
6. The second reading goes on with every run: the program does this.

An enabled source has no TODO left in its `source.toml`: the contract suite refuses it.
"""

from .collector import TemplateSourceCollector

COLLECTOR = TemplateSourceCollector
