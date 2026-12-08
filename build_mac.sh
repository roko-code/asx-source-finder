#!/bin/bash
# Build ASX_Source_Finder.app (run on a Mac, in this folder; needs Python 3.10+ with Tk, e.g. from python.org)
# Result: dist/ASX_Source_Finder.app and dist/ASX_Source_Finder_mac.zip (zip this to share).
set -e
python3 -m venv .buildenv
source .buildenv/bin/activate
python -m pip install --upgrade pip pyinstaller requests beautifulsoup4 pypdf cryptography
pyinstaller --windowed --onedir --name ASX_Source_Finder \
  --add-data "reference/company_registry_seed.csv:reference" \
  --hidden-import check_sources --collect-submodules pypdf --noconfirm asx_source_finder.py
(cd dist && ditto -c -k --keepParent ASX_Source_Finder.app ASX_Source_Finder_mac.zip)
echo "Built: $(pwd)/dist/ASX_Source_Finder.app"
echo "First open on another Mac: right-click the app > Open (it is not signed)."
