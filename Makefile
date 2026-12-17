.PHONY: check serve package clean

check:
	python3 -m py_compile platform/server/server.py tools/build-platform.py
	bash -n deploy/build-couchpotato-image.sh

serve:
	python3 platform/server/server.py --dev --port 8000 --data-dir ./data --ui-dir ./platform/ui

package:
	@python3 tools/build-platform.py

clean:
	rm -rf data dist platform/server/__pycache__ tools/__pycache__
