#!/usr/bin/env python3
"""按看板与领队技能之间的数据格式约定（docs/contract/lead-board.md）只读检查文件。

用法：
  contract_check.py <coord 目录> [--roles <roles.json>]   检查一个协作目录里领队写的文件
  contract_check.py --self-test                           用 docs/contract/examples/ 自测 schema 和校验器

schema 在 docs/contract/schemas/，是 JSON Schema 的一个小子集（见 SUPPORTED）。用了不支持的关键字，
自测会失败，免得 schema 写了校验器却不查。只用标准库；只读，不写任何文件。

每条问题分两档：
  error  看板读不懂、会显示错或会出错（约定里的「必须」）
  warn   不合约定，但看板按约定降级照常显示（schema 里 "x-severity": "warn" 的部分）
有 error 时退出码是 1。

两侧对多余字段的判法不同（#2459）：
  产出侧    看板自己产出的数据：/api/board 回包（manifest items 里 where 为 api 的几项）、manifest endpoints 和
            actions 分区登记的各接口、各动作回包，以及 board/*.json 这类只被它们 $ref 的 schema。schema 没写
            additionalProperties 时，数据里多出没登记的字段报 error「约定里没有这个字段」，字段改名、写到错的位置
            都能抓到。
  读领队文件  manifest items 里 where 不是 api 的几项（协作目录里的 questions、relay、seat 等，领队技能的
            roles.json、roles show 的输出等），是领队写、看板读的文件。按 docs/contract/lead-board.md「不认识的
            字段一律忽略」照旧宽松，只有 schema 自己写了 additionalProperties: false 的地方才报。
宽松与否按 schema 所在的分区判、不按调用方判：load_validator 查 schema 目录里的 manifest.json，schema 是
where 不为 api 的那几项之一就宽松，其余一律严格（目录里没有 manifest.json 时也严格）。领队技能的契约拷贝
manifest 只有领队那几项，所以 boardcontract 照旧宽松。直接构造 Validator(schema) 默认宽松，要严格时传 strict=True。

严格时谁来报多余字段：声明了 properties、又没写 additionalProperties 的那一层对象报，它认得的字段是自己的
properties 加上 $ref、allOf、anyOf、if/then/else 里各分支声明的字段。分支本身不报（分支看不见父级声明的字段）；
父级不声明 properties 的 anyOf（例如可为 null 的对象、几种完整写法二选一），每个分支就是完整的对象，由分支自己报。
"""

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTRACT_DIR = ROOT / "docs" / "contract"
SCHEMA_DIR = CONTRACT_DIR / "schemas"
EXAMPLES_DIR = CONTRACT_DIR / "examples"
MANIFEST = SCHEMA_DIR / "manifest.json"

# 校验器认得的关键字。schema 里出现别的关键字，自测失败。
SUPPORTED = frozenset({
    "$schema", "$id", "$defs", "$ref", "$comment", "title", "description", "examples",
    "type", "enum", "const", "pattern", "minLength", "maxLength", "format",
    "minimum", "maximum", "exclusiveMinimum",
    "properties", "required", "additionalProperties", "propertyNames",
    "items", "minItems", "maxItems",
    "anyOf", "allOf", "not", "if", "then", "else",
    # 本仓库自己加的，标准 JSON Schema 校验器会忽略它们
    "x-severity", "x-unique-by", "x-member-of", "x-contract-version", "x-read-by", "x-written-by",
    "x-on-missing", "x-board-reads", "x-schema-version",
    "x-local-only", "x-cross-site-guarded", "x-sends-text", "x-ui",
})
EXTRA_FIELD = "约定里没有这个字段"
TYPES = ("object", "array", "string", "integer", "number", "boolean", "null")
FORMATS = ("date-time",)


class SchemaError(Exception):
    """The schema itself is outside the supported subset."""


def _type_ok(value, name):
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return type(value) is int
    if name == "number":
        return type(value) in (int, float)
    if name == "boolean":
        return type(value) is bool
    if name == "null":
        return value is None
    raise SchemaError(f"不认识的 type {name!r}")


def _type_name(value):
    for name in ("null", "boolean", "integer", "number", "string", "array", "object"):
        if _type_ok(value, name):
            return name
    return type(value).__name__


def _date_time_ok(value):
    """ISO 8601 with a time zone, as the contract asks (Z or an offset)."""
    if not isinstance(value, str) or "T" not in value:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _show(value):
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 60 else text[:57] + "..."


class Validator:
    """Validates one value against one schema document. Problems are (severity, path, message)."""

    def __init__(self, schema, base_dir=None, schema_path=None, strict=False):
        self.root = schema
        # strict: 没写 additionalProperties 的对象拒收多余字段（产出侧，见模块文档串）
        self.strict = strict
        self._extras_on = strict
        self._known = {}
        self.schema_path = Path(schema_path).resolve() if schema_path else None
        self.base_dir = Path(base_dir).resolve() if base_dir else (self.schema_path.parent if self.schema_path else None)
        self._doc_cache = {}
        self._file_map = {}
        if self.schema_path:
            self._doc_cache[str(self.schema_path)] = schema
            self._register_nodes(schema, self.schema_path)
        check_schema(schema)

    def _register_nodes(self, node, path):
        if isinstance(node, dict):
            self._file_map[id(node)] = path
            for v in node.values():
                self._register_nodes(v, path)
        elif isinstance(node, list):
            for item in node:
                self._register_nodes(item, path)

    def _load_doc(self, target_path):
        resolved_path = str(target_path.resolve())
        if resolved_path in self._doc_cache:
            return self._doc_cache[resolved_path]
        try:
            raw = target_path.read_text(encoding="utf-8")
            doc = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SchemaError(f"读取 schema 文件 {target_path} 失败：{exc}") from exc
        check_schema(doc)
        self._doc_cache[resolved_path] = doc
        self._register_nodes(doc, target_path)
        return doc

    def resolve(self, ref, context=None):
        file_part, _, fragment = ref.partition("#")
        if not file_part:
            doc = self.root
            if context is not None and id(context) in self._file_map:
                doc_path = self._file_map[id(context)]
                doc = self._doc_cache.get(str(doc_path.resolve()), self.root)
        else:
            current_dir = None
            if context is not None and id(context) in self._file_map:
                current_dir = self._file_map[id(context)].parent
            elif self.base_dir is not None:
                current_dir = self.base_dir

            target_path = None
            if current_dir is not None:
                p = (current_dir / file_part).resolve()
                if p.is_file():
                    target_path = p
            if target_path is None and self.base_dir is not None:
                p = (self.base_dir / file_part).resolve()
                if p.is_file():
                    target_path = p

            if target_path is None:
                raise SchemaError(f"$ref {ref!r} 找不到目标文件")
            doc = self._load_doc(target_path)

        if not fragment or fragment == "/":
            return doc

        frag = fragment[1:] if fragment.startswith("/") else fragment
        parts = frag.split("/") if frag else []
        node = doc
        for part in parts:
            if not isinstance(node, dict) or part not in node:
                raise SchemaError(f"$ref {ref!r} 指不到东西")
            node = node[part]
        return node

    def validate(self, value, ref=None):
        schema = self.resolve(ref) if ref else self.root
        problems = []
        self._check(value, schema, "$", "error", problems)
        return problems

    def _ok(self, value, schema, severity, branch=True):
        """Whether value passes schema with no error (warnings do not count against it). By default the schema is a
        condition (not, if), not a whole object shape, so it is judged as a branch: it does not refuse extra fields."""
        found = []
        self._check(value, schema, "$", severity, found, branch)
        return not any(s == "error" for s, _, _ in found)

    def _check(self, value, schema, path, severity, out, branch=False):
        """branch: schema is a part of an object shape whose fields its parent declares (allOf, if/then/else, a $ref
        next to properties), so in strict mode it does not refuse fields it does not declare itself."""
        if schema is True or schema == {}:
            return
        if schema is False:
            out.append((severity, path, "这里不该有值"))
            return
        severity = schema.get("x-severity", severity)
        owns = isinstance(schema.get("properties"), dict)
        if "$ref" in schema:
            self._check(value, self.resolve(schema["$ref"], context=schema), path, severity, out, branch or owns)

        types = schema.get("type")
        if types is not None:
            names = types if isinstance(types, list) else [types]
            if not any(_type_ok(value, n) for n in names):
                out.append((severity, path, f"类型应为 {'/'.join(names)}，实际是 {_type_name(value)}"))
                return
        if "const" in schema and value != schema["const"]:
            out.append((severity, path, f"应为 {_show(schema['const'])}，实际是 {_show(value)}"))
        if "enum" in schema and not any(value == v and type(value) is type(v) for v in schema["enum"]):
            allowed = "、".join(_show(v) for v in schema["enum"])
            out.append((severity, path, f"取值 {_show(value)} 不认识，只能是 {allowed}"))

        if isinstance(value, str):
            self._check_string(value, schema, path, severity, out)
        if type(value) in (int, float):
            self._check_number(value, schema, path, severity, out)
        if isinstance(value, dict):
            self._check_object(value, schema, path, severity, out, branch)
        if isinstance(value, list):
            self._check_array(value, schema, path, severity, out)

        for sub in schema.get("allOf", ()):
            self._check(value, sub, path, severity, out, branch=True)
        if "anyOf" in schema:
            self._check_any_of(value, schema, path, severity, out, branch or owns)
        if "not" in schema and self._ok(value, schema["not"], "error"):
            out.append((severity, path, schema["not"].get("description") or "不应符合这种写法"))
        if "if" in schema:
            then_else = schema.get("then") if self._ok(value, schema["if"], "error") else schema.get("else")
            if then_else is not None:
                self._check(value, then_else, path, severity, out, branch=True)

    def _check_any_of(self, value, schema, path, severity, out, branch):
        """A branch passes when it has no error of its own; its explicit warnings still count. The branches are
        judged as errors, so a warn context around them does not make every branch pass.

        In strict mode a branch that is a whole object shape refuses extra fields, which also tells shapes apart.
        When no branch passes that way, the first branch that passes without the extra-field check is taken and its
        extra fields are reported one by one, so a renamed field reads as that field, not as "matches no shape"."""
        for b in schema["anyOf"]:
            found = []
            self._check(value, b, path, "error", found, branch)
            if not any(s == "error" for s, _, _ in found):
                out.extend(found)
                return
        if self._extras_on:
            for b in schema["anyOf"]:
                self._extras_on = False
                try:
                    passes = self._ok(value, b, "error", branch)
                finally:
                    self._extras_on = True
                if passes:
                    self._check(value, b, path, severity, out, branch)
                    return
        titles = [b.get("title") or self._ref_title(b) for b in schema["anyOf"]]
        named = "、".join(t for t in titles if t)
        out.append((severity, path, f"不符合任何一种允许的写法{('（' + named + '）') if named else ''}"))

    def _declared(self, schema, seen=None):
        """The field names an object shape declares: its properties and those of its $ref, allOf, anyOf and
        if/then/else parts. None when a part allows any extra field (additionalProperties other than false)."""
        if not isinstance(schema, dict):
            return set()
        seen = set() if seen is None else seen
        if id(schema) in seen:
            return set()
        seen.add(id(schema))
        names = set(schema.get("properties") or ())
        parts = []
        if "$ref" in schema:
            parts.append(self.resolve(schema["$ref"], context=schema))
        parts.extend(schema.get("allOf", ()))
        parts.extend(schema.get("anyOf", ()))
        parts.extend(schema[k] for k in ("if", "then", "else") if k in schema)
        for part in parts:
            if isinstance(part, dict) and part.get("additionalProperties", False) is not False:
                return None
            sub = self._declared(part, seen)
            if sub is None:
                return None
            names |= sub
        return names

    def _ref_title(self, schema):
        ref = schema.get("$ref") if isinstance(schema, dict) else None
        if not ref:
            return None
        target = self.resolve(ref, context=schema)
        return target.get("title") or ref.rsplit("/", 1)[-1]

    def _check_string(self, value, schema, path, severity, out):
        if "minLength" in schema and len(value) < schema["minLength"]:
            out.append((severity, path, f"至少 {schema['minLength']} 个字，实际 {len(value)} 个"))
        if "maxLength" in schema and len(value.strip()) > schema["maxLength"]:
            out.append((severity, path, f"超过 {schema['maxLength']} 字（{len(value.strip())} 字）"))
        if "pattern" in schema and not re.search(schema["pattern"], value):
            hint = schema.get("description") or f"不符合格式 {schema['pattern']}"
            out.append((severity, path, f"{_show(value)} {hint}"))
        if schema.get("format") == "date-time" and not _date_time_ok(value):
            out.append((severity, path, f"{_show(value)} 不是带时区的 ISO 8601 时间"))

    def _check_number(self, value, schema, path, severity, out):
        if "minimum" in schema and value < schema["minimum"]:
            out.append((severity, path, f"不能小于 {schema['minimum']}，实际是 {value}"))
        if "maximum" in schema and value > schema["maximum"]:
            out.append((severity, path, f"不能大于 {schema['maximum']}，实际是 {value}"))
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            out.append((severity, path, f"必须大于 {schema['exclusiveMinimum']}，实际是 {value}"))

    def _check_object(self, value, schema, path, severity, out, branch=False):
        props = schema.get("properties", {})
        for key in schema.get("required", ()):
            if key not in value:
                out.append((severity, f"{path}.{key}", "缺这个字段"))
        for key, sub in props.items():
            if key in value:
                self._check(value[key], sub, f"{path}.{key}", severity, out)
        extra = schema.get("additionalProperties", True)
        for key in value:
            if key in props:
                continue
            if extra is False:
                out.append((severity, f"{path}.{key}", EXTRA_FIELD))
            elif isinstance(extra, dict):
                self._check(value[key], extra, f"{path}.{key}", severity, out)
        if self._extras_on and not branch and isinstance(schema.get("properties"), dict) \
                and "additionalProperties" not in schema:
            if id(schema) not in self._known:
                self._known[id(schema)] = self._declared(schema)
            known = self._known[id(schema)]
            if known is not None:
                for key in value:
                    if key not in known:
                        out.append((severity, f"{path}.{key}", EXTRA_FIELD))
        if "propertyNames" in schema:
            for key in value:
                self._check(key, schema["propertyNames"], f"{path}.{key}（键名）", severity, out)
        for rule in schema.get("x-member-of", ()):
            self._check_member(value, rule, path, severity, out)

    def _check_member(self, value, rule, path, severity, out):
        """{"value": field, "list": field, "key": field}: value[field] is one of value[list][*][key], or null."""
        field = rule["value"]
        if field not in value or value[field] is None:
            return
        items = value.get(rule["list"])
        keys = [i.get(rule["key"]) for i in items if isinstance(i, dict)] if isinstance(items, list) else []
        if value[field] not in keys:
            out.append((rule.get("x-severity", severity), f"{path}.{field}",
                        f"{_show(value[field])} 不是 {rule['list']} 里某一项的 {rule['key']}"))

    def _check_array(self, value, schema, path, severity, out):
        if "minItems" in schema and len(value) < schema["minItems"]:
            out.append((severity, path, f"至少要 {schema['minItems']} 项，实际 {len(value)} 项"))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            out.append((severity, path, f"最多 {schema['maxItems']} 项，实际 {len(value)} 项"))
        if "items" in schema:
            for index, item in enumerate(value):
                self._check(item, schema["items"], f"{path}[{index}]", severity, out)
        key = schema.get("x-unique-by")
        if key:
            seen = set()
            for index, item in enumerate(value):
                if not isinstance(item, dict) or not isinstance(item.get(key), (str, int)):
                    continue
                if item[key] in seen:
                    out.append((severity, f"{path}[{index}].{key}", f"{_show(item[key])} 重复"))
                seen.add(item[key])


def check_schema(schema, where="$"):
    """Raise SchemaError when the schema uses a keyword or type the validator does not support."""
    if isinstance(schema, bool):
        return
    if not isinstance(schema, dict):
        raise SchemaError(f"{where}: schema 必须是对象或布尔值")
    for key, sub in schema.items():
        if key not in SUPPORTED:
            raise SchemaError(f"{where}: 不支持的关键字 {key!r}")
        if key in ("properties", "$defs"):
            for name, child in sub.items():
                check_schema(child, f"{where}.{key}.{name}")
        elif key in ("items", "not", "if", "then", "else", "additionalProperties", "propertyNames"):
            check_schema(sub, f"{where}.{key}")
        elif key in ("anyOf", "allOf"):
            for index, child in enumerate(sub):
                check_schema(child, f"{where}.{key}[{index}]")
        elif key == "type":
            for name in sub if isinstance(sub, list) else [sub]:
                if name not in TYPES:
                    raise SchemaError(f"{where}: 不认识的 type {name!r}")
        elif key == "format" and sub not in FORMATS:
            raise SchemaError(f"{where}: 不支持的 format {sub!r}")
        elif key == "pattern":
            try:
                re.compile(sub)
            except re.error as exc:
                raise SchemaError(f"{where}: pattern 写错了：{exc}") from None
        elif key == "x-severity" and sub not in ("error", "warn"):
            raise SchemaError(f"{where}: x-severity 只能是 error 或 warn")


def load_manifest(schema_dir=SCHEMA_DIR):
    return json.loads((Path(schema_dir) / "manifest.json").read_text(encoding="utf-8"))


def reads_lead_file(name, schema_dir=SCHEMA_DIR):
    """Whether schema name (relative to schema_dir) is one of the files the lead writes and the board reads: a
    manifest item whose where is not api. Those stay lenient on extra fields; see the module docstring."""
    try:
        manifest = load_manifest(schema_dir)
    except (OSError, ValueError):
        return False
    target = (Path(schema_dir) / name).resolve()
    return any(
        item.get("where") != "api" and (Path(schema_dir) / item["schema"]).resolve() == target
        for item in manifest.get("items", ())
        if isinstance(item, dict) and isinstance(item.get("schema"), str)
    )


def load_validator(name, schema_dir=SCHEMA_DIR):
    """The validator for schema name in schema_dir: strict on extra fields on the producer side, lenient for the
    files the lead writes (see the module docstring)."""
    path = (Path(schema_dir) / name).resolve()
    return Validator(json.loads(path.read_text(encoding="utf-8")), base_dir=Path(schema_dir).resolve(), schema_path=path,
                     strict=not reads_lead_file(name, schema_dir))


def _read_value(path, kind):
    """(value, problem): the file's content as the contract item reads it. JSON items are parsed, text items
    decoded. A file that cannot be read or parsed is one error."""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        return None, f"读不了文件：{exc.strerror or exc}"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "不是合法的 UTF-8 文本"
    if kind == "text":
        return text, None
    try:
        return json.loads(text), None
    except ValueError as exc:
        return None, f"不是合法的 JSON：{exc}"


def check_file(path, item, schema_dir=SCHEMA_DIR):
    """[(severity, path, message)] for one file of a manifest item."""
    value, problem = _read_value(path, item["kind"])
    if problem:
        return [("error", "$", problem)]
    name_pattern = item.get("file_pattern")
    problems = []
    if name_pattern and not re.fullmatch(name_pattern, Path(path).name):
        problems.append(("error", "（文件名）", f"文件名应符合 {name_pattern}"))
    problems.extend(load_validator(item["schema"], schema_dir).validate(value))
    return problems


def check_coord(coord, roles=None, schema_dir=SCHEMA_DIR):
    """[(file name, status, problems)] for every coord file the contract names. status is ok, warn, error or
    missing. Only reads."""
    coord = Path(coord)
    results = []
    for item in load_manifest(schema_dir)["items"]:
        if item.get("where") != "coord":
            continue
        paths = sorted(coord.glob(item["glob"])) if "glob" in item else [coord / item["file"]]
        paths = [p for p in paths if p.is_file()]
        if not paths:
            results.append((item.get("glob") or item["file"], "missing", []))
            continue
        for path in paths:
            results.append(_result(path.name, check_file(path, item, schema_dir)))
    if roles is not None:
        item = next(i for i in load_manifest(schema_dir)["items"] if i["id"] == "roles")
        if Path(roles).is_file():
            results.append(_result(str(roles), check_file(roles, item, schema_dir)))
        else:
            results.append((str(roles), "missing", []))
    return results


def _result(name, problems):
    if any(s == "error" for s, _, _ in problems):
        return name, "error", problems
    return name, ("warn" if problems else "ok"), problems


STATUS_WORDS = {"ok": "OK   ", "warn": "WARN ", "error": "ERROR", "missing": "缺失 "}


def report(results, out=None):
    out = out or sys.stdout
    for name, status, problems in results:
        out.write(f"{STATUS_WORDS[status]} {name}\n")
        for severity, path, message in problems:
            out.write(f"    {severity:<5} {path}: {message}\n")
    errors = sum(1 for _, s, _ in results if s == "error")
    warns = sum(1 for _, s, _ in results if s == "warn")
    checked = sum(1 for _, s, _ in results if s != "missing")
    out.write(f"检查了 {checked} 个文件：{errors} 个出错，{warns} 个有提醒\n")
    return errors


def self_test(schema_dir=SCHEMA_DIR, examples_dir=EXAMPLES_DIR, out=None):
    """Every manifest item has a schema in the supported subset and examples that behave as written.
    Returns the list of failures."""
    out = out or sys.stdout
    failures = []
    manifest = load_manifest(schema_dir)
    if type(manifest.get("contract_version")) is not int:
        failures.append("manifest.json 缺整数 contract_version")
    ids = [i["id"] for i in manifest["items"]]
    schemas = {i["schema"] for i in manifest["items"]}
    on_disk = {p.name for p in Path(schema_dir).glob("*.schema.json") if p.name != "error.schema.json"}
    for name in sorted(on_disk - schemas):
        failures.append(f"{name} 不在 manifest.json 里")
    for item in manifest["items"]:
        try:
            validator = load_validator(item["schema"], schema_dir)
        except (OSError, ValueError, SchemaError) as exc:
            failures.append(f"{item['id']}: schema {item['schema']} 用不了：{exc}")
            continue
        if validator.root.get("x-contract-version") != manifest.get("contract_version"):
            failures.append(f"{item['id']}: {item['schema']} 的 x-contract-version 和 manifest 不一致")
        example_path = Path(examples_dir) / f"{item['id']}.json"
        try:
            examples = json.loads(example_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            failures.append(f"{item['id']}: 没有可用的例子 {example_path.name}：{exc}")
            continue
        if not examples.get("valid") or not examples.get("invalid"):
            failures.append(f"{item['id']}: 例子里合格和不合格的都至少要一个")
        for index, case in enumerate(examples.get("valid", ())):
            try:
                problems = validator.validate(case["value"], case.get("ref"))
            except SchemaError as exc:
                failures.append(f"{item['id']} valid[{index}]: {exc}")
                continue
            worst = "error" if any(s == "error" for s, _, _ in problems) else ("warn" if problems else "ok")
            if worst != case.get("expect", "ok"):
                failures.append(f"{item['id']} valid[{index}] 应为 {case.get('expect', 'ok')}，实际 {worst}：{problems}")
        for index, case in enumerate(examples.get("invalid", ())):
            try:
                problems = validator.validate(case["value"], case.get("ref"))
            except SchemaError as exc:
                failures.append(f"{item['id']} invalid[{index}]: {exc}")
                continue
            want = case.get("expect", "error")
            found = [p for p in problems if p[0] == want]
            if not found:
                failures.append(f"{item['id']} invalid[{index}] 应报 {want}，实际 {problems}")
            elif case.get("path") and not any(p[1] == case["path"] for p in found):
                failures.append(f"{item['id']} invalid[{index}] 应在 {case['path']} 报 {want}，实际 {found}")
    if len(ids) != len(set(ids)):
        failures.append("manifest.json 里 id 重复")
    for failure in failures:
        out.write(f"contract_check 自测失败：{failure}\n")
    if not failures:
        out.write(f"contract_check 自测通过：{len(ids)} 项约定\n")
    return failures


def check_schema_target(schema_id, target, schema_dir=SCHEMA_DIR):
    """[(file name, status, problems)] validating arbitrary JSON against one manifest schema item."""
    manifest = load_manifest(schema_dir)
    item = next((i for i in manifest["items"] if i["id"] == schema_id), None)
    if not item:
        return [("（schema）", "error", [("error", "$", f"manifest.json 里没有约定 {schema_id!r}")])]
    if target == "-":
        name = "<stdin>"
        try:
            raw = sys.stdin.read()
        except OSError as exc:
            return [(name, "error", [("error", "$", f"无法读取标准输入：{exc}")])]
    else:
        path = Path(target)
        name = path.name
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            return [(name, "error", [("error", "$", f"无法读取文件：{exc.strerror or exc}")])]
        except UnicodeDecodeError:
            return [(name, "error", [("error", "$", "不是合法的 UTF-8 文本")])]
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return [(name, "error", [("error", "$", f"不是合法的 JSON：{exc}")])]
    if isinstance(data, dict) and "valid" in data and isinstance(data.get("valid"), list) and data["valid"]:
        val = data["valid"][0]
        if isinstance(val, dict) and "value" in val:
            data = val["value"]
    validator = load_validator(item["schema"], schema_dir)
    problems = validator.validate(data)
    return [_result(name, problems)]


def main(argv=None):
    parser = argparse.ArgumentParser(description="按看板与领队技能的数据格式约定只读检查文件")
    parser.add_argument("coord", nargs="?", help="要检查的协作目录（.claude/coord 或 .scratch/coord）")
    parser.add_argument("--roles", help="同时检查这个 roles.json")
    parser.add_argument("--self-test", action="store_true", help="用 docs/contract/examples/ 自测")
    parser.add_argument("--schema", nargs=2, metavar=("ID", "FILE"), help="用清单里指定约定校验任意 JSON（- 为标准输入）")
    args = parser.parse_args(argv)
    if args.self_test:
        return 1 if self_test() else 0
    if args.schema:
        schema_id, target = args.schema
        return 1 if report(check_schema_target(schema_id, target)) else 0
    if not args.coord:
        parser.error("要给出协作目录，或用 --self-test，或用 --schema")
    if not Path(args.coord).is_dir():
        parser.error(f"{args.coord} 不是目录")
    return 1 if report(check_coord(args.coord, roles=args.roles)) else 0


if __name__ == "__main__":
    sys.exit(main())
