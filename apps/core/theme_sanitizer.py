"""AST-based CSS sanitizer for user and per-application custom themes."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import tinycss2
from constance import config
from django.conf import settings
from django.contrib.staticfiles.storage import staticfiles_storage
from PIL import Image, UnidentifiedImageError

MAX_RAW_CSS_BYTES = 512 * 1024
MAX_RULES = 3000
MAX_NESTING_DEPTH = 3
MAX_SELECTOR_LENGTH = 512
MAX_DATA_URI_BYTES = 128 * 1024
MAX_TOTAL_DATA_URI_BYTES = 512 * 1024
MAX_DATA_URI_COUNT = 20
MAX_IMAGE_DIMENSION = 2048

LUNASPIRE_ORIGIN_PLACEHOLDER = "__LUNASPIRE_ORIGIN__"
STATIC_IMG_PLACEHOLDER = "__STATIC_IMG__"

_WHITENOISE_HASH_RE = re.compile(r"^(.+)\.[0-9a-f]{12}(\.[A-Za-z0-9]+)$")
_DATA_URI_RE = re.compile(
    r"^data:image/(png|jpeg|jpg|gif|webp);base64,([A-Za-z0-9+/=\s]+)$",
    re.IGNORECASE,
)
_SAFE_CDN_PATH_RE = re.compile(
    r"^[A-Za-z0-9/_\.\-]+\.(?:png|jpe?g|gif|webp|ico)$",
    re.IGNORECASE,
)
_CUSTOM_PROP_RE = re.compile(r"^--[A-Za-z0-9_-]{1,64}$")
_SENSITIVE_ATTR_SUBSTRINGS = ("csrf", "token", "password", "nonce", "secret", "cookie")
_BLOCKED_ATTR_NAMES = frozenset({"value", "name", "content", "action", "src", "formaction"})

_SAFE_ATTR_NAMES = frozenset({
    "type", "style", "class", "id", "href", "target", "disabled", "checked",
    "readonly", "selected", "dir", "lang", "role", "colspan", "rowspan",
    "align", "valign", "width", "height", "alt", "title", "rel", "tabindex",
    "data-theme", "data-current-rating", "data-rating",
})

_HARD_BLOCKED_PROPS = frozenset({
    "behavior", "-ms-behavior", "-moz-binding", "binding",
    "user-modify", "-webkit-user-modify", "-moz-user-modify",
})

# Grouped into tuples so the allowlist stays compact and readable.
_ALLOWED_PROP_GROUPS = (
    # Box model & layout
    "display", "position", "top", "right", "bottom", "left", "inset",
    "float", "clear", "z-index", "zoom", "overflow", "overflow-x", "overflow-y",
    "visibility", "box-sizing", "vertical-align", "clip", "clip-path",
    "width", "min-width", "max-width", "height", "min-height", "max-height",
    "margin", "margin-top", "margin-right", "margin-bottom", "margin-left",
    "padding", "padding-top", "padding-right", "padding-bottom", "padding-left",
    # Flex & Grid
    "flex", "flex-grow", "flex-shrink", "flex-basis", "flex-direction",
    "flex-wrap", "flex-flow", "justify-content", "align-items", "align-self",
    "align-content", "order", "gap", "row-gap", "column-gap",
    "grid", "grid-template", "grid-template-columns", "grid-template-rows",
    "grid-auto-columns", "grid-auto-rows", "grid-auto-flow", "grid-column", "grid-row",
    # Typography
    "color", "font", "font-family", "font-size", "font-weight", "font-style",
    "font-variant", "line-height", "letter-spacing", "word-spacing",
    "text-align", "text-decoration", "text-decoration-color", "text-decoration-style",
    "text-transform", "text-indent", "text-shadow", "text-overflow",
    "white-space", "word-wrap", "overflow-wrap", "word-break",
    # Backgrounds & Borders
    "background", "background-color", "background-image", "background-position",
    "background-position-x", "background-position-y", "background-repeat",
    "background-attachment", "background-size", "background-clip", "background-origin",
    "border", "border-width", "border-style", "border-color", "border-collapse", "border-spacing",
    "border-top", "border-top-width", "border-top-style", "border-top-color",
    "border-right", "border-right-width", "border-right-style", "border-right-color",
    "border-bottom", "border-bottom-width", "border-bottom-style", "border-bottom-color",
    "border-left", "border-left-width", "border-left-style", "border-left-color",
    "border-radius", "border-top-left-radius", "border-top-right-radius",
    "border-bottom-right-radius", "border-bottom-left-radius",
    "border-image", "border-image-source", "border-image-slice",
    "border-image-width", "border-image-outset", "border-image-repeat",
    "outline", "outline-width", "outline-style", "outline-color", "outline-offset",
    "box-shadow", "opacity", "mix-blend-mode", "backdrop-filter", "-webkit-backdrop-filter",
    "filter", "-ms-filter", "-webkit-filter",
    # Tables, Lists, UI & Effects
    "table-layout", "caption-side", "empty-cells",
    "list-style", "list-style-type", "list-style-position", "list-style-image",
    "cursor", "pointer-events", "user-select", "-webkit-user-select", "resize",
    "appearance", "-webkit-appearance", "-moz-appearance", "accent-color",
    "object-fit", "object-position", "content", "quotes",
    "transform", "transform-origin", "transition", "transition-property",
    "transition-duration", "transition-timing-function", "transition-delay",
    "animation", "animation-name", "animation-duration", "animation-timing-function",
    "animation-delay", "animation-iteration-count", "animation-direction", "animation-fill-mode",
    "scrollbar-color", "scrollbar-width", "rotate",
)
ALLOWED_CSS_PROPERTIES = frozenset(_ALLOWED_PROP_GROUPS)

SAFE_CSS_FUNCTIONS = frozenset({
    "rgb", "rgba", "hsl", "hsla", "hwb", "lab", "lch", "oklab", "oklch", "color-mix",
    "linear-gradient", "radial-gradient", "conic-gradient",
    "repeating-linear-gradient", "repeating-radial-gradient",
    "calc", "min", "max", "clamp", "var", "url",
    "translate", "translatex", "translatey", "translate3d",
    "scale", "scalex", "scaley", "rotate", "skew", "skewx", "skewy", "matrix",
    "cubic-bezier", "steps",
    "blur", "brightness", "contrast", "drop-shadow", "grayscale",
    "hue-rotate", "invert", "opacity", "saturate", "sepia",
    "minmax", "repeat", "fit-content", "rotate", "rotatex", "rotatey", "rotatez", "rotate3d",
})

_SAFE_FILTER_FUNCTIONS = frozenset({
    "blur", "brightness", "contrast", "drop-shadow", "grayscale",
    "hue-rotate", "invert", "opacity", "saturate", "sepia",
})

_DANGEROUS_SCHEMES = ("javascript:", "vbscript:", "livescript:", "file:", "ftp:", "about:", "blob:")
_PIL_TO_MIME = {"PNG": "png", "JPEG": "jpeg", "GIF": "gif", "WEBP": "webp"}


@dataclass(frozen=True)
class SanitizedCSSResult:
    css: str
    css_hash: str
    warnings: list[str]
    rules_count: int


def get_allowed_spire_hosts() -> set[str]:
    """Collect configured LunaSpire CDN hostnames including GeoIP overrides."""
    hosts: set[str] = set()
    candidates = [
        getattr(settings, "LUNASPIRE_URL", "") or "",
        getattr(settings, "LUNASPIRE_URL_WITHOUT_PROTO", "") or "",
    ]
    try:
        raw_overrides = getattr(config, "GEO_DOMAIN_OVERRIDES", "{}")
        parsed = json.loads(raw_overrides) if raw_overrides else {}
        if isinstance(parsed, dict):
            for entry in parsed.values():
                if isinstance(entry, dict) and entry.get("SPIRE_URL"):
                    candidates.append(str(entry["SPIRE_URL"]))
    except Exception:
        pass

    for raw in candidates:
        val = str(raw).strip()
        if not val:
            continue
        url = val if "://" in val or val.startswith("//") else f"//{val}"
        try:
            hostname = (urlsplit(url).hostname or "").lower().rstrip(".")
        except ValueError:
            hostname = ""
        if hostname:
            hosts.add(hostname)
    return hosts


def _normalize_raw_css(raw_css: str) -> str:
    if not isinstance(raw_css, str):
        raise ValueError("CSS должен быть строкой.")
    encoded = raw_css.encode("utf-8")
    if len(encoded) > MAX_RAW_CSS_BYTES:
        raise ValueError(f"Размер CSS превышает лимит {MAX_RAW_CSS_BYTES // 1024} КБ.")
    cleaned = raw_css.lstrip("\ufeff").replace("\x00", "")
    return "".join(
        ch for ch in cleaned
        if ch in ("\t", "\n", "\r") or (ord(ch) >= 0x20 and ord(ch) != 0x7F)
    )


def _static_img_root() -> Path:
    return (Path(settings.BASE_DIR) / "staticfiles" / "img").resolve()


class _ThemeCSSSanitizer:
    def __init__(self, asset_map: dict[str, str], allowed_spire_hosts: set[str]):
        self.asset_map = {str(k).strip().lower(): str(v).strip().lstrip("/") for k, v in asset_map.items() if k and v}
        self.allowed_spire_hosts = {h.lower().rstrip(".") for h in allowed_spire_hosts if h}
        self.warnings: list[str] = []
        self._warn_seen: set[str] = set()
        self.rules_count = 0
        self.data_uri_count = 0
        self.data_uri_total_bytes = 0
        self.static_img_root = _static_img_root()

    def warn(self, message: str) -> None:
        if message not in self._warn_seen and len(self.warnings) < 100:
            self._warn_seen.add(message)
            self.warnings.append(message)

    def sanitize_stylesheet(self, raw_css: str) -> SanitizedCSSResult:
        normalized = _normalize_raw_css(raw_css)
        rules = tinycss2.parse_stylesheet(normalized, skip_comments=True, skip_whitespace=True)
        out_blocks = self._process_rule_list(rules, depth=0)
        css_text = "\n".join(out_blocks).strip()

        lowered = css_text.lower()
        if "</style" in lowered or "expression(" in lowered:
            raise ValueError("Санитайзер обнаружил запрещённую последовательность в итоговом CSS.")

        css_hash = hashlib.sha256(css_text.encode("utf-8")).hexdigest()[:16] if css_text else ""
        return SanitizedCSSResult(
            css=css_text,
            css_hash=css_hash,
            warnings=self.warnings,
            rules_count=self.rules_count,
        )

    def _process_rule_list(self, rules, depth: int) -> list[str]:
        if depth > MAX_NESTING_DEPTH:
            self.warn("Превышена максимальная глубина вложенности CSS-правил.")
            return []

        blocks: list[str] = []
        for rule in rules:
            if self.rules_count >= MAX_RULES:
                self.warn(f"Достигнут лимит правил CSS ({MAX_RULES}).")
                break
            if rule.type == "error":
                self.warn(f"Синтаксическая ошибка CSS пропущена: {rule.message}")
                continue
            if rule.type == "at-rule":
                blocks.extend(self._process_at_rule(rule, depth))
                continue
            if rule.type == "qualified-rule":
                rendered = self._process_qualified_rule(rule)
                if rendered:
                    self.rules_count += 1
                    blocks.append(rendered)
        return blocks

    def _process_at_rule(self, rule, depth: int) -> list[str]:
        kw = rule.lower_at_keyword
        if kw in ("-moz-document", "document"):
            if rule.content is None:
                return []
            self.warn(f"Развёрнут блок @{kw} (формат UserStyle).")
            inner = tinycss2.parse_rule_list(rule.content, skip_comments=True, skip_whitespace=True)
            return self._process_rule_list(inner, depth)

        if kw in ("media", "supports"):
            if rule.content is None or not self._is_safe_at_prelude(rule.prelude):
                self.warn(f"Удалено небезопасное правило @{kw}.")
                return []
            prelude = tinycss2.serialize(rule.prelude).strip()
            if not prelude:
                return []
            inner = tinycss2.parse_rule_list(rule.content, skip_comments=True, skip_whitespace=True)
            inner_blocks = self._process_rule_list(inner, depth + 1)
            if not inner_blocks:
                return []
            return [f"@{kw} {prelude} {{\n" + "\n".join(inner_blocks) + "\n}"]

        if kw in ("keyframes", "-webkit-keyframes"):
            if rule.content is None or not self._is_safe_keyframes_prelude(rule.prelude):
                self.warn(f"Удалено небезопасное правило @{kw}.")
                return []
            name = tinycss2.serialize(rule.prelude).strip()
            inner = tinycss2.parse_rule_list(rule.content, skip_comments=True, skip_whitespace=True)
            kf_blocks = self._process_keyframe_rules(inner)
            if not kf_blocks:
                return []
            return [f"@{kw} {name} {{\n" + "\n".join(kf_blocks) + "\n}"]

        self.warn(f"Удалено запрещённое @-правило @{kw}.")
        return []

    def _is_safe_at_prelude(self, prelude) -> bool:
        for tok in prelude:
            if tok.type in ("error", "url", "bad-url", "string"):
                return False
            if isinstance(tok, tinycss2.ast.FunctionBlock):
                return False
            if isinstance(
                tok,
                (tinycss2.ast.ParenthesesBlock, tinycss2.ast.SquareBracketsBlock, tinycss2.ast.CurlyBracketsBlock),
            ) and not self._is_safe_at_prelude(tok.content):
                return False
        return True

    def _is_safe_keyframes_prelude(self, prelude) -> bool:
        significant = [t for t in prelude if t.type not in ("whitespace", "comment")]
        return len(significant) == 1 and significant[0].type == "ident"

    def _is_safe_keyframe_prelude(self, prelude) -> bool:
        significant = [t for t in prelude if t.type not in ("whitespace", "comment")]
        if not significant:
            return False
        segments: list[list] = [[]]
        for tok in significant:
            if tok.type == "literal" and tok.value == ",":
                segments.append([])
            else:
                segments[-1].append(tok)
        for seg in segments:
            if len(seg) != 1:
                return False
            item = seg[0]
            if item.type == "percentage":
                continue
            if item.type == "ident" and item.lower_value in ("from", "to"):
                continue
            return False
        return True

    def _process_keyframe_rules(self, rules) -> list[str]:
        blocks: list[str] = []
        for rule in rules:
            if self.rules_count >= MAX_RULES:
                self.warn(f"Достигнут лимит правил CSS ({MAX_RULES}).")
                break
            if rule.type != "qualified-rule" or rule.content is None:
                continue
            if not self._is_safe_keyframe_prelude(rule.prelude):
                self.warn("Удалён некорректный селектор внутри @keyframes.")
                continue
            sel = tinycss2.serialize(rule.prelude).strip()
            decls = self._sanitize_declarations(rule.content)
            if decls:
                self.rules_count += 1
                blocks.append(f"{sel} {{ {'; '.join(decls)}; }}")
        return blocks

    def _process_qualified_rule(self, rule) -> str | None:
        if rule.content is None:
            return None
        selector_text = self._sanitize_selector(rule.prelude)
        if not selector_text:
            return None
        decls = self._sanitize_declarations(rule.content)
        if not decls:
            return None
        return f"{selector_text} {{\n  " + ";\n  ".join(decls) + ";\n}"

    def _sanitize_selector(self, prelude) -> str | None:
        if any(tok.type == "error" for tok in prelude):
            self.warn("Удалён некорректный CSS-селектор.")
            return None
        if not self._check_selector_tokens(prelude):
            return None
        selector = tinycss2.serialize(prelude).strip()
        if not selector or len(selector) > MAX_SELECTOR_LENGTH:
            self.warn("Удалён пустой или слишком длинный селектор.")
            return None
        return selector

    def _check_selector_tokens(self, tokens) -> bool:
        for tok in tokens:
            if tok.type in ("url", "bad-url", "error"):
                self.warn("Удалён селектор с запрещённым токеном.")
                return False
            if isinstance(tok, tinycss2.ast.SquareBracketsBlock):
                if not self._is_safe_attribute_selector(tok.content):
                    return False
                if not self._check_selector_tokens(tok.content):
                    return False
            elif isinstance(tok, (tinycss2.ast.ParenthesesBlock, tinycss2.ast.CurlyBracketsBlock)):
                if not self._check_selector_tokens(tok.content):
                    return False
            elif isinstance(tok, tinycss2.ast.FunctionBlock):
                if tok.lower_name not in ("not", "is", "where", "nth-child", "nth-last-child", "lang"):
                    self.warn(f"Удалён селектор с функцией :{tok.lower_name}().")
                    return False
                if not self._check_selector_tokens(tok.arguments):
                    return False
        return True

    def _is_safe_attribute_selector(self, tokens) -> bool:
        idents = [t.lower_value for t in tokens if t.type == "ident"]
        if not idents:
            self.warn("Удалён пустой атрибутный селектор.")
            return False
        attr_name = idents[0]
        if attr_name in _BLOCKED_ATTR_NAMES or any(s in attr_name for s in _SENSITIVE_ATTR_SUBSTRINGS):
            self.warn(f"Заблокирован атрибутный селектор [{attr_name}] (защита от утечки данных).")
            return False
        if attr_name in _SAFE_ATTR_NAMES or attr_name.startswith("aria-"):
            return True
        self.warn(f"Удалён неразрешённый атрибутный селектор [{attr_name}].")
        return False

    def _sanitize_declarations(self, content) -> list[str]:
        parsed = tinycss2.parse_declaration_list(content, skip_comments=True, skip_whitespace=True)
        out: list[str] = []
        for item in parsed:
            if item.type == "error":
                continue
            if item.type != "declaration":
                continue
            prop = item.lower_name
            if prop in _HARD_BLOCKED_PROPS:
                self.warn(f"Заблокировано опасное CSS-свойство: {prop}.")
                continue
            is_custom_prop = bool(_CUSTOM_PROP_RE.match(item.name))
            if not is_custom_prop and prop not in ALLOWED_CSS_PROPERTIES:
                self.warn(f"Удалено неподдерживаемое свойство: {prop}.")
                continue

            cleaned_tokens = self._sanitize_value_tokens(item.value, prop=prop)
            if cleaned_tokens is None:
                continue
            serialized_val = tinycss2.serialize(cleaned_tokens).strip()
            if not serialized_val:
                continue
            prop_out = item.name if is_custom_prop else prop
            important = " !important" if item.important else ""
            out.append(f"{prop_out}: {serialized_val}{important}")
        return out

    def _sanitize_value_tokens(self, tokens, *, prop: str) -> list | None:
        cleaned = []
        for tok in tokens:
            if tok.type in ("error", "bad-url", "bad-string"):
                self.warn(f"Удалено значение свойства {prop} из-за ошибки синтаксиса.")
                return None

            if tok.type == "url":
                safe_url_tok = self._rewrite_url_token(tok.value, prop=prop)
                if safe_url_tok is None:
                    return None
                cleaned.append(safe_url_tok)
                continue

            if tok.type == "function":
                fn = tok.lower_name
                if prop in ("filter", "-ms-filter", "-webkit-filter"):
                    if fn == "alpha":
                        if not self._is_safe_ie_alpha(tok.arguments):
                            self.warn("Удалён небезопасный IE filter alpha().")
                            return None
                    elif fn not in _SAFE_FILTER_FUNCTIONS:
                        self.warn(f"Удалена небезопасная filter-функция: {fn}().")
                        return None
                elif prop == "content" and fn in ("url", "attr"):
                    self.warn(f"В свойстве content запрещена функция {fn}().")
                    return None
                elif fn not in SAFE_CSS_FUNCTIONS:
                    self.warn(f"Удалена запрещённая CSS-функция: {fn}().")
                    return None

                if fn == "url":
                    arg_url = self._extract_url_function_arg(tok.arguments)
                    if arg_url is None:
                        self.warn(f"Удалён некорректный url() в {prop}.")
                        return None
                    safe_url_tok = self._rewrite_url_token(arg_url, prop=prop)
                    if safe_url_tok is None:
                        return None
                    cleaned.append(safe_url_tok)
                    continue

                inner_args = self._sanitize_value_tokens(tok.arguments, prop=prop)
                if inner_args is None:
                    return None
                cleaned.append(tinycss2.ast.FunctionBlock(
                    tok.source_line, tok.source_column, tok.name, inner_args,
                ))
                continue

            if isinstance(
                tok,
                (tinycss2.ast.ParenthesesBlock, tinycss2.ast.SquareBracketsBlock, tinycss2.ast.CurlyBracketsBlock),
            ):
                inner = self._sanitize_value_tokens(tok.content, prop=prop)
                if inner is None:
                    return None
                cls = type(tok)
                cleaned.append(cls(tok.source_line, tok.source_column, inner))
                continue

            if prop in ("filter", "-ms-filter", "-webkit-filter"):
                if tok.type == "string":
                    self.warn(f"Удалено небезопасное строковое значение в {prop}.")
                    return None
                if tok.type == "ident" and "progid" in tok.lower_value:
                    self.warn("Удалён небезопасный filter progid:.")
                    return None

            if tok.type in ("string", "ident") and (
                LUNASPIRE_ORIGIN_PLACEHOLDER in tok.value or STATIC_IMG_PLACEHOLDER in tok.value
            ):
                self.warn("Удалён запрещённый служебный маркер в CSS.")
                return None

            cleaned.append(tok)
        return cleaned

    def _is_safe_ie_alpha(self, arguments) -> bool:
        text = tinycss2.serialize(arguments).strip()
        return bool(re.match(r"^opacity\s*=\s*(?:100|[1-9]?\d)$", text, re.IGNORECASE))

    def _extract_url_function_arg(self, arguments) -> str | None:
        significant = [t for t in arguments if t.type not in ("whitespace", "comment")]
        if len(significant) == 1 and significant[0].type == "string":
            return significant[0].value
        return None

    def _rewrite_url_token(self, raw_url: str, *, prop: str) -> tinycss2.ast.FunctionBlock | None:
        if prop in ("filter", "-ms-filter", "-webkit-filter", "content"):
            self.warn(f"URL запрещён внутри свойства {prop}.")
            return None

        url_val = (raw_url or "").strip()
        if not url_val or any(ord(c) < 0x20 for c in url_val):
            self.warn("Удалён пустой или управляющий URL.")
            return None

        lower = url_val.lower()
        if any(lower.startswith(scheme) for scheme in _DANGEROUS_SCHEMES):
            self.warn("Удалён опасный URI в url().")
            return None

        if lower.startswith("asset:"):
            asset_key = url_val.split(":", 1)[1].strip().lower()
            cdn_path = self.asset_map.get(asset_key)
            if not cdn_path or not _SAFE_CDN_PATH_RE.match(cdn_path) or ".." in cdn_path:
                self.warn(f"Ассет темы 'asset:{asset_key}' не найден или некорректен.")
                return None
            return self._make_url_node(f"{LUNASPIRE_ORIGIN_PLACEHOLDER}/{cdn_path}")

        if lower.startswith("data:"):
            sanitized_data_uri = self._sanitize_data_uri(url_val)
            if sanitized_data_uri is None:
                return None
            return self._make_url_node(sanitized_data_uri)

        if lower.startswith(("../img/", "/staticfiles/img/", "img/")):
            static_rel = self._resolve_static_img(url_val)
            if static_rel is None:
                self.warn(f"Системное изображение '{url_val}' не найдено в staticfiles/img/.")
                return None
            return self._make_url_node(f"{STATIC_IMG_PLACEHOLDER}/{static_rel}")

        if lower.startswith(("http://", "https://", "//")):
            cdn_path = self._match_spire_cdn_url(url_val)
            if cdn_path is None:
                self.warn(f"Внешний URL заблокирован: {url_val[:80]}")
                return None
            return self._make_url_node(f"{LUNASPIRE_ORIGIN_PLACEHOLDER}/{cdn_path}")

        self.warn(f"Неразрешённый относительный или внешний URL: {url_val[:80]}")
        return None

    def _make_url_node(self, value: str) -> tinycss2.ast.FunctionBlock:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        str_tok = tinycss2.ast.StringToken(0, 0, value, f'"{escaped}"')
        return tinycss2.ast.FunctionBlock(0, 0, "url", [str_tok])

    def _match_spire_cdn_url(self, url_val: str) -> str | None:
        normalized = url_val if url_val.startswith("//") or "://" in url_val else f"//{url_val}"
        try:
            parts = urlsplit(normalized)
        except ValueError:
            return None
        host = (parts.hostname or "").lower().rstrip(".")
        if not host or host not in self.allowed_spire_hosts:
            return None
        if parts.query or parts.fragment:
            return None
        rel_path = (parts.path or "").lstrip("/")
        if not rel_path or ".." in rel_path or "\\" in rel_path:
            return None
        if not _SAFE_CDN_PATH_RE.match(rel_path):
            return None
        return rel_path

    def _resolve_static_img(self, raw_url: str) -> str | None:
        if "?" in raw_url or "#" in raw_url or "\\" in raw_url:
            return None
        lower = raw_url.lower()
        for prefix in ("../img/", "/staticfiles/img/", "img/"):
            if lower.startswith(prefix):
                rel = raw_url[len(prefix):].lstrip("/")
                break
        else:
            return None

        if not rel or ".." in rel:
            return None

        candidate = (self.static_img_root / rel).resolve()
        if not self._is_inside_static_root(candidate):
            return None
        if candidate.is_file():
            return rel

        match = _WHITENOISE_HASH_RE.match(rel)
        if match:
            unhashed_rel = f"{match.group(1)}{match.group(2)}"
            unhashed = (self.static_img_root / unhashed_rel).resolve()
            if self._is_inside_static_root(unhashed) and unhashed.is_file():
                return unhashed_rel
        return None

    def _is_inside_static_root(self, target: Path) -> bool:
        try:
            target.relative_to(self.static_img_root)
            return True
        except ValueError:
            return False

    def _sanitize_data_uri(self, raw_uri: str) -> str | None:
        if self.data_uri_count >= MAX_DATA_URI_COUNT:
            self.warn(f"Превышен лимит числа inline-картинок ({MAX_DATA_URI_COUNT}).")
            return None
        match = _DATA_URI_RE.match(raw_uri.strip())
        if not match:
            self.warn("Заблокирован неподдерживаемый data: URI (разрешены только base64 PNG/JPEG/GIF/WebP).")
            return None

        b64_body = re.sub(r"\s+", "", match.group(2))
        try:
            raw_bytes = base64.b64decode(b64_body, validate=True)
        except (binascii.Error, ValueError):
            self.warn("Удалён повреждённый base64 data: URI.")
            return None

        if not raw_bytes or len(raw_bytes) > MAX_DATA_URI_BYTES:
            self.warn("Inline data: URI превышает лимит 128 КБ.")
            return None
        if self.data_uri_total_bytes + len(raw_bytes) > MAX_TOTAL_DATA_URI_BYTES:
            self.warn("Суммарный размер inline data: URI превышает 512 КБ.")
            return None

        try:
            with Image.open(BytesIO(raw_bytes)) as img:
                fmt = (img.format or "").upper()
                width, height = img.size
                img.verify()
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
            self.warn("Удалён data: URI, не прошедший проверку изображения Pillow.")
            return None

        mime_subtype = _PIL_TO_MIME.get(fmt)
        if not mime_subtype or width <= 0 or height <= 0 or width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
            self.warn("Удалено изображение data: URI с недопустимым форматом или размерами.")
            return None

        self.data_uri_count += 1
        self.data_uri_total_bytes += len(raw_bytes)
        canonical_b64 = base64.b64encode(raw_bytes).decode("ascii")
        return f"data:image/{mime_subtype};base64,{canonical_b64}"


def sanitize_theme_css(
    raw_css: str,
    *,
    asset_map: dict[str, str] | None = None,
    allowed_spire_hosts: set[str] | None = None,
) -> SanitizedCSSResult:
    """Parse, sanitize via AST allowlist, and re-serialize custom theme CSS."""
    hosts = allowed_spire_hosts if allowed_spire_hosts is not None else get_allowed_spire_hosts()
    sanitizer = _ThemeCSSSanitizer(asset_map or {}, hosts)
    return sanitizer.sanitize_stylesheet(raw_css)


def render_runtime_css(sanitized_css: str, *, spire_origin: str) -> str:
    """Substitute runtime LunaSpire origin and WhiteNoise static URLs into sanitized CSS."""
    if not sanitized_css:
        return ""
    origin = spire_origin.rstrip("/")
    rendered = sanitized_css.replace(LUNASPIRE_ORIGIN_PLACEHOLDER, origin)

    def _replace_static(match: re.Match) -> str:
        rel_path = match.group(1)
        try:
            return staticfiles_storage.url(f"img/{rel_path}")
        except ValueError:
            return f"/staticfiles/img/{rel_path}"

    return re.sub(
        rf"{re.escape(STATIC_IMG_PLACEHOLDER)}/([A-Za-z0-9/_\.\-]+)",
        _replace_static,
        rendered,
    )
