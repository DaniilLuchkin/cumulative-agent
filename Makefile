.PHONY: ui-setup ui-check ui-capture ui-smoke ui-notes
ui-setup:
	python3 scripts/ui.py setup
ui-check:
	python3 scripts/ui.py check
ui-capture:
	python3 scripts/ui.py capture
ui-smoke:
	python3 scripts/ui.py smoke
ui-notes:
	python3 scripts/ui.py notes
