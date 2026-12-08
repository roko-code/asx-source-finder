@echo off
REM Build ASX_Source_Finder.exe  (run this on Windows, in this folder; needs Python 3.10+ from python.org)
REM Result: dist\ASX_Source_Finder.exe  - one file, no Python needed to run it.
py -3 -m venv .buildenv || goto :err
call .buildenv\Scripts\activate.bat
python -m pip install --upgrade pip pyinstaller requests beautifulsoup4 pypdf cryptography || goto :err
pyinstaller --onefile --windowed --name ASX_Source_Finder ^
  --add-data "reference\company_registry_seed.csv;reference" ^
  --hidden-import check_sources --collect-submodules pypdf --noconfirm asx_source_finder.py || goto :err
echo.
echo Built: %CD%\dist\ASX_Source_Finder.exe
goto :eof
:err
echo BUILD FAILED - copy the messages above to Claude.
exit /b 1
