"""Fork configuration: which roles run on which provider.

The fork is on when ``config["fork"]`` is truthy or ``TRADINGAGENTS_FORK`` is
1/true/yes/on. The role map is DEFAULT_ROLE_MAP, overlaid by
``config["fork"]["roles"]``, overlaid by ``TRADINGAGENTS_ROLE_<ROLE>=provider:model[:effort]``.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .roles import DEFAULT_ROLE_MAP, ROLES, RoleSpec

ENV_FLAG = "TRADINGAGENTS_FORK"
ENV_ROLE_PREFIX = "TRADINGAGENTS_ROLE_"
_TRUE = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class ForkConfig:
    roles: dict[str, RoleSpec]


def parse_spec_string(text: str, where: str) -> RoleSpec:
    """``provider:model[:effort]`` -> RoleSpec; ValueError naming ``where`` when malformed."""
    parts = [p.strip() for p in str(text).strip().split(":")]
    if not 2 <= len(parts) <= 3 or not parts[0] or not parts[1] or (len(parts) == 3 and not parts[2]):
        raise ValueError(f"{where}: expected 'provider:model[:effort]', got {text!r}")
    return RoleSpec(parts[0].lower(), parts[1], parts[2] if len(parts) == 3 else None)


def _parse_value(value, where: str) -> RoleSpec:
    if isinstance(value, RoleSpec):
        return value
    if isinstance(value, str):
        return parse_spec_string(value, where)
    if isinstance(value, Mapping):
        if not value.get("provider") or not value.get("model"):
            raise ValueError(f"{where}: needs 'provider' and 'model', got {dict(value)!r}")
        fallback = tuple(_parse_value(f, f"{where} fallback") for f in value.get("fallback") or ())
        return RoleSpec(str(value["provider"]).lower(), str(value["model"]), value.get("effort") or None, fallback)
    raise ValueError(f"{where}: unsupported role value {value!r}")


def _role_name(raw: str, where: str) -> str:
    role = raw.strip().lower()
    if role not in ROLES:
        raise ValueError(f"{where}: unknown role '{role}'; roles are {', '.join(ROLES)}")
    return role


def load_fork_config(config: Mapping, environ: Mapping[str, str]) -> ForkConfig | None:
    """The fork's role map, or None when the fork is off."""
    fork = config.get("fork")
    flag = str(environ.get(ENV_FLAG, "")).strip().lower() in _TRUE
    if not fork and not flag:
        return None
    roles = dict(DEFAULT_ROLE_MAP)
    for raw, value in ((fork or {}).get("roles") or {}).items():
        role = _role_name(str(raw), "config['fork']['roles']")
        roles[role] = _parse_value(value, f"config['fork']['roles']['{role}']")
    for name, value in environ.items():
        if not name.upper().startswith(ENV_ROLE_PREFIX) or not str(value).strip():
            continue   # a blank value is "unset"
        role = _role_name(name[len(ENV_ROLE_PREFIX):], name)
        override = parse_spec_string(value, name)
        roles[role] = RoleSpec(override.provider, override.model, override.effort, roles[role].fallback)
    return ForkConfig(roles=roles)


def validate_chatgpt_models(role_map: Mapping[str, RoleSpec], list_models: Callable | None = None) -> list[str]:
    """Problems (one string each) for chatgpt model ids the plan's model list does not offer.

    ``list_models`` returns ``[(name, id)]`` like ``chatgpt_auth.list_models`` (one read-only call).
    """
    if list_models is None:
        from tradingagents.llm_clients.chatgpt_auth import list_models
    available = {model_id for _, model_id in list_models()}
    problems = []
    for role, spec in role_map.items():
        for candidate in (spec, *spec.fallback):
            if candidate.provider == "chatgpt" and candidate.model not in available:
                problems.append(f"{role}: chatgpt model '{candidate.model}' is not in the plan's model list")
    return problems
