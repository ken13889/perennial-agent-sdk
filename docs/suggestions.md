# Tool suggestions

An agent sometimes needs a tool that belongs to its job but that nobody gave it, or that it
can only replace with a long chain of other calls. With suggestions enabled it can say so:
the built-in `suggest_tool_or_skill` tool records what is missing, precisely enough for a
person or another agent to build it. It is off by default.

```python
from perennial_agent import AgentSDK, SDKConfig, SuggestionConfig

config = SDKConfig(suggestions=SuggestionConfig(enabled=True, skill_groups=("office", "data/sql")))
# or for one agent, over a shared configuration
sdk = AgentSDK(config, suggestions=SuggestionConfig(enabled=True))
agent = await platform.agent("builder", ..., suggestions=SuggestionConfig(enabled=True),
                             profile_revision="2")
```

Turning it on or changing it changes the tools of the profile, so use a new partition or
profile revision and move the idle conversations with `Perennial.move_all` (see
[tools](tools.md)). Agents with suggestions off keep their profile.

Nothing is installed and suggested code is never run. The model is told that it gets no
answer and must finish with the tools it has.

## What the model gives

| Argument | Meaning |
| --- | --- |
| `kind` | `tool` (one function) or `skill` (instructions, with files or scripts) |
| `name` | A tool name must be one a provider accepts. A name the agent already has is refused |
| `description` | What it does and when to use it |
| `problem` | What the agent was trying to do and what is missing |
| `input_schema` | The JSON Schema of a call's arguments. It must be a valid schema of an object |
| `implementation` | In words: what the call does, returns and how it fails |
| `code`, `code_language` | Code of the function. At least one of `implementation` and `code` is needed |
| `skill_path` | For a skill: the group or path it belongs to, relative to the skills directory |

`skill_path` is required when skills are installed, and may be null otherwise. The SDK takes
skills as installed when the agent has an `execute_skill` callback, a `SkillSpec` or
`skill_groups`; it does not read the skills directory. With `skill_groups` the path must be one
of the groups or inside one. Without them any path inside the directory is accepted, and `.`
means the directory itself. An invalid call is refused with a message the model can act on.

A run makes at most `max_per_run` suggestions (default 5). A call that is re-run after a crash
writes one row.

## Host API

On an owner scope:

```python
rows = await owner.list_tool_suggestions(kind="skill", agent_id="builder", limit=50)
rows = await owner.list_tool_suggestions(after=rows[-1]["id"], limit=50)   # next page
full = await owner.read_tool_suggestion(rows[0]["id"])
```

Rows are newest first and cover every agent profile of the owner. Filters: `kind`, `agent_id`,
`project_id`, `conversation_id`, `run_id`. A page leaves out `input_schema`, `implementation`,
`code`, `available_tools` and `available_skills`. A suggestion of another owner raises
`UnknownSuggestion`, and another owner's conversation `UnknownConversation`.

Each suggestion also holds the conversation, the run, the agent, project and profile that made
it, and the names of the tools and skills the agent had then.

All of the text is untrusted model output: review it before building anything from it.
`perennial-observer` reads suggestions through this API, links them to the code the agent ran
and records the decision made about each one.

## Events and storage

`tool.suggested` carries `suggestion_id` and `kind`, never the text. Rows are in
`tool_suggestions` and never change. The text may quote the conversation, so deleting a
conversation deletes its suggestions; a fork does not copy them.
