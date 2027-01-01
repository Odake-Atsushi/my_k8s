import os
import uuid
from pathlib import Path
from typing import Optional, Iterator
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import io
import math
import tempfile

# import wave
import av
import pyloudnorm
import soundfile

import httpx
from mcp.server.mcpserver import MCPServer
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams, PointStruct

##############################################################
# 環境変数
##############################################################
# MCP
MCP_HOST = os.getenv("MCP_HOST", "0.0.0.0")
MCP_PORT = int(os.getenv("MCP_PORT", "8000"))
MCP_TRANSPORT = os.getenv("MCP_TRANSPORT", "streamable-http")
# Web検索
SEARXNG_URL = os.getenv("SEARXNG_URL", "http://searxng:8080")
# Webスクレイピング
CRAWL4AI_URL = os.getenv("CRAWL4AI_URL", "http://crawl4ai:11235")
CRAWL4AI_TOKEN = os.getenv("CRAWL4AI_TOKEN", "local-crawl4ai-token")
# LLM（ollama）
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://ollama:11434")
EMBED_MODEL = os.getenv("EMBED_MODEL", "nomic-embed-text")
# ベクトルデータベース
QDRANT_URL = os.getenv("QDRANT_URL", "http://qdrant:6333")
COLLECTION_NAME = "my_agent_db"
# 文字起こし
SPEACHES_URL = os.getenv("SPEACHES_URL", "http://speaches:8000")
SPEACHES_MODEL = os.getenv("SPEACHES_MODEL", "Systran/faster-whisper-small")
# ワークスペースディレクトリ
WORKSPACE_DIR = Path(os.getenv("WORKSPACE_DIR", "/workspace")).resolve()
WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)

##############################################################
# MCPサーバーとQdrantクライアントの初期化
##############################################################
mcp = MCPServer("my-agent-tools")
qdrant = QdrantClient(url=QDRANT_URL)


# ワークスペースディレクトリの安全なパスを返す関数（パストラバーサル防止）
def _safe_path(rel_path: str) -> Path:
    target = (WORKSPACE_DIR / rel_path).resolve()
    if not target.is_relative_to(WORKSPACE_DIR):
        raise ValueError("Access outside workspace directory is forbidden.")
    return target


# ---------------------------------------------------------
# 1. Web検索 (SearXNG)
# ---------------------------------------------------------
@mcp.tool()
async def web_search(query: str, max_results: int = 5) -> str:
    """SearXNGを使ってWeb検索を実行し、タイトル・URL・スニペットを返す。"""
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.get(
            f"{SEARXNG_URL}/search",
            params={"q": query, "format": "json", "language": "ja"},
        )
        res.raise_for_status()
        results = res.json().get("results", [])[:max_results]
        if not results:
            return "検索結果が見つかりませんでした。"
        lines = []
        for i, r in enumerate(results, 1):
            lines.append(
                f"{i}. {r.get('title')}\n   URL: {r.get('url')}\n   {r.get('content', '')}"
            )
        return "\n\n".join(lines)


# ---------------------------------------------------------
# 2. Webページ取得 (Crawl4AI)
# ---------------------------------------------------------
@mcp.tool()
async def fetch_webpage(url: str) -> str:
    """指定URLのWebページを取得し、LLM向けにクリーンなMarkdownとして返す。"""
    headers = {"Authorization": f"Bearer {CRAWL4AI_TOKEN}"}
    payload = {"urls": [url], "priority": 10}
    async with httpx.AsyncClient(timeout=60.0) as client:
        res = await client.post(f"{CRAWL4AI_URL}/crawl", json=payload, headers=headers)
        res.raise_for_status()
        data = res.json()
        results = data.get("results", [])
        if not results:
            return "ページの取得に失敗しました。"
        md = results[0].get("markdown", "")
        if isinstance(md, dict):
            return md.get("raw_markdown", "")
        return str(md)


# ---------------------------------------------------------
# 3. RAG (Qdrant + Ollama Embeddings)
# ---------------------------------------------------------
async def _get_embedding(text: str) -> list[float]:
    async with httpx.AsyncClient(timeout=60.0) as client:
        res = await client.post(
            f"{OLLAMA_URL}/api/embeddings",
            json={"model": EMBED_MODEL, "prompt": text},
        )
        res.raise_for_status()
        return res.json()["embedding"]


@mcp.tool()
async def rag_ingest(text: str, source: str = "manual") -> str:
    """テキストをベクトル化してローカルRAG(Qdrant)に保存する。"""
    vector = await _get_embedding(text)
    collections = [c.name for c in qdrant.get_collections().collections]
    if COLLECTION_NAME not in collections:
        qdrant.create_collection(
            collection_name=COLLECTION_NAME,
            vectors_config=VectorParams(size=len(vector), distance=Distance.COSINE),
        )
    point_id = str(uuid.uuid4())
    qdrant.upsert(
        collection_name=COLLECTION_NAME,
        points=[
            PointStruct(
                id=point_id,
                vector=vector,
                payload={"text": text, "source": source},
            )
        ],
    )
    return f"RAGに保存しました (id={point_id}, source={source})"


@mcp.tool()
async def rag_search(query: str, top_k: int = 3) -> str:
    """ローカルRAG(Qdrant)からクエリに類似したドキュメントを検索する。"""
    collections = [c.name for c in qdrant.get_collections().collections]
    if COLLECTION_NAME not in collections:
        return "RAGコレクションがまだ作成されていません。"
    vector = await _get_embedding(query)
    response = qdrant.query_points(
        collection_name=COLLECTION_NAME,
        query=vector,
        limit=top_k,
    )
    hits = response.points
    if not hits:
        return "関連するドキュメントが見つかりませんでした。"
    output = []
    for i, h in enumerate(hits, 1):
        payload = h.payload or {}
        output.append(
            f"[{i}] (score={h.score:.3f}, source={payload.get('source')})\n{payload.get('text')}"
        )
    return "\n\n---\n\n".join(output)


# ---------------------------------------------------------
# 4. 文字起こし (speaches)
# ---------------------------------------------------------
def _to_wav_16k_mono(src: Path, dst: Path) -> None:
    """PyAVでデコード・16kHz/モノラル化し、soundfileで16-bit PCM WAVへ保存する。"""
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    with av.open(str(src)) as container:
        audio_streams = container.streams.audio
        if not audio_streams:
            raise ValueError(f"音声ストリームが見つかりません: {src}")
        with soundfile.SoundFile(
            str(dst),
            mode="w",
            samplerate=16000,
            channels=1,
            format="WAV",
            subtype="PCM_16",
        ) as out_file:
            for frame in container.decode(audio_streams[0]):
                for out in resampler.resample(frame):
                    pcm = out.to_ndarray().reshape(
                        -1
                    )  # (1, N) のint16配列を soundfile 向けに1次元化
                    out_file.write(pcm)
            for out in resampler.resample(None):
                pcm = out.to_ndarray().reshape(
                    -1
                )  # (1, N) のint16配列を soundfile 向けに1次元化
                out_file.write(pcm)


# def _to_wav_16k_mono(src: Path, dst: Path) -> None:
#     """PyAVで音声を 16kHz / モノラル / 16-bit PCM WAV に正規化して保存する。"""
#     resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
#     with av.open(str(src)) as container, wave.open(str(dst), "wb") as wf:
#         wf.setnchannels(1)  # チャンネル数（1: モノラル, 2: ステレオ）
#         wf.setsampwidth(2)  # サンプル幅（2バイト = 16bit PCM）
#         wf.setframerate(16000)  # サンプリングレート（Hz）
#         audio_streams = container.streams.audio
#         if not audio_streams:
#             raise ValueError(f"音声ストリームが見つかりません: {src}")
#         stream = audio_streams[0]
#         for frame in container.decode(stream):
#             for out in resampler.resample(frame):
#                 wf.writeframes(out.to_ndarray().tobytes())
#         for out in resampler.resample(None):
#             wf.writeframes(out.to_ndarray().tobytes())


def _encode_wav_pcm16(audio, sample_rate: int) -> bytes:
    """音声配列を 16-bit PCM WAV バイト列へ変換する。"""
    out_buf = io.BytesIO()
    soundfile.write(out_buf, audio, sample_rate, format="WAV", subtype="PCM_16")
    return out_buf.getvalue()


def _normalize_chunk_loudness(chunk_wav: bytes, target_lufs: float = -26.0) -> bytes:
    """チャンクWAVをラウドネス正規化する。1秒未満の末尾チャンクはそのまま返す。"""
    audio, sample_rate = soundfile.read(io.BytesIO(chunk_wav))
    if len(audio) < sample_rate:
        return chunk_wav
    meter = pyloudnorm.Meter(sample_rate)
    loudness = meter.integrated_loudness(audio)
    normalized_audio = pyloudnorm.normalize.loudness(audio, loudness, target_lufs)
    return _encode_wav_pcm16(normalized_audio, sample_rate)


def _iter_chunks(
    wav_path: Path, chunk_seconds: int = 30, target_lufs: float = -26.0
) -> Iterator[tuple[int, int, int, bytes]]:
    """WAVをチャンク分割し、ラウドネス正規化済みの (index, start_s, end_s, wav_bytes) を順次返す。"""
    with soundfile.SoundFile(str(wav_path), "r") as audio_file:
        sample_rate = audio_file.samplerate
        block_size = max(1, chunk_seconds * sample_rate)
        start_frame = 0
        for idx, block in enumerate(
            soundfile.blocks(audio_file, blocksize=block_size, always_2d=False)
        ):
            frames = len(block)
            end_frame = start_frame + frames
            buf_chunk_wav = _encode_wav_pcm16(block, sample_rate)
            normalized_wav = _normalize_chunk_loudness(
                buf_chunk_wav, target_lufs=target_lufs
            )
            yield idx, start_frame // sample_rate, math.ceil(
                end_frame / sample_rate
            ), normalized_wav
            start_frame = end_frame


# def _iter_chunks(wav_path: Path, chunk_seconds: int):
#     """16kHz/mono/16-bit WAV を (index, start_s, end_s, wav_bytes) で順次返す。"""
#     with wave.open(str(wav_path), "rb") as wf:
#         rate = wf.getframerate()
#         width = wf.getsampwidth()
#         channels = wf.getnchannels()
#         total_frames = wf.getnframes()
#         step = max(1, chunk_seconds * rate)
#         for i, start in enumerate(range(0, total_frames, step)):
#             end = min(total_frames, start + step)
#             wf.setpos(start)
#             pcm = wf.readframes(end - start)
#             buf = io.BytesIO()
#             with wave.open(buf, "wb") as out:
#                 out.setnchannels(channels)
#                 out.setsampwidth(width)
#                 out.setframerate(rate)
#                 out.writeframes(pcm)
#             yield i, start // rate, math.ceil(end / rate), buf.getvalue()


@mcp.tool()
async def transcribe_audio(
    file_path: str,
    language: Optional[str] = "ja",
    model: Optional[str] = SPEACHES_MODEL,
    chunk_seconds: int = 30,
) -> str:
    """音声を16kHzモノラルWAV化して分割し、Speachesで順番に文字起こしする。"""
    target = _safe_path(file_path)
    if not target.exists():
        return f"ファイルが見つかりません: {file_path}"
    lines: list[str] = []
    with tempfile.TemporaryDirectory() as tmpdir:
        wav_path = Path(tmpdir) / "norm.wav"
        _to_wav_16k_mono(target, wav_path)
        async with httpx.AsyncClient(timeout=3600.0, trust_env=False) as client:
            for i, start_s, end_s, chunk_wav in _iter_chunks(wav_path, chunk_seconds):
                data = {"model": model}
                if language:
                    data["language"] = language
                res = await client.post(
                    f"{SPEACHES_URL}/v1/audio/transcriptions",
                    files={"file": (f"chunk_{i:03d}.wav", chunk_wav, "audio/wav")},
                    data=data,
                )
                res.raise_for_status()
                text = res.json().get("text", "").strip()
                lines.append(f"[{start_s}s-{end_s}s] {text}")
    return "\n".join(lines)


# @mcp.tool()
# async def transcribe_audio(
#     file_path: str,
#     language: Optional[str] = "ja",
#     model: Optional[str] = SPEACHES_MODEL,
# ) -> str:
#     """workspace内の音声ファイル(.mp3, .wav, .m4a等)をSpeachesで文字起こしする。"""
#     target = _safe_path(file_path)
#     if not target.exists():
#         return f"ファイルが見つかりません: {file_path}"
#     async with httpx.AsyncClient(timeout=3600.0) as client:
#         with open(target, "rb") as f:
#             files = {"file": (target.name, f, "application/octet-stream")}
#             data = {"model": model}
#             if language:
#                 data["language"] = language
#             res = await client.post(
#                 f"{SPEACHES_URL}/v1/audio/transcriptions", files=files, data=data
#             )
#             res.raise_for_status()
#             return res.json().get("text", "")


@mcp.tool()
async def list_downloaded_models(task: Optional[str] = None) -> str:
    """Speachesサーバーの /v1/models を参照して事前ダウンロード済みモデル一覧を返す。"""
    async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
        res = await client.get(f"{SPEACHES_URL}/v1/models")
        res.raise_for_status()
        data = res.json().get("data", [])
    task_filter = task.strip().lower() if task and task.strip() else None
    lines: list[str] = []
    for m in data:
        if not isinstance(m, dict):
            continue
        model_id = m.get("id")
        if not model_id:
            continue
        model_task = str(m.get("task") or m.get("owned_by") or "-")
        if task_filter and task_filter not in model_task.lower():
            continue
        lines.append(f"- {model_id} ({model_task})")
    if not lines:
        return "事前ダウンロード済みのモデルは見つかりませんでした。"
    return f"事前ダウンロード済みモデル ({len(lines)}件):\n" + "\n".join(lines)


# ---------------------------------------------------------
# 5. ファイル操作 (Workspace PVC)
# ---------------------------------------------------------
@mcp.tool()
def list_files(subdir: str = "") -> str:
    """workspace内のファイル・ディレクトリ一覧を取得する。"""
    target = _safe_path(subdir)
    if not target.exists():
        return f"ディレクトリが存在しません: {subdir}"
    items = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name))
    return (
        "\n".join(
            f"{'[DIR] ' if p.is_dir() else '[FILE]'} {p.relative_to(WORKSPACE_DIR)}"
            for p in items
        )
        or "(空です)"
    )


@mcp.tool()
def read_file(file_path: str) -> str:
    """workspace内のテキストファイルを読み込む。"""
    target = _safe_path(file_path)
    if not target.is_file():
        return f"ファイルが見つかりません: {file_path}"
    return target.read_text(encoding="utf-8")


@mcp.tool()
def write_file(file_path: str, content: str) -> str:
    """workspace内にテキストファイルを書き込む（既存の場合は上書き）。"""
    target = _safe_path(file_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"保存しました: {file_path}"


# ---------------------------------------------------------
# 6. 現在日時 (Timezone対応)
# ---------------------------------------------------------
@mcp.tool()
def get_current_datetime(timezone: str = "Asia/Tokyo") -> str:
    """指定されたIANAタイムゾーン（既定: Asia/Tokyo）の現在日時を返す。"""
    try:
        tz = ZoneInfo(timezone)
    except ZoneInfoNotFoundError:
        return f"不明なタイムゾーンです: {timezone}（例: Asia/Tokyo, UTC, America/New_York）"

    now = datetime.now(tz)
    weekdays_ja = ["月", "火", "水", "木", "金", "土", "日"]
    weekday_ja = weekdays_ja[now.weekday()]

    return (
        f"iso: {now.isoformat()}\n"
        f"formatted: {now.strftime('%Y-%m-%d %H:%M:%S')} ({weekday_ja})\n"
        f"timezone: {timezone} ({now.tzname()})\n"
        f"unix_timestamp: {int(now.timestamp())}"
    )


##############################################################
# MCPサーバー起動
##############################################################
def main() -> None:
    if MCP_TRANSPORT == "sse":
        mcp.run(transport="sse", host=MCP_HOST, port=MCP_PORT)
    else:
        mcp.run(transport="streamable-http", host=MCP_HOST, port=MCP_PORT)


if __name__ == "__main__":
    main()
