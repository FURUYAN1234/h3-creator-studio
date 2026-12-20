"""Muse 720p 出力を任意の実アップスケーラーへ渡す境界。

既定ではAIアップスケーラーを偽装しない。studio.local.toml の [muse]
upscaler_command に、入力・出力・幅・高さを受けるコマンドテンプレートを
設定したときだけ実行する。APIキーはこのモジュールで扱わない。
"""
from __future__ import annotations

import asyncio
import shlex
from pathlib import Path

from .config import settings
from .jobs import JobFailed


def configured() -> bool:
    return bool(str(settings.muse.get("upscaler_command") or "").strip())


def command(input_path: Path, output_path: Path, width: int, height: int) -> list[str]:
    template = str(settings.muse.get("upscaler_command") or "").strip()
    if not template:
        raise JobFailed("Museの720pを高解像度化するアップスケーラーが未設定です([muse] upscaler_command)")
    values = {"input": str(input_path), "output": str(output_path), "width": str(width), "height": str(height)}
    try:
        return shlex.split(template.format(**values), posix=False)
    except (KeyError, ValueError) as exc:
        raise JobFailed("アップスケーラーの設定が不正です: {input} {output} {width} {height} を使ってください") from exc


async def run(input_path: Path, output_path: Path, width: int, height: int) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    argv = command(input_path, output_path, width, height)
    proc = await asyncio.create_subprocess_exec(*argv)
    code = await proc.wait()
    if code != 0 or not output_path.is_file() or output_path.stat().st_size == 0:
        output_path.unlink(missing_ok=True)
        raise JobFailed(f"アップスケーラーが失敗しました(exit={code})")
