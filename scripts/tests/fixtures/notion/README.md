# Notion export fixtures

Hand-written request and response shapes for `scripts/tests/test_notion_backup.py`.
Every ID and URL is a placeholder: this repo is public, so never paste real responses here
(they carry the space ID, user IDs, emails, page titles and signed download URLs).

- Source of the shapes (all checked against the live API on 2027-01-01, values masked):
  - `get_spaces.json`: `getSpaces`, keyed by user ID, then `space` by space ID
  - `enqueue_export_space_request.json` / `_response.json`: `enqueueExportSpace` (the body mirrors the web
    app's page export options with `spaceId`); the reply carries only `outputKey`
  - `notification_log_before.json` / `notification_log_export_completed.json`: `getNotificationLogV2`.
    A finished workspace export shows up as an `export-completed` activity (`parent_table: space`) whose
    `edits[0].link` is the download URL on `file.notion.com`; older activities come back as `role: none`
  - `export_rate_limited_error.json`: the 429 for more than 3 workspace exports an hour
  - `unauthorized_error.json`: the JSON 401 for a bad `token_v2`
- `__EXPORT_URL__` and `__START_MS__` are replaced by the tests
- Workspace exports don't use the `task_output` record that single-page exports report through
