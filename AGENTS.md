# For coding agents

This folder is a plugin: SheetLake, an Excel data lake that runs as one container per company. To use it in an app:

1. Start it and load the Excel files as shown in README.md. Create the keys, and keep them out of the repository.
2. Do the task in `src/sheetlake/task.md` (also served at `GET /task`): fix the reading errors that are clear, flag the others to the people who run the server.
3. Build the app from `src/sheetlake/guide.md` (also served at `GET /guide`).
4. Tell the user which questions you flagged. Do not present data with open questions as final.

To change the plugin itself, run `uv run pytest` before and after.
