"""仓库的 gitleaks 规则补上默认规则不认的密钥写法（#28）：`.gitleaks.toml` 对齐 `redaction.py` 的 `RULES`。
只写验收、不变式和「同一规则的其他地方」。

样本表 SAMPLE_TABLE 和 `redaction.RULES` 按序号对齐，一共 43 行：
- 第 1 到 34 行要对齐。每行写着期望报出的规则名：默认规则已经认的 17 行写 gitleaks 自带的规则名，默认规则不认的
  17 行写这张单要补的规则名（NEW_RULES，都以 orcboard- 开头）。规则被删、被改名，或者样本其实是被另一条规则顺带
  报出的，对应的用例变红。
- 第 35 到 43 行不对齐，理由照抄工单；它们的样本用仓库的规则扫不被报出。

每个样本放在一个多行文件的中间，前后各有几行普通文字，断言报出的行号就是样本的第一行、规则名是表里那个、输出里没有
样本的值、前后的普通文字不被报出。反例放在同一个多行文件里一条接一条，整份文件不被报。

测试分三类：
- 不用 gitleaks 的（SampleTableTest、ConfigFileTest）：样本表和 `RULES` 对齐、每个样本被自己那一条 `RULES` 改掉、
  读 `.gitleaks.toml` 的结构和开头的说明。本机照常跑。
- 用真 gitleaks 的（类名以 RealGitleaks 开头）：可执行文件由环境变量 ORCBOARD_GITLEAKS 给。本机没设时跳过并打印原因；
  在 CI 上（GITHUB_ACTIONS=true）没设或指向的文件不能执行时失败，不跳过（和 tests/test_secret_sweep.py 的规矩一样）。
- 扫本仓库自己的（RealGitleaksRepositoryTest）：在当前检出里跑 `tools/secret_sweep.py`，只读。

怎么跑被测的脚本：每个测试在临时目录里建一个小仓库（下面叫「世界」），把检出里 tools/ 下的 .py 和 `.gitleaks.toml`
拷进去并提交，在它的根下跑 `python3 -I tools/secret_sweep.py <用法>`，提交前和推送前那两处跑检出里的
`tools/secret_gate.py`。git 只许走本地（GIT_ALLOW_PROTOCOL=file），测试不联网。

假密钥都在运行时拼出来：本文件的文本里没有整串，按 `RULES` 第 1 到 34 条去套一处都不改（SampleTableTest 核对），
放进中性目录用被测的脚本扫也是干净的（RealGitleaksRepositoryTest 核对）。同一个样本每次拼出来都是同一串，结论不取决于
随机数。

哪些今天就通过：标着「保持」的用例守的是不变式，今天（配置里只有「沿用默认」一句）就通过，补了规则以后也得通过；
其余的今天不通过，等实现。

评审打回之后补的：名字=值多了三组要报出的样本（值里带 public、值的中间有「分隔符加 名字.名字」、名字的另外几种写法），
反例多了三行（带引号的命令替换、带引号且名字里有数字的变量、打了星号又留着几位的值）。规则按这些修好之前，
这三组各自的用例、走提交的两条用例和反例文件那一条不通过。

第 3 轮评审之后又补的：名字=值多了两组要报出的样本（带引号的变量引用里写死了默认口令、名字结尾带分隔符），
反例多了四行守住该放走的形状（带花括号且名字里有数字的变量、默认值为空、默认值又是一个变量，带花括号和
不带花括号的各一行）。不带花括号的那一行 redaction.py 第 34 条会改，领队裁定不报：有意比 redaction.py 窄的一处。
"""

import base64
import copy
import hashlib
import json
import os
import re
import shlex
import shutil
import string
import subprocess
import sys
import tempfile
import tomllib
import unittest
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
SWEEP = TOOLS / "secret_sweep.py"
GATE = TOOLS / "secret_gate.py"
GITLEAKS_CONFIG = ROOT / ".gitleaks.toml"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import redaction  # noqa: E402

RULES = redaction.RULES

INSTALL_HINT = "python3 tools/get_gitleaks.py"
DEFAULT_ONLY_CONFIG = "[extend]\nuseDefault = true\n"
GITHUB_HTTPS = "https://github.com/example-org/example-repo.git"
ALIGNED = 34
# 上限放宽：结论不取决于机器快慢。
TIMEOUT = 300

# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")

_skip_noted = []


# ═══ 运行时拼假串 ═══════════════════════════════════════

ALNUM = string.ascii_letters + string.digits
UPPER_DIGITS = string.ascii_uppercase + string.digits
HEX = "0123456789abcdef"
BASE64 = ALNUM + "+/"


def fake(label, length, alphabet=ALNUM):
    """一串假密钥的主体：由 label 算出来，同一个 label 每次都是同一串；文件里没有整串。"""
    out, block = [], 0
    usable = 256 - 256 % len(alphabet)
    while len(out) < length:
        for byte in hashlib.sha256(f"{label}:{block}".encode("utf-8")).digest():
            if byte < usable:
                out.append(alphabet[byte % len(alphabet)])
        block += 1
    return "".join(out[:length])


def phrase(word, digits):
    """一个普通口令：六七个字母的单词加数字。不到 10 个字符，默认规则的 generic-api-key 认不了。"""
    return word + digits


def key_body(label, rows=3, width=64):
    """私钥正文的样子：几行 base64。"""
    return tuple(fake(f"{label}-{index}", width, BASE64) for index in range(rows))


def base64_url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def compact_json(value):
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


# ═══ 样本放在什么样的文件里 ═══════════════════════════════════════
# （文件名，样本前面的几行，样本后面的几行）。前后的行都是普通文字，按 RULES 第 1 到 34 条去套一处都不改。

NOTES = ("ops/deploy-notes.txt",
         ("# deploy notes for the staging board", "region: eu-west-1", "owner: platform team"),
         ("workers: 4", "log level stays at info"))
ENV_FILE = ("config/deploy.env",
            ("# deploy settings for the staging board", "APP_NAME=orcboard-demo", "DB_HOST=db.internal.example",
             "DB_USER=deploy"),
            ("WORKERS=4", "LOG_LEVEL=info"))
SHELL_FILE = ("scripts/deploy.sh",
              ("#!/bin/sh", "set -e", "export APP_ENV=staging"),
              ("./bin/migrate", "./bin/serve --workers 4"))
YAML_NESTED = ("config/database.yml",
               ("database:", "  db_host: db.internal.example", "  db_user: deploy"),
               ("  pool: 5", "  timeout: 30"))
JSON_FILE = ("config/settings.json",
             ("{", '  "service": "orcboard-demo",', '  "user": "deploy",'),
             ('  "workers": 4,', '  "region": "eu-west-1"', "}"))
TS_FILE = ("src/client.ts",
           ('const clientId = "orcboard-demo";', 'const region = "eu-west-1";'),
           ("const retries = 3;", "export const client = { clientId, region, retries };"))
YAML_FLAT = ("config/values.yaml",
             ("service: orcboard-demo", "username: deploy"),
             ("replicas: 2", "region: eu-west-1"))
HTTP_FILE = ("docs/requests.http",
             ("GET /api/board HTTP/1.1", "Host: board.internal.example", "Accept: application/json"),
             ("Cache-Control: no-cache", "", "# the reply is a JSON document"))
PEM_FILE = ("ops/tls-notes.txt",
            ("# what the operator pasted into the ticket", "host: board.internal.example"),
            ("renew before: 2027-01-31", "owner: platform team"))
TOML_FILE = ("config/service.toml",
             ("[database]", 'driver = "postgres"', "pool = 5"),
             ("timeout = 30", 'region = "eu-west-1"'))
COMPOSE_FILE = ("deploy/docker-compose.yml",
                ("services:", "  db:", "    image: postgres:16", "    environment:", "      POSTGRES_USER: deploy"),
                ("      POSTGRES_DB: orcboard", "    restart: unless-stopped"))
CPP_FILE = ("src/client.cc",
            ("#include <string>", "", "Client::Client() {", '  region_ = "eu-west-1";'),
            ("  retries_ = 3;", "}"))
PROPERTIES_FILE = ("config/application.properties",
                   ("# settings the service reads at start", "storage.region=eu-west-1",
                    "storage.bucket=orcboard-demo"),
                   ("server.port=8080", "logging.level=info"))


@dataclass(frozen=True)
class Sample:
    """一个样本：label 是它叫什么；lines 是样本本身（一行，私钥是几行）；hidden 是输出里不许出现的值。"""
    label: str
    lines: tuple
    hidden: tuple
    place: tuple = NOTES

    @property
    def file(self):
        return self.place[0]

    @property
    def before(self):
        return self.place[1]

    @property
    def after(self):
        return self.place[2]

    @property
    def text(self):
        return "\n".join(self.lines)

    @property
    def first_line(self):
        return len(self.before) + 1

    @property
    def last_line(self):
        return len(self.before) + len(self.lines)

    def file_text(self):
        return "\n".join((*self.before, *self.lines, *self.after)) + "\n"

    def placeholder_text(self):
        """同一个文件，样本的位置换成一行普通文字：先提交它，再把这一行改成样本，这次改动就只有样本那几行。"""
        return "\n".join((*self.before, "# to be filled in by the operator", *self.after)) + "\n"


@dataclass(frozen=True)
class Row:
    """样本表的一行，对着 RULES 的一条。number 从 1 数。rule 是用仓库的规则扫时期望报出的规则名；
    default 为真表示默认规则已经认（这时 rule 是 gitleaks 自带的规则名）；also 是同一行也算数的另一个规则名；
    not_aligned 非空表示这一条不对齐，写的是理由。"""
    number: int
    what: str
    samples: tuple
    rule: str = ""
    default: bool = False
    also: tuple = ()
    not_aligned: str = ""

    @property
    def aligned(self):
        return not self.not_aligned

    @property
    def accepted_rules(self):
        return (self.rule, *self.also)


def one(label, line, hidden, place=NOTES):
    return Sample(label, (line,), (hidden,), place)


# ── 这张单要补的 17 条规则的名字 ──────────────────────────────────────────────
# 键是 RULES 的序号（从 1 数）。`.gitleaks.toml` 里带正则的规则正好是这 17 个，description 写明对应 redaction.py 第几条。

NEW_RULES = {
    1: "orcboard-sk-rk-pk-key",
    4: "orcboard-aws-access-key-id",
    5: "orcboard-bearer-token",
    8: "orcboard-private-key-begin",
    9: "orcboard-private-key-end",
    10: "orcboard-private-key-body",
    11: "orcboard-convex-deploy-key",
    14: "orcboard-webhook-signing-secret",
    18: "orcboard-google-oauth-client-secret",
    21: "orcboard-url-password",
    22: "orcboard-keychain-password",
    23: "orcboard-huggingface-token",
    26: "orcboard-notion-token",
    28: "orcboard-supabase-token",
    32: "orcboard-telegram-bot-token",
    33: "orcboard-http-basic",
    34: "orcboard-assigned-secret",
}


# ── 名字=值（第 34 条）：一组样本 ──────────────────────────────────────────────

def assigned(label, template, value, place):
    """template 里的 {} 换成口令。模板本身不带值，按 RULES 去套不改。"""
    return one(label, template.replace("{}", value), value, place)


# 验收列的 6 种写法，每种都要报出。
ASSIGNMENT_FORMS = (
    assigned("环境变量写法，值不带引号", "DB_PASSWORD={}", phrase("winter", "24"), ENV_FILE),
    assigned("export 加双引号", 'export DB_PASSWORD="{}"', phrase("sommer", "31"), SHELL_FILE),
    assigned("YAML，单引号", "  db_password: '{}'", phrase("herbst", "07"), YAML_NESTED),
    assigned("JSON 字段，名字和值都带双引号", '  "password": "{}",', phrase("garten", "58"), JSON_FILE),
    assigned("驼峰名字", 'const clientSecret = "{}";', phrase("kiefer", "63"), TS_FILE),
    assigned("小写名字，冒号，不带引号", "password: {}", phrase("laterne", "19"), YAML_FLAT),
)

# 不许按词排除（「要做的事」第 4 条）：值里带这些词的普通口令照样报出。
ASSIGNMENT_WORD_VALUES = (
    assigned("值里带 example", "SMTP_PASSWORD={}", phrase("example", "42"), ENV_FILE),
    assigned("值里带 fake", 'api_token: "{}"', phrase("fakepw", "731"), YAML_FLAT),
    assigned("值里带 public", "  db_password: '{}'", phrase("public", "48"), YAML_NESTED),
)

# 允许窄到哪：只有「值是纯字母的单词」可以不报。带标点的口令不是纯字母的单词，有没有数字都要报出。
ASSIGNMENT_SHAPED_VALUES = (
    assigned("字母、数字加标点", "REDIS_PASSWORD='{}'", "Sommer" + "#31!", ENV_FILE),
    assigned("字母加标点，没有数字", 'mail_password: "{}"', "Sommer" + "!Regen", YAML_FLAT),
)

# ── 评审打回之后补的三组 ──
# 每个样本 redaction.py 第 34 条都会改，值都不是纯字母的单词，所以都要报出；每组防一种验收不允许的收窄。

# 第一组：「名字里有 public」这条排除条件只许看名字。值里带 public（开头、中间、驼峰里的 Public）不影响报不报。
# 这几个值有的超过 10 个字符，默认规则照样不认：它的 generic-api-key 自己按词放过了带 public 的值（实测 8.30.1）。
ASSIGNMENT_PUBLIC_VALUES = (
    assigned("不带引号的值以 public- 开头", "DB_PASSWORD={}", "public-" + fake("public-env", 4, string.digits) + "x",
             ENV_FILE),
    assigned("单引号里的值以 public_ 开头", "  db_password: '{}'", "public_" + fake("public-yaml", 4, string.digits),
             YAML_NESTED),
    assigned("双引号里的值中间有 -public-", '  "password": "{}",', "my-public-" + phrase("mantel", "52"), JSON_FILE),
    assigned("双引号里的值是驼峰，中间有 Public", 'const dbPassword = "{}";', "myPublic" + phrase("Zelten", "46"),
             TS_FILE),
)

# 第二组：「值是不带引号的成员访问」这条排除条件只许看名字和分隔符后面紧跟的那个不带引号的值。值的中间出现
# 「等号或冒号，后面跟 名字.名字」不算成员访问。名字和后半截分两段写：整行写出来会被 RULES 第 34 条改。
ASSIGNMENT_DOTTED_VALUES = (
    assigned("双引号里是一串连接参数，中间有主机名", "dsn" + ' = "host=db.example.com user=app password={}"',
             phrase("becher", "68"), TOML_FILE),
    assigned("双引号里的值，中间的冒号后面跟 名字.名字", "password" + ': "user:pa.{}"', phrase("wolken", "17"),
             YAML_FLAT),
    assigned("不带引号的值，中间的冒号后面跟 名字.名字", "password" + ": user:pa.{}", phrase("ziegel", "39"),
             YAML_FLAT),
)

# 第三组：名字的写法。redaction.py 把名字按下划线、点、连字符和驼峰拆成词，看最后一个词，或者「限定词加 key」。
# 首字母大写的、分隔符后面接驼峰的、小写后面接几个大写字母的、只有一个字母的前缀的，它都认。
ASSIGNMENT_NAME_FORMS = (
    assigned("首字母大写的 SecretKey，JSON 字段", '  "SecretKey": "{}",', phrase("kerzen", "84"), JSON_FILE),
    assigned("首字母大写的 AccessKey，冒号，不带引号", "AccessKey: {}", phrase("tunnel", "61"), YAML_FLAT),
    assigned("首字母大写的 PrivateKey，等号，双引号", 'PrivateKey = "{}"', phrase("balkon", "27"), TOML_FILE),
    assigned("首字母大写的 SigningKey", "SigningKey: {}", phrase("kessel", "95"), YAML_FLAT),
    assigned("首字母大写的 EncryptionKey", "EncryptionKey: {}", phrase("treppe", "43"), YAML_FLAT),
    assigned("点后面是首字母大写的 AccessKey", "storage.AccessKey={}", phrase("nelken", "83"), PROPERTIES_FILE),
    assigned("点后面是小写开头的驼峰", "cloud.secretKey={}", phrase("birken", "36"), PROPERTIES_FILE),
    assigned("下划线后面是小写开头的驼峰", 'my_privateKey = "{}"', phrase("ampeln", "71"), TOML_FILE),
    assigned("小写后面接 APIKey", 'const demoAPIKey = "{}";', phrase("hobeln", "29"), TS_FILE),
    assigned("只有一个字母的前缀", 'const aToken = "{}";', phrase("sattel", "54"), TS_FILE),
)

# ── 第 3 轮评审之后补的两组 ──

# 第四组：带引号的变量引用里写死了默认口令（脚本和 compose 文件里常见）。「值以 $ 开头」这条排除条件只许放走两种
# 形状：整个值就是一个变量引用，或者整个值就是一段命令替换。冒号加减号、冒号加等号后面是字面量的，redaction.py
# 第 34 条会往引号里再看一层把它改掉，要报出。名字和后半截分两段写：整行写在本文件里，规则修好以后本文件过不了
# 仓库自己的检查。
ASSIGNMENT_QUOTED_DEFAULTS = (
    assigned("环境变量写法，双引号，冒号加减号", "DB_PASSWORD" + '="${DB_PASSWORD:-{}}"', phrase("giebel", "15"),
             ENV_FILE),
    assigned("export 加双引号", "export DB_PASSWORD" + '="${DB_PASSWORD:-{}}"', phrase("lampen", "62"), SHELL_FILE),
    assigned("compose 文件里的环境变量，冒号，双引号", "      POSTGRES_PASSWORD" + ': "${POSTGRES_PASSWORD:-{}}"',
             phrase("kutter", "38"), COMPOSE_FILE),
    assigned("小写名字，冒号，单引号", "password" + ": '${DB_PASSWORD:-{}}'", phrase("mauern", "57"), YAML_FLAT),
    assigned("JSON 字段，名字和值都带双引号", '  "api_key"' + ': "${API_KEY:-{}}",', phrase("rinnen", "21"),
             JSON_FILE),
    assigned("冒号加等号", "TOKEN" + '="${TOKEN:={}}"', phrase("socken", "86"), ENV_FILE),
    assigned("默认值是一个固定的前缀加口令", "SECRET_KEY" + ': "${SECRET_KEY:-{}}"',
             "django-insecure-" + phrase("wippen", "73"), YAML_FLAT),
)

# 默认值为空、或者默认值又是一个变量引用的（带不带花括号都算），领队裁定不报：值里没有写死的口令。它们在反例里。

# 第五组：名字结尾带分隔符（成员变量习惯在结尾加下划线的代码里常见）。redaction.py 拆词时丢掉空词，这些它都认；
# 名字最后一个词后面允许跟分隔符。
ASSIGNMENT_TRAILING_SEPARATOR_NAMES = (
    assigned("成员变量 password_，等号，双引号", '  password_ = "{}";', phrase("zirkel", "91"), CPP_FILE),
    assigned("api_key_，冒号，不带引号", "api_key_: {}", phrase("fackel", "28"), YAML_FLAT),
    assigned("token_，等号，不带引号", "token_={}", phrase("gondel", "65"), ENV_FILE),
    assigned("JSON 字段 client_secret_", '  "client_secret_": "{}",', phrase("kurbel", "13"), JSON_FILE),
)

# 有意留着不测的两种（领队在工单上的裁定），都不放进样本，也不放进反例，报不报都不断言。机制相同：redaction.py 会
# 往引号里再看一层，gitleaks 一处命中不再往里找。
# - 名字带 public 的字段，引号里的值本身又是一段带口令的赋值。要补上，名字带 public 的字段下面带地址的值都会被拦，不值。
# - 带引号的命令替换，里面又写着口令。整个值就是一段命令替换的，裁定点名放走。

# 可以不报的那一种，理由照抄工单：代码里把一个变量赋给另一个变量，redaction.py 也会改掉，放进提交前的检查会误拦。
# 这两行不断言报不报，只放进「每条排除条件都有对应用例」那条用例的文件里。分段拼：本文件里没有整行。
PLAIN_WORD_VALUES = (
    "token" + " = payload",
    "  token" + ": string;",
)


# ── 地址里夹着的密码（第 21 条）：一组样本 ──────────────────────────────────────────────

def address(label, template, value, place):
    return one(label, template.replace("{}", value), value, place)


ADDRESS_FORMS = (
    address("数据库的地址", "DATABASE_URL=postgres://deploy:{}@db.internal.example/orcboard", phrase("fenster", "26"),
            ENV_FILE),
    address("https:// 的地址", "  remote: https://deploy:{}@git.example.com/team/board.git", phrase("brunnen", "74"),
            YAML_NESTED),
    address("redis:// 的地址", "CACHE_URL=redis://default:{}@cache.internal.example:6379/0", phrase("kompass", "35"),
            ENV_FILE),
)


# ── 只剩正文的私钥（第 10 条）：RULES 认的 8 种开头各一个样本 ──────────────────────────────────────────────

def der_sample(label, head_parts, rows):
    """head_parts 拼起来是私钥 base64 固定的开头；后面接假的正文。开头分段写，文件里没有「开头加 20 个字符」的整串。"""
    head = "".join(head_parts)
    first = head + fake(f"der-{label}", 64 - len(head), BASE64)
    lines = (first, *key_body(f"der-{label}", rows - 1)) if rows > 1 else (first,)
    return Sample(label, lines, lines, PEM_FILE)


DER_BODIES = (
    der_sample("RSA PKCS#8", ("MII", "EvQ", "IBADANBg", "kqhkiG9w0BAQEF"), 3),
    der_sample("RSA PKCS#1", ("MII", "EpA", "IBAAKC"), 3),
    der_sample("EC PKCS#8", ("MIG", "H", "AgEAMBMG", "ByqGSM49AgEG"), 3),
    der_sample("EC SEC1 P-256", ("MHcC", "AQEEI"), 3),
    der_sample("EC SEC1 P-384", ("MIGk", "AgEBBDA"), 3),
    der_sample("EC SEC1 P-521", ("MIHc", "AgEBBEI"), 3),
    der_sample("Ed25519 PKCS#8", ("MC4C", "AQAwBQYDK2Vw"), 1),
    der_sample("openssh-key-v1", ("b3Blbn", "NzaC1rZXktdjEA"), 3),
)


# ── 样本表 ──────────────────────────────────────────────

def _jwt():
    head = base64_url(compact_json({"alg": "HS256", "typ": "JWT"}))
    body = base64_url(compact_json({"sub": "1234567890", "name": "Demo User", "iat": 1516239022}))
    return head + "." + body + "." + fake("jwt", 43)


def _pem(label, begin, end):
    """整块 PEM 私钥，或者只有 BEGIN 行、只有 END 行的半截。标记行分两段写。"""
    body = key_body(label)
    lines = ((begin,) if begin else ()) + body + ((end,) if end else ())
    return Sample(label, lines, body, PEM_FILE)


def _token_row(label, prefix_parts, tail, context="{}"):
    """一串带前缀的令牌，放在一行不带「key、token、secret」这类词的普通文字里：默认规则的 generic-api-key 靠这些词认，
    没有它们才看得出是哪条规则报的。前缀分段写。"""
    value = "".join(prefix_parts) + tail
    return one(label, context.replace("{}", value), tail)


_NOT_ALIGNED_CUT = "只看一段文字最后 600 个字符，是给看板的标题和预览用的，对文件没有意义。"
_NOT_ALIGNED_EMAIL = "不是密钥，自写的密钥扫描本来也不报它；邮箱由隐私扫描管。"
_NOT_ALIGNED_OLD = ("看板的七条旧规则：为显示时宁可多隐去写的，很宽（任何 Bearer <词>、单独的 32 位十六进制）。"
                    "放进提交前的检查会把哈希和编号都拦下。")

_WORD = "demo" + "42"

SAMPLE_TABLE = (
    Row(1, "sk-/rk-/pk- 长串", rule=NEW_RULES[1], samples=(
        _token_row("sk-", ("s", "k-"), fake("sk", 24), "session {} opened"),
        _token_row("rk-", ("r", "k-"), fake("rk", 24), "session {} opened"),
        _token_row("pk-", ("p", "k-"), fake("pk", 24), "session {} opened"),
    )),
    Row(2, "gh?_ 长令牌", rule="github-pat", default=True, samples=(
        _token_row("ghp_", ("gh", "p_"), fake("ghp", 36), "GITHUB_PAT={}"),
    )),
    Row(3, "xox?-", rule="slack-bot-token", default=True, samples=(
        _token_row("xoxb-", ("xo", "xb-"), fake("xoxb-1", 11, string.digits) + "-" + fake("xoxb-2", 11, string.digits)
                   + "-" + fake("xoxb-3", 24), "SLACK_BOT={}"),
    )),
    Row(4, "AKIA（16 位里有 0、1、8、9，默认规则不认）", rule=NEW_RULES[4], samples=(
        _token_row("AKIA", ("AK", "IA"), "0189" + fake("akia", 12, UPPER_DIGITS), "aws id {} for the uploader"),
    )),
    Row(5, "长的 Bearer 串", rule=NEW_RULES[5], samples=(
        one("请求头", "Authorization: Bea" + "rer " + fake("bearer", 32), fake("bearer", 32), HTTP_FILE),
    )),
    # 第 6 条：默认规则里是 generic-api-key 在报。补了名字=值那条以后，这一行同时被它认出来，gitleaks 这时只留更具体的
    # 那条、丢掉名字里带 generic 的那条（实测 8.30.1），所以两个规则名都算数。
    Row(6, "API_KEY 等四个固定名字加值", rule="generic-api-key", default=True, also=(NEW_RULES[34],), samples=(
        one("不带引号的值", "API" + "_KEY=" + fake("apikey", 24), fake("apikey", 24), ENV_FILE),
    )),
    Row(7, "整块 PEM", rule="private-key", default=True, samples=(
        _pem("整块", "-----BEGIN " + "PRIVATE KEY-----", "-----END " + "PRIVATE KEY-----"),
    )),
    Row(8, "只有 BEGIN 行的 PEM", rule=NEW_RULES[8], samples=(
        _pem("END 行被截掉", "-----BEGIN RSA " + "PRIVATE KEY-----", ""),
    )),
    Row(9, "只有 END 行的 PEM", rule=NEW_RULES[9], samples=(
        _pem("BEGIN 行被去掉", "", "-----END EC " + "PRIVATE KEY-----"),
    )),
    Row(10, "只剩正文的私钥", rule=NEW_RULES[10], samples=DER_BODIES),
    Row(11, "Convex 部署钥", rule=NEW_RULES[11], samples=(
        one("prod:<名字>|<钥匙>", "deploy with prod:" + "happy-otter-123|" + fake("convex", 48), fake("convex", 48)),
    )),
    Row(12, "JWT", rule="jwt", default=True, samples=(
        one("三段", "session " + _jwt(), fake("jwt", 43)),
    )),
    Row(13, "sk_live_", rule="stripe-access-token", default=True, samples=(
        _token_row("sk_live_", ("s", "k_", "live_"), fake("stripe", 24), "stripe {}"),
    )),
    Row(14, "whsec_", rule=NEW_RULES[14], samples=(
        _token_row("whsec_", ("wh", "sec_"), fake("whsec", 32), "endpoint signs with {}"),
    )),
    Row(15, "xapp-", rule="slack-app-token", default=True, samples=(
        _token_row("xapp-", ("xa", "pp-"), "1-A0" + fake("xapp-1", 9, UPPER_DIGITS) + "-"
                   + fake("xapp-2", 13, string.digits) + "-" + fake("xapp-3", 64, HEX), "slack app {}"),
    )),
    Row(16, "Slack 回调地址", rule="slack-webhook-url", default=True, samples=(
        _token_row("hooks.slack.com", ("https://hooks.", "slack.com/services/"), "T" + fake("hook-1", 8, UPPER_DIGITS)
                   + "/B" + fake("hook-2", 8, UPPER_DIGITS) + "/" + fake("hook-3", 24), "notify {}"),
    )),
    Row(17, "AIza", rule="gcp-api-key", default=True, samples=(
        _token_row("AIza", ("AI", "za"), fake("aiza", 35), "maps {}"),
    )),
    Row(18, "GOCSPX-", rule=NEW_RULES[18], samples=(
        _token_row("GOCSPX-", ("GOC", "SPX-"), fake("gocspx", 28), "google client {}"),
    )),
    Row(19, "github_pat_", rule="github-fine-grained-pat", default=True, samples=(
        _token_row("github_pat_", ("github", "_pat_"), fake("github-pat", 82), "fine grained {}"),
    )),
    Row(20, "npm_", rule="npm-access-token", default=True, samples=(
        _token_row("npm_", ("np", "m_"), fake("npm", 36), "registry {}"),
    )),
    Row(21, "地址里夹着的密码", rule=NEW_RULES[21], samples=ADDRESS_FORMS),
    Row(22, "钥匙串命令", rule=NEW_RULES[22], samples=(
        one("add-generic-password -w", "security add-generic-password -a deploy -s orcboard-demo -" + "w "
            + phrase("leuchte", "82"), phrase("leuchte", "82"), SHELL_FILE),
        one("unlock-keychain -p", "security unlock-keychain -" + "p " + phrase("schloss", "47") + " build.keychain",
            phrase("schloss", "47"), SHELL_FILE),
    )),
    Row(23, "hf_（34 位里有数字，默认规则不认）", rule=NEW_RULES[23], samples=(
        _token_row("hf_", ("h", "f_"), fake("hf", 30, string.ascii_letters) + "4827", "hub {}"),
    )),
    Row(24, "SG.", rule="sendgrid-api-token", default=True, samples=(
        _token_row("SG.", ("S", "G."), fake("sendgrid-1", 22) + "." + fake("sendgrid-2", 43), "mail {}"),
    )),
    Row(25, "glpat-", rule="gitlab-pat", default=True, samples=(
        _token_row("glpat-", ("gl", "pat-"), fake("glpat", 20), "gitlab {}"),
    )),
    Row(26, "secret_/ntn_", rule=NEW_RULES[26], samples=(
        _token_row("secret_", ("sec", "ret_"), fake("notion-old", 43), "notion {}"),
        _token_row("ntn_", ("nt", "n_"), fake("notion-new", 46), "notion {}"),
    )),
    Row(27, "lin_api_", rule="linear-api-key", default=True, samples=(
        _token_row("lin_api_", ("lin", "_api_"), fake("linear", 40), "linear {}"),
    )),
    Row(28, "sbp_", rule=NEW_RULES[28], samples=(
        _token_row("sbp_", ("sb", "p_"), fake("supabase", 40, HEX), "supabase {}"),
    )),
    Row(29, "dop_v1_", rule="digitalocean-pat", default=True, samples=(
        _token_row("dop_v1_", ("dop", "_v1_"), fake("digitalocean", 64, HEX), "ocean {}"),
    )),
    Row(30, "shpat_", rule="shopify-access-token", default=True, samples=(
        _token_row("shpat_", ("shp", "at_"), fake("shopify", 32, HEX), "shop {}"),
    )),
    Row(31, "pypi-", rule="pypi-upload-token", default=True, samples=(
        _token_row("pypi-", ("py", "pi-"), "AgEIcHlwaS5vcmc" + fake("pypi", 60), "upload {}"),
    )),
    Row(32, "Telegram 机器人令牌", rule=NEW_RULES[32], samples=(
        one("<编号>:AA<主体>", "notify bot " + fake("bot-id", 9, "123456789") + ":" + "AA" + fake("bot-body", 33),
            fake("bot-body", 33)),
    )),
    Row(33, "HTTP Basic", rule=NEW_RULES[33], samples=(
        one("请求头", "Authorization: Bas" + "ic " + base64.b64encode(
            ("deploy:" + phrase("pforte", "93") + "-staging").encode("utf-8")).decode("ascii"),
            base64.b64encode(("deploy:" + phrase("pforte", "93") + "-staging").encode("utf-8")).decode("ascii"),
            HTTP_FILE),
    )),
    Row(34, "名字=值（值是普通口令）", rule=NEW_RULES[34],
        samples=(*ASSIGNMENT_FORMS, *ASSIGNMENT_WORD_VALUES, *ASSIGNMENT_SHAPED_VALUES, *ASSIGNMENT_PUBLIC_VALUES,
                 *ASSIGNMENT_DOTTED_VALUES, *ASSIGNMENT_NAME_FORMS, *ASSIGNMENT_QUOTED_DEFAULTS,
                 *ASSIGNMENT_TRAILING_SEPARATOR_NAMES)),
    Row(35, "文末被截断的钥匙", not_aligned=_NOT_ALIGNED_CUT, samples=(
        one("半截令牌", "preview ends with gh" + "p_" + fake("cut", 10), fake("cut", 10)),
    )),
    Row(36, "邮箱", not_aligned=_NOT_ALIGNED_EMAIL, samples=(
        one("邮箱", "contact deploy-bot" + "@" + "example.com for access", "deploy-bot"),
    )),
    Row(37, "任何 Bearer <词>", not_aligned=_NOT_ALIGNED_OLD, samples=(
        one("Bearer 加短词", "Authorization: Bea" + "rer " + _WORD, _WORD, HTTP_FILE),
    )),
    Row(38, "ghp_ 加任意长度", not_aligned=_NOT_ALIGNED_OLD, samples=(
        one("短的 ghp_", "label gh" + "p_" + _WORD, _WORD),
    )),
    Row(39, "gho_ 加任意长度", not_aligned=_NOT_ALIGNED_OLD, samples=(
        one("短的 gho_", "label gh" + "o_" + _WORD, _WORD),
    )),
    Row(40, "sk- 加带数字的短串", not_aligned=_NOT_ALIGNED_OLD, samples=(
        one("短的 sk-", "label s" + "k-" + _WORD, _WORD),
    )),
    Row(41, "xox 加任意长度", not_aligned=_NOT_ALIGNED_OLD, samples=(
        one("短的 xox", "label xo" + "xz-" + _WORD, _WORD),
    )),
    Row(42, "AKIA 加任意长度", not_aligned=_NOT_ALIGNED_OLD, samples=(
        one("短的 AKIA", "label AK" + "IA" + _WORD, _WORD),
    )),
    Row(43, "单独的 32 位十六进制", not_aligned=_NOT_ALIGNED_OLD, samples=(
        one("32 位十六进制", "checksum " + fake("hex32", 32, HEX), fake("hex32", 32, HEX)),
    )),
)


def table_rows(aligned=True, default=None):
    """样本表里的行：aligned 挑要对齐的还是不对齐的；default 挑默认规则认的（True）、不认的（False）或都要（None）。"""
    return [row for row in SAMPLE_TABLE
            if row.aligned == aligned and (default is None or row.default == default)]


def pairs(rows, first_only=False):
    """（行，样本）一对一对列出来；first_only 时每行只要第一个样本。"""
    return [(row, sample) for row in rows for sample in (row.samples[:1] if first_only else row.samples)]


def slot(row, sample):
    """每个样本一个自己的目录：同一份扫描里各放各的文件。按序号起名，一行里的样本再多也排得下。"""
    return f"r{row.number:02d}-{row.samples.index(sample) + 1:02d}"


def sample_path(row, sample):
    return f"{slot(row, sample)}/{sample.file}"


# ═══ 反例：不该报的 ═══════════════════════════════════════
# 同一个多行文件，一条接一条，每条后面都还有内容。每一行按 RULES 第 1 到 34 条逐行去套都不改：redaction.py 自己就不当它是
# 密钥（SampleTableTest 核对）。「对应」写的是这一行守的是什么。
# 评审打回之后补的三行（变量名里有数字的 $ 变量、命令替换、打了星号又留着四位数字）分两段写：规则补上对应的排除条件
# 之前，整行写在本文件里会被仓库自己的检查拦下。gitleaks 默认规则自带的全局条件只管纯字母的 $VAR 和一整串星号，
# 这三种它不管。
# 第 3 轮评审之后补的三行守的是「值以 $ 开头」那条排除条件该放走的形状：带花括号且名字里有数字的变量（整个值就是
# 一个变量引用）、默认值为空、默认值又是带花括号的变量（后两种 redaction.py 第 34 条不改）。同样分两段写。

# 领队裁定不报、redaction.py 第 34 条却会改的反例：有意比 redaction.py 窄的地方，上面「逐行去套都不改」对它们不适用
# （SampleTableTest 反过来核对它们确实会被改）。现在只有一行：变量引用的默认值是不带花括号的另一个变量。值里没有
# 写死的口令，报了会拦正常提交；和带花括号的那一行只差一对花括号，结果应当一样。分三段写：整行写出来会被 RULES
# 第 34 条改。
RULED_COUNTER_EXAMPLES = (
    ("带引号的变量引用，默认值又是不带花括号的变量", "DB_PASSWORD" + '="${DB_PASSWORD:-' + '$FALLBACK_PASSWORD}"'),
)

COUNTER_EXAMPLES = (
    ("开头的普通文字", "# settings the deploy script reads"),
    ("从环境变量取值的赋值", 'password = os.environ["DB_PASSWORD"]'),
    ("从参数取值的赋值", "password=args.password"),
    ("引用变量", "TOKEN=${TOKEN}"),
    ("空值（下一行是另一条反例）", "API_KEY="),
    ("占位符", "secret_key: <在这里填>"),
    ("没有密码的地址", "DATABASE_URL=postgres://user@host/db"),
    ("普通句子里的 Basic", "The proxy accepts Basic auth only on the staging network."),
    ("普通句子里的 Bearer", "Bearer tokens are rotated every week by the platform team."),
    ("跨行：空值后面紧跟一行普通的「名字: 值」", "API_KEY="),
    ("跨行：上一行的下一行", "description: staging-board-settings"),
    ("跨行：钥匙串命令以 -w 结尾", "security add-generic-password -a deploy -s orcboard-demo -w"),
    ("跨行：下一行是别的命令", "security find-generic-password -a deploy -s orcboard-demo"),
    ("值是成员访问", "apiKey: process.env.API_KEY"),
    ("值是驼峰标识符", "token: authToken"),
    ("值是下划线标识符", "password = db_password"),
    ("值是全大写的标识符", "DEPLOY_TOKEN=DEPLOY_TOKEN_NAME"),
    ("值是数字", "password: 12345678"),
    ("值是带引号的 $ 变量", 'export DB_PASSWORD="$DB_PASSWORD"'),
    ("值是带引号的 $ 变量，变量名里有数字", "REPLICA_PASSWORD" + '="$DB_PASSWORD_1"'),
    ("值是带引号的命令替换", "export DB_PASSWORD" + '="$(cat /run/secrets/db_password)"'),
    ("值是带引号、带花括号的 $ 变量，变量名里有数字", "REPLICA_PASSWORD" + '="${DB_PASSWORD_2}"'),
    ("带引号的变量引用，默认值为空", "DB_PASSWORD" + '="${DB_PASSWORD:-}"'),
    ("带引号的变量引用，默认值又是带花括号的变量", "DB_PASSWORD" + '="${DB_PASSWORD:-${FALLBACK_PASSWORD}}"'),
    *RULED_COUNTER_EXAMPLES,
    ("值是带引号的 {{ }} 变量", 'password: "{{ vault_db_password }}"'),
    ("值是带引号的占位符", 'secret_key: "<your-secret-key>"'),
    ("值已经打了星号", "password: ********"),
    ("值打了星号，后面留着四位数字", "password" + ": ****" + fake("masked-tail", 4, string.digits)),
    ("值已经被隐去", '"token": "[已隐去]",'),
    ("名字里带 public", "NEXT_PUBLIC_API_TOKEN=demo4821"),
    ("名字只是提到密钥：结尾不是那几个词", "SECRET_NAME=orcboard-demo-7"),
    ("名字只是提到密钥：驼峰", 'tokenExpiresAt = "2026-12-03T08:00"'),
    ("名字以 key 结尾，前面不是那几个限定词", "cache_key: board-summary-7"),
    ("结尾的普通文字", "workers: 4"),
)
COUNTER_FILE = "config/board.settings"

# 可以排除、也可以不排除的写法：redaction.py 会改它们，但它们指向别处的值，实现者给规则挂按值的形状排除的条件时可以
# 把它们算进去。这几行不断言报不报，只放进「每条排除条件都有对应用例」那条用例的文件里。分段拼：本文件里没有整行。
OPTIONAL_EXCLUSIONS = (
    *PLAIN_WORD_VALUES,
    "security unlock-keychain -" + 'p "$KEYCHAIN_PASSWORD" build.keychain',
    "DATABASE_URL=postgres://app:" + "${DB_PASSWORD}@db:5432/app",
)


def counter_text():
    return "\n".join(line for _, line in COUNTER_EXAMPLES) + "\n"


def exclusion_corpus_text():
    """反例加上「可以排除」的那几行：每条不带路径的排除条件，都得让这份文件里的某一行不被报出。"""
    rows = [line for _, line in COUNTER_EXAMPLES[:-1]]
    for line in OPTIONAL_EXCLUSIONS:
        rows.extend((line, "# next entry"))
    rows.append(COUNTER_EXAMPLES[-1][1])
    return "\n".join(rows) + "\n"


# ═══ 读配置 ═══════════════════════════════════════

def load_config():
    return tomllib.loads(GITLEAKS_CONFIG.read_text(encoding="utf-8"))


def header_of(text):
    """文件开头的说明：第一行不是注释也不是空行之前的那些注释行。"""
    rows = []
    for row in text.splitlines():
        if row.strip() and not row.lstrip().startswith("#"):
            break
        rows.append(row)
    return "\n".join(rows)


def rule_allowlists(rule):
    """一条规则挂的全部条件（新写法 allowlists 是一组，旧写法 allowlist 是一个）：（键，下标，条件）。"""
    found = [("allowlists", index, entry) for index, entry in enumerate(rule.get("allowlists") or [])]
    if isinstance(rule.get("allowlist"), dict):
        found.append(("allowlist", None, rule["allowlist"]))
    return found


def all_allowlists(config):
    """配置里每条规则挂的每个条件：（规则名，键，下标，条件）。"""
    return [(rule.get("id", "<没有 id>"), key, index, entry)
            for rule in config.get("rules") or [] for key, index, entry in rule_allowlists(rule)]


def toml_key(name):
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name, ensure_ascii=False)


def toml_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    raise TypeError(f"写不出这种值：{type(value).__name__}")


def dump_toml(table, prefix=""):
    """把读进来的配置写回 TOML（只管 gitleaks 配置用到的那几种值）。写出来的再读一遍要和原来的一样，用例里核对。"""
    rows, tables, arrays = [], [], []
    for key, value in table.items():
        if isinstance(value, dict):
            tables.append((key, value))
        elif isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
            arrays.append((key, value))
        else:
            rows.append(f"{toml_key(key)} = {toml_value(value)}")
    text = "\n".join(rows) + ("\n" if rows else "")
    for key, value in tables:
        name = prefix + toml_key(key)
        text += f"\n[{name}]\n" + dump_toml(value, name + ".")
    for key, value in arrays:
        name = prefix + toml_key(key)
        for item in value:
            text += f"\n[[{name}]]\n" + dump_toml(item, name + ".")
    return text


# ═══ 跑命令 ═══════════════════════════════════════

def real_gitleaks(test):
    """真 gitleaks 的路径。本机没设 ORCBOARD_GITLEAKS 时跳过并打印原因；CI 上没设或不能执行时判失败。"""
    path = os.environ.get("ORCBOARD_GITLEAKS", "")
    if path and os.path.isfile(path) and os.access(path, os.X_OK):
        return path
    reason = "没设 ORCBOARD_GITLEAKS" if not path else "ORCBOARD_GITLEAKS 指向的文件不存在或不能执行"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        test.fail(f"CI 上用真 gitleaks 的测试必须跑，不能跳过：{reason}。ci.yml 的 test 任务要在「Run checks」之前跑 "
                  f"{INSTALL_HINT}，把它打印的路径以 ORCBOARD_GITLEAKS=<路径> 写进 $GITHUB_ENV")
    note = (f"{reason}，跳过用真 gitleaks 的测试（不用 gitleaks 的照常跑）；要在本机跑，先 {INSTALL_HINT}，"
            "再把它打印的路径设进 ORCBOARD_GITLEAKS")
    if not _skip_noted:
        _skip_noted.append(True)
        print(f"\ntest_secret_rules_parity: {note}", file=sys.stderr)
    test.skipTest(note)


def run(argv, cwd, env, stdin=None, check=True):
    res = subprocess.run(argv, cwd=cwd, env=env, input=stdin if stdin is not None else "", capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)
    if check and res.returncode != 0:
        raise AssertionError(f"命令失败（{res.returncode}）：{shlex.join(map(str, argv))}\n{res.stdout}{res.stderr}")
    return res


def plain_env():
    """在当前检出里跑命令用的环境：照当前进程的抄一份，去掉钩子里 git 会设的那几个变量。"""
    env = dict(os.environ)
    for name in GIT_HOOK_VARS:
        env.pop(name, None)
    return env


REPORT_ROW = re.compile(r"^\s+(?P<rule>\S+): (?P<file>.+):(?P<line>\d+)(?: \([0-9a-f]{6,}\))?$")


def report_rows(res):
    """检查的输出每行是「规则名: 文件:行号」（后面可以带提交的短号）。返回（规则名，文件，行号）的列表。"""
    rows = []
    for row in (res.stdout + res.stderr).splitlines():
        match = REPORT_ROW.match(row)
        if match:
            rows.append((match["rule"], match["file"], int(match["line"])))
    return rows


# ═══ 夹具 ═══════════════════════════════════════


class ParityTestCase(unittest.TestCase):
    """每个测试一个临时目录：自己的 HOME、空的缓存目录、自己的临时文件目录、不读全局和系统的 git 设置、git 只许走本地。"""

    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="secret-parity-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = plain_env()
        for name in [n for n in env if n.startswith("GIT_CONFIG")]:
            env.pop(name)
        env.pop("ORCBOARD_GITLEAKS", None)
        (self.tmp / "home").mkdir()
        (self.tmp / "scratch").mkdir()
        env.update({
            "HOME": str(self.tmp / "home"),
            "XDG_CACHE_HOME": str(self.tmp / "cache"),
            "XDG_CONFIG_HOME": str(self.tmp / "xdg-config"),
            "TMPDIR": str(self.tmp / "scratch"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0",
            # 临时目录就算放在某个仓库里面，测试里「不是仓库的目录」也不会被 git 当成那个仓库的一部分。
            "GIT_CEILING_DIRECTORIES": str(self.tmp),
        })
        self.env = env
        self.worlds = 0

    # ── 仓库 ──────────────────────────────────────────────

    def git(self, repo, *args, stdin=None, check=True):
        return run(["git", *args], cwd=repo, env=self.env, stdin=stdin, check=check)

    def write(self, base, rel, content):
        path = Path(base) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def commit(self, repo, message):
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", message)
        return self.head(repo)

    def head(self, repo):
        return self.git(repo, "rev-parse", "HEAD").stdout.strip()

    def make_world(self, config_text=None):
        """一个有一次初始提交的小仓库：README、一份源码、检出里 tools/ 下的 .py，再加一份 `.gitleaks.toml`：
        config_text 没给时是检出里的那份（被测的规则），给了就是它（对照用）。"""
        self.worlds += 1
        repo = self.tmp / f"world-{self.worlds}"
        run(["git", "init", "-q", "-b", "main", str(repo)], cwd=self.tmp, env=self.env)
        for key, value in (("user.name", "Parity Tester"), ("user.email", "parity-tester@example.invalid"),
                           ("commit.gpgsign", "false"), ("tag.gpgsign", "false")):
            self.git(repo, "config", key, value)
        self.write(repo, ".gitignore", "__pycache__/\n*.pyc\n")
        self.write(repo, "README.md", "# demo service\n\nA small service used by the rule parity tests.\n")
        self.write(repo, "src/app.py", "def main():\n    return 'ok'\n\n\nif __name__ == '__main__':\n    main()\n")
        (repo / "tools").mkdir()
        for source in sorted(TOOLS.glob("*.py")):
            shutil.copy(source, repo / "tools" / source.name)
        if config_text is None:
            self.assertTrue(GITLEAKS_CONFIG.is_file(), "检出里没有 .gitleaks.toml")
            config_text = GITLEAKS_CONFIG.read_text(encoding="utf-8")
        self.write(repo, ".gitleaks.toml", config_text)
        self.commit(repo, "initial commit")
        return repo

    def make_plain_dir(self, files):
        """一个不是仓库的目录，里面是 files（相对路径 → 内容）。"""
        self.worlds += 1
        directory = self.tmp / f"plain-{self.worlds}"
        self.write(directory, "README.md", "# exported files\n\nA plain directory, not a git repository.\n")
        for rel, content in files.items():
            self.write(directory, rel, content)
        return directory

    def sample_files(self, chosen, placeholder=False):
        """（行，样本）每对一个文件：样本在中间，前后是普通文字。placeholder 时样本的位置先放一行普通文字。"""
        return {sample_path(row, sample): sample.placeholder_text() if placeholder else sample.file_text()
                for row, sample in chosen}

    # ── 被测的脚本 ──────────────────────────────────────────────

    def sweep(self, world, *args):
        """在世界的根下跑 `python3 -I tools/secret_sweep.py <args>`。"""
        self.assertTrue((Path(world) / "tools" / "secret_sweep.py").is_file(), "夹具不对：世界里没有 tools/secret_sweep.py")
        return run([sys.executable, "-I", "tools/secret_sweep.py", *args], cwd=world, env=self.env, check=False)

    def gate(self, repo, *args, stdin=""):
        """在仓库的根下跑检出里的 `python3 -I tools/secret_gate.py <args>`（提交前、推送前的那道检查）。"""
        self.assertTrue(GATE.is_file(), "tools/secret_gate.py 不在")
        return run([sys.executable, "-I", str(GATE), *args], cwd=repo, env=self.env, stdin=stdin, check=False)

    def tree_scan(self, files, config_text=None):
        """把 files 放进一个不是仓库的目录，用一个世界（它的 `.gitleaks.toml` 是 config_text 或检出里的那份）扫它。"""
        world = self.make_world(config_text)
        return self.sweep(world, "tree", "--dir", str(self.make_plain_dir(files)))

    # ── 断言 ──────────────────────────────────────────────

    def assertNoValue(self, res, sample):
        """输出里没有样本的值：整串没有，任何连续 8 个字符的一截也没有（隐去一半也不行）。失败时不把输出印出来。"""
        output = res.stdout + res.stderr
        for value in sample.hidden:
            windows = [value[i:i + 8] for i in range(max(1, len(value) - 7))]
            leaked = sum(1 for window in windows if window in output)
            self.assertEqual(leaked, 0, f"输出里带出了样本「{sample.label}」的值（{leaked} 截）")

    def assertSampleReported(self, res, rows, row, sample):
        """样本被报出：退出 1；样本那个文件、样本第一行，报出的规则名里有表里写的那个；样本前后的普通文字不被报出；
        输出里没有样本的值。"""
        output = res.stdout + res.stderr
        path = sample_path(row, sample)
        where = f"第 {row.number} 条「{row.what}」的样本「{sample.label}」（{path} 第 {sample.first_line} 行）"
        self.assertEqual(res.returncode, 1, f"{where}：有命中应退出 1\n{output}")
        mine = sorted({(rule, line) for rule, file, line in rows if file == path})
        self.assertTrue(any((rule, sample.first_line) in mine for rule in row.accepted_rules),
                        f"{where}：没有被规则 {'、'.join(row.accepted_rules)} 报出；这个文件报出的是 {mine}")
        outside = [(rule, line) for rule, line in mine if not sample.first_line <= line <= sample.last_line]
        self.assertEqual(outside, [], f"{where}：样本前后的普通文字被报出了")
        self.assertNoValue(res, sample)

    def assertEachReported(self, res, chosen):
        rows = report_rows(res)
        for row, sample in chosen:
            with self.subTest(f"第 {row.number} 条 {row.what}：{sample.label}"):
                self.assertSampleReported(res, rows, row, sample)

    def assertNothingReported(self, res, what):
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 0, f"{what}：不该报，应退出 0\n{output}")
        self.assertEqual(report_rows(res), [], f"{what}：不该报\n{output}")


class RealGitleaksTestCase(ParityTestCase):
    def setUp(self):
        super().setUp()
        self.gitleaks = real_gitleaks(self)
        self.env["ORCBOARD_GITLEAKS"] = str(self.gitleaks)


# ═══ 不用 gitleaks：样本表 ═══════════════════════════════════════


class SampleTableTest(unittest.TestCase):
    def test_table_is_aligned_with_rules_by_position(self):
        """保持。验收：样本表和 RULES 按序号对齐，表的长度等于 len(RULES)；以后 RULES 加了新条，长度对不上，测试变红。
        要对齐的是第 1 到 34 条（到 `_assignments` 为止），后面 9 条不对齐。"""
        self.assertEqual(len(SAMPLE_TABLE), len(RULES),
                         "样本表的长度和 redaction.RULES 对不上：RULES 加了或减了条目，样本表要跟着改")
        self.assertEqual([row.number for row in SAMPLE_TABLE], list(range(1, len(RULES) + 1)), "样本表的序号不是从 1 连着数的")
        self.assertIs(RULES[ALIGNED - 1], redaction._assignments, "RULES 第 34 条不是 _assignments：要对齐的范围变了")
        self.assertIs(RULES[ALIGNED], redaction._cut_short, "RULES 第 35 条不是 _cut_short：不对齐的范围变了")
        self.assertEqual([row.number for row in table_rows(aligned=True)], list(range(1, ALIGNED + 1)))
        self.assertEqual([row.number for row in table_rows(aligned=False)], list(range(ALIGNED + 1, len(RULES) + 1)))

    def test_every_sample_is_changed_by_its_own_rule(self):
        """保持。验收：表里每个样本先用 RULES[i] 自己验一遍，确实被这一条改掉了，而且样本的值不在改完的文字里。"""
        for row in SAMPLE_TABLE:
            self.assertTrue(row.samples, f"第 {row.number} 条没有样本")
            for sample in row.samples:
                with self.subTest(f"第 {row.number} 条 {row.what}：{sample.label}"):
                    changed = RULES[row.number - 1](sample.text)
                    self.assertNotEqual(changed, sample.text, "这个样本没有被 RULES 里对应的那一条改掉")
                    self.assertIn(redaction.MARK, changed)
                    for value in sample.hidden:
                        self.assertNotIn(value, changed, "对应的那一条改完以后，样本的值还在")

    def test_two_lists_are_seventeen_each_and_new_rules_cover_the_missing_list(self):
        """保持。「要做的事」第 1 条的两张清单：默认规则已经认的 17 类、不认的 17 类；不认的每一类对着一条要补的规则，
        新规则一共 17 条，名字互不相同，也不和默认规则已经认的那 17 类撞名。"""
        known = table_rows(default=True)
        missing = table_rows(default=False)
        self.assertEqual(len(known), 17)
        self.assertEqual(len(missing), 17)
        self.assertEqual({row.number: row.rule for row in missing}, NEW_RULES)
        self.assertEqual(len(set(NEW_RULES.values())), 17, "新规则的名字有重复")
        self.assertFalse(set(NEW_RULES.values()) & {row.rule for row in known})
        for name in NEW_RULES.values():
            self.assertNotIn("generic", name, "新规则的名字里不能带 generic：gitleaks 会在同一行有别的规则报出时把它丢掉")

    def test_rows_left_out_carry_the_reason_from_the_issue(self):
        """保持。「要做的事」第 3 条：第 35 条、第 36 条、第 37 到 43 条不对齐，理由照抄进样本表；这些行没有期望的规则名。"""
        left_out = table_rows(aligned=False)
        self.assertEqual(len(left_out), 9)
        for row in left_out:
            with self.subTest(f"第 {row.number} 条 {row.what}"):
                self.assertEqual(row.rule, "", "不对齐的行不该写期望的规则名")
                self.assertGreater(len(row.not_aligned), 20, "不对齐的理由没写")
        self.assertIn("600", SAMPLE_TABLE[34].not_aligned)
        self.assertIn("隐私扫描", SAMPLE_TABLE[35].not_aligned)
        for row in SAMPLE_TABLE[36:]:
            self.assertIn("哈希", row.not_aligned)

    def test_lines_around_the_samples_are_ordinary_text(self):
        """保持。夹具：样本前后的行、占位的那一行，按 RULES 第 1 到 34 条去套（逐行、整份都套）一处都不改。"""
        for row, sample in pairs(SAMPLE_TABLE):
            around = "\n".join((*sample.before, "# to be filled in by the operator", *sample.after))
            for index, rule in enumerate(RULES[:ALIGNED], start=1):
                self.assertEqual(rule(around), around, f"{sample.file} 里样本前后的文字被 RULES 第 {index} 条改了")

    def test_counter_examples_are_left_alone_by_the_rules(self):
        """保持。夹具：反例的每一行，按 RULES 第 1 到 34 条逐行去套都不改（redaction.py 自己就不当它是密钥）；
        「可以排除」的那几行则确实会被改（所以它们不在反例里，只算可以不报）。例外是领队裁定不报的那几行
        （RULED_COUNTER_EXAMPLES）：它们在反例文件里，第 34 条确实会改，别的条不改。"""
        ruled = {line for _, line in RULED_COUNTER_EXAMPLES}
        self.assertTrue(ruled <= {line for _, line in COUNTER_EXAMPLES}, "裁定不报的行没有放进反例文件")
        for what, line in COUNTER_EXAMPLES:
            for index, rule in enumerate(RULES[:ALIGNED], start=1):
                if line in ruled and index == ALIGNED:
                    self.assertNotEqual(rule(line), line,
                                        f"反例「{what}」不再被 RULES 第 {index} 条改：它该算普通的反例，不用单列")
                    continue
                self.assertEqual(rule(line), line, f"反例「{what}」被 RULES 第 {index} 条改了，它不该算反例")
        for line in OPTIONAL_EXCLUSIONS:
            self.assertTrue(any(rule(line) != line for rule in RULES[:ALIGNED]),
                            "「可以排除」的一行没有被 RULES 改：它该放进反例")
        for line in PLAIN_WORD_VALUES:
            self.assertNotEqual(RULES[ALIGNED - 1](line), line, "「值是纯字母的单词」的一行没有被 _assignments 改")

    def test_this_file_holds_no_whole_sample(self):
        """保持。验收：假密钥在测试运行时拼出来，不以完整形态写在任何文件里。本文件的文本按 RULES 第 1 到 34 条去套
        （逐行、整份都套）一处都不改。"""
        text = Path(__file__).read_text(encoding="utf-8")
        for index, rule in enumerate(RULES[:ALIGNED], start=1):
            changed = [number for number, line in enumerate(text.splitlines(), start=1) if rule(line) != line]
            self.assertEqual(changed, [], f"本文件这些行被 RULES 第 {index} 条改了（逐行套）")
            whole = rule(text)
            if whole != text:
                moved = [number for number, (old, new) in enumerate(zip(text.splitlines(), whole.splitlines()), start=1)
                         if old != new]
                self.fail(f"本文件被 RULES 第 {index} 条改了（整份套），从第 {moved[:1]} 行起")


# ═══ 不用 gitleaks：读 .gitleaks.toml ═══════════════════════════════════════


class ConfigFileTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.assertTrue(GITLEAKS_CONFIG.is_file(), "检出里没有 .gitleaks.toml")
        self.text = GITLEAKS_CONFIG.read_text(encoding="utf-8")
        self.config = tomllib.loads(self.text)

    def test_default_rules_stay_on(self):
        """保持。「要做的事」第 2 条和不变式：`[extend] useDefault = true` 保留，默认规则一条不关。"""
        extend = self.config.get("extend") or {}
        self.assertIs(extend.get("useDefault"), True, "[extend] useDefault = true 没有保留")
        self.assertFalse(extend.get("disabledRules"), "不许关默认规则（extend.disabledRules）")
        self.assertNotIn("path", extend, "不许把默认规则换成别的配置文件（extend.path）")

    def test_rules_with_a_regex_are_exactly_the_seventeen_new_ones(self):
        """「要做的事」第 2 条、「真实数据的样子」（新规则一共 17 条）：配置里带正则的规则，名字正好是样本表里那 17 个。
        多一条、少一条、改了名、给默认规则换了正则，都不通过。"""
        defined = sorted(rule.get("id", "<没有 id>") for rule in self.config.get("rules") or [] if "regex" in rule)
        self.assertEqual(defined, sorted(NEW_RULES.values()))

    def test_each_new_rule_says_which_redaction_rule_it_mirrors(self):
        """「要做的事」第 2 条：每条新规则的 description 写明对应 redaction.py 的哪一条，写法是带上 `redaction.py`
        和「第 N 条」（N 是 RULES 里从 1 数的序号）。"""
        by_id = {rule.get("id"): rule for rule in self.config.get("rules") or []}
        for number, name in NEW_RULES.items():
            with self.subTest(f"第 {number} 条 → {name}"):
                self.assertIn(name, by_id, f".gitleaks.toml 里没有规则 {name}")
                description = by_id[name].get("description", "")
                self.assertIn("redaction.py", description, f"规则 {name} 的 description 没提 redaction.py")
                self.assertRegex(description, rf"第\s*{number}\s*条",
                                 f"规则 {name} 的 description 没写明对应 redaction.py 第 {number} 条")

    def test_header_says_what_to_do_when_wrongly_blocked(self):
        """「要做的事」第 7 条：开头的说明写明被误拦了怎么办，三句：先把假值改成运行时拼接；确实要放行，就在这份文件里按
        「规则 + 路径 + 文字」加并写理由；不写行内放行记号、不加 `.gitleaksignore`。原来那句「放行项只按路径或按规则加」
        和第 5 条不一致，换掉。"""
        header = header_of(self.text)
        self.assertNotIn("只按路径或按规则加", header, "开头那句「放行项只按路径或按规则加」还在")
        for word, why in (("拼接", "没写先把假值改成运行时拼接"),
                          ("规则", "没写放行项要带上是哪条规则"),
                          ("路径", "没写放行项要带上是哪个路径"),
                          ("文字", "没写放行项要带上是哪一段文字"),
                          ("理由", "没写放行项要写理由"),
                          ("行内", "没写不写行内放行记号"),
                          (".gitleaksignore", "没写不加 .gitleaksignore")):
            with self.subTest(word):
                self.assertIn(word, header, f".gitleaks.toml 开头的说明{why}")

    def test_conditions_hang_on_rules_and_none_excludes_by_word(self):
        """保持。「要做的事」第 4、5 条：排除条件和放行项都挂在规则上（`[[rules.allowlists]]`），不写不挂规则的全局条件；
        不许按词排除（stopwords）；不按提交放行（放行项只按「规则 + 路径 + 文字」加）；每个条件都有正则。"""
        self.assertNotIn("allowlist", self.config, "不许写不挂规则的全局条件 [allowlist]")
        self.assertNotIn("allowlists", self.config, "不许写不挂规则的全局条件 [[allowlists]]")
        for rule_id, key, index, entry in all_allowlists(self.config):
            with self.subTest(f"{rule_id} 的 {key}[{index}]"):
                self.assertFalse(entry.get("stopwords"), "不许按词排除（stopwords）")
                self.assertFalse(entry.get("commits"), "不按提交放行")
                self.assertTrue(entry.get("regexes"), "条件里没有正则：不带正则的条件等于整类或整文件放行")

    def test_entries_with_a_path_name_one_file_one_text_and_a_reason(self):
        """保持。「要做的事」第 5 条：带路径的条件是放行项，只按「哪条规则 + 哪个路径 + 那一段文字的正则」加，每条写明理由；
        不许整文件、整目录放行。gitleaks 里路径和正则默认是「或」，所以必须写 condition = "AND"；每个路径正则在
        已经进了仓库的文件里正好对上一个文件。"""
        with_path = [(rule_id, key, index, entry) for rule_id, key, index, entry in all_allowlists(self.config)
                     if entry.get("paths")]
        if not with_path:
            return
        if checkout_is_git():
            listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, env=plain_env(), capture_output=True,
                                    text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)
            self.assertEqual(listed.returncode, 0, f"git ls-files 失败\n{listed.stderr}")
            tracked = [name for name in listed.stdout.split("\0") if name]
        else:  # 不是 git 检出（比如导出的副本）：拿目录里现有的文件当「已经进了仓库的文件」
            tracked = [path.relative_to(ROOT).as_posix() for path in ROOT.rglob("*")
                       if path.is_file() and "__pycache__" not in path.parts and "node_modules" not in path.parts]
        for rule_id, key, index, entry in with_path:
            with self.subTest(f"{rule_id} 的 {key}[{index}]"):
                self.assertEqual(entry.get("condition"), "AND",
                                 '带路径的放行项没写 condition = "AND"：路径和正则是「或」，等于整文件放行')
                self.assertTrue(entry.get("regexes"), "放行项没写那一段文字的正则")
                self.assertGreater(len(entry.get("description", "").strip()), 5, "放行项没写理由（description）")
                for pattern in entry["paths"]:
                    hits = [name for name in tracked if re.search(pattern, name)]
                    self.assertEqual(len(hits), 1, f"路径 {pattern!r} 对上了 {len(hits)} 个文件：放行项的路径要正好是一个文件")

    def test_no_gitleaksignore_file(self):
        """保持。「要做的事」第 5 条：不加 `.gitleaksignore`。"""
        self.assertFalse((ROOT / ".gitleaksignore").exists(), "仓库根下有 .gitleaksignore")

    def test_written_back_config_reads_the_same(self):
        """保持。家什自查：把配置读进来再写回 TOML，读出来和原来一样（下面「每条排除条件都有对应用例」靠它去掉一条条件）。"""
        self.assertEqual(tomllib.loads(dump_toml(self.config)), self.config)
        sample = {"title": "演示", "extend": {"useDefault": True},
                  "rules": [{"id": "a", "regex": "\\bx\\s*[:=]\\s*\"([^\"]+)\"", "entropy": 3.5, "keywords": ["x", "y"],
                             "allowlists": [{"regexTarget": "match", "regexes": ["^\\$", "'{2}"]},
                                            {"condition": "AND", "paths": ["^docs/a\\.md$"], "regexes": ["-w$"]}]},
                            {"id": "b", "regex": "y", "secretGroup": 1}]}
        self.assertEqual(tomllib.loads(dump_toml(sample)), sample)


# ═══ 用真 gitleaks：扫目录 ═══════════════════════════════════════


class RealGitleaksTreeTest(RealGitleaksTestCase):
    def test_default_only_config_already_reports_the_first_list(self):
        """保持。「要做的事」第 1 条：把配置换成只有 `useDefault = true` 的版本，「默认规则已经认」的 17 类每个样本
        报出，规则名是表里写的那个（gitleaks 自带的）。"""
        chosen = pairs(table_rows(default=True))
        res = self.tree_scan(self.sample_files(chosen), DEFAULT_ONLY_CONFIG)
        rows = report_rows(res)
        for row, sample in chosen:
            with self.subTest(f"第 {row.number} 条 {row.what}：{sample.label}"):
                self.assertIn((row.rule, sample_path(row, sample), sample.first_line), rows,
                              f"默认规则没有用 {row.rule} 报出这个样本")

    def test_default_only_config_does_not_report_the_second_list(self):
        """保持。验收的反证：把配置换成只有 `useDefault = true` 的版本，第 1 步清单里「不认」的那些样本（17 类，每类的
        每个样本，都是默认规则不认的形状）不被报出，证明是新规则在起作用。"""
        chosen = pairs(table_rows(default=False))
        res = self.tree_scan(self.sample_files(chosen), DEFAULT_ONLY_CONFIG)
        self.assertNothingReported(res, "只有默认规则时，「不认」的那 17 类的样本")

    def test_classes_the_default_rules_report_stay_reported(self):
        """保持。不变式：默认规则不关，原来报的照旧报。用仓库的规则扫，「默认规则已经认」的 17 类每个样本在自己那一行
        报出，规则名是表里写的那个，输出里没有样本的值。"""
        chosen = pairs(table_rows(default=True))
        self.assertEachReported(self.tree_scan(self.sample_files(chosen)), chosen)

    def test_classes_the_default_rules_miss_are_reported_by_the_new_rules(self):
        """验收：要对齐的 34 类里默认规则不认的 17 类。每个样本放在一个多行文件的中间一行，前后各有至少一行普通文字；
        `python3 -I tools/secret_sweep.py tree --dir <目录>` 退出 1，报出的行号就是样本那一行，规则名是表里写的那个，
        输出里没有样本的值。样本本身占多行的（私钥），报出的起始行是样本的第一行。每类一个样本。"""
        chosen = pairs(table_rows(default=False), first_only=True)
        self.assertEqual(len(chosen), 17)
        self.assertEachReported(self.tree_scan(self.sample_files(chosen)), chosen)

    def test_every_alternative_a_rule_lists_is_reported(self):
        """「要做的事」第 2 条（让要对齐的每一类都被报出）：RULES 的一条里并列写着几种开头的，每种一个样本，都要报出。
        第 1 条的 sk-、rk-、pk-，第 10 条私钥正文的 8 种固定开头，第 22 条钥匙串命令的 -w 和 -p，第 26 条的 secret_ 和 ntn_。"""
        chosen = pairs([SAMPLE_TABLE[number - 1] for number in (1, 10, 22, 26)])
        self.assertEqual(len(chosen), 3 + 8 + 2 + 2)
        self.assertEachReported(self.tree_scan(self.sample_files(chosen)), chosen)

    def test_six_ways_to_write_an_assignment_are_each_reported(self):
        """验收：名字=值这一类是一组样本。6 种写法每种都要报出：环境变量写法不带引号、export 加双引号、YAML 单引号、
        JSON 字段、驼峰名字、小写名字加冒号不带引号。只认全大写的名字、只认等号、只认不带引号，都会让其中某一种漏掉。"""
        row = SAMPLE_TABLE[ALIGNED - 1]
        chosen = [(row, sample) for sample in ASSIGNMENT_FORMS]
        self.assertEqual(len(chosen), 6)
        self.assertEachReported(self.tree_scan(self.sample_files(chosen)), chosen)

    def test_assignment_values_are_not_excluded_by_word(self):
        """「要做的事」第 4 条：不许加按词排除的条件（比如值里带 fake、example 就不算），那等于整类放行。值里带
        example、fake、public 的普通口令照样报出。"""
        row = SAMPLE_TABLE[ALIGNED - 1]
        chosen = [(row, sample) for sample in ASSIGNMENT_WORD_VALUES]
        self.assertEachReported(self.tree_scan(self.sample_files(chosen)), chosen)

    def test_assignment_values_with_punctuation_are_reported(self):
        """验收：名字=值允许窄到哪。只有「值是纯字母的单词」可以不报，别的收窄都不行：带标点的口令（有数字的、没有
        数字的各一个）不是纯字母的单词，要报出。"""
        row = SAMPLE_TABLE[ALIGNED - 1]
        chosen = [(row, sample) for sample in ASSIGNMENT_SHAPED_VALUES]
        self.assertEachReported(self.tree_scan(self.sample_files(chosen)), chosen)

    def test_assignment_values_that_carry_public_are_reported(self):
        """评审打回之后补。验收：名字=值只许窄到「值是纯字母的单词」；「要做的事」第 4 条：不许按词排除。「名字里有
        public」这条排除条件只许看名字：值以 public- 开头、以 public_ 开头、中间有 -public-、驼峰里有 Public 的口令，
        redaction.py 第 34 条都会改，都要报出。"""
        row = SAMPLE_TABLE[ALIGNED - 1]
        chosen = [(row, sample) for sample in ASSIGNMENT_PUBLIC_VALUES]
        self.assertEqual(len(chosen), 4)
        self.assertEachReported(self.tree_scan(self.sample_files(chosen)), chosen)

    def test_assignment_values_with_a_dotted_part_in_the_middle_are_reported(self):
        """评审打回之后补。验收：名字=值只许窄到「值是纯字母的单词」。「值是不带引号的成员访问」这条排除条件只许看
        名字、分隔符后面紧跟的那个不带引号的值（redaction.py 只在值不带引号、并且从头就是成员访问时才不改）。值的
        中间出现「等号或冒号，后面跟 名字.名字」的三种写法都要报出：双引号里的一串连接参数、双引号里的值、不带引号的值。"""
        row = SAMPLE_TABLE[ALIGNED - 1]
        chosen = [(row, sample) for sample in ASSIGNMENT_DOTTED_VALUES]
        self.assertEqual(len(chosen), 3)
        self.assertEachReported(self.tree_scan(self.sample_files(chosen)), chosen)

    def test_assignment_names_in_other_spellings_are_reported(self):
        """评审打回之后补。验收：名字=值按名字的收窄不行（点名了「只认全大写的名字」）。redaction.py 认的这些名字都要
        报出：首字母大写的 SecretKey、AccessKey、PrivateKey、SigningKey、EncryptionKey（单独出现的，和点后面的）；
        点或下划线后面接小写开头的驼峰；小写后面接 APIKey；只有一个字母的前缀。"""
        row = SAMPLE_TABLE[ALIGNED - 1]
        chosen = [(row, sample) for sample in ASSIGNMENT_NAME_FORMS]
        self.assertEqual(len(chosen), 10)
        self.assertEachReported(self.tree_scan(self.sample_files(chosen)), chosen)

    def test_quoted_variable_references_with_a_literal_default_are_reported(self):
        """第 3 轮评审之后补。验收：名字=值只许窄到「值是纯字母的单词」。「值以 $ 开头」这条排除条件只许放走整个值
        就是一个变量引用、或者整个值就是一段命令替换的；带引号的变量引用里写死了默认口令（冒号加减号、冒号加等号后面
        是字面量）的 7 种写法，redaction.py 第 34 条都会改，都要报出。"""
        row = SAMPLE_TABLE[ALIGNED - 1]
        chosen = [(row, sample) for sample in ASSIGNMENT_QUOTED_DEFAULTS]
        self.assertEqual(len(chosen), 7)
        self.assertEachReported(self.tree_scan(self.sample_files(chosen)), chosen)

    def test_assignment_names_that_end_in_a_separator_are_reported(self):
        """第 3 轮评审之后补。验收：名字=值按名字的收窄不行。名字最后一个词后面跟着分隔符的（password_、api_key_、
        token_、client_secret_），redaction.py 拆词时丢掉空词，都认；4 种写法都要报出。"""
        row = SAMPLE_TABLE[ALIGNED - 1]
        chosen = [(row, sample) for sample in ASSIGNMENT_TRAILING_SEPARATOR_NAMES]
        self.assertEqual(len(chosen), 4)
        self.assertEachReported(self.tree_scan(self.sample_files(chosen)), chosen)

    def test_three_kinds_of_address_with_a_password_are_each_reported(self):
        """验收：地址里夹着的密码也是一组。数据库的（postgres://）、https:// 的、redis:// 的各一个，都要报出。"""
        row = SAMPLE_TABLE[20]
        chosen = [(row, sample) for sample in ADDRESS_FORMS]
        self.assertEqual(len(chosen), 3)
        self.assertEachReported(self.tree_scan(self.sample_files(chosen)), chosen)

    def test_counter_examples_in_one_file_are_not_reported(self):
        """保持。验收：不该报的。反例都放在同一个多行文件里，一条接一条，每条后面都还有内容（最后一条后面也有一行普通
        文字）；整份文件不被报，退出 0。有工单列的那几条（从环境变量或参数取值、引用变量、空值、占位符、没有密码的地址、
        普通句子里的 Basic 和 Bearer、两条跨行的），再加 redaction.py 当作「指向别处」的每种值的形状和「只是提到密钥」
        的名字：「要做的事」第 4 条说的排除条件，每条在这里都有一条对应的反例。评审打回之后补了三行，redaction.py 都
        不改、脚本和配置里常见：带引号的命令替换、带引号且变量名里有数字的 $ 变量、打了星号又留着四位数字的值。
        第 3 轮评审之后又补四行，守住「值以 $ 开头」那条排除条件该放走的形状：带花括号且名字里有数字的变量、默认值
        为空、默认值又是一个变量（带花括号和不带花括号的各一行）。不带花括号的那一行 redaction.py 会改，领队裁定
        不报：值里没有写死的口令。"""
        self.assertGreaterEqual(len(COUNTER_EXAMPLES), 12)
        res = self.tree_scan({COUNTER_FILE: counter_text()})
        output = res.stdout + res.stderr
        reported = sorted({(rule, line) for rule, _, line in report_rows(res)})
        named = [f"第 {line} 行「{COUNTER_EXAMPLES[line - 1][0]}」被 {rule} 报出"
                 for rule, line in reported if 1 <= line <= len(COUNTER_EXAMPLES)]
        self.assertEqual(named, [], "反例被报出了")
        self.assertNothingReported(res, "反例文件")
        self.assertNotIn("staging-board-settings", output)

    def test_rules_left_out_on_purpose_are_not_reported(self):
        """保持。「要做的事」第 3 条：第 35 到 43 条不对齐。它们的样本（文末的半截令牌、邮箱、Bearer 加短词、几种短前缀、
        单独的 32 位十六进制）放在一个多行文件里，用仓库的规则扫不被报出：这几条放进提交前的检查会把哈希和编号都拦下。"""
        left_out = pairs(table_rows(aligned=False))
        self.assertEqual(len(left_out), 9)
        rows = ["# values the board hides on screen but the commit check lets through"]
        for _, sample in left_out:
            rows.extend((*sample.lines, "# next entry"))
        res = self.tree_scan({"ops/display-only.txt": "\n".join(rows) + "\n"})
        self.assertNothingReported(res, "不对齐的那 9 条的样本")

    def test_every_exclusion_without_a_path_has_a_counter_example(self):
        """保持。「要做的事」第 4 条：按值的形状排除的条件（不带路径）算规则定义的一部分，每条都要在验收的反例里有一条
        对应的用例。做法：把这一条正则从配置里去掉，其余不动，再扫「反例加可以排除的那几行」这份文件，必须有哪一行因此
        被报出。没有，要么反例里没有对应它的用例（要加条件先让测试写手补反例），要么这条条件是多余的（默认规则自带的
        全局条件已经不报 $VAR、${VAR}、{{ var }}、一串星号这几种值，不用再写）。今天配置里没有条件，这条用例一条也不查。"""
        config = load_config()
        files = {COUNTER_FILE: exclusion_corpus_text()}
        without_path = [(rule_id, key, index, number)
                        for rule_id, key, index, entry in all_allowlists(config) if not entry.get("paths")
                        for number in range(len(entry.get("regexes") or []))]
        if not without_path:
            return
        baseline = set(report_rows(self.tree_scan(files)))
        for rule_id, key, index, number in without_path:
            with self.subTest(f"{rule_id} 的 {key}[{index}] 第 {number + 1} 条正则"):
                variant = copy.deepcopy(config)
                rule = next(item for item in variant["rules"] if item.get("id") == rule_id)
                entry = rule[key] if index is None else rule[key][index]
                del entry["regexes"][number]
                if not entry["regexes"]:
                    if index is None:
                        del rule[key]
                    else:
                        del rule[key][index]
                        if not rule[key]:
                            del rule[key]
                text = dump_toml(variant)
                self.assertEqual(tomllib.loads(text), variant, "家什坏了：写回的配置读出来不一样")
                res = self.tree_scan(files, text)
                self.assertIn(res.returncode, (0, 1), f"去掉这条条件以后扫描出错\n{res.stdout}{res.stderr}")
                self.assertTrue(set(report_rows(res)) - baseline,
                                f"规则 {rule_id} 的这条排除条件去掉以后，反例文件里没有哪一行因此被报出："
                                "反例里没有对应它的用例，或者它是多余的")


# ═══ 用真 gitleaks：走提交的那几条路 ═══════════════════════════════════════
# 提交前、推送前、GitHub 上的检查用的都是扫提交的用法，和上面扫目录的不是同一种。读同一份配置的几处各一条用例。


class RealGitleaksCommitPathTest(RealGitleaksTestCase):
    def new_class_samples(self):
        return pairs(table_rows(default=False))

    def few_samples(self):
        """走推送和全部历史那两条路的小样：地址里的密码、JSON 字段的名字=值、只有 BEGIN 行的 PEM（占多行）。"""
        return [(SAMPLE_TABLE[20], ADDRESS_FORMS[0]), (SAMPLE_TABLE[33], ASSIGNMENT_FORMS[3]),
                (SAMPLE_TABLE[7], SAMPLE_TABLE[7].samples[0])]

    def commit_samples(self, world, chosen):
        """世界里提交带样本的文件（样本在中间）；返回（提交之前，提交之后）。"""
        base = self.head(world)
        for rel, content in self.sample_files(chosen).items():
            self.write(world, rel, content)
        return base, self.commit(world, "add deploy settings")

    def test_range_reports_a_sample_committed_in_the_middle_of_a_file(self):
        """验收：走提交那条路的一条。临时仓库里提交带样本的文件（样本在中间一行），
        `python3 -I tools/secret_sweep.py range <旧提交> <新提交>` 退出 1，报出那一行。工单要求选一个新规则的类
        （地址里的密码）；这里 17 类新规则的每个样本都走一遍，地址里的密码在其中。GitHub 上的检查跑的就是这种用法。"""
        world = self.make_world()
        chosen = self.new_class_samples()
        self.assertIn((SAMPLE_TABLE[20], ADDRESS_FORMS[0]), chosen)
        base, tip = self.commit_samples(world, chosen)
        self.assertEachReported(self.sweep(world, "range", base, tip), chosen)

    def test_gate_blocks_a_staged_change_that_is_only_the_sample(self):
        """同一规则的其他地方：提交前的检查（tools/secret_gate.py 读同一份配置）。文件先提交好，样本的位置是一行普通
        文字；再把那一行改成样本并暂存。这次改动只有样本那几行，扫描拿到的那一段文字前后都没有别的行：只在一段文字
        最前面才认、或者非要前面有个字符才认的规则，在这里和上面「样本在文件中间」里总有一处漏掉。17 类新规则的每个样本
        都被拦下，退出 1，报出样本那一行。"""
        world = self.make_world()
        chosen = self.new_class_samples()
        for rel, content in self.sample_files(chosen, placeholder=True).items():
            self.write(world, rel, content)
        self.commit(world, "add deploy settings without values")
        for rel, content in self.sample_files(chosen).items():
            self.write(world, rel, content)
        self.git(world, "add", "-A")
        self.assertEachReported(self.gate(world), chosen)

    def test_gate_blocks_a_push_to_a_network_address(self):
        """同一规则的其他地方：推送前的检查（tools/secret_gate.py push，读同一份配置）。带样本的提交推往 GitHub 地址
        （改写到本地裸仓库，不联网），被拦，退出 1，报出样本那一行。"""
        bare = self.tmp / "dest.git"
        run(["git", "init", "-q", "--bare", str(bare)], cwd=self.tmp, env=self.env)
        world = self.make_world()
        self.git(world, "push", "-q", str(bare), "main")
        self.git(world, "config", f"url.{bare}.insteadOf", GITHUB_HTTPS)
        chosen = self.few_samples()
        base, tip = self.commit_samples(world, chosen)
        res = self.gate(world, "push", GITHUB_HTTPS, stdin=f"refs/heads/main {tip} refs/heads/main {base}\n")
        self.assertEachReported(res, chosen)

    def test_refs_reports_a_sample_a_later_commit_removed(self):
        """同一规则的其他地方：扫全部历史（tools/secret_sweep.py refs，每天的兜底检查）。样本只在一个早已被后续提交
        删掉的版本里，照样报出，退出 1。"""
        world = self.make_world()
        chosen = self.few_samples()
        self.commit_samples(world, chosen)
        for rel, content in self.sample_files(chosen, placeholder=True).items():
            self.write(world, rel, content)
        self.commit(world, "move the values out of the repository")
        self.assertEachReported(self.sweep(world, "refs"), chosen)


# ═══ 用真 gitleaks：本仓库自己 ═══════════════════════════════════════


def checkout_is_git():
    """检出的根下有没有 .git（主检出是目录，工作树是文件）。"""
    return (ROOT / ".git").exists()


class RealGitleaksRepositoryTest(RealGitleaksTestCase):
    def need_checkout(self):
        if checkout_is_git():
            return
        note = f"{ROOT.name} 的根下没有 .git，不是 git 检出，扫不了本仓库自己；跳过这一条，其余各条照常跑"
        if os.environ.get("GITHUB_ACTIONS") == "true":
            self.fail(f"CI 上这一条必须跑，不能跳过：{note}")
        self.skipTest(note)

    def here(self, *args):
        """在当前检出的根下跑 `python3 -I tools/secret_sweep.py <args>`：只读，环境照当前进程的。"""
        env = plain_env()
        env["ORCBOARD_GITLEAKS"] = str(self.gitleaks)
        return run([sys.executable, "-I", "tools/secret_sweep.py", *args], cwd=ROOT, env=env, check=False)

    def test_this_repository_is_clean_under_its_own_rules(self):
        """保持。验收：本仓库自己用新规则扫是干净的。`python3 -I tools/secret_sweep.py tree` 退出 0。"""
        self.need_checkout()
        res = self.here("tree")
        self.assertEqual(res.returncode, 0, f"本仓库的文件用自己的规则扫不干净\n{res.stdout}{res.stderr}")

    def test_commits_since_main_are_clean_under_the_repository_rules(self):
        """保持。验收：`python3 -I tools/secret_sweep.py range origin/main HEAD` 退出 0（GitHub 上推 dev 时跑的就是
        这一条）。没有 origin/main 时用 main；两个都没有，本机跳过并写明原因，CI 上判失败。"""
        self.need_checkout()
        base = None
        for name in ("origin/main", "main"):
            found = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"], cwd=ROOT,
                                   env=plain_env(), capture_output=True, text=True, timeout=TIMEOUT)
            if found.returncode == 0:
                base = name
                break
        if base is None:
            note = "这个检出里没有 origin/main，也没有 main，算不出要扫哪一段提交"
            if os.environ.get("GITHUB_ACTIONS") == "true":
                self.fail(f"CI 上这一条必须跑，不能跳过：{note}")
            self.skipTest(note)
        res = self.here("range", base, "HEAD")
        self.assertEqual(res.returncode, 0, f"{base} 之后的提交用仓库的规则扫不干净\n{res.stdout}{res.stderr}")

    def test_clean_without_inline_marks_or_an_ignore_file(self):
        """保持。「要做的事」第 5 条：不在源文件里写 gitleaks 的行内放行记号，不加 `.gitleaksignore`。把已经进了仓库的
        文件导到临时目录（不带 `.gitleaksignore`），直接用 gitleaks 加 `--ignore-gitleaks-allow`（不认行内记号）和仓库
        的规则扫，一处命中都没有：干净不是靠这两样换来的。"""
        self.need_checkout()
        listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, env=plain_env(), capture_output=True,
                                timeout=TIMEOUT)
        self.assertEqual(listed.returncode, 0, "git ls-files 失败")
        export = self.tmp / "export"
        for raw in listed.stdout.split(b"\0"):
            rel = os.fsdecode(raw)
            source = ROOT / rel
            if not rel or rel == ".gitleaksignore" or source.is_symlink() or not source.is_file():
                continue
            target = export / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        empty = self.tmp / "no-ignore-file"
        empty.mkdir()
        res = run([self.gitleaks, "dir", ".", "--no-banner", "--no-color", "--redact", "--ignore-gitleaks-allow",
                   "--gitleaks-ignore-path", str(empty), "--exit-code", "10", "-c", str(GITLEAKS_CONFIG),
                   "-f", "json", "-r", "-"], cwd=export, env=self.env, check=False)
        self.assertIn(res.returncode, (0, 10), f"gitleaks 自己出错了（{res.returncode}）\n{res.stderr[-2000:]}")
        found = sorted((item.get("RuleID"), item.get("File"), item.get("StartLine")) for item in json.loads(res.stdout or "[]"))
        self.assertEqual(found, [], "不认行内放行记号、不带 .gitleaksignore 时，本仓库的文件有命中")

    def test_this_test_file_holds_no_whole_fake_secret(self):
        """保持。验收：假密钥在测试运行时拼出来，不以完整形态写在任何文件里（把本文件放进一个中性的目录，用被测的
        tree 和仓库的规则扫）。"""
        res = self.tree_scan({"copied/test_secret_rules_parity.py.txt": Path(__file__).read_text(encoding="utf-8")})
        self.assertNothingReported(res, "本测试文件的文本")


if __name__ == "__main__":
    unittest.main()
