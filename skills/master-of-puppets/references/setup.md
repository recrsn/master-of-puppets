# First-run setup

Run this when `coordinator.py config show --project-root "$PWD"` exits 3
(machine or project not configured yet).

## 1. Detect what you can

Check the repository's default branch (`git symbolic-ref refs/remotes/origin/HEAD`
or `gh repo view --json defaultBranchRef,mergeCommitAllowed,squashMergeAllowed,rebaseMergeAllowed`).

## 2. Ask only what is missing

- **Machine config** (only if `machine` is in `unconfigured`):
  - Confirm the helper server port (default `4720`, set via
    `coordinator.py config set-machine --server-port 4720`).
- **Project config** (only if `project` is in `unconfigured`):
  - Confirm `baseBranch` (default `main`) and `mergeMethod`
    (`squash` | `merge` | `rebase` | `auto`), then run:
    ```sh
    coordinator.py config set-project --root "$PWD" --base-branch main --merge-method squash
    ```

Keep standing project and fleet rules in the Markdown rulebooks
(`coordinator.py rules add`), never in `config.json`.
