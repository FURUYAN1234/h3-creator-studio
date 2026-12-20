"""Meta Muse Video 2 の最小クライアントと、実行時だけ保持する認証情報。

API キーは呼び出し元から渡された値をプロセスメモリ内にだけ保持する。
台帳・設定ファイル・URL・ログへ保存しない。
"""
from __future__ import annotations

import asyncio
import base64
import mimetypes
from pathlib import Path
from typing import Any, Optional

import httpx

BASE_URL = "https://api.meta.ai"
MODEL = "muse-video-2.0"
MIN_DURATION_S, MAX_DURATION_S = 4, 30
SUPPORTED_RATIOS = {"16:9", "9:16", "1:1", "4:3", "3:4", "21:9"}
OUTPUT_SIZES = {"16:9": (1280, 720), "9:16": (720, 1280), "4:3": (960, 720),
                "3:4": (720, 960), "1:1": (720, 720), "21:9": (1680, 720)}


class MuseError(RuntimeError):
    """Muse API の失敗。秘密値はメッセージに含めない。"""


class MuseCredentialStore:
    """API キーをプロセスのメモリだけに置く小さなストア。"""

    def __init__(self) -> None:
        self._api_key: Optional[str] = None

    def set(self, api_key: str) -> None:
        key = str(api_key or "").strip()
        if not key:
            raise ValueError("Muse API キーが空です")
        self._api_key = key

    def clear(self) -> None:
        self._api_key = None

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    def get(self) -> Optional[str]:
        return self._api_key


def _data_url(path: Path, mime: Optional[str] = None) -> str:
    """ローカル参照素材を data URL にする。APIキーは扱わない。"""
    if not path.is_file():
        raise MuseError(f"Muse の参照素材が見つかりません: {path.name}")
    content_type = mime or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{content_type};base64,{encoded}"


def build_payload(prompt: str, duration_s: float, ratio: str, *, resolution: str = "720p",
                  reference_images: list[Path] | None = None, reference_videos: list[Path] | None = None,
                  reference_audios: list[Path] | None = None, previous_video: Path | str | None = None) -> dict[str, Any]:
    """Muse Video 2 の生成要求を組み立てる。秒数は API の整数制約に合わせて切り上げる。"""
    if ratio not in SUPPORTED_RATIOS:
        raise MuseError(f"Muse はこの画角に対応していません: {ratio}")
    duration = max(MIN_DURATION_S, min(MAX_DURATION_S, int(float(duration_s) + 0.999999)))
    payload: dict[str, Any] = {"model": MODEL, "prompt": str(prompt or ""), "duration": duration,
                               "ratio": ratio, "resolution": resolution}
    if reference_images:
        payload["reference_images"] = [{"image_url": _data_url(p)} for p in reference_images[:20]]
    if reference_videos:
        payload["reference_videos"] = [{"video_url": _data_url(p, "video/mp4")} for p in reference_videos[:5]]
    if reference_audios:
        payload["reference_audios"] = [{"audio_url": _data_url(p, "audio/wav")} for p in reference_audios[:5]]
    if previous_video:
        payload["previous_video"] = {"video_url": _data_url(previous_video, "video/mp4")} if isinstance(previous_video, Path) else previous_video
    return payload


class MuseClient:
    """公式 HTTPS API の create / poll / content を扱う非同期クライアント。"""

    def __init__(self, api_key: str, *, base_url: str = BASE_URL, client: httpx.AsyncClient | None = None) -> None:
        if not str(api_key or "").strip():
            raise MuseError("Muse API が接続されていません")
        self.api_key = str(api_key).strip()
        self.base_url = base_url.rstrip("/")
        self._client = client

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=20.0))
        try:
            response = await client.request(method, self.base_url + path, headers=self._headers(), **kwargs)
        finally:
            if own:
                await client.aclose()
        if response.status_code >= 400:
            raise MuseError(f"Muse API が失敗しました: HTTP {response.status_code}")
        return response

    async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = await self._request("POST", "/v1/videos", json=payload)
        return response.json()

    async def poll(self, video_id: str, *, interval_s: float = 2.0, timeout_s: float = 900.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout_s
        while True:
            result = (await self._request("GET", f"/v1/videos/{video_id}")).json()
            status = str(result.get("status") or result.get("state") or "").lower()
            if status in {"completed", "complete", "succeeded", "success", "ready"} or result.get("video_url"):
                return result
            if status in {"failed", "error", "cancelled", "canceled"}:
                raise MuseError("Muse の動画生成に失敗しました")
            if asyncio.get_running_loop().time() >= deadline:
                raise MuseError("Muse の動画生成がタイムアウトしました")
            await asyncio.sleep(interval_s)

    async def download(self, video_id: str, dest: Path) -> None:
        response = await self._request("GET", f"/v1/videos/{video_id}/content")
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_suffix(dest.suffix + ".part")
        try:
            part.write_bytes(response.content)
            part.replace(dest)
        finally:
            part.unlink(missing_ok=True)

    async def create_and_download(self, payload: dict[str, Any], dest: Path) -> dict[str, Any]:
        created = await self.create(payload)
        video_id = created.get("id") or created.get("video_id")
        if not video_id:
            raise MuseError("Muse が動画IDを返しませんでした")
        result = await self.poll(str(video_id))
        if result.get("video_url"):
            response = await self._request("GET", str(result["video_url"]).replace(self.base_url, ""))
            dest.parent.mkdir(parents=True, exist_ok=True)
            part = dest.with_suffix(dest.suffix + ".part")
            try:
                part.write_bytes(response.content)
                part.replace(dest)
            finally:
                part.unlink(missing_ok=True)
        else:
            await self.download(str(video_id), dest)
        return {**created, **result, "id": str(video_id)}
