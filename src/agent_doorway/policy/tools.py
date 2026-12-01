"""Tool decisions as pure functions: which tools a team may offer, and whether a model's call holds.

Function tools (declared by the client, run by the client) are restricted only when the team has a
``tools`` list; MCP tools (run by the gateway, phase 5b) are deny-by-default instead, see
``decide.tool_allowed``. Policy names use dots (``orders.lookup``); function names can't contain
dots, so the first ``__`` in a function name stands for one (``orders__lookup``).
"""

from collections.abc import Iterable, Mapping
from fnmatch import fnmatchcase

from agent_doorway.policy.decide import ALLOW, Decision
from agent_doorway.policy.model import Policy
from agent_doorway.policy.safe_schema import SchemaProblem, first_error
from agent_doorway.providers.base import ToolCall, ToolDef


def tool_policy_name(name: str) -> str:
    """``orders__lookup`` -> ``orders.lookup``; a name without ``__`` is used as it is."""
    return name.replace("__", ".", 1)


def _team_patterns(policy: Policy, team_slug: str) -> tuple[str, ...] | None:
    team = policy.teams.get(team_slug)
    return team.tools if team is not None else None


def _team_allows(patterns: tuple[str, ...], name: str) -> bool:
    policy_name = tool_policy_name(name)
    return any(fnmatchcase(policy_name, pattern) for pattern in patterns)


def declared_tools_allowed(
    policy: Policy, tenant_slug: str, team_slug: str, tools: Iterable[ToolDef]
) -> Decision:
    patterns = _team_patterns(policy, team_slug)
    if patterns is None:
        return ALLOW  # no list: the gateway doesn't run function tools, so it doesn't restrict them
    for tool in tools:
        if not _team_allows(patterns, tool.name):
            message = f"Tool {tool.name!r} is not allowed for team {tenant_slug}/{team_slug}."
            return Decision(False, f"teams.{team_slug}.tools", message)
    return ALLOW


def check_tool_call(
    call: ToolCall,
    declared: Mapping[str, ToolDef],
    policy: Policy,
    tenant_slug: str,
    team_slug: str,
) -> Decision:
    """A model's tool call is passed on only if the tool was declared, its arguments match the
    tool's schema, and the team may use it. Messages name the tool and the failing place in the
    arguments, never an argument's value."""
    tool = declared.get(call.name)
    if tool is None:
        message = f"The model called tool {call.name!r}, which the request did not declare."
        return Decision(False, "output.tool_not_declared", message)
    try:
        error = first_error(tool.input_schema, call.arguments)
    except SchemaProblem as problem:
        # Fail closed: a schema that can't be applied safely can't vouch for a call.
        message = f"The schema of tool {call.name!r} can't be applied safely ({problem})."
        return Decision(False, "output.tool_schema", message)
    if error is not None:
        # The place in the schema, never in the arguments: an argument's key can be data too.
        place = "/".join(str(part) for part in list(error.schema_path)[:-1]) or "(root)"
        where = f"schema {place} fails {str(error.validator)!r}"
        message = f"The model's call to tool {call.name!r} has invalid arguments: {where}."
        return Decision(False, "output.tool_arguments", message)
    patterns = _team_patterns(policy, team_slug)
    if patterns is not None and not _team_allows(patterns, call.name):
        message = f"Tool {call.name!r} is not allowed for team {tenant_slug}/{team_slug}."
        return Decision(False, f"teams.{team_slug}.tools", message)
    return ALLOW
