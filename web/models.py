"""Model configuration, stats and options response."""

import time

import infer
from store import tracker as store_tracker


def _available_models_with_stats(tracker, job=None, models=None, now=None):
    models = [dict(m) for m in (models if models is not None else infer.available_models())]
    llm = tracker.llm or {}
    stats = llm.get("by_model", {}) if job is None else (llm.get("by_job") or {}).get(job, {})
    now = time.time() if now is None else now
    for m in models:
        bm = stats.get(m["id"]) or {}
        timed_calls = bm.get("timed_calls", 0)
        seconds = bm.get("seconds", 0.0)
        m["avg_seconds"] = round(seconds / timed_calls, 1) if timed_calls > 0 else None
        m["failed"] = bm.get("failed", 0)
        # 近 24 小时失败（#1076）: the count, and the reason of the latest one when there is any. The rows are copies
        # of the list above, which may already carry a reason from another job, so the old one is dropped first.
        m.pop("last_error", None)
        recent = store_tracker.failures_within(llm, m["id"], now, job)
        m["failed_24h"] = len(recent)
        if recent:
            m["last_error"] = max(recent, key=lambda r: r["at"])["error"]
    return models


def _tidy_model(choice):
    """The model 润色 uses: model_choice["tidy"] when it names one, else Haiku (#566, #649)."""
    raw = choice.get("tidy") if isinstance(choice, dict) else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else "claude:haiku"


def _tidy_board_names(snap, board_view):
    """The names the board knows right now, for the tidy check (#694): projects, their leads, and every agent.
    Whatever is missing is skipped; the check only asks for the names the Owner actually said."""
    names = [agent.get("name") for agent in (snap or {}).get("agents") or () if isinstance(agent, dict)]
    for project in (board_view or {}).get("projects") or ():
        if not isinstance(project, dict):
            continue
        lead = project.get("lead") if isinstance(project.get("lead"), dict) else {}  # copy-ok: 接口字段
        names.extend((project.get("name"), project.get("label"), lead.get("name")))
    return [name for name in names if isinstance(name, str) and name.strip()]


def direct_without_list():
    """What a call needs to know of the direct endpoint (#2602): whether a usable config exists. The proxy's list is not
    read, so no chosen ``direct:*`` is judged gone by it; a model the proxy does not know fails the call, and the
    fallback takes over."""
    return {"configured": infer.direct_config() is not None, "listed": False, "models": [], "error": None}


def _direct_gone(model, direct):
    """Whether a chosen ``direct:*`` is not called now: the config is gone, or the proxy's list, read successfully,
    no longer has it (#2602). A list that could not be read says nothing: the choice stays."""
    if not (isinstance(model, str) and model.startswith("direct:")):
        return False
    if not direct.get("configured"):
        return True
    return bool(direct.get("listed")) and model not in {m["id"] for m in direct.get("models") or ()}


def _tidy_model_in_effect(choice, direct):
    """(model, direct_missing): the model 润色 really uses. ``direct`` is ``infer.direct_listing()`` or
    ``direct_without_list()``. A chosen direct model that is gone (``_direct_gone``) is not called; the default is used
    until it is back (#671, #2602)."""
    model = _tidy_model(choice)
    if _direct_gone(model, direct):
        return "claude:haiku", True
    return model, False


def _model_in_effect(model, direct, default):
    """(model, direct_missing) for any job (#1420): the same rule as 润色 — a chosen direct model that is gone is not
    called, and the job's own default is shown until it is back."""
    if _direct_gone(model, direct):
        return default, True
    return model, False


def _direct_offered(direct, choice):
    """The direct items the dropdowns offer. A list that was read is offered as it is. When it cannot be read, the
    config's own model is offered with every direct model a job has chosen, so a kept choice still shows as itself."""
    models = list(direct.get("models") or ())
    if not direct.get("configured") or direct.get("listed"):
        return models
    names = {m["name"] for m in models}
    for job in MODEL_JOBS:
        chosen = choice.get(job)
        if isinstance(chosen, str) and chosen.startswith("direct:") and infer.direct_name_ok(chosen[len("direct:"):]):
            names.add(chosen[len("direct:"):])
    return [{"id": f"direct:{n}", "provider": "direct", "name": n} for n in sorted(names)]


# Every job a model choice can be saved for (#649). Outcomes and the asks split use the summaries choice.
MODEL_JOBS = ("brief", "replies", "titles", "summaries", "tasks", "tidy", "fallback")

JOB_LABELS = {
    "brief": "领队简报",
    "replies": "回复概括",
    "titles": "通俗标题",
    "summaries": "工单摘要",
    "tasks": "任务推断",
    "tidy": "润色",
    "fallback": "备用模型",
}


def revert_direct_choices(tracker):
    """Clear every job's choice of a direct endpoint, so each goes back to the model it uses when nothing is set
    (#1420). Returns ``[{"job", "label"}]`` for the jobs that were on direct, in panel order. The caller holds the
    lock and saves the tracker."""
    reverted = []
    for job in MODEL_JOBS:
        chosen = tracker.model_choice.get(job)
        if isinstance(chosen, str) and chosen.startswith("direct:"):
            tracker.model_choice.pop(job, None)
            tracker.model_choice_at.pop(job, None)
            reverted.append({"job": job, "label": JOB_LABELS[job]})
    return reverted


def _models_response(tracker, choice=None, direct=None):
    """The model settings panel's reply. ``direct`` is ``infer.direct_listing()``, read by the caller outside
    poller.lock (#2602: it asks the proxy); read here when not given."""
    choice = dict(choice if choice is not None else tracker.model_choice)
    # The direct endpoint (#671, #1420) is offered to every job while its config file exists; its models are the
    # proxy's own list, read live (#2602).
    direct = infer.direct_listing() if direct is None else direct
    offered = _direct_offered(direct, choice)
    available = _available_models_with_stats(tracker)
    brief_raw = choice.get("brief", "claude:haiku")
    brief_model, brief_missing = _model_in_effect(brief_raw, direct, "claude:haiku")
    if "replies" in choice:
        replies_model, replies_missing = _model_in_effect(choice["replies"], direct, brief_model)
    else:
        replies_model, replies_missing = brief_model, brief_missing
    titles_model, titles_missing = _model_in_effect(choice.get("titles", "claude:haiku"), direct, "claude:haiku")
    summaries_model, summaries_missing = _model_in_effect(choice.get("summaries", "claude:haiku"), direct, "claude:haiku")
    tasks_model, tasks_missing = _model_in_effect(choice.get("tasks", "claude:haiku"), direct, "claude:haiku")
    tidy_model, tidy_missing = _tidy_model_in_effect(choice, direct)
    definitions = {
        "brief": (brief_model, "根据领队的对话生成项目简报", brief_missing),
        "replies": (replies_model, "概括 agent 的最新回复；未单独设置时与领队简报相同", replies_missing),
        "titles": (titles_model, "把工单标题译成中文，并改写为通俗标题", titles_missing),
        "summaries": (summaries_model, "概括单项工单", summaries_missing),
        "tasks": (tasks_model, "根据 agent 的对话推断当前任务", tasks_missing),
        "tidy": (tidy_model, "发送前把输入框里的原话整理成一条消息", tidy_missing),
    }
    jobs = {}
    for job, (model, note, missing) in definitions.items():
        jobs[job] = {
            "label": JOB_LABELS[job],
            "note": note,
            "model": model,
            "available": _available_models_with_stats(tracker, job, models=available + offered),
        }
        if missing:
            jobs[job]["direct_missing"] = True
    # #701: until a fallback is chosen, the default is another channel. The uses running on the same model are named
    # under the row, so the Owner sees where a failure has nothing else to fall back to. 润色 is left out: the
    # row's note already says it does not use the fallback.
    default_fallback = infer.default_fallback(available)
    fallback_model, fallback_missing = _model_in_effect(choice.get("fallback") or default_fallback, direct, default_fallback)
    same_as = [JOB_LABELS[job] for job, (model, _note, _missing) in definitions.items() if job != "tidy" and model == fallback_model]
    jobs["fallback"] = {
        "label": JOB_LABELS["fallback"],
        "note": "以上用途所选模型失败时改用这个模型重做，润色除外",
        "model": fallback_model,
        "available": available + _available_models_with_stats(tracker, models=offered),
        "same_as": same_as,
    }
    if fallback_missing:
        jobs["fallback"]["direct_missing"] = True
    view = infer.direct_view()
    if direct.get("configured") and direct.get("error"):
        view["list_error"] = direct["error"]
    return {"jobs": jobs, "available": available, "default": "claude:haiku", "direct": view}

_exported = (_available_models_with_stats, _tidy_model, _tidy_board_names, direct_without_list, _tidy_model_in_effect, _model_in_effect, revert_direct_choices, JOB_LABELS, MODEL_JOBS, _models_response)
