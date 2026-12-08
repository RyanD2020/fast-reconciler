# Deployment Runbook — Databricks Apps

**Status: not deployed anywhere yet.** This documents what's needed to
deploy this app to Databricks Apps (the platform named in Sean's Business
Requirements doc / the CODA meeting notes; per the 2026-12-07 demo review,
this web app is the direction — see the README's
"Direction" note), and is explicit about what's confirmed vs. assumed, since
I have no network access from this environment and no sibling Databricks
Apps config from your org to test or compare against.

## Prerequisites — confirm with your Databricks workspace admin / IT

- [ ] Databricks Apps is enabled for the target workspace.
- [ ] You (or someone) has permission to create an App in that workspace.
- [ ] Decide whether this app will ever use the "Databricks Volume path"
      input mode (vs. upload-only). If yes, the app's service principal
      needs a READ grant on that specific Unity Catalog Volume/path —
      nothing has been provisioned for this yet. (Apps don't mount
      `/Volumes`; the app reads those paths through the Files API in
      `databricks-sdk`, using the service principal's credentials, so
      anyone who can open the app can load any file it can read.)
- [ ] Ask whether your org has a house convention for `app.yaml` (env vars,
      secret scopes, service principal assignment) that this should follow
      instead of the generic one committed here. I don't have an existing
      app to match against — see the note in `app.yaml`.
- [ ] A Unity Catalog Volume for the audit log, added to the app as a UC
      volume resource (key `audit-volume`, Can read and write) — see
      "Audit log" below.

## Audit log

The app writes an audit entry for every new session and every
reconciliation run, one JSON file each (see the README's "Audit log"
section). On Databricks it writes to a Unity Catalog Volume:

1. **Create or pick a Volume** for it, e.g. `<catalog>.<schema>.<volume>`.
2. **Add the Volume to the app as a resource.** In the App's settings, add a
   **UC volume** resource for it with the permission **Can read and write**
   and the resource key **`audit-volume`**. Databricks then grants the app's
   service principal that access itself — no `GRANT` statements needed. The
   Audit log page needs the read side too, to list entries.

   People reading the log through the app don't need their own grant — the
   app reads it as the service principal. Keep direct access to the
   Volume to the people who should see colleagues' activity.
3. **Set the environment** in `app.yaml`:

   ```yaml
   env:
     - name: AUDIT_LOG_DIR
       valueFrom: audit-volume
     - name: AUDIT_VIEWERS
       value: "first.viewer@example.com,second.viewer@example.com"
     - name: APP_VERSION
       value: "<short hash of the commit being deployed>"
   ```

   - `AUDIT_LOG_DIR` — `valueFrom: audit-volume` makes Databricks fill in
     the resource's Volume path (`/Volumes/<catalog>/<schema>/<volume>`), so
     the path isn't hard-coded in `app.yaml`. The app creates the `access/`
     and `runs/` subfolders, each split by month (`access/2026-12/`). Unset,
     it writes to `audit_log/` in the app's own folder, which on Databricks
     isn't where you want it. Writes and reads go through the Files API
     (`databricks-sdk`, in `requirements.txt`), because Apps don't mount
     `/Volumes` — ordinary file access fails with "Permission denied:
     '/Volumes'".
   - `AUDIT_VIEWERS` — comma-separated emails or usernames who see the
     **Audit log** page; case doesn't matter. **Always set it on
     Databricks.** Unset, the page is shown only when running locally.
   - `APP_VERSION` — recorded on every entry. `databricks sync` doesn't
     copy `.git`, so without this the version is `unknown`. See step 1 of
     "Steps" below.

**Assumed, not verified here:** the user comes from the
`X-Forwarded-Email` / `X-Forwarded-Preferred-Username` headers Databricks
Apps forwards, and the app recognises Databricks by the
`DATABRICKS_APP_NAME` / `DATABRICKS_APP_PORT` environment variables. Both
are from Databricks' documentation. If the headers are missing, entries
record the user as unknown and the Audit log page stays hidden.

If a write fails (resource missing, wrong key or path), the page shows a
warning and the person keeps working — check the first deployed run for it.

## Steps (via Databricks CLI, once you have workspace access)

1. **Set `APP_VERSION` to the commit being deployed**, so every audit
   entry and every workbook's Run log sheet names the exact code that
   produced it. `databricks sync` doesn't copy `.git`, so the app can't
   work it out itself. Deploy from a clean, committed checkout, then:

   ```bash
   git status --short          # should print nothing - commit first
   git rev-parse --short HEAD  # e.g. fc26804
   ```

   and put that value in `app.yaml` under `env:` (see "Audit log" above):

   ```yaml
     - name: APP_VERSION
       value: "fc26804"
   ```

   Update it on every deployment. Leave this `app.yaml` edit uncommitted
   (or keep it in a deploy-only copy): committing it would make a new
   commit, and the recorded version would no longer match.
2. **Create, sync and deploy:**

   ```bash
   databricks apps create fast-reconciler
   databricks sync . /Workspace/Users/<you>/fast-reconciler
   databricks apps deploy fast-reconciler --source-code-path /Workspace/Users/<you>/fast-reconciler
   ```

Or via the workspace UI: **Compute → Apps → Create App**, then point it at
this source. **I have not run these commands myself** (no Databricks Apps
access from this environment) — treat the exact flags as a starting point
and check `databricks apps --help` / current Databricks docs for your CLI
version before relying on them.

## Before calling a deployment done

- [ ] Upload `sample_data/sample_cadency_export.csv`,
      `sample_sap_export.csv`, and `sample_bank_export.csv` through the
      *deployed* app's UI and confirm Phase 1 and Phase 2 render identically
      to local testing (see README's "Running locally" section for expected
      results).
- [ ] Confirm the account selector and the Active Rules expanders load.
- [ ] If Volume-path input is in use: confirm a real Volume path load works
      end-to-end with the granted service principal.
- [ ] Decide who gets access (workspace group vs. individual users) via the
      App's permissions tab.
- [ ] Open the app and run one reconciliation, then confirm an entry
      appeared in both `access/<yyyy-mm>/` and `runs/<yyyy-mm>/` in the audit Volume, with your
      email on it, and that the run ID shown under the verdict matches the
      file name and the workbook's **Run log** sheet.
- [ ] Confirm the **Audit log** page appears for someone in `AUDIT_VIEWERS`
      and not for someone who isn't.

## Open items that affect deployment readiness, not just the app.yaml guess

These carry over from `README.md`'s "open items" — resolving them matters
before this is trusted with real daily data, deployed or not:

- SAP export layout and Treasury/bank export layout are still unconfirmed
  assumptions (`core/schema.py`).
- Whether Phase 1's `"5801"` code should match a range (5801–5905) or the
  exact string.
- Account 187's trigger condition (conditional, not daily) is undocumented.
- Ownership of hosting/deployment/defect-fixes is still an open leadership
  question (Umar was named as the contact in the meeting notes).
