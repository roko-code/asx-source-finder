# Build the Windows exe and Mac DMG on GitHub (no Python needed on your machine)

You need a free GitHub account. A public repository is fine (builds are free and unlimited on public repositories). Everything in the repository will be visible to anyone.

## One-time setup
1. github.com > **New repository**. Name: `asx-source-finder`. Choose **Public**. Create it.
2. In the repository: **Add file > Upload files**. Drag in these from your `source_finder` folder:
   `asx_source_finder.py`, `check_sources.py`, `requirements.txt`, and the whole `reference` folder
   (it holds `company_registry_seed.csv`). Click **Commit changes** (to main).
3. **Add file > Create new file**. In the name box type exactly `.github/workflows/build.yml`
   (typing the slashes makes the folders). Open the attached `build.yml` in Notepad, copy everything, paste it
   into the big box, click **Commit changes**.

## Run a build
4. Click the **Actions** tab. If GitHub asks, click "I understand my workflows, go ahead and enable them".
   The commit in step 3 usually starts a build by itself. If nothing is running: click
   **Build ASX Source Finder (Mac DMG + Windows EXE)** in the left list > **Run workflow** > **Run workflow**.
5. Wait about 5 to 10 minutes. Click the run. Two jobs, `Build macOS app and DMG` and `Build Windows exe`,
   should both get a green tick. Each job also runs a small test that the program and company list are inside the build.
6. If a job shows a red cross: click it, click the step with the red cross, copy the last 30 lines of the log, and
   send them to Claude. Most failures are one-line fixes.

## Get the files
7. Scroll to the bottom of the run page, **Artifacts**:
   - `ASX_Source_Finder-windows`: a zip holding `ASX_Source_Finder.exe`
   - `ASX_Source_Finder-macos`: a zip holding `ASX_Source_Finder-macos.dmg` (and a plain zip of the app)
   You must be logged in to download. Artifacts are kept 30 days.
8. To share with friends: **Releases > Draft a new release**, type a tag such as `v1.0`, click **Publish release**.
   The workflow attaches the exe and dmg to that release, and anyone with the release page link can download them
   without a GitHub account. (Artifacts, step 7, need a GitHub login and expire after 30 days; releases do not expire.)

## Updating later
Edit a file on GitHub (pencil icon) and commit: the build runs again by itself.

## First open on the other computer (the programs are not signed)
- Windows: SmartScreen shows "Windows protected your PC": click **More info > Run anyway**.
- Mac: open the DMG, drag the app to Applications, then **right-click the app > Open > Open** the first time.
- The Mac build is for Apple Silicon Macs (M1 or later). An older Intel Mac needs a different build.
