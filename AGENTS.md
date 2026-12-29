# Agent Instructions

This project uses `mote` for all planning, memory and task tracking. Knowledge is stored in `.memory/`, which is not committed to this repository.

## Quick Reference

```bash
mote ls --ready                                  # Find available work
mote show <id>                                   # View a task
mote add --type=task --title="..." --tag=topic --body "What and why"
mote update <id> --status=completed              # Complete work
mote search "<text>"                             # Search past decisions and lessons
```

Create a task mote before changing code and close it afterwards. Do not track work in markdown TODO lists or other trackers. `bd` (beads), used earlier, is retired; its guidance is archived in [docs/archive/](docs/archive/README.md).

Commit, push and open pull requests only when the user asks.

## Non-Interactive Shell Commands

**ALWAYS use non-interactive flags** with file operations to avoid hanging on confirmation prompts.

Shell commands like `cp` and `mv` may be aliased to include `-i` (interactive) mode on some systems, causing the agent to hang indefinitely waiting for y/n input.

**Use these forms instead:**
```bash
# Force overwrite without prompting
cp -f source dest           # NOT: cp source dest
mv -f source dest           # NOT: mv source dest

# For recursive operations
cp -rf source dest          # NOT: cp -r source dest
```

**Never use `rm` / `rm -rf`.** Delete with `trash` (`trash file`, `trash -r directory/`), which recovers from the trash and never prompts.

**Other commands that may prompt:**
- `scp` - use `-o BatchMode=yes` for non-interactive
- `ssh` - use `-o BatchMode=yes` to fail instead of prompting
- `apt-get` - use `-y` flag
- `brew` - use `HOMEBREW_NO_AUTO_UPDATE=1` env var
