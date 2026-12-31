#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
"""CI helpers for building and publishing ZWRT U-Boot releases.

Used by .github/workflows/build-installers.yml:

  plan    Resolve "all" / an explicit board slug list into concrete build
          targets (production images + optional read-only probe targets) and
          split them into evenly sized GitHub Actions matrix shards.
  verify  Verify a directory of downloaded build artifacts contains exactly
          one .uimg per planned target, the matching static installers and
          the bootctl helper.
  notes   Generate RELEASE_NOTES.md describing every downloadable asset.
"""

from __future__ import annotations

import argparse
import glob
import json
import struct
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = REPO_ROOT / "tools/zwrt_zte/zwrt_boards_manifest.json"
CONFIG_DIR = REPO_ROOT / "configs"
UBOOT_VERSION = "2026.10"
SLOT_LIMIT = 262144  # 256 KiB per boot slot
UIMG_MAGIC = 0x27051956


def str2bool(value) -> bool:
    if isinstance(value, bool):
        return value
    low = str(value).strip().lower()
    if low in ("1", "true", "yes", "y", "on"):
        return True
    if low in ("0", "false", "no", "n", "off", ""):
        return False
    raise argparse.ArgumentTypeError(f"invalid boolean value: {value!r}")


# --------------------------------------------------------------------------
# Manifest / target resolution
# --------------------------------------------------------------------------

def load_manifest() -> dict:
    with open(MANIFEST_PATH, encoding="utf-8") as fh:
        manifest = json.load(fh)
    return manifest


def build_lookup(manifest: dict) -> dict:
    """Return slug -> entry map covering production boards and probe targets."""
    lookup = {}
    for board in manifest["boards"]:
        entry = dict(board)
        entry["_is_probe"] = False
        entry["_is_generic"] = False
        lookup[board["slug"]] = entry
        probe_slug = f"{board['slug']}_probe"
        if (CONFIG_DIR / f"zte_{probe_slug}_defconfig").is_file():
            probe = dict(board)
            probe["_is_probe"] = True
            probe["_is_generic"] = False
            probe["slug"] = probe_slug
            probe["model"] = f"{board.get('model') or board['slug']} [只读探测版]"
            lookup[probe_slug] = probe
    for generic in manifest.get("generic_probe_targets", []):
        entry = dict(generic)
        entry["_is_probe"] = True
        entry["_is_generic"] = True
        lookup[generic["slug"]] = entry
    return lookup


def resolve_targets(manifest: dict, boards_input: str, include_probe: bool) -> list:
    """Expand the user selection into an ordered, de-duplicated target list."""
    lookup = build_lookup(manifest)
    tokens = [t for t in boards_input.replace(",", " ").split() if t]
    if not tokens:
        tokens = ["all"]

    selected = []
    seen = set()

    def add(slug: str) -> None:
        if slug not in lookup:
            raise SystemExit(
                f"ERROR: unknown board/target slug '{slug}'.\n"
                f"Available boards: {' '.join(b['slug'] for b in manifest['boards'])}"
            )
        if slug not in seen:
            seen.add(slug)
            selected.append(slug)

    if "all" in tokens:
        for board in manifest["boards"]:
            add(board["slug"])
            probe_slug = f"{board['slug']}_probe"
            if include_probe and probe_slug in lookup:
                add(probe_slug)
        if include_probe:
            for generic in manifest.get("generic_probe_targets", []):
                add(generic["slug"])
    else:
        for tok in tokens:
            entry = lookup.get(tok)
            if entry is None:
                add(tok)  # raises the friendly error above
                continue
            add(tok)
            if not entry["_is_probe"] and include_probe:
                probe_slug = f"{tok}_probe"
                if probe_slug in lookup:
                    add(probe_slug)
    return selected


def shard_targets(manifest: dict, targets: list, group_size: int) -> list:
    lookup = build_lookup(manifest)
    board_slugs = {b["slug"] for b in manifest["boards"]}
    size = max(1, group_size)
    shards = []
    for idx in range(0, len(targets), size):
        chunk = targets[idx:idx + size]
        group_boards = [t for t in chunk if t in board_slugs]
        shards.append({
            "group": f"{len(shards) + 1:02d}",
            "targets": " ".join(chunk),
            "boards": " ".join(group_boards),
        })
    return shards


def uimg_stem(lookup: dict, slug: str) -> str:
    entry = lookup[slug]
    if entry["_is_probe"]:
        return entry["probe_uimg_stem"]
    return entry["prod_uimg_stem"]


def find_uimg(dist: Path, lookup: dict, slug: str) -> list:
    stem = uimg_stem(lookup, slug)
    return sorted(glob.glob(str(dist / f"{stem}-uboot*.uimg")))


# --------------------------------------------------------------------------
# Sub-commands
# --------------------------------------------------------------------------

def cmd_plan(args) -> int:
    manifest = load_manifest()
    lookup = build_lookup(manifest)
    targets = resolve_targets(manifest, args.boards, args.include_probe)
    board_slugs = {b["slug"] for b in manifest["boards"]}
    prod_boards = [t for t in targets if t in board_slugs]
    probe_targets = [t for t in targets if t not in board_slugs]
    shards = shard_targets(manifest, targets, args.group_size)

    plan = {
        "targets": targets,
        "prod_boards": prod_boards,
        "probe_targets": probe_targets,
        "target_count": len(targets),
        "prod_count": len(prod_boards),
        "probe_count": len(probe_targets),
        "matrix": shards,
    }

    if args.json:
        json.dump(plan, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")

    if args.github_output:
        def write(key: str, value: str) -> None:
            with open(args.github_output, "a", encoding="utf-8") as fh:
                fh.write(f"{key}={value}\n")

        write("matrix", json.dumps(shards, separators=(",", ":")))
        write("target_count", str(len(targets)))
        write("prod_count", str(len(prod_boards)))
        write("probe_count", str(len(probe_targets)))
        write("targets", " ".join(targets))
        write("selected_boards", " ".join(prod_boards))
        write("include_probe", "1" if args.include_probe else "0")
        write("generated_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

    if not args.json and not args.github_output:
        print(f"targets={len(targets)} prod={len(prod_boards)} probe={len(probe_targets)} groups={len(shards)}")
        for shard in shards:
            print(f"  group {shard['group']}: {shard['targets']}")
    return 0


def cmd_verify(args) -> int:
    manifest = load_manifest()
    lookup = build_lookup(manifest)
    if args.targets:
        targets = args.targets.split()
    else:
        targets = resolve_targets(manifest, args.boards, args.include_probe)
    board_slugs = {b["slug"] for b in manifest["boards"]}
    dist = Path(args.dist)
    errors = []

    if not dist.is_dir():
        print(f"ERROR: dist directory not found: {dist}", file=sys.stderr)
        return 1

    all_uimgs = sorted(glob.glob(str(dist / "*.uimg")))
    if len(all_uimgs) != len(targets):
        errors.append(
            f"expected {len(targets)} .uimg files, found {len(all_uimgs)}: "
            f"{[Path(p).name for p in all_uimgs]}"
        )

    for slug in targets:
        matches = find_uimg(dist, lookup, slug)
        if len(matches) != 1:
            errors.append(f"{slug}: expected exactly 1 uimg matching '{uimg_stem(lookup, slug)}-uboot*.uimg', found {len(matches)}")
            continue
        path = Path(matches[0])
        data = path.read_bytes()
        if len(data) > SLOT_LIMIT:
            errors.append(f"{path.name}: {len(data)} B exceeds {SLOT_LIMIT} B slot limit")
        if len(data) < 64 or struct.unpack(">I", data[:4])[0] != UIMG_MAGIC:
            errors.append(f"{path.name}: invalid uImage magic/header")
        if slug in board_slugs:
            inst = dist / f"zwrt-uboot-install-{slug}"
            if not inst.is_file() or inst.stat().st_size == 0:
                errors.append(f"{slug}: missing static installer {inst.name}")

    bootctl = dist / "zwrt-bootctl-linux-arm64"
    if not bootctl.is_file() or bootctl.stat().st_size == 0:
        errors.append("missing zwrt-bootctl-linux-arm64")

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(
        f"verified {len(targets)} targets: "
        f"{len(targets) - len([t for t in targets if t in board_slugs])} probe/read-only images, "
        f"{len([t for t in targets if t in board_slugs])} production images + installers"
    )
    return 0


def cmd_notes(args) -> int:
    manifest = load_manifest()
    lookup = build_lookup(manifest)
    if args.targets:
        targets = args.targets.split()
    else:
        targets = resolve_targets(manifest, args.boards, args.include_probe)
    board_slugs = {b["slug"] for b in manifest["boards"]}
    prod_boards = [t for t in targets if t in board_slugs]
    probe_targets = [t for t in targets if t not in board_slugs]
    dist = Path(args.dist)

    def link(filename: str) -> str:
        if args.tag and args.repo:
            return f"[`{filename}`](https://github.com/{args.repo}/releases/download/{args.tag}/{filename})"
        return f"`{filename}`"

    def uimg_name(slug: str) -> str:
        matches = find_uimg(dist, lookup, slug)
        return Path(matches[0]).name if matches else "—"

    def probe_uimg_name(slug: str) -> str:
        probe_slug = f"{slug}_probe"
        if probe_slug in lookup and probe_slug in targets:
            matches = find_uimg(dist, lookup, probe_slug)
            return Path(matches[0]).name if matches else "—"
        return "—"

    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    lines = []
    title_suffix = f" {args.tag}" if args.tag else ""
    lines.append(f"# ZWRT U-Boot {UBOOT_VERSION}{title_suffix}")
    lines.append("")
    lines.append(f"- 提交：`{args.ref[:12] if args.ref else 'unknown'}`")
    lines.append(f"- 构建时间：{stamp}")
    lines.append(
        f"- 目标数量：{len(targets)}（正式版 {len(prod_boards)}，只读探测版 {len(probe_targets)}）"
    )
    lines.append("")
    lines.append("## 下载与使用")
    lines.append("")
    lines.append("- **正式版安装器** `zwrt-uboot-install-<board>`：静态链接 ARM64 单文件 ELF，内嵌对应 `.uimg`；传到路由器后 `chmod +x`，先 `--check` 再 `--flash`。")
    lines.append("- **正式版镜像** `<board>-<soc>-uboot" + UBOOT_VERSION + "-g<sha>.uimg`：供 TTL/TFTP 内存试跑或配合现有 U-Boot 更新槽位。")
    lines.append("- **只读探测版** `*-probe-ro-uboot*.uimg` / `zx279132_probe` / `zx279133_probe`：编译期锁定只读的硬件适配探测版，开机直进 WebUI，不能写入 Flash。")
    lines.append("- **`SHA256SUMS.txt`**：在下载目录执行 `sha256sum -c SHA256SUMS.txt` 校验全部文件。")
    lines.append(f"- **`{args.zip_name}`**（若存在）：包含本 Release 全部文件的单卷压缩包。")
    lines.append("- 校验前请先核对机身型号与 SoC，未实机验证的机型请先用 TTL 串口做内存加载测试。")
    lines.append("")
    lines.append("## 型号清单")
    lines.append("")
    lines.append("| 型号 | SoC | 正式版镜像 | 安装器 | 只读探测版 |")
    lines.append("| --- | --- | --- | --- | --- |")
    for slug in prod_boards:
        entry = lookup[slug]
        model = entry.get("model") or slug
        soc = entry.get("soc") or ("ZX279132" if entry.get("is_zx279132") else "ZX279133")
        install_name = f"zwrt-uboot-install-{slug}"
        install_cell = link(install_name) if (dist / install_name).is_file() else "—"
        lines.append(
            f"| {model} | {soc} | {link(uimg_name(slug))} | {install_cell} | {link(probe_uimg_name(slug)) if probe_uimg_name(slug) != '—' else '—'} |"
        )
    for slug in probe_targets:
        if slug[:-len("_probe")] in board_slugs:
            continue  # per-board probe already shown in its board row
        entry = lookup[slug]
        model = entry.get("model") or slug
        soc = entry.get("soc") or ("ZX279132" if entry.get("is_zx279132") else "ZX279133")
        lines.append(f"| {model} | {soc} | — | — | {link(uimg_name(slug))} |")
    lines.append("")
    lines.append("## 校验与说明")
    lines.append("")
    lines.append("- 每个正式版镜像均不超过 256 KiB 单槽上限，并已通过主机回归测试。")
    lines.append("- 完整签名/哈希见 `SHA256SUMS.txt`；构建版本号后缀为提交短哈希。")
    lines.append("")

    out = Path(args.out)
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {out} ({len(prod_boards)} production boards, {len(probe_targets)} probe targets)")
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo-root", help="(unused, kept for compatibility)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_selection(p):
        p.add_argument("--boards", default="all", help="'all' or space/comma separated board slugs")
        p.add_argument("--include-probe", type=str2bool, default=False, metavar="BOOL",
                       help="also include per-board *_probe targets and generic probes (true/false)")
        p.add_argument("--targets", default="", help="explicit whitespace-separated resolved target slug list")

    p_plan = sub.add_parser("plan")
    add_selection(p_plan)
    p_plan.add_argument("--group-size", type=int, default=12, help="targets per matrix shard")
    p_plan.add_argument("--json", action="store_true")
    p_plan.add_argument("--github-output", default="")
    p_plan.set_defaults(func=cmd_plan)

    p_verify = sub.add_parser("verify")
    add_selection(p_verify)
    p_verify.add_argument("--dist", required=True)
    p_verify.set_defaults(func=cmd_verify)

    p_notes = sub.add_parser("notes")
    add_selection(p_notes)
    p_notes.add_argument("--dist", required=True)
    p_notes.add_argument("--out", required=True)
    p_notes.add_argument("--tag", default="")
    p_notes.add_argument("--repo", default="")
    p_notes.add_argument("--ref", default="")
    p_notes.add_argument("--zip-name", default="")
    p_notes.set_defaults(func=cmd_notes)

    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
