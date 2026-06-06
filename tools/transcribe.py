#!/usr/bin/env python3
"""
全自动会议录音转文字
  1. 上传 MP3 到阿里云 OSS
  2. 调用阿里云百炼 Fun-ASR（说话人分离 + 时间戳）
  3. 下载转写结果（JSON + 格式化文本）
  4. 清理 OSS 临时文件（可选）

用法: python transcribe.py <mp3文件路径> [--speakers 4] [--keep-oss]

前置准备：
  1. 复制 .env.example 为 .env，填入你的阿里云凭证
  2. pip install dashscope oss2 python-dotenv
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import oss2
import requests
from dashscope.audio.asr import Transcription
from dotenv import load_dotenv

# 加载 .env 文件中的凭证
load_dotenv()

# ============================================================
# 配置（从环境变量读取，敏感信息不硬编码）
# ============================================================
OSS_ACCESS_KEY_ID = os.getenv("OSS_ACCESS_KEY_ID")
OSS_ACCESS_KEY_SECRET = os.getenv("OSS_ACCESS_KEY_SECRET")
OSS_ENDPOINT = os.getenv("OSS_ENDPOINT", "oss-cn-beijing.aliyuncs.com")
OSS_BUCKET_NAME = os.getenv("OSS_BUCKET_NAME")
DASHSCOPE_API_KEY = os.getenv("DASHSCOPE_API_KEY")

# 启动时校验
_MISSING = []
for _name, _val in [
    ("OSS_ACCESS_KEY_ID", OSS_ACCESS_KEY_ID),
    ("OSS_ACCESS_KEY_SECRET", OSS_ACCESS_KEY_SECRET),
    ("OSS_BUCKET_NAME", OSS_BUCKET_NAME),
    ("DASHSCOPE_API_KEY", DASHSCOPE_API_KEY),
]:
    if not _val:
        _MISSING.append(_name)

if _MISSING:
    print("错误: 以下环境变量未设置，请检查 .env 文件:")
    for _m in _MISSING:
        print(f"  - {_m}")
    print("\n提示: 复制 .env.example 为 .env，填入你的阿里云凭证后重试。")
    sys.exit(1)

# ============================================================
# OSS 上传
# ============================================================
def upload_to_oss(local_path: str, bucket: oss2.Bucket) -> tuple:
    """上传文件到 OSS，返回 (公网访问URL, OSS key)"""
    file_name = Path(local_path).name
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    oss_key = f"asr_input/{ts}_{file_name}"

    print(f"正在上传到 OSS: {file_name}")
    print(f"  本地路径: {local_path}")
    print(f"  OSS Key:  {oss_key}")

    bucket.put_object_from_file(oss_key, local_path)
    bucket.put_object_acl(oss_key, oss2.BUCKET_ACL_PUBLIC_READ)

    url = f"https://{OSS_BUCKET_NAME}.{OSS_ENDPOINT}/{oss_key}"
    print(f"  上传完成: {url}")
    return url, oss_key


# ============================================================
# Fun-ASR 转写
# ============================================================
def transcribe(file_url: str, speaker_count: int = None) -> dict:
    """提交 Fun-ASR 转写任务，轮询等待完成并返回结果"""
    print(f"\n正在提交 Fun-ASR 转写任务...")
    print(f"  文件URL: {file_url}")

    task_response = Transcription.async_call(
        model="fun-asr",
        file_urls=[file_url],
        api_key=DASHSCOPE_API_KEY,
        diarization_enabled=True if speaker_count else None,
        speaker_count=speaker_count if speaker_count else None,
        language_hints=["zh"],
        timestamp_alignment_enabled=True,
    )

    task_id = task_response.output.task_id
    task_status = task_response.output.task_status
    print(f"  任务ID: {task_id}")
    print(f"  状态: {task_status}")

    if task_status == "FAILED":
        print(f"  错误: {task_response.output.message}")
        sys.exit(1)

    print("  等待转写完成", end="", flush=True)
    transcribe_response = None
    max_wait = 3600
    start = time.time()

    while True:
        if time.time() - start > max_wait:
            print("\n  超时（超过1小时）")
            sys.exit(1)

        transcribe_response = Transcription.fetch(task=task_id, api_key=DASHSCOPE_API_KEY)
        status = transcribe_response.output.task_status

        if status == "SUCCEEDED":
            print(" 完成!")
            break
        elif status == "FAILED":
            print(f"\n  转写失败: {transcribe_response.output.message}")
            sys.exit(1)
        else:
            print(".", end="", flush=True)
            time.sleep(10)

    # 坑三：转写结果不在 API 响应体中，需要从 transcription_url 下载
    results = transcribe_response.output.results
    if results and len(results) > 0:
        # results[0] 可能是 dict 或对象
        first = results[0]
        if isinstance(first, dict):
            transcription_url = first.get('transcription_url', '')
        else:
            transcription_url = getattr(first, 'transcription_url', '')

        if transcription_url:
            print(f"  正在下载转写结果...")
            resp = requests.get(transcription_url, timeout=30)
            resp.raise_for_status()
            return resp.json()
        else:
            print("  警告: 未找到 transcription_url")
            # 尝试直接从结果中提取文本（fallback）
            if isinstance(first, dict) and 'text' in first:
                return {'transcripts': [{'text': first.get('text', ''), 'sentences': []}]}

    return {}


# ============================================================
# 结果解析和保存
# ============================================================
def format_transcript(data: dict, output_dir: Path):
    """解析 Fun-ASR 下载后的 JSON，保存原始 JSON 和格式化文本"""
    output_dir.mkdir(parents=True, exist_ok=True)

    # 保存原始 JSON
    json_path = output_dir / "transcript_raw.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"\n原始JSON已保存: {json_path}")

    if not data or 'transcripts' not in data:
        print("警告: 未找到转录结果（transcripts字段为空）")
        if data:
            print(f"返回数据 keys: {list(data.keys())}")
        return

    trans = data['transcripts'][0]
    full_text = trans.get('text', '')
    sentences = trans.get('sentences', [])

    # 完整连续文本
    full_txt_path = output_dir / "transcript_full.txt"
    with open(full_txt_path, "w", encoding="utf-8") as f:
        f.write(full_text)
    print(f"连续文本已保存: {full_txt_path} ({len(full_text)} 字)")

    # 过滤纯语气词
    filler_words = {'嗯', '啊', '呃', '对', '是', '好', '行', '可以',
                    '对呀', '是呀', '嗯嗯', '好的', '是的', '嗯呢', '就是'}

    # 按说话人+时间戳分段
    txt_path = output_dir / "transcript_by_speaker.txt"
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(f"会议录音转写结果\n")
        f.write(f"转写时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"音频时长: {data.get('properties', {}).get('original_duration_in_milliseconds', 0)//60000} 分钟\n")
        f.write(f"{'='*60}\n\n")

        for sent in sentences:
            begin = sent.get('begin_time', 0)
            end = sent.get('end_time', 0)
            text = sent.get('text', '').strip()
            speaker = sent.get('speaker_id', '')

            # 跳过长段纯语气词（>5字的不算语气词）
            stripped = text.rstrip('。，！？、')
            if len(stripped) <= 3 and stripped in filler_words:
                continue

            begin_ts = f'{begin//60000:02d}:{(begin%60000)//1000:02d}:{begin%1000//10:02d}'
            end_ts = f'{end//60000:02d}:{(end%60000)//1000:02d}:{end%1000//10:02d}'
            speaker_label = f"[说话人{speaker}]" if str(speaker) else ""
            f.write(f"[{begin_ts} → {end_ts}] {speaker_label} {text}\n\n")

    print(f"时间戳文本已保存: {txt_path} ({len(sentences)} 句)")

    # 统计
    seg_count = len(sentences)
    speakers_seen = set()
    for sent in sentences:
        s = sent.get('speaker_id', '')
        if s or str(s) == '0':
            speakers_seen.add(s)

    print(f"\n转写统计:")
    print(f"  总段落数: {seg_count}")
    print(f"  总字符数: {len(full_text)}")
    print(f"  识别说话人数: {len(speakers_seen)}")


# ============================================================
# 主流程
# ============================================================
def main():
    parser = argparse.ArgumentParser(description="会议录音转文字（阿里云 Fun-ASR）")
    parser.add_argument("mp3", help="MP3 文件路径")
    parser.add_argument("--speakers", type=int, default=4, help="预计说话人数（默认4）")
    parser.add_argument("--keep-oss", action="store_true", help="保留 OSS 上的文件（默认删除）")
    parser.add_argument("--output", default=None, help="输出目录（默认与MP3同目录下创建 _transcript 子目录）")
    args = parser.parse_args()

    mp3_path = Path(args.mp3)
    if not mp3_path.exists():
        print(f"错误: 文件不存在: {args.mp3}")
        sys.exit(1)

    file_size_mb = mp3_path.stat().st_size / 1024 / 1024
    print(f"录音文件: {mp3_path.name} ({file_size_mb:.1f} MB)")
    print(f"预计说话人数: {args.speakers}")

    # 输出目录
    if args.output:
        output_dir = Path(args.output)
    else:
        output_dir = mp3_path.parent / f"{mp3_path.stem}_transcript"
    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"输出目录: {output_dir}")

    # Step 1: 上传到 OSS
    auth = oss2.Auth(OSS_ACCESS_KEY_ID, OSS_ACCESS_KEY_SECRET)
    bucket = oss2.Bucket(auth, OSS_ENDPOINT, OSS_BUCKET_NAME)
    file_url, oss_key = upload_to_oss(str(mp3_path), bucket)

    # Step 2: Fun-ASR 转写
    try:
        result = transcribe(file_url, speaker_count=args.speakers)
    except Exception as e:
        print(f"\n转写出错: {e}")
        if not args.keep_oss:
            print("清理 OSS 文件...")
            bucket.delete_object(oss_key)
        sys.exit(1)

    # Step 3: 保存结果
    format_transcript(result, output_dir)

    # Step 4: 清理 OSS
    if not args.keep_oss:
        print(f"\n清理 OSS 临时文件: {oss_key}")
        bucket.delete_object(oss_key)
    else:
        print(f"\nOSS 文件已保留: {file_url}")

    print("\n全部完成!")


if __name__ == "__main__":
    main()
