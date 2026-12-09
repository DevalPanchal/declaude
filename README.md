# declaude

Remove Claude co-author trailers from the commit history of your GitHub repositories.

Claude Code adds lines like these to the commit messages it writes:

```text
Co-Authored-By: Claude <noreply@anthropic.com>
🤖 Generated with [Claude Code](https://claude.com/claude-code)
```

`declaude` finds every repository you own that contains them, shows you exactly which
commits are affected, and rewrites and force-pushes only the repositories you pick.
Everything runs on your machine: no server, no telemetry, and the only hosts contacted are
`api.github.com` and `github.com`.

> **Status:** pre-release, under active development. The commands below describe v0.1.0.

## Quick start

```bash
# See what would change. Nothing is rewritten or pushed.
uvx declaude --dry-run

# Try it on one repository first.
uvx declaude --repo my-app

# Scan everything, pick repositories interactively, confirm, rewrite.
uvx declaude
```

`pipx run declaude` works the same way as `uvx declaude`.

**Requirements:** Python 3.10+ and Git 2.36+ on your `PATH`. `git-filter-repo` is installed
automatically with `declaude`.

### What a dry run looks like

<!-- To replace this with a terminal recording, run `vhs docs/demo.tape` (see docs/demo.tape). -->

Example output, for sample repositories:

```text
$ uvx declaude --dry-run
Repositories with matching commits
┏━━━━━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Repository   ┃ Visibility ┃   Commits ┃ Sample commit subjects ┃
┡━━━━━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━┩
│ my-app       │ public     │ 12 of 340 │ Add OAuth login flow   │
│              │            │           │ Fix flaky upload test  │
│              │            │           │ Refactor config loader │
│ side-project │ private    │   3 of 41 │ Initial scaffold       │
│              │            │           │ Add CLI entry point    │
│              │            │           │ Write README           │
└──────────────┴────────────┴───────────┴────────────────────────┘
15 matching commit(s) in 2 repository(ies).
Skipped 2 repositories:
  forks (1): upstream-lib
  archived (1): old-blog
Dry run: nothing was changed.
```

## What changes, and what doesn't

Only commit **messages** are edited. In every rewritten commit:

| Unchanged | Changed |
| :--- | :--- |
| Files and their contents | The matching trailer lines are removed |
| Author and committer names and emails | The commit ID (SHA) |
| Author and commit dates | The IDs of every later commit on that branch |
| The number and order of commits | Signatures on rewritten commits and tags (they become invalid) |

No commits are deleted. A commit's ID is a hash that includes its message and its parent's
ID, so editing one message gives that commit, and everything after it, a new ID. Commits
before the first affected one keep their IDs.

The subject line (first line) of a message is never removed.

### What is matched

By default `declaude` removes, case-insensitively:

- `Co-Authored-By:` lines whose email address is at `anthropic.com`, for example
  `Co-Authored-By: Claude Opus 4.5 <noreply@anthropic.com>`;
- the `🤖 Generated with [Claude Code](…)` line.

A human co-author who happens to be named Claude (with a non-Anthropic email address) is
left alone. Use `--pattern <regex>` to match something else.

## Before you run it

Rewriting published history has consequences. Check these first:

- **Collaborators and open pull requests.** Anyone with a local clone, and any open pull
  request based on a rewritten branch, will diverge from the new history. Deselect shared
  repositories in the picker.
- **Signed commits and tags.** GPG and SSH signatures on rewritten commits and annotated tags
  become invalid.
- **Branch protection and rulesets.** Force-pushes to protected branches are rejected.
  `declaude` reports the repository and moves on; nothing in that repository is changed.
- **Old commits are not erased from GitHub immediately.** The previous commit IDs stay
  reachable through existing pull request refs, forks, and GitHub's caches until GitHub
  garbage-collects them. Contact GitHub Support if you need them purged.

Forks and archived repositories are skipped automatically.

## Options

| Flag | What it does | Default |
| :--- | :--- | :--- |
| `--dry-run` | Scan and report affected repositories and commits; change nothing. | off |
| `--repo <name>` | Only process this repository (a name you own, e.g. `my-app`). | all owned repos |
| `--public-only` | Only scan public repositories. | off |
| `--token <PAT>` | Use this GitHub token. Prefer the options below; see [Authentication](#authentication). | auto |
| `--yes`, `-y` | Skip the interactive picker and the confirmation prompt. | off |
| `--pattern <regex>` | Remove lines matching this Python regex instead of the default. | Claude trailers |

`--dry-run` always wins: combined with `--yes`, nothing is rewritten. Without a terminal
(for example in CI), `declaude` refuses to run unless you pass `--dry-run` or `--yes`.
Even with `--yes`, it prints the list of repositories before rewriting them.

`--pattern` is matched case-insensitively against one line at a time. It is rejected if it
can match an empty string, because it would then match every line.

### Exit codes

| Code | Meaning |
| :--- | :--- |
| `0` | Everything succeeded, or there was nothing to do. |
| `1` | At least one repository failed to scan or push. The summary says why. |
| `2` | Bad usage, Git missing or too old, or an authentication problem. |
| `130` | Interrupted with Ctrl+C (`143` for SIGTERM). |

A failure in one repository doesn't stop the others. If you interrupt `declaude` while it
is pushing, it reports that repository's state as unknown. The push is atomic, so the
repository was either fully updated or not changed at all. Run
`declaude --dry-run --repo <name>` to check which.

## Authentication

`declaude` looks for a token in this order:

1. `--token <PAT>`
2. the `GITHUB_TOKEN` environment variable
3. `gh auth token`, if the [GitHub CLI](https://cli.github.com/) is installed and logged in

If you already use `gh`, you don't need to do anything.

`--token` is supported for scripting but discouraged: the token is saved in your shell
history and is visible to other processes while `declaude` runs.

### Creating a token by hand

Use a **fine-grained personal access token**, not a classic one:

1. GitHub → Settings → Developer settings → Personal access tokens → **Fine-grained tokens**
   → Generate new token.
2. **Expiration:** 1 day.
3. **Repository access:** the repositories you want to clean (or all of your repositories).
4. **Permissions:** Repository permissions → **Contents: Read and write**. Nothing else.

Then run `GITHUB_TOKEN=<token> uvx declaude --dry-run`. Avoid classic tokens with the full
`repo` or `admin` scopes.

### How the token is protected

- It is never written to disk, never put in a remote URL, and never stored in
  `.git/config`. Git receives it through environment variables for the duration of each
  command.
- It never appears in a command line, so other users can't see it with `ps`.
- All output and error messages pass through a filter that replaces the token with
  `[REDACTED]`.
- Your global Git configuration (credential helpers, URL rewrites, hooks) is ignored
  while `declaude` runs Git, so the token can't be stored in your keychain or sent
  elsewhere.

## After a rewrite: update your local clones

Your existing local clones still have the old history. For each rewritten repository,
the simplest fix is a fresh clone:

```bash
mv my-app my-app.old
git clone https://github.com/<you>/my-app.git
```

To keep an existing clone instead, make sure it has no unpushed work, then:

```bash
git fetch --all --prune
git reset --hard origin/<branch>   # discards local changes on this branch
```

`declaude` prints these steps, with the clone URL of each rewritten repository, at the
end of a run.

## Stop Claude Code adding the trailer

Claude Code keeps adding attribution to new commits until you turn it off. Add this to
`~/.claude/settings.json` (all your projects), or to `.claude/settings.json` in one
repository:

```json
{
  "attribution": {
    "commit": "",
    "pr": ""
  }
}
```

- `commit: ""` stops the `Co-Authored-By: Claude …` trailer on commits.
- `pr: ""` stops the `🤖 Generated with [Claude Code](…)` line in pull request descriptions.
- Claude Code v2.1.281 and later also accept `"attribution": false`, which turns off all
  attribution at once. Earlier versions reject that value and ignore the whole settings
  file, so use the object form above if you aren't sure which version you have.
- The older `"includeCoAuthoredBy": false` setting is deprecated. Claude Code ignores it
  once `attribution.commit` or `attribution.pr` is set.

See the [`attribution` setting](https://code.claude.com/docs/en/settings) in the Claude
Code documentation.

## How it works

1. Lists the repositories you own through the GitHub API (skipping forks and archived ones).
2. Clones each one's branches and tags into a private temporary directory (no file
   contents are downloaded for scanning) and searches every commit message.
3. Shows a table of affected repositories and sample commits; you pick which to rewrite.
4. For each selected repository: clones it fully, runs `git-filter-repo` with a fixed
   message callback, and pushes all branches and tags in one atomic push with
   `--force-with-lease`. If anyone pushed to the repository since it was cloned, or a
   branch is protected, the push is rejected and nothing in that repository changes.
5. Deletes every temporary directory, including when a step fails or you press Ctrl+C.

## Development

```bash
uv venv
uv pip install -e ".[dev]"
uv run pytest
uv run ruff check .
uv run bandit -c pyproject.toml -r src
```

Integration tests run real `git` and `git-filter-repo` against temporary local bare
repositories. Run only the fast unit tests with `uv run pytest -m "not integration"`.

## Security

See [SECURITY.md](SECURITY.md) to report a vulnerability privately.

## License

[MIT](LICENSE)
