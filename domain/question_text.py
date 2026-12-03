"""Text parsing, pattern extraction and similarity calculation for questions."""

from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher

QUESTION = re.compile(r"[？?][\s*_`）)]*$|要你(决定|定|确认|选|拍板)|需要你(决定|确认|选|回答|拍板)|等你(决定|确认|拍板|回复)"
                      r"|请你?(决定|确认|选择|回答|拍板)|要不要|可以吗|好吗|行吗|对吗", re.M)
# Imperative hand-offs are requests even without a question mark.
REQUEST = re.compile(
    r"告诉(?:我|我们)|跟(?:我|我们)说|说一声|你来(?:决定|定|选)|需要你的(?:决定|选择)"
    r"|\b(?:let me know|tell me)\b",
    re.I,
)
NEGATED_DECISION = re.compile(
    r"(?:没有|没什么|无需|无须|不需要|不用|不必)"
    r"[^。！？!?\n；;，,]{0,20}?(?:要你|需要你|你)?(?:决定|拍板|确认|选择|回答|选|定)"
)
NEGATED_REQUEST = re.compile(
    r"(?:不用|无需|无须|不需要|不必|没有|别)"
    r"[^。！？!?\n；;，,]{0,24}?(?:告诉(?:我|我们)?|跟(?:我|我们)说|说一声|你来(?:决定|定|选)|你的(?:决定|选择))"
    r"|\b(?:do not|don't|no need to|you don't need to|you do not need to)\s+(?:tell me|let me know)\b[^.!?\n]*[.!?]?",
    re.I,
)
# "Default to A; if you don't answer in 30 minutes, do A" is an explicit hand-off even without a question mark.
DECISION_TEMPLATE = re.compile(
    r"(?:默认[^。！？!?\n]{0,100})?(?:不回复|未回复|没回复)"
    r"[^。！？!?\n]{0,80}(?:按|照|执行|办)"
)
NON_PROSE = re.compile(
    r"```.*?(?:```|\Z)|^\s{0,3}#{1,6}\s.*$|^\s*>.*$|`[^`\n]*`",
    re.M | re.S,
)


def _last_reply_segment(text):
    text = text.strip()
    paragraphs = re.split(r"\n[ \t]*\n+", text)
    if len(paragraphs) > 1:
        return paragraphs[-1]
    lines = [line for line in text.splitlines() if line.strip()]
    return "\n".join(lines[-3:])


def asks_user(text):
    """Does the end of this reply ask the user something, or only report?

    Only the last paragraph counts. If there are no blank lines, use the last
    three lines so questions in earlier code, headings and quoted context do
    not turn a finished report into a decision.
    """
    if not text:
        return False
    tail = _last_reply_segment(text)
    if not tail:
        return False
    tail = NON_PROSE.sub("", tail)
    if not tail.strip():
        return False
    if DECISION_TEMPLATE.search(tail):
        return True
    tail = NEGATED_DECISION.sub("", tail)
    tail = NEGATED_REQUEST.sub("", tail)
    return QUESTION.search(tail) is not None or REQUEST.search(tail) is not None


def strip_markdown(text):
    """Strip markdown formatting from text while preserving words."""
    if not text:
        return ""
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    text = re.sub(r"^\s*>.*$", "", text, flags=re.M)
    text = re.sub(r"https?://[^\s)\]}>\"'`]+", "", text)
    text = re.sub(r"`[^`\n]*`", lambda m: m.group(0).replace("?", "").replace("？", ""), text)
    text = re.sub(r"`([^`\n]*)`", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"\*([^*]+)\*", r"\1", text)
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"_([^_]+)_", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    return text.strip()


def extract_question(text):
    """Find the last sentence ending with a question mark in text, strip excluded constructs, and truncate to 60 chars."""
    if not text:
        return None
    cleaned = "\n".join(
        line for line in strip_markdown(text).splitlines()
        if not _REFERRED_DECISION_LINE.match(line.strip())
    )
    cleaned = _strip_quoted_spans(cleaned)
    raw_sentences = re.split(r"(?<=[。！？!?；;\n])", cleaned)
    questions = []
    for s in raw_sentences:
        s = s.strip()
        if not s:
            continue
        if re.search(r"[？?][」”’'）)]*$", s):
            questions.append(s)
    if not questions:
        return None
    q = questions[-1].strip()
    if len(q) > 60:
        q = q[:60] + "…"
    return q


_REFERRED_DECISION_LINE = re.compile(
    r"^(?:已经?开(?:\s+)?#\d+|已做|回答\s+Q\d+)\s*←?\s*[「“\"]"
)
_QUOTED_SPAN = re.compile(r"「[^」\n]*」|“[^”\n]*”|\"[^\"\n]*\"")


def _strip_quoted_spans(text):
    return _QUOTED_SPAN.sub("", text)


_LEAD_ASK_LABELS = ("要定什么", "要定的", "要定", "要决定", "要你定", "建议", "好处", "坏处")
_LEAD_DECISION_LABELS = ("这次要定的事", "要定的事", "要定什么", "要定的", "要定", "要决定", "要你定")
_LEAD_ASK_LIST = re.compile(r"^\s*(?:\d+[.、)]|[-*+])\s+(.+)$")
_LEAD_PENDING_HEAD = re.compile(
    r"^(?:Owner\s*|你)?(?:待你回答|还没回答(?:或还没做的事)?|还没回|未回答|待回答|要你回)"
    r"(?:的问题|的(?:两件事|事)|的事|的)?(?:（[^）]*）|\([^)]*\))?\s*[：:]$"
)
_LEAD_ASK_QUESTION_MARK = re.compile(r"^(.+?[？?])")
_LEAD_ASK_QUESTION_MA = re.compile(r"^(.+?吗)")
_OWNER_ANSWER = re.compile(
    r"^\s*回答\s*(?:(?P<q>Q\d+)\s*)?「(?P<question>.+?)」[：:]\s*(?P<answer>.*)$",
    re.S,
)
_OWNER_ANSWER_LINE = re.compile(
    r"^\s*回答\s*(?:(?P<q>Q\d+)\s*)?「(?P<question>.+?)」[：:]\s*(?P<answer>.*)$",
)
_CLARIFY_ANSWER = "没看懂，请按 要定什么→建议→好处→坏处 重新问，并说明选是和选不是各会发生什么。"
_LEAD_ASK_RECOMMEND = re.compile(r"建议\s*([^：:\n]{0,6})\s*[：:]\s*(.*)$")
_LEAD_ASK_BARE_RECOMMEND = re.compile(r"建议\s*[「“\"']?(不是|是)[」”\"']?(.*)$")
_LEAD_ASK_PAREN_RECOMMEND = re.compile(
    r"[（(]\s*建议\s*(?:([^：:\n）)]{0,6})\s*[：:]\s*([^）)]*)|(不是|是))\s*[）)]"
)
_LEAD_ASK_EMPTY = re.compile(r"^(?:暂无|没有|无|暂时没有)(?:[。；;，,\s]|$)")
_LEAD_ISSUE_REF = re.compile(r"#(\d+)")
_LEAD_TASK_SENTENCE = re.compile(r"^(.+?[。！？!?])(.*)$", re.S)
_LEAD_REFERRED_WORDS = ("还在等你处理的事", "别的项目", "其他项目", "不是问我")
_LEAD_FIRST_QUESTION = re.compile(r"^(.+?[？?])")
_GRILLING_RELIST_DATE = r"[（(]\s*\d{1,2}-\d{1,2}\s*起\s*[）)]"
_GRILLING_QUESTION = re.compile(
    r"^[ \t]*❓[ \t]+\*\*(?P<q>Q\d+)\*\*[ \t]+-[ \t]+\*\*(?P<title>.+?)\*\*"
    rf"(?:[ \t]*(?P<outside_date>{_GRILLING_RELIST_DATE}))?"
    r"(?:[ \t]*[：:][ \t]*(?P<body_colon>.*)"
    r"|[ \t]*(?:➡️[ \t]*(?P<inline_recommend>.*))?$)",
    re.M,
)
_GRILLING_RELIST_SUFFIX = re.compile(r"\s*" + _GRILLING_RELIST_DATE + r"\s*$")
_GRILLING_RECOMMEND = re.compile(r"^[ \t]*➡️[ \t]*(?P<recommend>.*)$", re.M)
_GRILLING_CHOICE = re.compile(r"选(?:择)?\s*[「“\"'](?P<choice>[^」”\"'\n]+)[」”\"']")
_GRILLING_REPLY_WORD = re.compile(r"回(?:[（(]我[）)]|我)?\s*[「“\"'](?P<word>[^」”\"'\n]+)[」”\"']")
_GRILLING_CHOICE_BARE = re.compile(
    r"选(?:择)?\s*(?P<choice>(?:[A-Za-z]|\d+)\b|[「“\"']?不是[」”\"']?|[「“\"']?是[」”\"']?)"
)
_GRILLING_OPTION = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?"
    r"(?:(?P<bold>\*\*)(?P<bold_label>[A-Za-z]|\d+)(?P=bold)[ \t]*[：:.]|"
    r"(?P<label>[A-Za-z]|\d+)[.)、）][：:]?)"
    r"(?P<body>.+)$"
)
_GRILLING_DESCRIPTION = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?(?:\*\*)?"
    r"(?P<label>要定什么|要定的|要定|建议|好处|坏处|"
    r"选「(?P<named>[^」\n]+)」会怎样|选是会怎样|选不是会怎样)"
    r"(?:\s*[（(][^）)\n]*[）)])?(?:\*\*)?[ \t]*[：:][ \t]*(?P<value>.+)$"
)
_GRILLING_SEPARATOR = re.compile(r"^[ \t]*---+[ \t]*$", re.M)
_LEGACY_MARKER_QUESTION = re.compile(r"^[ \t]*❓[ \t]*(?P<body>.+)$", re.M)
_LEGACY_ANSWER_RECOMMEND = re.compile(
    r"[（(]\s*(?:\*\*)?推荐(?:\*\*)?\s*[：:]\s*(?P<value>[^）)]*?)\s*[）)]"
)
_LEAD_ACTION = re.compile(
    r"(?:^|[。；;\n])\s*(?:请(?!回|执行上面|在下面|看下面|等一下)|麻烦|回我(?:一|两)?声|回我一句|"
    r"告诉(?:我|Codex|工人)|把上面|填完|去\s*Vault|去\s*Chrome|在\s*Chrome|"
    r"打开|登录|运行|执行)"
    r"|请(?:你)?\s*(?:运行|到|登录|确认|截|亲手|执行|打开|操作|把|做完|建|加|选|改|填|再看|现在)"
)
_LEAD_SUGGESTION = re.compile(
    r"(?:^|\n[ \t]*|(?:我|我们))"
    r"((?:建议|推荐)[：:]?[ \t]*[^\s。！？!?；;：:][^。！？!?；;\n]*[。！!]?)"
)
_LEAD_REASON = re.compile(
    r"(?:^|\n)[ \t]*(?:\*\*)?理由(?:\*\*)?\s*[：:]\s*(?P<value>.+?)(?=\n[ \t]*(?:\*\*)?(?:好处|坏处|理由)(?:\*\*)?\s*[：:]|\Z)",
    re.S,
)
_YES_NO_REPLY = re.compile(
    r"(?:请\s*回|回)\s*(?:[「“\"']是[」”\"']\s*)?"
    r"(?:还是|或|/)\s*(?:[「“\"']不是[」”\"']|不是)"
    r"|(?:是|不是)\s*/\s*(?:是|不是)"
)
_QUOTED_REPLY = re.compile(r"回\s*[「“\"']([^」”\"'\n]+)[」”\"']")
_ALL_BY_ADVICE = re.compile(r"(其余都按建议|都按建议)")


def _plain_lead_text(text):
    text = str(text or "").strip()
    text = re.sub(r"^\s*[-*+]\s+", "", text)
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"^`([^`]*)`$", r"\1", text)
    return text.strip()


def _strip_lead_title(text):
    """Remove a short Chinese title, but keep prose whose colons belong to code or data."""
    body = str(text or "").strip()
    in_code = False
    for index, char in enumerate(body[:41]):
        if char == "`":
            in_code = not in_code
            continue
        if in_code or char not in "：:" or index == 0:
            continue
        if re.search(r"[？?吗]", body[:index]):
            return body
        if (
            char == ":"
            and index + 1 < len(body)
            and body[index - 1].isascii()
            and not body[index - 1].isspace()
            and body[index + 1].isascii()
            and not body[index + 1].isspace()
        ):
            continue
        question = body[index + 1:].strip()
        if not question:
            return body
        has_chinese = re.search(r"[\u3400-\u9fff]", question)
        letters = re.findall(r"[A-Za-z]", question)
        return question if has_chinese or len(letters) >= 3 else body
    return body


def _lead_pending_head(line):
    raw = str(line or "").strip()
    if not raw:
        return False
    raw = re.sub(r"^\s*>+\s*", "", raw)
    raw = re.sub(r"^\s{0,3}#{1,6}\s*", "", raw)
    return _LEAD_PENDING_HEAD.match(_plain_lead_text(raw)) is not None


def _lead_field(line):
    raw = str(line or "").strip()
    if raw.startswith("|"):
        cells = [cell.strip() for cell in raw.strip("|").split("|")]
        if len(cells) < 2:
            return None
        label = _plain_lead_text(cells[0]).rstrip("：:")
        value = _plain_lead_text("|".join(cells[1:]))
    else:
        body = _plain_lead_text(raw)
        match = re.match(
            r"^((?:这次)?要定(?:什么|的|的事)?|要决定|要你定|建议|好处|坏处)\s*[：:]\s*(.*)$",
            body,
        )
        if not match:
            return None
        label, value = match[1], match[2]
    if label not in _LEAD_ASK_LABELS and "要定" not in label:
        return None
    if not value:
        return None
    return label, value


def _question_key(question):
    return re.sub(r"[\W_]+", "", str(question or "").lower())


_QUESTION_FILLER = re.compile(
    r"是否|要不要|需不需要|可否|能否|吗|呢|吧|这个|那个|一下|请问|到底|现在|改为|立即|应该|可以"
)


def _question_bigrams(text):
    return {text[index:index + 2] for index in range(len(text) - 1)}


def similar_questions(left, right):
    """Whether two question labels describe the same decision."""
    left_key = _question_key(left)
    right_key = _question_key(right)
    if not left_key or not right_key:
        return False
    if left_key == right_key:
        return True
    if min(len(left_key), len(right_key)) >= 8 and (
            left_key in right_key or right_key in left_key):
        return True
    left_core = _QUESTION_FILLER.sub("", left_key)
    right_core = _QUESTION_FILLER.sub("", right_key)
    if min(len(left_core), len(right_core)) >= 4 and (
            left_core in right_core or right_core in left_core):
        return True
    left_grams = _question_bigrams(left_core)
    right_grams = _question_bigrams(right_core)
    if left_grams and right_grams:
        shared = len(left_grams & right_grams)
        coverage = shared / min(len(left_grams), len(right_grams))
        if shared >= 3 and coverage >= 0.7:
            return True
    return SequenceMatcher(None, left_key, right_key).ratio() >= 0.82


def _lead_ask_options(recommend):
    value = str(recommend or "").strip()
    choice = _GRILLING_CHOICE.search(value)
    bare_choice = _GRILLING_CHOICE_BARE.search(value)
    chosen = (
        choice.group("choice").strip()
        if choice
        else bare_choice.group("choice").strip("「」“”\"'")
        if bare_choice
        else ""
    )
    if chosen in ("是", "不是"):
        return [
            {"label": "是", "reply": "是"},
            {"label": "不是", "reply": "不是"},
        ], 0 if chosen == "是" else 1
    if value == "是" or re.match(r"^(?:「是」|“是”|'是'|\"是\")(?:[。；;，,\s：:]|$)", value) \
            or re.match(r"^是(?:[。；;，,\s：:]|$)", value):
        return [
            {"label": "是", "reply": "是"},
            {"label": "不是", "reply": "不是"},
        ], 0
    if value == "不是" or re.match(r"^(?:「不是」|“不是”|'不是'|\"不是\")(?:[。；;，,\s：:]|$)", value) \
            or re.match(r"^不是(?:[。；;，,\s：:]|$)", value):
        return [
            {"label": "是", "reply": "是"},
            {"label": "不是", "reply": "不是"},
        ], 1
    if value:
        action = re.sub(r"^(?:建议|推荐)\s*[：:]?\s*", "", value).strip()
        label = f"按建议：{action or value}"
        return [
            {"label": label, "reply": label},
            {"label": "不是", "reply": "不是"},
        ], 0
    return [
        {"label": "是", "reply": "是"},
        {"label": "不是", "reply": "不是"},
    ], None


def _lead_ask(question, recommend, pro, con, from_at, options=None, recommended=None):
    question = str(question or "").strip()
    if not question:
        return None
    recommend = str(recommend or "").strip()
    if options is None:
        options, recommended = _lead_ask_options(recommend)
    ask = {
        "question": question,
        "recommend": recommend,
        "recommend_reason": "",
        "pro": str(pro or "").strip(),
        "con": str(con or "").strip(),
        "kind": "choice",
        "options": options,
        "recommended": recommended,
        "from_at": from_at,
    }
    return ask


def _grilling_title_key(title):
    return _GRILLING_RELIST_SUFFIX.sub("", str(title or "").strip()).strip()


def _grilling_relisted(match):
    """Whether a question header carries the relist date, inside or outside its bold title."""
    return bool(
        _GRILLING_RELIST_SUFFIX.search(match.group("title"))
        or match.group("outside_date")
    )


def relisted_question_matches(left, right):
    """Whether two asks are the same grilling question, ignoring the relist date."""
    left = left or {}
    right = right or {}
    left_q = str(left.get("q") or "").strip()
    right_q = str(right.get("q") or "").strip()
    if not left_q or left_q != right_q:
        return False
    left_title = _grilling_title_key(left.get("title"))
    right_title = _grilling_title_key(right.get("title"))
    return bool(left_title and left_title == right_title)


def same_question(left, right):
    """Whether two asks identify the same card, by grilling title or ordinary text."""
    if (left or {}).get("q") and (right or {}).get("q"):
        return relisted_question_matches(left, right)
    return similar_questions(
        (left or {}).get("question"),
        (right or {}).get("question"),
    )


def _grilling_field(body, label):
    for line in str(body or "").splitlines():
        match = _GRILLING_DESCRIPTION.match(line)
        if match and match.group("label") == label:
            return match.group("value").strip()
    return ""


def _grilling_choice_index(recommend, options):
    """The button named by a recommendation that starts with exactly that label."""
    choice = _GRILLING_CHOICE.search(str(recommend or ""))
    label = choice.group("choice").strip() if choice else ""
    value = str(recommend or "").strip()
    if not label:
        bare = _GRILLING_CHOICE_BARE.search(str(recommend or ""))
        label = bare.group("choice").strip("「」“”\"'") if bare else ""
    if not label:
        label = next(
            (
                str((option or {}).get("label") or "").strip()
                for option in options or ()
                if value.startswith(str((option or {}).get("label") or "").strip())
            ),
            "",
        )
    if not label:
        return None
    match = re.match(
        r"^[「“\"']?" + re.escape(label) + r"[」”\"']?(?:[。；;，,\s：:]|$)",
        value,
    ) or re.match(
        r"^选(?:择)?\s*[「“\"']?" + re.escape(label) + r"[」”\"']?(?:[。；;，,\s：:]|$)",
        value,
    )
    if not match:
        return None
    return next(
        (
            index for index, option in enumerate(options or ())
            if str((option or {}).get("label") or "").strip() == label
        ),
        None,
    )


def _grilling_named_options(body):
    """Buttons named by ``选「X」会怎样`` labels, in the order they appear."""
    options = []
    seen = set()
    for line in str(body or "").splitlines():
        match = _GRILLING_DESCRIPTION.match(line)
        if not match:
            continue
        label = (match.group("named") or "").strip()
        if not label or label in seen:
            continue
        seen.add(label)
        options.append({"label": label, "reply": label})
    return options


def _grilling_option(line):
    """Return a numbered choice's short button label and reply, or None."""
    raw = str(line or "")
    match = _GRILLING_OPTION.match(raw)
    if not match:
        return None
    number = match.group("bold_label") or match.group("label")
    delimiter = raw[match.end("label"):match.end("label") + 1]
    if not match.group("bold_label") and delimiter != " " and not re.match(r"[.)、）]", delimiter):
        return None
    text = match.group("body").lstrip(" \t：:").strip()
    if not number or not text:
        return None
    first_sentence = re.match(r"^(.+?(?:[。！？!?]|$))", text).group(1).strip()
    return {
        "label": number,
        "reply": f"选 {number}：{first_sentence}",
    }


def _is_pending_heading_line(lines, index):
    """Whether ``lines[index]`` is a pending-ask heading, optionally wrapped in bold."""
    line = str(lines[index] if index < len(lines) else "").strip()
    if not line:
        return False
    if _lead_pending_head(line):
        return True
    return _lead_pending_head(line.lstrip("*").rstrip("*").strip())


def ask_needs_explanation(ask):
    """Whether an ask has only the fallback yes/no pair instead of the lead's own choice."""
    if (ask or {}).get("fallback"):
        return False
    if _grilling_reply_words((ask or {}).get("recommend")):
        return False
    options = (ask or {}).get("options")
    if not options:
        return True
    labels = [
        option.get("label")
        for option in options
        if isinstance(option, dict)
    ]
    if labels != ["是", "不是"]:
        return False
    return not _YES_NO_REPLY.search(str(ask.get("question") or ""))


def _grilling_reply_words(recommend):
    """The ``回「X」`` words in a recommendation, in order and without repeats."""
    words = []
    for match in _GRILLING_REPLY_WORD.finditer(str(recommend or "")):
        word = match.group("word").strip()
        if word and word not in words:
            words.append(word)
    return words


def _grilling_reply_options(words):
    """Buttons for ``回「X」`` words: one per word, the first one recommended."""
    if all(word in ("是", "不是") for word in words):
        return [
            {"label": "是", "reply": "是"},
            {"label": "不是", "reply": "不是"},
        ], 0 if words[0] == "是" else 1
    return [{"label": word, "reply": word} for word in words], 0


def _lead_question_like(text):
    return re.search(r"(?:[？?]|吗)[\s*_`）)】」”’'\"]*$", str(text or "").strip()) is not None


def _lead_referred_head(line):
    """Whether a heading names another project's asks instead of this lead's own."""
    raw = str(line or "").strip()
    if not raw:
        return False
    is_heading = raw.startswith("#") or raw.rstrip(" *_`").endswith(("：", ":"))
    raw = re.sub(r"^\s*>+\s*", "", raw)
    raw = re.sub(r"^\s{0,3}#{1,6}\s*", "", raw)
    raw = _plain_lead_text(raw)
    return is_heading and any(word in raw for word in _LEAD_REFERRED_WORDS)


_LEAD_WAITING_HEAD = re.compile(
    r"^(在等你、现在不用回的|在等你|等你动手)\s*[：:]\s*(.*)$"
)
_LEAD_WAITING_ISSUE = re.compile(r"#(\d+)")
_MARKDOWN_HEADING = re.compile(r"^\s{0,3}#{1,6}\s")


def _lead_waiting_head(line):
    """The text after a 「在等你、现在不用回的：」 heading, or None when the line is something else."""
    raw = str(line or "").strip()
    if not raw:
        return None
    if raw.startswith(">"):
        raw = raw.lstrip(">").strip()
    raw = _MARKDOWN_HEADING.sub("", raw)
    match = _LEAD_WAITING_HEAD.match(_plain_lead_text(raw))
    return match[2] if match else None
