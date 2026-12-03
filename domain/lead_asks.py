"""Recognition and parsing of lead ask states, cards, and options."""

from __future__ import annotations

import hashlib
import re

from domain.question_text import (
    _ALL_BY_ADVICE,
    _CLARIFY_ANSWER,
    _GRILLING_CHOICE,
    _GRILLING_CHOICE_BARE,
    _GRILLING_OPTION,
    _GRILLING_QUESTION,
    _GRILLING_RECOMMEND,
    _GRILLING_RELIST_SUFFIX,
    _GRILLING_SEPARATOR,
    _LEAD_ACTION,
    _LEAD_ASK_BARE_RECOMMEND,
    _LEAD_ASK_EMPTY,
    _LEAD_ASK_LIST,
    _LEAD_ASK_PAREN_RECOMMEND,
    _LEAD_ASK_QUESTION_MA,
    _LEAD_ASK_QUESTION_MARK,
    _LEAD_ASK_RECOMMEND,
    _LEAD_DECISION_LABELS,
    _LEAD_FIRST_QUESTION,
    _LEAD_ISSUE_REF,
    _LEAD_REASON,
    _LEAD_SUGGESTION,
    _LEAD_TASK_SENTENCE,
    _LEGACY_ANSWER_RECOMMEND,
    _LEGACY_MARKER_QUESTION,
    _QUOTED_REPLY,
    _REFERRED_DECISION_LINE,
    _YES_NO_REPLY,
    _grilling_choice_index,
    _grilling_field,
    _grilling_named_options,
    _grilling_option,
    _grilling_relisted,
    _grilling_reply_options,
    _grilling_reply_words,
    _is_pending_heading_line,
    _lead_ask,
    _lead_ask_options,
    _lead_field,
    _lead_pending_head,
    _lead_question_like,
    _lead_referred_head,
    _lead_waiting_head,
    _plain_lead_text,
    _question_key,
    _strip_lead_title,
    extract_question,
    similar_questions,
)

def _block_before_lead_heads(block):
    """Cut a question block where the lead's next list heading begins.

    The numbered items under 「在等你、现在不用回的：」 are not options of the question above them.
    """
    kept = []
    for line in str(block or "").splitlines(keepends=True):
        if (
            _lead_waiting_head(line) is not None
            or _lead_pending_head(line)
            or _lead_referred_head(line)
        ):
            break
        kept.append(line)
    return "".join(kept)


def _grilling_buttons(body, recommend):
    """Buttons and recommended index for a grilling question with no ``回「X」`` word."""
    options = _grilling_named_options(body)
    named_options = bool(options)
    if not options:
        options = [
            option
            for option in (_grilling_option(line) for line in body.splitlines())
            if option
        ]
    if not options:
        return _lead_ask_options(recommend)
    recommended = _grilling_choice_index(recommend, options)
    if (
        named_options
        or _GRILLING_CHOICE.search(recommend)
        or _GRILLING_CHOICE_BARE.search(recommend)
    ):
        recommend_key = ""
    else:
        recommend_key = _question_key(recommend)
    if recommended is None and recommend_key:
        for option_index, option in enumerate(options):
            label = _question_key(option["label"])
            if (
                recommend_key
                and label
                and (
                    recommend == option["label"]
                    or label == recommend_key
                    or recommend_key.startswith(label)
                    or label.startswith(recommend_key)
                )
            ):
                recommended = option_index
                break
    if (
        recommended is None
        and recommend
        and [
            str((option or {}).get("label") or "").strip()
            for option in options
        ] == ["是", "不是"]
    ):
        recommended = 0
    return options, recommended


def _grilling_asks(text, from_at):
    """Parse the question blocks grilling writes in one round."""
    value = str(text or "")
    starts = list(_GRILLING_QUESTION.finditer(value))
    if not starts:
        return _legacy_marker_asks(value, from_at)
    full_by_q = {
        match.group("q"): match
        for match in starts
        if not _grilling_relisted(match)
    }
    asks = []
    seen_q = set()
    for index, match in enumerate(starts):
        relisted = _grilling_relisted(match)
        if relisted and match.group("q") in full_by_q:
            continue
        end = starts[index + 1].start() if index + 1 < len(starts) else len(value)
        block = value[match.end():end]
        separator = _GRILLING_SEPARATOR.search(block)
        if separator:
            block = block[:separator.start()]
        block = _block_before_lead_heads(block)
        recommendation = _GRILLING_RECOMMEND.search(block)
        recommend = ""
        recommend_reason = ""
        body = block
        original_body = (match.group("body_colon") or "").strip()
        inline_recommend = (match.group("inline_recommend") or "").strip()
        if inline_recommend:
            recommend = inline_recommend
        if recommendation:
            recommend = recommendation.group("recommend").strip()
            body = block[:recommendation.start()]
            detail = block[recommendation.end():].strip()
            detail = re.split(
                r"\n(?=[ \t>]*(?:\*\*)?[ \t]*(?:Owner[ \t]*)?"
                r"(?:待你回答|还没回答|还没回|未回答|待回答|要你回))",
                detail,
                maxsplit=1,
            )[0].strip()
            reason = _LEAD_REASON.search(detail)
            recommend_reason = (
                reason.group("value").strip()
                if reason
                else detail.split("\n\n", 1)[0].strip()
            )
            detail_lines = detail.splitlines()
            if any(_is_pending_heading_line(detail_lines, i) for i in range(len(detail_lines))):
                recommend_reason = ""
        rest = body[:recommendation.start()].strip("\n") if recommendation else block
        body = original_body + ("\n\n" + rest.strip() if rest.strip() else "")
        body = body.rstrip()
        title = _GRILLING_RELIST_SUFFIX.sub("", match.group("title").strip())
        question = f"{title}: {body}" if body else f"{title}:"
        if relisted and not recommend:
            suggestion = _LEAD_SUGGESTION.search(original_body)
            if suggestion:
                recommend = suggestion.group(1).strip()
        pro = _grilling_field(body, "好处")
        con = _grilling_field(body, "坏处")
        replies = _grilling_reply_words(recommend)
        if replies:
            options, recommended = _grilling_reply_options(replies)
        else:
            options, recommended = _grilling_buttons(body, recommend)
        ask = _lead_ask(
            question,
            recommend,
            pro,
            con,
            from_at,
            options=options,
            recommended=recommended,
        )
        if ask:
            ask["recommend_reason"] = recommend_reason
            ask["q"] = match.group("q")
            ask["title"] = title
            if relisted:
                ask["relisted"] = True
                ask["first_asked_at"] = from_at
            if ask["q"] in seen_q:
                continue
            seen_q.add(ask["q"])
            asks.append(ask)
    return asks


def _legacy_marker_asks(text, from_at):
    """Parse the older ``❓`` blocks whose recommendation sits in parentheses."""
    starts = list(_LEGACY_MARKER_QUESTION.finditer(text))
    if not starts:
        return None
    asks = []
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        block = text[match.end():end]
        separator = _GRILLING_SEPARATOR.search(block)
        if separator:
            block = block[:separator.start()]
        block = _block_before_lead_heads(block)
        recommend = ""
        recommendation = _LEGACY_ANSWER_RECOMMEND.search(block)
        arrow = _GRILLING_RECOMMEND.search(block)
        if recommendation:
            recommend = recommendation.group("value").strip()
            block = (block[:recommendation.start()] + block[recommendation.end():]).strip()
        elif arrow:
            recommend = arrow.group("recommend").strip()
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        question = _plain_lead_text(match.group("body"))
        if not question:
            question = lines[0] if lines else "需要你回复"
        question = _strip_lead_title(question)
        options = [
            {"label": option.group("label").strip(), "reply": option.group("label").strip()}
            for option in (
                _GRILLING_OPTION.match(line)
                for line in block.splitlines()
            )
            if option
        ]
        ask = _lead_ask(
            question,
            recommend,
            "",
            "",
            from_at,
            options=options or None,
        )
        if ask:
            asks.append(ask)
    return asks


def _action_answer(question):
    return {"label": "做好了", "reply": f"做好了：{question}"}


def _reply_options(question):
    """The choices a lead spelled out in the item, or None when it is prose only."""
    body = str(question or "")
    if _YES_NO_REPLY.search(body):
        return [
            {"label": "是", "reply": "是"},
            {"label": "不是", "reply": "不是"},
        ], None
    if re.match(r"^(?:请(?!回)|麻烦|回我(?:一|两)?声|回我一句|告诉(?:我|Codex|工人))", body):
        return [_action_answer(body)], None
    quoted = _QUOTED_REPLY.search(body)
    if quoted:
        raw = body[quoted.start():]
        value = quoted.group(1).strip()
        if value:
            if _LEAD_ACTION.search(raw) or (
                value in ("好了", "好") and re.search(r"(?:点完|完成后|跑完|填完|做完|之后|以后)", raw)
            ):
                return [_action_answer(body)], None
            return [{"label": value, "reply": value}], 0
    advice = _ALL_BY_ADVICE.search(body)
    if advice:
        value = advice.group(1)
        return [{"label": value, "reply": value}], 0
    if _LEAD_ACTION.search(body):
        return [_action_answer(body)], None
    return None, None


def _pending_lead_asks(text, from_at):
    grilling = _grilling_asks(text, from_at)
    if grilling is not None:
        return grilling
    lines = str(text or "").splitlines()
    asks = []
    index = 0
    while index < len(lines):
        if _lead_referred_head(lines[index]):
            index += 1
            while index < len(lines) and lines[index].strip():
                index += 1
            continue
        if not _lead_pending_head(lines[index]):
            index += 1
            continue

        index += 1
        while index < len(lines) and not lines[index].strip():
            index += 1

        current = None
        current_subitem = False
        current_strict = False
        while index < len(lines):
            line = lines[index]
            match = _LEAD_ASK_LIST.match(line)
            if match:
                if current:
                    asks.append(_lead_ask_item(
                        current,
                        from_at,
                        strict=current_strict and current_subitem,
                    ))
                current = match[1].strip()
                current_subitem = line[:1].isspace()
                current_strict = True
            elif not line.strip():
                break
            elif _lead_pending_head(line):
                if current:
                    asks.append(_lead_ask_item(
                        current,
                        from_at,
                        strict=current_strict and current_subitem,
                    ))
                current = None
                break
            elif current and line[:1].isspace():
                current += " " + line.strip()
                current_strict = False
            else:
                if current:
                    asks.append(_lead_ask_item(
                        current,
                        from_at,
                        strict=current_strict and current_subitem,
                    ))
                current = None
                break
            index += 1
        if current:
            asks.append(_lead_ask_item(
                current,
                from_at,
                strict=current_strict and current_subitem,
            ))
        if index < len(lines) and _lead_pending_head(lines[index]):
            continue
        index += 1
    asks = [ask for ask in asks if ask]
    for index, ask in enumerate(asks, 1):
        if ask.get("kind") != "task":
            continue
        raw = str(ask.pop("_raw", "") or "")
        detail = str(ask.get("explanation") or "").strip()
        context = _lead_task_context(text, raw, detail)
        ask["q"] = f"Q{index}"
        ask["title"] = ask["question"]
        ask["explanation"] = "\n\n".join(part for part in (context, detail) if part)
    return asks


def _lead_task_parts(body):
    """The action sentence shown as a task title, and the rest shown as its note."""
    value = str(body or "").strip()
    match = _LEAD_TASK_SENTENCE.match(value)
    if not match:
        return value.rstrip("。"), ""
    title = match.group(1).strip().rstrip("。")
    rest = match.group(2).strip()
    return title, rest


def _lead_task_context(text, raw, detail=""):
    """Borrow the nearest issue paragraph from the same lead message for a short task."""
    paragraphs = [
        part.strip()
        for part in re.split(r"\n[ \t]*\n+", str(text or ""))
        if part.strip()
    ]
    item_key = _question_key(raw)
    candidates = []
    item_index = None
    for index, paragraph in enumerate(paragraphs):
        plain = _plain_lead_text(re.sub(r"^\s*\d+[.、)]\s*", "", paragraph, flags=re.M))
        if item_key and _question_key(plain).startswith(item_key[:40]):
            item_index = index
        if "现在不用回" in plain or "不用你回答" in plain:
            continue
        refs = _LEAD_ISSUE_REF.findall(paragraph)
        if refs:
            candidates.append((index, paragraph, refs))
    if item_index is None:
        item_index = next(
            (
                index for index, paragraph in enumerate(paragraphs)
                if raw and raw in paragraph
            ),
            0,
        )
    own_refs = set(_LEAD_ISSUE_REF.findall(f"{raw}\n{detail}"))
    matching = [
        item for item in candidates
        if own_refs and own_refs.intersection(item[2])
    ]
    pool = matching or candidates
    if pool:
        _, paragraph, _ = min(pool, key=lambda item: abs(item[0] - item_index))
        return re.sub(r"^\s*\d+[.、)]\s*", "", paragraph, flags=re.M).strip()
    nearest = next(
        (
            paragraph for index, paragraph in sorted(
                enumerate(paragraphs), key=lambda item: abs(item[0] - item_index)
            )
            if index != item_index and "现在不用回" not in _plain_lead_text(paragraph)
        ),
        "",
    )
    return re.sub(r"^\s*\d+[.、)]\s*", "", nearest, flags=re.M).strip()


def _lead_ask_item(raw, from_at, strict=False):
    body = _plain_lead_text(raw).strip().rstrip("")
    if _LEAD_ASK_EMPTY.match(body):
        return None
    numbered = re.match(r"^(\d+)[.、)]\s*(.+)$", body)
    if numbered:
        body = numbered.group(2)
    if re.match(r"^(?:请(?:执行上面|在下面|看下面|等一下)|麻烦看看)", body):
        return None
    if re.search(r"(?:^|[：:]\s*)(?:就是上面这个|同上|如上)(?:[，,。；;]|$)", body):
        return None
    body = re.sub(r"^(?:要定什么|要定的|要定|要决定|要你定)\s*[：:]\s*", "", body)
    body = _strip_lead_title(body)
    if re.match(r"^(?:就是上面这个|同上|如上)", body):
        return None

    recommendation = _LEAD_ASK_PAREN_RECOMMEND.search(body)
    recommend = ""
    if recommendation:
        prefix = (recommendation[1] or "").strip()
        value = (recommendation[2] or recommendation[3] or "").strip()
        recommend = f"{prefix}：{value}" if prefix else value
        body = (body[:recommendation.start()] + body[recommendation.end():]).strip()
    else:
        inline = _LEAD_ASK_RECOMMEND.search(body)
        if inline:
            prefix, value = inline[1].strip(), inline[2].strip()
            recommend = f"{prefix}：{value}" if prefix else value
            body = body[:inline.start()].strip()
        else:
            bare = _LEAD_ASK_BARE_RECOMMEND.search(body)
            if bare:
                recommend = bare[1] + bare[2].strip()
                body = body[:bare.start()].strip()

    options, recommended = _reply_options(body)
    question_match = _LEAD_ASK_QUESTION_MARK.match(body) or _LEAD_ASK_QUESTION_MA.match(body)
    if not question_match:
        title, detail = _lead_task_parts(body)
        if not title:
            return None
        ask = _lead_ask(
            title,
            recommend,
            "",
            "",
            from_at,
            options=[
                {"label": "已做", "reply": "已做"},
                {"label": "自己写", "reply": ""},
            ],
            recommended=None,
        )
        if ask:
            ask["kind"] = "task"
            ask["explanation"] = detail
            ask["_raw"] = body
        return ask
    question = question_match[1].strip() if question_match else body
    con = body[question_match.end():].strip() if question_match else ""
    if not recommend:
        suggestion = _LEAD_SUGGESTION.search(body)
        if suggestion:
            recommend = suggestion.group(1).strip()
            question_end = question_match.end()
            body = (
                body[:question_end]
                + body[suggestion.end():]
            ).strip()
            question_match = (
                _LEAD_ASK_QUESTION_MARK.match(body)
                or _LEAD_ASK_QUESTION_MA.match(body)
            )
            question = question_match[1].strip() if question_match else body
            con = body[question_match.end():].strip() if question_match else ""
    if options is not None:
        return _lead_ask(
            question,
            recommend,
            "",
            con,
            from_at,
            options=options,
            recommended=recommended,
        )
    return _lead_ask(question, recommend, "", con, from_at)


def referred_lead_questions(text):
    """Questions listed under a heading about another project or another agent."""
    lines = str(text or "").splitlines()
    questions = []
    index = 0
    while index < len(lines):
        if not _lead_referred_head(lines[index]):
            index += 1
            continue
        index += 1
        while index < len(lines) and not lines[index].strip():
            index += 1
        while index < len(lines):
            match = _LEAD_ASK_LIST.match(lines[index])
            if not match:
                break
            body = _plain_lead_text(match[1])
            body = _strip_lead_title(body)
            question = _LEAD_ASK_QUESTION_MARK.match(body)
            questions.append(question[1].strip() if question else body)
            index += 1
    return questions


_OWNER_REPLY_WORD = re.compile(
    r"(?P<lead>回我(?:一句|其中一个)?[：:]?|(?<!你)说一句|(?<!你)说|等你回|等你说|或者|或)\s*"
    r"[「『“\"'](?P<word>[^」』”\"'\n]+)[」』”\"']"
)
_OWNER_REPLY_FUTURE = re.compile(
    r"会(?:请|等|叫|提醒)你|之后|以后|之前|到了那一步|再请你"
    r"|才(?:保存|合并|上线|发布|做|执行|开始)|(?:保存|合并|上线|发布|部署|付款|执行)前"
)
_OWNER_REPLY_HEADER = re.compile(r"^(?:只是告诉你，不用回|只是告诉你|需要你回)\s*[：:]?\s*")


def _owner_reply_words(sentence):
    """Fixed words the lead asks the Owner to reply now; clauses about later are skipped."""
    words = []
    asked = False
    for match in _OWNER_REPLY_WORD.finditer(sentence):
        follow = match["lead"] in ("或者", "或")
        if follow and not asked:
            continue
        left = max(sentence.rfind(mark, 0, match.start()) for mark in "，,；;") + 1
        right = min(
            [pos for pos in (sentence.find(mark, match.end()) for mark in "，,；;") if pos != -1]
            or [len(sentence)]
        )
        if _OWNER_REPLY_FUTURE.search(sentence[left:right]):
            continue
        asked = True
        word = match["word"].strip()
        if word and word not in words:
            words.append(word)
    return words


def _owner_reply_asks(text, from_at):
    """Cards for sentences in a 只是告诉你 or 需要你回 reply that ask the Owner for a fixed word now."""
    lines = str(text or "").lstrip().splitlines()
    first = next((line.strip() for line in lines if line.strip()), "")
    if not first.startswith(("只是告诉你", "需要你回")):
        return []
    asks = []
    listed = False
    for line in lines:
        if not line.strip():
            listed = False
            continue
        if _lead_waiting_head(line) is not None or _lead_pending_head(line) or _lead_referred_head(line):
            listed = True
            continue
        if listed:
            continue
        plain = _plain_lead_text(line)
        plain = _OWNER_REPLY_HEADER.sub("", re.sub(r"^\s*\d+[.、)]\s*", "", plain))
        if plain.startswith("在跑：") or _REFERRED_DECISION_LINE.match(plain):
            continue
        for sentence in plain.split("。"):
            words = _owner_reply_words(sentence)
            question = sentence.strip(" ，,；;")
            if not words or not question:
                continue
            key = _question_key(question)
            if any(key == _question_key(ask["question"]) for ask in asks):
                continue
            ask = _lead_ask(
                question,
                "",
                "",
                "",
                from_at,
                options=[{"label": word, "reply": word} for word in words],
                recommended=None,
            )
            ask["ask_id"] = "owner-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
            asks.append(ask)
    return asks


def _with_owner_reply_asks(asks, text, from_at):
    merged = list(asks)
    for ask in _owner_reply_asks(text, from_at):
        if not any(similar_questions(ask["question"], item["question"]) for item in merged):
            merged.append(ask)
    return merged


def lead_ask_state(text, from_at):
    """Whether a lead message owns the current asks and which asks it lists."""
    if not isinstance(text, str):
        return {"fixed": False, "asks": []}
    grilling = _grilling_asks(text, from_at)
    if grilling is not None:
        return {"fixed": True, "asks": grilling}
    lines = text.lstrip().splitlines()
    first_line = next((line.strip() for line in lines if line.strip()), "")
    if first_line.startswith("只是告诉你"):
        asks = _with_owner_reply_asks(_pending_lead_asks(text, from_at), text, from_at)
    elif first_line.startswith("需要你回"):
        body = first_line[len("需要你回"):].lstrip()
        fields = {}
        for line in lines[1:]:
            found = _lead_field(line)
            if found:
                fields[found[0]] = found[1]

        asks = []
        if body.startswith(("：", ":")):
            body = body[1:].strip()
            decision_text = "\n".join([body, *lines[1:]]).strip()
            question = next(
                (fields[label] for label in _LEAD_DECISION_LABELS
                 if fields.get(label) and _lead_question_like(fields[label])),
                "",
            )
            if not question:
                first = _LEAD_FIRST_QUESTION.match(body)
                question = first[1].strip() if first else ""
            if not question and _lead_question_like(body):
                question = body
            options, recommended = _reply_options(body)
            if not question and options is not None:
                question = body
            ask = _lead_ask(
                question,
                (
                    fields.get("建议", "")
                    or (_LEAD_SUGGESTION.search(decision_text) or [None, ""])[1].strip()
                ),
                fields.get("好处", ""),
                fields.get("坏处", ""),
                from_at,
                options=options,
                recommended=recommended,
            )
            if ask and not any(
                similar_questions(ask["question"], item["question"]) for item in asks
            ):
                if fields.get("好处", "").strip() and not ask.get("pro"):
                    ask["recommend_reason"] = fields["好处"].strip()
                asks.append(ask)
        for extra in _pending_lead_asks(text, from_at):
            if (
                extra
                and not any(
                    similar_questions(extra["question"], referred)
                    for referred in referred_lead_questions(text)
                )
                and not any(similar_questions(extra["question"], item["question"]) for item in asks)
            ):
                extra["relisted"] = True
                asks.append(extra)
        asks = _with_owner_reply_asks(asks, text, from_at)
    else:
        return {"fixed": False, "asks": []}
    return {"fixed": True, "asks": asks}


def parse_lead_asks(text, from_at):
    """Parse one fixed-format lead reply into answer cards without calling a model."""
    return lead_ask_state(text, from_at)["asks"]


def lead_waits_for_owner(text):
    """Whether the lead's latest reply says it is waiting for the Owner.

    This deliberately ignores the pane status and whether a brief exists.
    """
    if not isinstance(text, str) or not text.strip():
        return False
    lines = text.lstrip().splitlines()
    first_line = next((line.strip() for line in lines if line.strip()), "")
    if first_line.startswith("需要你回"):
        return True
    if _owner_reply_asks(text, ""):
        return True
    if _LEGACY_MARKER_QUESTION.search(text):
        return True
    if not extract_question(text) and not any(
        _lead_pending_head(line) and _pending_head_has_items(lines, index)
        for index, line in enumerate(lines)
    ):
        return False
    return any(
        _lead_pending_head(line) and _pending_head_has_items(lines, index)
        for index, line in enumerate(lines)
    )


def _pending_head_has_items(lines, index):
    index += 1
    while index < len(lines) and not lines[index].strip():
        index += 1
    while index < len(lines):
        match = _LEAD_ASK_LIST.match(lines[index])
        if not match:
            return False
        body = _plain_lead_text(match[1])
        if body:
            head = _strip_lead_title(body).rstrip("：:")
            if not _LEAD_ASK_EMPTY.match(body) and not _lead_pending_head(head):
                return True
        index += 1
    return False


def asks_again(text):
    """Whether the lead explicitly asked to revisit an earlier decision."""
    value = str(text or "")
    return "重新问" in value or "再确认一次" in value


def is_clarification_answer(text):
    """The clarification request is not an answer and must not suppress the card."""
    return str(text or "").strip().startswith(_CLARIFY_ANSWER[:12])
