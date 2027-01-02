# Notion export fixtures

Hand-written request and response shapes for `scripts/tests/test_notion_backup.py`.
Every ID and URL is a placeholder: this repo is public, so never paste real responses here
(they carry the space ID, user IDs, emails, page titles and signed download URLs).

- Source of the shapes: a masked capture of Notion's web app exporting one page (2027-01-01), plus
  masked live replies from `getSpaces` and the export rate-limit error. The old `enqueueTask` /
  `getTasks` shapes (from `darobin/notion-backup`) were dropped: that flow no longer exports anything
- `enqueue_export_space_request.json` mirrors the page export's options with `spaceId` in place of `block`
- `task_output_*.json`: queued (no inner `value`), `progress`, then `complete` with `exportURL`;
  `__EXPORT_URL__` is replaced by the test with the fake file server's URL
- The `eventName` for a workspace export (`partitionedExportSpace`) is a guess; the code doesn't read it
- Confirmed end to end against the live API: pending (spec step 5)
