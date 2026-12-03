# Partly adapted from Threadbear (MIT), runner/src/redaction.ts at commit 9b8d624; see THIRD_PARTY_NOTICES.md.
"""The one place that hides secrets (#695). Every exit uses `redact`: the page, text sent to a model, and the logs.

The rule table is Threadbear's, rewritten for Python's `re`; each of its rules was added after a real leak. Its own
product tokens (tb_, tbr_, aa_) are left out. After it come the board's older rules (email, Bearer, ghp_/gho_, sk-,
xox, AKIA, a lone 32-digit hex), kept so nothing the board hid before shows now; sk- and the hex rule are narrowed so
ordinary words (sk-learn), commit ids, file hashes and pasted picture names stay.

Patterns use re.ASCII so \\b, \\w, \\d and \\s mean what they mean in JavaScript: a token right next to Chinese text
is still a whole word. Every rule stays linear on long runs of what it looks for (tests/test_redaction.py LongRuns).
"""

import bisect
import re

MARK = "[已隐去]"
A = re.ASCII

# ── Names that hold a credential ──

# The last word of a variable or field name that holds a credential, as in ORCBOARD_ENROLLMENT_SECRET,
# refreshToken or "password". Names that only mention one, such as tokenExpiresAt or SECRET_NAME, do not qualify.
SECRET_LAST_WORDS = {"secret", "password", "passwd", "passphrase", "token", "dsn", "apikey"}
SECRET_KEY_QUALIFIERS = {"private", "api", "secret", "signing", "access", "encryption"}
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_NAME_SPLIT = re.compile(r"[_.-]+")


def name_holds_secret(name: str) -> bool:
    words = [w for w in _NAME_SPLIT.split(_CAMEL.sub(r"\1_\2", name).lower()) if w]
    if not words or "public" in words:  # EXPO_PUBLIC_* and NEXT_PUBLIC_* values ship in client bundles
        return False
    last = words[-1]
    return last in SECRET_LAST_WORDS or (last == "key" and len(words) > 1 and words[-2] in SECRET_KEY_QUALIFIERS)


_IDENTIFIER = re.compile(
    r"(?:[A-Za-z][a-z]*(?:[A-Z][a-z]+)+|[a-z]+(?:_[a-z]+)+|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+|\d+)\Z")
_REFERENCE = re.compile(r"(?:\$|\{\{|" + re.escape(MARK[:-1]) + r"|<[^>]*>\Z)")
_STARS = re.compile(r"\*{4,}")
_MEMBER = re.compile(r"[A-Za-z_$][\w$]*\??\.[A-Za-z_$]", A)


def refers_to_secret(value: str, quoted: bool) -> bool:
    """True for a value that points at a secret instead of holding one, so `apiKey: process.env.API_KEY` or
    `token: RefreshToken` stays readable: identifiers, ENV_VAR_NAMES, digits, $VAR, {{var}}, <placeholder>, a value
    already hidden or masked, and unquoted member access."""
    return bool(_IDENTIFIER.match(value) or _REFERENCE.match(value) or _STARS.search(value)
                or (not quoted and _MEMBER.match(value)))


# ── Private keys ──

# One or more key lines, each a whole word of 16+ base64 characters with a lowercase letter, so ALL_CAPS names never
# match. A line may follow a quote; lines are separated by whitespace or a literal \n or \r, as in JSON-escaped text.
PEM_BODY_LINES = re.compile(
    r"""(?:^|(?<=[\s'"])|(?<=\\[nr]))(?=[A-Z0-9+/=]*[a-z])[A-Za-z0-9+/=]{16,}(?![\w+/=-])"""
    r"(?:(?:\s|\\[nr])+(?=[A-Z0-9+/=]*[a-z])[A-Za-z0-9+/=]{16,}(?![\w+/=-]))*", A)

# How the base64 of an unencrypted private key starts, whatever its length bytes: RSA PKCS#8 and PKCS#1, EC PKCS#8
# (Apple .p8 keys among them) and SEC1, Ed25519 and X25519 PKCS#8, and openssh-key-v1.
PRIVATE_KEY_DER_HEADERS = [
    "MII[A-Za-z0-9+/]{3}IBADANBgkqhkiG9w0BAQEF",
    "MII[A-Za-z0-9+/]{3}IBAAKC",
    "MI[GH][A-Za-z0-9+/]AgEAMB[AM]GByqGSM49AgEG",
    "MHcCAQEEI",
    "MIGkAgEBBDA",
    "MIHcAgEBBEI",
    "MC4CAQAwBQYDK2V[uw]",
    "b3BlbnNzaC1rZXktdjEA",
]

_PEM_END = re.compile(r"-----END ([A-Z0-9 ]{0,40})PRIVATE KEY-----")
_PEM_BEGIN = re.compile(r"-----BEGIN ([A-Z0-9 ]{0,40})PRIVATE KEY-----")


def _pem_blocks(text: str) -> str:
    """Whole PEM private keys, BEGIN to the END line with the same label. By hand rather than one regex: retrying the
    search for END from every BEGIN is quadratic on a text of unclosed BEGIN lines. Every END line is found once."""
    if "PRIVATE KEY-----" not in text:
        return text
    ends = {}
    for m in _PEM_END.finditer(text):
        ends.setdefault(m.group(1), []).append(m.start())
    if not ends:
        return text
    nexts = dict.fromkeys(ends, 0)
    out = []
    start = 0
    pos = 0
    while True:
        m = _PEM_BEGIN.search(text, pos)
        if not m:
            break
        pos = m.end()
        label = m.group(1)
        at = ends.get(label)
        if at is None:
            continue
        i = nexts[label]
        while i < len(at) and at[i] < m.end():
            i += 1
        nexts[label] = i
        if i == len(at):
            continue
        out.append(text[start:m.start()])
        out.append(MARK)
        start = pos = at[i] + len(f"-----END {label}PRIVATE KEY-----")
    if not out:
        return text
    out.append(text[start:])
    return "".join(out)


def _rule(pattern, flags=0, repl=MARK, needles=(), hint=None):
    """A rule that replaces each match. `needles`: strings one of which every match contains; the rule is skipped when
    none is in the text (for a case-insensitive rule, lowercase needles in the lowercased text). A cheap test first
    keeps a long text from paying for dozens of full scans. `hint`: a fast pattern every match contains, for rules
    whose own pattern starts with a lookbehind and so is tried at every position."""
    compiled = re.compile(pattern, flags | A)

    def apply(text):
        if needles:
            hay = text.lower() if flags & re.IGNORECASE else text
            if not any(n in hay for n in needles):
                return text
        if hint is not None and not hint.search(text):
            return text
        return compiled.sub(repl, text)
    return apply


def _keep_group(group):
    return lambda m: m.group(group) + MARK


_SEP = r"""(?:[\s'"]|\\[nr'"])"""

# ── Keychain passwords ──

# security add-generic-password ... -w <password>, or unlock-keychain -p <password>. The option is looked for at most
# 500 characters along the same line. Each command and each option is found once and paired up with a bisect, so a
# long line of commands without a password stays linear.
_KEYCHAIN_COMMAND = re.compile(r"\bsecurity\s+(?:add-(?:generic|internet)-password\b|(?:unlock|create)-keychain\b)", A)
_ASCII_SPACE = set(" \t\n\r\f\v")  # what \s matches under re.ASCII
_KEYCHAIN_OPTION = re.compile(r"""(\s-([wp])\s+)("[^"\n]*"|'[^'\n]*'|(?!-)[^\s"']+)""", A)


def _keychain(text: str) -> str:
    if "security" not in text:
        return text
    commands = list(_KEYCHAIN_COMMAND.finditer(text))
    if not commands:
        return text
    options = {"w": [], "p": []}
    for flag in options:
        at = text.find("-" + flag, 1)
        while at != -1:
            if text[at - 1] in _ASCII_SPACE and text[at + 2:at + 3] in _ASCII_SPACE:
                options[flag].append(at - 1)
            at = text.find("-" + flag, at + 2)
    out = []
    done = 0  # text before this is settled
    for c in commands:
        if c.start() < done:
            continue
        flag = "w" if c.group(0).endswith("password") else "p"
        found = options[flag]
        i = bisect.bisect_left(found, c.end())
        while i < len(found) and found[i] - c.end() <= 500:
            at = found[i]
            if "\n" in text[c.end():at]:
                break
            m = _KEYCHAIN_OPTION.match(text, at)
            if m and m.group(2) == flag:
                out.append(text[done:m.start(3)])
                out.append(MARK)
                done = m.end(3)
                break
            i += 1
    if not out:
        return text
    out.append(text[done:])
    return "".join(out)


# ── Names that hold a credential, with their value ──

# Values of 6 characters or more: Threadbear asks for 12, but the board used to hide a short password after a name like
# DB_PASSWORD= on the page (PASSWORD=hunter2), so the floor sits lower. Under a name that only mentions a secret, or a
# value that points elsewhere, nothing goes whatever the length.
_ASSIGNED = re.compile(
    r"""(?<![A-Za-z0-9_.])(["']?)([A-Za-z][A-Za-z0-9_.-]{0,80})\1(\s*[:=]\s*)"""
    r"""(?:"((?:[^"\\\n]|\\.){6,})"|'([^'\n]{6,})'|\\"([^"\\\n]{6,})\\"|([^\s"'`,;(){}[\]<>\\]{6,}))""", A)


def _assigned_value(m):
    double, single, escaped, bare = m.group(4, 5, 6, 7)
    value = next(v for v in (double, single, escaped, bare) if v is not None)
    whole = m.group(0)
    if not name_holds_secret(m.group(2)) or refers_to_secret(value, bare is None):
        # A quoted value under another name may itself hold an assignment, as in
        # {"command": "export DB_PASSWORD=\"...\""}: look inside it once.
        if double is not None or single is not None:
            group = 4 if double is not None else 5
            inner_start = m.start(group) - m.start()
            inner_end = m.end(group) - m.start()
            return whole[:inner_start] + _assignments(whole[inner_start:inner_end]) + whole[inner_end:]
        return whole
    prefix = whole[:m.start(4 if double is not None else 5 if single is not None else 6 if escaped is not None else 7)
                   - m.start()]
    if double is not None:
        return prefix + MARK + '"'
    if single is not None:
        return prefix + MARK + "'"
    if escaped is not None:
        return prefix + MARK + '\\"'
    return prefix + MARK


def _assignments(text: str) -> str:
    if ":" not in text and "=" not in text:
        return text
    return _ASSIGNED.sub(_assigned_value, text)


# ── A key cut short at the very end of the text ──

# A title or preview that ends part way through a key: too short for the rules above and still most of one. Only in
# the last 600 characters, with a prefix that is clearly a credential's; prefixes that can start an ordinary name
# (hf_transfer, npm_registry) need a digit or a length no name has.
_CUT_SHORT = re.compile(
    r"(?<![A-Za-z0-9_])(?:" + "|".join([
        r"(?:sk|rk|pk)-[A-Za-z0-9_-]{8,}",
        r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{4,}",
        r"gh[pousr]_[A-Za-z0-9]{8,}",
        r"github_pat_[A-Za-z0-9_]{8,}",
        r"xox[baprs]-[A-Za-z0-9-]{8,}",
        r"xapp-[A-Za-z0-9-]{8,}",
        r"AKIA[0-9A-Z]{8,}",
        r"AIza[0-9A-Za-z_-]{8,}",
        r"GOCSPX-[A-Za-z0-9_-]{8,}",
        r"whsec_[A-Za-z0-9+/=]{8,}",
        r"(?:npm|hf|secret|ntn)_(?:(?=[A-Za-z]*\d)[A-Za-z0-9]{8,}|[A-Za-z0-9]{20,})",
        r"glpat-[A-Za-z0-9_-]{8,}",
        r"lin_(?:api|oauth)_[A-Za-z0-9]{8,}",
        r"sbp_[a-f0-9]{8,}",
        r"dop_v1_[a-f0-9]{8,}",
        r"shp(?:at|ss|ca|pa)_[a-fA-F0-9]{8,}",
        r"pypi-[A-Za-z0-9_-]{8,}",
        r"\d{8,10}:AA[A-Za-z0-9_-]{4,}",
        r"eyJ[A-Za-z0-9_.-]{8,}",
        r"Bearer\s+[A-Za-z0-9._~+/=-]{8,}",
    ]) + r")((?:…|\.\.\.|\n\n\[cut: [^\]\n]*\](?:\n\n\[\d+ pictures?\])?)?\s*)\Z", A)


def _cut_short(text: str) -> str:
    start = max(0, len(text) - 600)
    tail = text[start:]
    out = _CUT_SHORT.sub(lambda m: MARK + m.group(1), tail)
    return text if out == tail else text[:start] + out


# ── The board's older rules, kept so nothing hidden before shows now ──
# The email rule starts only at the start of a run of the characters it takes, which keeps it linear on long runs
# such as "eyJabcdefgh." repeated (it took minutes before).

RE_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9])")
RE_BEARER = re.compile(r"(?<![A-Za-z0-9])Bearer\s+[A-Za-z0-9_\-\.~+/]+=*(?![A-Za-z0-9])", re.IGNORECASE)
RE_GHP = re.compile(r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9_]+(?![A-Za-z0-9])")
RE_GHO = re.compile(r"(?<![A-Za-z0-9])gho_[A-Za-z0-9_]+(?![A-Za-z0-9])")
# sk- followed by a digit somewhere: sk-learn is a word, sk-abcd1234 is a key.
RE_SK = re.compile(r"(?<![A-Za-z0-9])sk-(?=[A-Za-z_-]*\d)[A-Za-z0-9_\-]+(?![A-Za-z0-9])")
RE_XOX = re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9_\-]+(?![A-Za-z0-9])|(?<![A-Za-z0-9])xox[A-Za-z0-9_\-]+(?![A-Za-z0-9])")
RE_AKIA = re.compile(r"(?<![A-Za-z0-9])AKIA[A-Za-z0-9_]+(?![A-Za-z0-9])")
# Exactly 32 hex digits on their own: a 40-digit commit id, a 64-digit file hash, and a pasted picture's file name
# (…/pastes/<32 hex>.png) are not secrets.
RE_HEX32 = re.compile(r"(?<![A-Za-z0-9/])[0-9a-fA-F]{32}(?![A-Za-z0-9])")



def _legacy(pattern, needle):
    def apply(text):
        if needle and needle not in (text.lower() if pattern.flags & re.IGNORECASE else text):
            return text
        return pattern.sub(MARK, text)
    return apply


RULES = [
    # Threadbear's first rules.
    _rule(r"\b(?:sk|rk|pk)-[A-Za-z0-9_-]{16,}\b", needles=('k-',)),
    _rule(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b", needles=('gh',)),
    _rule(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b", needles=('xox',)),
    _rule(r"\bAKIA[0-9A-Z]{16}\b", needles=('AKIA',)),
    _rule(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b", re.IGNORECASE, needles=('bearer',)),
    _rule(r"""\b(?:API_KEY|ACCESS_TOKEN|AUTH_TOKEN|SECRET_KEY)\s*[=:]\s*[^\s"']{12,}""", re.IGNORECASE, needles=('api_key', 'access_token', 'auth_token', 'secret_key')),

    # PEM private keys: the whole block, or the base64 body when the END line was cut off.
    _pem_blocks,
    _rule(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:\s|\\[nr])*(?:[A-Za-z0-9+/=]{16,}(?:\s|\\[nr])*)+", needles=('-----BEGIN ',)),
    # PEM key bodies whose BEGIN line was stripped, for example by `env list | sed 's/=.*//' | sort`, which leaves the
    # key lines in any order among ENV_VAR_NAMES and quotes. Any run of words that holds an END ... PRIVATE KEY line
    # loses its key lines; names, quotes and the END line stay. A run starts only where the previous character cannot
    # continue one, so each run is scanned once.
    _rule(r"""(?<![\w+/=\\\s'"-])""" + _SEP + r"*(?:[\w+/=-]+" + _SEP + r"+)*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
          r"(?:" + _SEP + r"+[\w+/=-]+)*", repl=lambda m: PEM_BODY_LINES.sub(MARK, m.group(0)), needles=('PRIVATE KEY-----',)),
    # Private keys known by the DER header their base64 always starts with, for copies where neither PEM line
    # survived whole. The match carries on over the key's later lines, wherever newlines, escaped newlines, quotes,
    # commas, diff markers or line numbers separate them.
    _rule(r"(?:^|(?<=[^A-Za-z0-9+/=])|(?<=\\[nr]))(?:" + "|".join(PRIVATE_KEY_DER_HEADERS) + r")[A-Za-z0-9+/=]{20,}"
          r"""(?:(?:\s|\\+[nrt"']|["'`,|>]|\.{3}|…|\+(?=[\s\\"'])|\d{1,6}(?:\t|→))+[A-Za-z0-9+/=]{16,}"""
          r"(?![A-Za-z0-9+/=]))*", hint=re.compile("|".join(PRIVATE_KEY_DER_HEADERS), A)),

    # Convex deploy keys such as prod:name|token or preview:team:project|token.
    _rule(r"\b(?:prod|dev|preview|project):[A-Za-z0-9_-]{1,128}(?::[A-Za-z0-9_-]{1,128}){0,6}\|[A-Za-z0-9+/=_-]{20,}", needles=('|',)),
    # JSON Web Tokens.
    _rule(r"\beyJ[A-Za-z0-9_-]{8,512}\.eyJ[A-Za-z0-9_-]{8,65536}\.[A-Za-z0-9_-]{16,}", needles=('eyJ',)),
    # Stripe, Slack, Google, GitHub and npm.
    _rule(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b", needles=('_live_', '_test_')),
    _rule(r"\bwhsec_[A-Za-z0-9+/=]{24,}", needles=('whsec_',)),
    _rule(r"\bxapp-[A-Za-z0-9-]{16,}\b", needles=('xapp-',)),
    _rule(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]{20,}", needles=('hooks.slack.com',)),
    _rule(r"\bAIza[0-9A-Za-z_-]{35}\b", needles=('AIza',)),
    _rule(r"\bGOCSPX-[A-Za-z0-9_-]{20,}", needles=('GOCSPX-',)),
    _rule(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b", needles=('github_pat_',)),
    _rule(r"\bnpm_[A-Za-z0-9]{36}\b", needles=('npm_',)),
    # Passwords in connection URLs, such as postgres://user:pw@host. The lookbehind and the bounded scheme keep it
    # linear on runs like "ab-ab-ab-...".
    _rule(r"""((?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,31}://[^\s:@/"']+:)([^\s@/"']{8,})(@)""", re.IGNORECASE,
          repl=lambda m: m.group(1) + MARK + m.group(3),
          hint=re.compile(r"""://[^\s:@/"']+:[^\s@/"']{8,}@""", A)),
    # macOS Keychain passwords on the command line.
    _keychain,
    # More provider token shapes with distinctive prefixes.
    _rule(r"\bhf_[A-Za-z0-9]{30,}\b", needles=('hf_',)),
    _rule(r"\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}", needles=('SG.',)),
    _rule(r"\bglpat-[A-Za-z0-9_-]{20,}", needles=('glpat-',)),
    _rule(r"\b(?:secret|ntn)_[A-Za-z0-9]{40,}\b", needles=('secret_', 'ntn_')),
    _rule(r"\blin_(?:api|oauth)_[A-Za-z0-9]{32,}\b", needles=('lin_',)),
    _rule(r"\bsbp_[a-f0-9]{40}\b", needles=('sbp_',)),
    _rule(r"\bdop_v1_[a-f0-9]{64}\b", needles=('dop_v1_',)),
    _rule(r"\bshp(?:at|ss|ca|pa)_[a-fA-F0-9]{32}\b", needles=('shp',)),
    _rule(r"\bpypi-[A-Za-z0-9_-]{50,}", needles=('pypi-',)),
    _rule(r"\b\d{8,10}:AA[A-Za-z0-9_-]{33}\b", needles=(':AA',)),
    # HTTP Basic credentials.
    _rule(r"(\bBasic\s+)[A-Za-z0-9+/]{16,}={0,2}", repl=_keep_group(1), needles=('Basic',)),
    # Assignments and fields whose name marks a credential: only the value goes.
    _assignments,
    _cut_short,

    # The board's older rules.
    _legacy(RE_EMAIL, "@"),
    _legacy(RE_BEARER, "bearer"),
    _legacy(RE_GHP, "ghp_"),
    _legacy(RE_GHO, "gho_"),
    _legacy(RE_SK, "sk-"),
    _legacy(RE_XOX, "xox"),
    _legacy(RE_AKIA, "AKIA"),
    _legacy(RE_HEX32, None),
]


def redact(text: str) -> str:
    """The text with every secret the rules know replaced by [已隐去]."""
    if not text:
        return ""
    for rule in RULES:
        text = rule(text)
    return text
