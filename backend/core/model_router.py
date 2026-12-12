import re
from dataclasses import dataclass
from math import log1p, sqrt

from sqlalchemy import select

from backend.database.models import ModelStepStats
from worker.adapters import CLI_PROVIDERS

from .council import STEP_LINE, is_compact_plan, scheduled_steps
from .model_performance import model_key, upsert


FAST = {"flash", "mini", "nano", "lite", "haiku", "fast", "turbo"}
ARCHITECT = {"sol", "codex", "opus", "sonnet", "pro", "o1", "o3", "o4", "r1", "reasoner"}
LOCAL = {"local", "local_api", "ollama", "lmstudio", "lm_studio"}
HIGH = re.compile(
    r"\b(?:architect\w*|migrat\w*|schema|security|auth(?:entication|orization)?|"
    r"integrat\w*|concurren\w*|orchestrat\w*|database design|business logic|"
    r"архитектур\w*|миграц\w*|схем\w*\s+бд|безопасност\w*|аутентификац\w*|"
    r"авторизац\w*|интеграц\w*|бизнес[- ]логик\w*|проектирован\w*\s+(?:бд|баз\w* данных))\b",
    re.I,
)
ROUTINE = re.compile(
    r"\b(?:ui|css|templates?|fixtures?|seeds?|docs|documentation|crud|tests?|"
    r"шаблон\w*|стил[иейя]\w*|фикстур\w*|документац\w*|тест\w*|сидирован\w*)\b", re.I,
)
JS_COMPLEX = re.compile(
    r"\b(?:state|timers?|settimeout|setinterval|countdown|websockets?|fetch|"
    r"api|состояни\w*|таймер\w*|вебсокет\w*)\b", re.I,
)
REVIEW = re.compile(
    r"^\s*(?:финальн\w*\s+(?:при[её]мк\w*|проверк\w*|ревью)|"
    r"при[её]мк\w*|(?:проверить|проверь|проверка|сверить|сверка|ревью)\s+(?:результат\w*|проект\w*)|"
    r"(?:final|cross-model)\s+(?:acceptance|review|verification|checks?)|acceptance review)\b", re.I,
)


@dataclass(frozen=True)
class ModelCapability:
    tier: int
    base: float
    routine_base: float
    adjustment: float
    exploration_bonus: float
    unreliable: bool = False


def score_model_capability(model_name, provider_type, db_stats, *, total_runs=None):
    model_name = model_name.lower().rsplit("/", 1)[-1]
    tags = set(re.findall(r"[a-z0-9]+", model_name))
    tier, base, routine = 2, 0.65, 0.65
    if provider_type.lower() not in LOCAL:
        if tags & FAST:
            tier, base, routine = 3, 0.45, 0.90
        elif tags & ARCHITECT or re.search(r"\bgpt[-_. ]?[56](?!\d)", model_name):
            tier, base, routine = 1, 0.85, 0.85
    runs = db_stats.runs if db_stats else 0
    successes = db_stats.clean_successes if db_stats else 0
    # Four prior observations keep the first outcome from dominating the profile.
    adjustment = 0.4 * (successes - runs * base) / (runs + 4)
    exploration = 0.0
    if tier == 2 and runs < 5:
        observations = max(5, runs, total_runs or 0)
        exploration = min(0.10, 0.05 * sqrt(2 * log1p(observations) / (runs + 1)))
    # Use the same four prior observations. Let exploration finish before demotion.
    reliability = (successes + 4 * base) / (runs + 4)
    return ModelCapability(tier, base, routine, adjustment, exploration, runs >= 5 and reliability < 0.5)


def estimate_step_complexity(step_title, step_description, target_files):
    if REVIEW.match(step_title or "") or REVIEW.match(step_description or ""):
        return "review"
    paths = [target_files] if isinstance(target_files, str) else target_files or ()
    paths = " ".join(path.replace("\\", "/") for path in paths)
    description = f"{step_title or ''} {step_description or ''}"
    if re.search(r"\.[cm]?js(?=$|[ ,`])", paths, re.I) and JS_COMPLEX.search(description):
        return "high"
    if HIGH.search(f"{description} {paths.replace('_', ' ')}") or re.search(
        r"(?:^|[ /])(?:alembic|auth|security)(?:[/. ]|$)", paths, re.I,
    ):
        return "high"
    if ROUTINE.search(description) or re.search(
        r"(?:^|[ /])(?:templates?|tests?|fixtures|seeds?|docs|static)(?:[/_ ]|$)|"
        r"\.(?:css|scss|sass|less|html?|jinja2?|j2|[cm]?js|md|rst)(?: |$)", paths, re.I,
    ):
        return "routine"
    return "standard"


def step_model_key(agent):
    return model_key(agent.provider, agent.model, agent.settings)


async def record_step_result(session, agent, clean):
    row = ModelStepStats
    insert = upsert(session, row).values(model_key=step_model_key(agent), runs=1, clean_successes=int(clean))
    await session.execute(insert.on_conflict_do_update(
        index_elements=[row.model_key],
        set_={"runs": row.runs + 1, "clean_successes": row.clean_successes + int(clean)},
    ))


def assign_reviewer(plan, active, last_review):
    steps = scheduled_steps(plan)
    replace = last_review and len(steps) > 1
    implementer = steps[-2 if replace else -1][0]
    reviewers = [
        item.name for item in active if item.name != implementer
        and item.agent_role_type != "image_gen" and item.provider.lower() not in CLI_PROVIDERS
    ]
    if not reviewers:
        raise ValueError("Для отдельного ревью нужен второй API-агент.")
    if replace:
        if steps[-1][0] in reviewers:
            return plan
        match = list(STEP_LINE.finditer(plan))[-1]
        return plan[:match.start(1)] + reviewers[0] + " " + plan[match.end(1):]
    return (f"{plan.rstrip()}\n- [loomis] @{reviewers[0]} | - | "
            "Проверить результат по критериям плана, без правок файлов.")


async def route_plan(session, plan, agents, text_names):
    candidates = [agent for agent in agents if agent.name in text_names]
    if not candidates:
        return plan
    keys = {agent.name: step_model_key(agent) for agent in candidates}
    rows = await session.scalars(select(ModelStepStats).where(ModelStepStats.model_key.in_(set(keys.values()))))
    history = {row.model_key: row for row in rows}
    total_runs = sum(row.runs for row in history.values())
    profiles = {
        agent.name: score_model_capability(agent.model, agent.provider, history.get(keys[agent.name]),
                                           total_runs=total_runs)
        for agent in candidates
    }
    routed = assign_plan_steps(plan, profiles, {agent.name for agent in agents if agent.agent_role_type == "image_gen"})
    if routed != plan and routed.startswith("# Очередь исполнителей\n\n"):
        _, _, body = routed.split("\n\n", 2)
        roster = "\n".join(f"{index}. {agent.name}" for index, agent in enumerate(agents, 1))
        return f"# Очередь исполнителей\n\n{roster}\n\n{body}"
    return routed


def assign_plan_steps(plan, profiles, artists=()):
    steps = list(STEP_LINE.finditer(plan))
    if not steps or not profiles:
        return plan
    counts = dict.fromkeys(profiles, 0)
    uniform = len({profile.tier for profile in profiles.values()}) == 1
    last = steps[-1]
    final_review = (REVIEW.match(last[3].strip()) or (is_compact_plan(plan) and len(steps) == 2))
    fast_used = False

    def rank(name, complexity, current):
        profile = profiles[name]
        balance = (not profile.unreliable, -counts[name]) if uniform else (not profile.unreliable,)
        if complexity in {"high", "review"}:
            return (*balance, -profile.tier, profile.base + profile.adjustment, -counts[name], name == current)
        if complexity == "routine":
            return (*balance, profile.tier, profile.routine_base + profile.adjustment, -counts[name], name == current)
        # Medium work favors balanced capability while leaving room for measured reliability.
        standard_base = {1: 0.70, 2: profile.base, 3: 0.67}[profile.tier]
        return (*balance, standard_base + profile.adjustment + profile.exploration_bonus,
                -counts[name], name == current)

    def replace(match):
        nonlocal fast_used
        current = match[1].strip()
        if current in artists:
            return match[0]
        review = match.start() == last.start() and final_review
        complexity = "review" if review else estimate_step_complexity("", match[3], match[2].strip())
        if complexity == "review" and not review:
            complexity = "standard"
        if review and not fast_used and not uniform and current in profiles and not profiles[current].unreliable:
            name = current
        else:
            name = max(profiles, key=lambda name: rank(name, complexity, current))
        if not review:
            fast_used |= profiles[name].tier == 3
        counts[name] += 1
        return match[0] if name == current else f"- [loomis] @{name} |{match[2]}|{match[3]}"

    routed = STEP_LINE.sub(replace, plan)
    strong = [name for name, profile in profiles.items() if profile.tier < 3]
    compact = is_compact_plan(plan) and len(steps) == 1 and len(profiles) > 1
    if (fast_used and strong and (not final_review or last[1].strip() in artists)) or compact:
        reviewer = max(strong if fast_used and strong else profiles, key=lambda name: rank(name, "review", ""))
        routed = (f"{routed.rstrip()}\n- [loomis] @{reviewer} | - | "
                  "Проверить результат по критериям плана, без правок файлов.")
    return routed
