# 藏密钥

看板只有一处藏密钥的规则：`redaction.py` 的 `redact`（`infer.redact` 就是它）。页面上的工具调用和 agent 说的话、发给模型做概括的回复、发送日志、失败命令、各处报错，都走这一个函数，替换成「[已隐去]」。各出口不再另加规则。

## 认得什么

- 带前缀的令牌：OpenAI 式、GitHub（经典令牌和细粒度令牌）、Slack（机器人、应用、webhook 地址）、AWS 访问密钥 ID、Google API 密钥和 OAuth 客户端密钥、npm、Stripe（密钥和 webhook 签名）、JWT、Convex 部署密钥、Hugging Face、SendGrid、GitLab、Notion、Linear、Supabase、DigitalOcean、Shopify、PyPI、Telegram 机器人。紧贴中文、括号、引号也认。
- 带上下文的凭据：`Authorization` 里 Basic 和 Bearer 后面的值；连接地址里 `用户:密码@主机` 的密码；`security` 命令 `-w`、`-p` 后面的钥匙串密码；名字最后一个词是 secret、password、passwd、passphrase、token、dsn、apikey，或者是 private、api、secret、signing、access、encryption 加 key 的变量和字段，只藏它的值，名字和引号留着。名字里有 public 的不藏；值是变量名、`$VAR`、占位符、`process.env.X` 这类指向别处的也不藏。
- 私钥：整块 PEM；END 行被截掉的；BEGIN 行被 `sed` 去掉、各行被排序打散的（只删密钥行，其余词按原顺序留着）；两行都残缺时，按私钥 base64 固定的开头认，换行、转义换行、引号、逗号、diff 标记、行号隔开的也认。
- 文本末尾被截断的密钥：只看最后 600 个字符，前缀明确像凭据的才藏。
- 看板原来的几条：邮箱、Bearer、GitHub 经典令牌、`sk-` 后面带数字的、Slack、AWS 访问密钥 ID、单独一段正好 32 位的十六进制数。

## 不藏的

提交号（40 位）、文件哈希（64 位等）、UUID、粘贴图片的文件名（`pastes/` 后面的 32 位十六进制数）、`sk-learn` 一类普通词、只提到 secret 的变量名（`SECRET_NAME`、`tokenExpiresAt`）、`MONKEY=...` 这种名字里碰巧有 key 的赋值。

## 来源和限度

规则表改写自 Threadbear（MIT，见 `THIRD_PARTY_NOTICES.md`）。规则只认得写进去的样子，没见过的格式照样会漏；密钥一旦出现在别处，换掉它才算处理完。每条规则在约 1MB 的病态长串上都是线性的，`tests/test_redaction.py` 的 `LongRuns` 会检查。
