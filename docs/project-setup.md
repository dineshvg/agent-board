# Set up a project

What a repository needs so that its agents use the board.

## 1. Start the board and install the hooks

Do this once per computer, in the agent-board checkout:

```bash
docker compose up -d --build
python3 hooks/install.py
```

## 2. Opt the project in

Create `.agents/board.json` in the project's main checkout. The hooks do nothing without it.

```json
{ "project": "my-repo", "url": "http://127.0.0.1:8787" }
```

## 3. Add the skills

The hooks tell an agent its name and pass on news. The skills tell it how to work with the board. Copy both from [`examples/skills`](../examples/skills), then replace `<project>` and `<path-to-agent-board>`.

| Skill | Teaches |
| --- | --- |
| `agent-board` | Names, messages, locks, checkpoints, tasks |
| `agent-handoff` | Handing over at a usage limit and taking over |

```bash
AB=/path/to/agent-board
mkdir -p .claude/skills .agents/skills
cp -R $AB/examples/skills/. .claude/skills/   # Claude Code
cp -R $AB/examples/skills/. .agents/skills/   # Antigravity and others
```

## 4. Optional: an always-on rule

Skills load when the agent thinks they apply. To make the board a standing rule, add a few lines to the project's instruction file (`CLAUDE.md`, `AGENTS.md` or a rule in `.agents/rules/`):

```markdown
Coordinate with other agents through the agent board. Follow the `agent-board` skill,
and `agent-handoff` near a usage limit or when taking over work. Use the agent name
the board gives you.
```

## Git

`.agents/board.json` is local to your computer: keep `.agents/` out of git, or commit only the skills if your team shares them.
