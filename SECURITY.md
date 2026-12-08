# Security Policy

## Supported versions

Only the latest release of `declaude` receives security fixes.

## Reporting a vulnerability

Please **do not open a public issue** for security problems.

Report privately through GitHub: open the repository's **Security** tab and choose
**Report a vulnerability** (GitHub Private Vulnerability Reporting). Include:

- the `declaude` version (`declaude --version`), OS, Python and Git versions;
- what you did, what happened, and what you expected;
- a proof of concept, if you have one. Never include a real token: use a fake value.

You should receive an acknowledgement within 7 days. Once a fix is released, the
advisory is published with credit to the reporter unless you prefer otherwise.

## In scope

- A GitHub token appearing in terminal output, error messages, logs, `.git/config`,
  process arguments, or any file left on disk.
- Command, argument or code injection through repository names, URLs, commit messages or
  the `--pattern` option.
- Temporary clones readable by other local users, or left behind after a run.
- Rewriting or force-pushing a repository the user did not select.
- Network requests to any host other than `api.github.com` and `github.com`.

## Out of scope

- Effects that are inherent to rewriting Git history and are documented in the README
  (changed commit IDs, invalidated signatures, diverged collaborator clones).
- Vulnerabilities in Git, GitHub, or `git-filter-repo` themselves. Please report those
  upstream.
