import shutil
import site
import sys
import urllib.request
from pathlib import Path

GPL2_URLS = [
    "https://raw.githubusercontent.com/quodlibet/mutagen/main/COPYING",
    "https://raw.githubusercontent.com/spdx/license-list-data/main/text/GPL-2.0-only.txt",
    "https://www.gnu.org/licenses/old-licenses/gpl-2.0.txt",
]

LGPL21_URLS = [
    "https://raw.githubusercontent.com/FFmpeg/FFmpeg/master/COPYING.LGPLv2.1",
    "https://raw.githubusercontent.com/spdx/license-list-data/main/text/LGPL-2.1-only.txt",
    "https://www.gnu.org/licenses/old-licenses/lgpl-2.1.txt",
]

CHROMAPRINT_MIT_URLS = [
    "https://raw.githubusercontent.com/acoustid/chromaprint/master/LICENSE.md",
]


def download_first_ok(urls: list[str], dest: Path) -> bool:
    for url in urls:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read().decode("utf-8", errors="replace")
            if len(data.strip()) > 200:
                dest.write_text(data, encoding="utf-8")
                print(f"Downloaded: {dest} (from {url})")
                return True
        except Exception as e:
            print(f"  Retry next ({url}): {e}")
    return False


def find_local_file(patterns: list[str]) -> Path | None:
    search_roots = [
        Path(sys.prefix),
        Path(sys.base_prefix),
        *[Path(p) for p in site.getsitepackages()],
        Path(site.getusersitepackages()),
    ]
    seen = set()
    for root in search_roots:
        if not root.exists() or root in seen:
            continue
        seen.add(root)
        for pat in patterns:
            for hit in root.rglob(pat):
                if hit.is_file():
                    return hit
    return None


def main():
    root_dir = Path(__file__).resolve().parent.parent
    lic_dir = root_dir / "licenses"
    lic_dir.mkdir(exist_ok=True)
    ok_all = True

    # 1. GNU GPL v2.0 (LICENSE.txt)
    gpl_dest = root_dir / "LICENSE.txt"
    if not download_first_ok(GPL2_URLS, gpl_dest):
        local_gpl = find_local_file(["mutagen*/COPYING", "mutagen*/*/COPYING"])
        if local_gpl:
            shutil.copy2(local_gpl, gpl_dest)
            print(f"Copied local: {gpl_dest}")
        else:
            print("ERROR: LICENSE.txt (GPL-2.0) を取得できませんでした。", file=sys.stderr)
            ok_all = False

    # 2. GNU LGPL v2.1 (licenses/LGPL-2.1.txt)
    lgpl_dest = lic_dir / "LGPL-2.1.txt"
    if not download_first_ok(LGPL21_URLS, lgpl_dest):
        local_lgpl = find_local_file(["pygame*/*LGPL*", "pygame*/LICENSE*"])
        if local_lgpl:
            shutil.copy2(local_lgpl, lgpl_dest)
            print(f"Copied local: {lgpl_dest}")
        else:
            print("ERROR: LGPL-2.1.txt を取得できませんでした。", file=sys.stderr)
            ok_all = False

    # 3. Chromaprint MIT (licenses/MIT-Chromaprint.txt) - 任意取得
    mit_dest = lic_dir / "MIT-Chromaprint.txt"
    download_first_ok(CHROMAPRINT_MIT_URLS, mit_dest)

    # 4. Python PSF License (licenses/PSF-2.0.txt)
    psf_dest = lic_dir / "PSF-2.0.txt"
    py_lic = Path(sys.base_prefix) / "LICENSE.txt"
    if py_lic.is_file():
        shutil.copy2(py_lic, psf_dest)
        print(f"Copied: {psf_dest}")
    else:
        print("WARN: Python LICENSE.txt が見つかりませんでした。")

    # 5. Tcl/Tk License (licenses/TCL-TK-LICENSE.txt)
    tcl_dest = lic_dir / "TCL-TK-LICENSE.txt"
    tcl_lic = find_local_file(["license.terms"])
    if tcl_lic:
        shutil.copy2(tcl_lic, tcl_dest)
        print(f"Copied: {tcl_dest} (from {tcl_lic})")
    else:
        # 見つからなければ Tcl 公式から取得
        if not download_first_ok(
            ["https://raw.githubusercontent.com/tcltk/tcl/main/license.terms"],
            tcl_dest,
        ):
            print("WARN: Tcl/Tk license.terms が見つかりませんでした。")

    if not ok_all:
        sys.exit(1)
    print("\nライセンス収集が完了しました。")


if __name__ == "__main__":
    main()