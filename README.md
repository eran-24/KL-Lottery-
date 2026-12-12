# KL Lottery

Android app (Capacitor) + GitHub Actions.

## Files
- `www/index.html` the app screens
- `data/results.json` past results (grows daily)
- `data/app.json` what the app downloads (next draws, 100 ranked numbers per lottery, last 30 days of results)
- `scripts/update.py` downloads results and rebuilds the analysis
- `.github/workflows/update-data.yml` runs daily
- `.github/workflows/build.yml` builds the APK

## First-time setup
1. Upload everything to your GitHub repo (replace old files, keep the `.github` folder).
2. Settings -> Actions -> General -> Workflow permissions -> **Read and write permissions** -> Save.
3. Actions -> **Update lottery data** -> Run workflow -> backfill_days = **365** (one-time, takes a while).
4. Actions -> **Build APK** -> Run workflow -> download the APK artifact and install it.

After that the app fetches fresh data by itself every time you open it. You only rebuild the APK when you change the design.

If your repo or user name is different, edit `DATA_URL` at the top of the script in `www/index.html`.
