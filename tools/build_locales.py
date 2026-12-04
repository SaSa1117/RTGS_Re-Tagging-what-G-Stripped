import argparse
import importlib.util
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+(?::[^}]*)?\}")
KANA_RE = re.compile(r"[\u3040-\u309F\u30A0-\u30FF]")

SUPPORTED_LANGUAGES = [
    ("ja", "日本語"),
    ("en", "English"),
    ("zh_CN", "简体中文"),
    ("zh_TW", "繁體中文"),
    ("ko", "한국어"),
    ("de", "Deutsch"),
    ("fr", "Français"),
    ("es", "Español"),
]

SUPPORTED_REGIONS = [
    "JP", "US", "GB", "DE", "FR", "ES", "IT", "CA", "AU", "KR", "TW", "HK", "CN"
]

GOOGLE_LANG_MAP = {
    "en": "en",
    "zh_CN": "zh-CN",
    "zh_TW": "zh-TW",
    "ko": "ko",
    "de": "de",
    "fr": "fr",
    "es": "es",
}


def load_existing_translations(out_path: Path) -> dict:
    if not out_path.is_file():
        return {}
    spec = importlib.util.spec_from_file_location("_existing_translations", str(out_path))
    if not spec or not spec.loader:
        return {}
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
        return dict(getattr(mod, "TRANSLATIONS", {}))
    except Exception:
        return {}


def extract_placeholders(text: str) -> list[str]:
    return sorted(PLACEHOLDER_RE.findall(text))


def protect_text(text: str) -> tuple[str, list[str]]:
    """翻訳で {var} や改行が崩れないよう一時トークンへ置換"""
    placeholders: list[str] = []

    def _repl(m: re.Match) -> str:
        idx = len(placeholders)
        placeholders.append(m.group(0))
        return f"[[PH{idx}]]"

    protected = PLACEHOLDER_RE.sub(_repl, text)
    protected = protected.replace("\n", " [[NL]] ")
    return protected, placeholders


def restore_text(text: str, placeholders: list[str]) -> str:
    res = re.sub(r"\s*\[\[\s*NL\s*\]\]\s*", "\n", text, flags=re.IGNORECASE)
    for idx, orig in enumerate(placeholders):
        res = re.sub(rf"\[\[\s*PH\s*{idx}\s*\]\]", lambda _: orig, res, flags=re.IGNORECASE)
    return res.strip()


def gtx_translate(text: str, target_lang: str) -> str:
    """Google Translate の JSON エンドポイントを直接呼び出す"""
    g_lang = GOOGLE_LANG_MAP.get(target_lang, target_lang)
    params = urllib.parse.urlencode(
        {
            "client": "gtx",
            "sl": "ja",
            "tl": g_lang,
            "dt": "t",
            "q": text,
        }
    )
    url = f"https://translate.googleapis.com/translate_a/single?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    data = json.loads(raw)
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        raise RuntimeError(f"予期しないレスポンス形式: {raw[:200]}")
    return "".join(seg[0] for seg in data[0] if isinstance(seg, list) and seg and seg[0])


def translate_single(ja_val: str, target_lang: str) -> str:
    protected, phs = protect_text(ja_val)
    raw = gtx_translate(protected, target_lang)
    restored = restore_text(raw, phs)
    if extract_placeholders(ja_val) != extract_placeholders(restored):
        raise RuntimeError(
            f"プレースホルダ復元失敗: src={ja_val!r} -> got={restored!r}"
        )
    return restored


def translate_batch(items: list[tuple[str, str]], target_lang: str) -> dict[str, str]:
    """10件ずつまとめて翻訳し、行ズレやプレースホルダ崩れ時のみ個別翻訳する"""
    result: dict[str, str] = {}
    protected_list: list[tuple[str, str, str, list[str]]] = []
    for k, ja_val in items:
        prot, phs = protect_text(ja_val)
        protected_list.append((k, ja_val, prot, phs))

    joined = "\n".join(x[2] for x in protected_list)
    raw_batch = gtx_translate(joined, target_lang)
    lines = raw_batch.split("\n") if raw_batch else []

    if len(lines) == len(protected_list):
        for (k, ja_val, _, phs), tr_line in zip(protected_list, lines):
            restored = restore_text(tr_line, phs)
            if extract_placeholders(ja_val) != extract_placeholders(restored) or (
                KANA_RE.search(ja_val) and KANA_RE.search(restored)
            ):
                restored = translate_single(ja_val, target_lang)
                time.sleep(0.2)
            result[k] = restored
        return result

    # 行ズレ発生時は1件ずつ翻訳
    for k, ja_val, _, _ in protected_list:
        result[k] = translate_single(ja_val, target_lang)
        time.sleep(0.2)
    return result


def needs_translation(key: str, existing_val: str | None, ja_val: str, force: bool) -> bool:
    if force or not existing_val:
        return True
    # 前回の不具合で日本語原文のまま保存された項目も再翻訳対象にする
    if existing_val == ja_val:
        return True
    if KANA_RE.search(ja_val) and KANA_RE.search(existing_val):
        return True
    return False


def validate_dictionary(master: dict[str, str], translations: dict[str, dict[str, str]]) -> list[str]:
    warnings: list[str] = []
    for lang_code, _ in SUPPORTED_LANGUAGES:
        lang_dict = translations.get(lang_code, {})
        for key, ja_val in master.items():
            if key not in lang_dict:
                warnings.append(f"[{lang_code}] キー欠落: {key}")
                continue
            val = lang_dict[key]
            exp_ph = extract_placeholders(ja_val)
            got_ph = extract_placeholders(val)
            if exp_ph != got_ph:
                warnings.append(
                    f"[{lang_code}] プレースホルダ不一致 ({key}): expected={exp_ph}, got={got_ph}"
                )
            if lang_code != "ja" and KANA_RE.search(ja_val) and KANA_RE.search(val):
                warnings.append(f"[{lang_code}] 未翻訳(日本語残存)の疑い ({key}): {val!r}")
            if key.startswith("btn.") and len(val) > 42:
                warnings.append(f"[{lang_code}] ボタン文言長め ({len(val)}文字): {key} = {val!r}")
    return warnings


def write_translations_module(out_path: Path, translations: dict[str, dict[str, str]]):
    lines = [
        "# Auto-generated by tools/build_locales.py. Do not edit manually unless regenerating.",
        "",
        f"SUPPORTED_LANGUAGES = {json.dumps(SUPPORTED_LANGUAGES, ensure_ascii=False, indent=4)}",
        "",
        f"SUPPORTED_REGIONS = {json.dumps(SUPPORTED_REGIONS, ensure_ascii=False, indent=4)}",
        "",
        f"TRANSLATIONS = {json.dumps(translations, ensure_ascii=False, indent=4)}",
        "",
    ]
    out_path.write_text("\n".join(lines), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="ja_master.json から多言語辞書 translations.py を生成・検証する")
    parser.add_argument("--force", action="store_true", help="既存訳を破棄して全キーを再翻訳する")
    parser.add_argument("--validate-only", action="store_true", help="翻訳せず既存 translations.py の整合性検証のみ行う")
    args = parser.parse_args()

    script_dir = Path(__file__).resolve().parent
    master_path = script_dir / "ja_master.json"
    out_path = script_dir.parent / "translations.py"

    if not master_path.is_file():
        print(f"ERROR: {master_path} が見つかりません。", file=sys.stderr)
        sys.exit(1)

    master: dict[str, str] = json.loads(master_path.read_text(encoding="utf-8"))
    translations = load_existing_translations(out_path)
    translations["ja"] = dict(master)

    if not args.validate_only:
        for lang_code, lang_name in SUPPORTED_LANGUAGES:
            if lang_code == "ja":
                continue
            existing = dict(translations.get(lang_code, {}))
            todo = [
                (k, v)
                for k, v in master.items()
                if needs_translation(k, existing.get(k), v, args.force)
            ]
            updated = dict(existing)

            if todo:
                print(f"Translating [{lang_code} - {lang_name}]: {len(todo)} keys...")
                batch_size = 10
                for i in range(0, len(todo), batch_size):
                    chunk = todo[i : i + batch_size]
                    try:
                        updated.update(translate_batch(chunk, lang_code))
                    except Exception as e:
                        print(f"ERROR [{lang_code}] batch {i}: {e}", file=sys.stderr)
                        sys.exit(1)
                    time.sleep(0.35)

            translations[lang_code] = {k: updated[k] for k in master.keys() if k in updated}
            print(f"Done [{lang_code} - {lang_name}]: total={len(translations[lang_code])}, newly_translated={len(todo)}")

        write_translations_module(out_path, translations)
        print(f"Generated: {out_path}")

    warnings = validate_dictionary(master, translations)
    if warnings:
        print("\n=== Validation Warnings ===")
        for w in warnings:
            print(" ", w)
        sys.exit(2 if any("プレースホルダ不一致" in w or "キー欠落" in w for w in warnings) else 0)
    else:
        print("Validation OK: 全言語のキーとプレースホルダが一致し、日本語残存もありません。")


if __name__ == "__main__":
    main()