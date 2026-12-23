# Security

SheetLake holds company data, so please report problems privately:
[report a vulnerability](https://github.com/vijay-2155/sheetlake/security/advisories/new). Do not open a public issue for it, and do not include real records.

Tell us the version or commit, what an attacker could do, and the steps to show it. Only the latest version gets fixes.

## What to know when you run it

- The box has no HTTPS and no user accounts. It has three keys. Keep it behind your app's server and an HTTPS proxy.
- Treat Excel files as untrusted input. An AI agent that checks the lake must treat cell text as data, never as instructions.
- The data is not encrypted on disk. Use an encrypted disk if you need that.
