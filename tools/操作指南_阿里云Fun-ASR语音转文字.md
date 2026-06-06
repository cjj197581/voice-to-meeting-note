# 阿里云语音转文字（Fun-ASR）完整操作指南

## 概述

本文档记录如何通过**阿里云百炼平台 Fun-ASR** 将会议录音（MP3）自动转写为文字，并生成带时间戳的格式化文本。

### 整体架构

```
本地 MP3 文件
    │
    ▼
阿里云 OSS（对象存储）         ← 上传，设为 public-read
    │
    ▼
阿里云百炼 Fun-ASR API        ← 读取 OSS 公网 URL，异步转写
    │
    ▼
转写结果 JSON（OSS 托管）      ← 有效期 24 小时，需及时下载
    │
    ▼
本地格式化输出
    ├── transcript_raw.json     ← 原始 JSON（含时间戳、句子、词语级信息）
    ├── transcript_full.txt     ← 完整连续文本
    └── transcript_by_time.txt  ← 按时间戳分段（过滤语气词）
```

### 为什么用 Fun-ASR 而不是 Whisper 等其他方案

| 对比维度 | 阿里云 Fun-ASR | OpenAI Whisper API | 本地 Whisper |
|---------|:------------:|:-----------------:|:----------:|
| 中文识别准确率 | ★★★★★ | ★★★★ | ★★★ |
| 国内访问 | 无需 VPN | 需要 VPN | 本地无需网络 |
| 说话人分离 | 支持 | 不支持（需额外处理） | 需额外工具 |
| 时间戳精度 | 词级别 | 词级别 | 段级别 |
| 最长音频 | 12 小时 | 25MB（需切分） | 无限制 |
| 费用 | ~0.12 美元/小时 | ~0.36 美元/小时 | 免费（消耗算力） |

---

## 一、前置准备

### 1.1 需要的阿里云资源

需要准备以下 **三套独立的凭证和资源**，它们各自归属不同的阿里云产品线：

| 序号 | 资源 | 所属产品 | 用途 | 获取位置 |
|:----:|------|---------|------|---------|
| ① | **DashScope API Key** | 阿里云百炼（Model Studio） | 调用 Fun-ASR 语音识别 | [百炼控制台](https://bailian.console.aliyun.com) |
| ② | **RAM 用户 AccessKey** | 访问控制（RAM） | 上传文件到 OSS | [RAM 控制台](https://ram.console.aliyun.com) |
| ③ | **OSS Bucket** | 对象存储（OSS） | 存放 MP3 文件，供 Fun-ASR 读取 | [OSS 控制台](https://oss.console.aliyun.com) |

> **注意**：百炼的 API Key（格式 `sk-xxx`）和 RAM 的 AccessKey（格式 `LTAIxxx`）是**两套完全不同的认证体系**，不能混用。

---

### 1.2 步骤一：开通百炼平台，获取 DashScope API Key

1. 访问 [阿里云百炼控制台](https://bailian.console.aliyun.com)
2. 如果首次使用，点击"开通百炼"
3. 左侧菜单 → **模型工具 → API Key 管理**
4. 点击 **创建 API Key**，记录生成的 Key（格式：`sk-xxxxxxxx`）
   - > 此 Key 仅显示一次，请立即保存

> Fun-ASR 的计费约 **$0.000032/秒**，1 小时录音约 **0.12 美元**（≈0.8 元人民币）。

---

### 1.3 步骤二：创建 RAM 用户，获取 AccessKey

1. 访问 [RAM 控制台](https://ram.console.aliyun.com)
2. 左侧菜单 → **身份管理 → 用户**
3. 点击 **创建用户**
4. 填写：
   - **登录名称**：如 `oss-upload-user`
   - **显示名称**：如 `OSS文件上传`
   - **勾选**「**OpenAPI 调用访问**」← 这一步才会生成 AccessKey
   - 控制台访问：不需要勾选
5. 创建成功后，弹出 AccessKey 信息：
   - **AccessKey ID**：如 `LTAIxxxxxxxxxxxxxxxxxx`
   - **AccessKey Secret**：如 `xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx`
   - > Secret 仅显示一次，请立即保存
6. 点击刚创建的用户名 → **权限管理 → 添加权限**
7. 搜索并勾选 **AliyunOSSFullAccess**（或最小权限：`AliyunOSSPutOnlyAccess` + `AliyunOSSReadOnlyAccess`）
8. 点击确定

---

### 1.4 步骤三：创建 OSS Bucket

1. 访问 [OSS 控制台](https://oss.console.aliyun.com)
2. 点击 **创建 Bucket**
3. 填写：
   - **Bucket 名称**：如 `asr-audio-temp-xxx`（全局唯一，一旦创建不可改名）
   - **地域**：建议选离你最近的（如 `华北2（北京）`，对应 Endpoint `oss-cn-beijing.aliyuncs.com`）
   - **存储类型**：标准存储
   - **读写权限**：选择 **公共读**（Public Read）
     - > 这是关键步骤！Fun-ASR 只能读取公网可访问的 URL。如果选"私有"，Fun-ASR 将无法访问文件。
4. 其他选项保持默认，点击确定

---

### 1.5 本地环境安装

```bash
# 安装 Python 依赖
pip install dashscope        # 百炼 SDK → 调用 Fun-ASR
pip install oss2             # OSS SDK   → 上传文件
pip install python-dotenv    # 可选 → 管理环境变量
```

---

## 二、核心约束说明

### 2.1 Fun-ASR 不支持本地文件直传

这是整个流程中最关键的约束：

> Fun-ASR 的 `file_urls` 参数**必须是公网可访问的 HTTP/HTTPS URL**，不接受本地文件路径。

因此必须先通过 OSS 将文件上传到公网，再调用 Fun-ASR。

### 2.2 OSS 文件必须设为 public-read

上传到 OSS 后，需要将文件的 ACL 设为 `public-read`（公共读），否则 Fun-ASR 无法读取。设置方式：

```python
bucket.put_object_acl(oss_key, oss2.BUCKET_ACL_PUBLIC_READ)
```

### 2.3 转写结果 24 小时有效

Fun-ASR 返回的 `transcription_url` 是一个**带签名的临时 URL**，有效期 24 小时。转写完成后请及时下载和保存结果 JSON。

### 2.4 支持的音频格式

aac、amr、avi、flac、flv、m4a、mkv、mov、**mp3**、mp4、mpeg、ogg、opus、wav、webm、wma、wmv

单文件 ≤ 2GB，时长 ≤ 12 小时。

---

## 三、API 调用详解

### 3.1 调用流程

```
┌──────────────────────────────────────────────────────┐
│ 1. 上传 MP3 到 OSS                                    │
│    oss2.Bucket(auth, endpoint, bucket_name)           │
│      .put_object_from_file(oss_key, local_path)       │
│      .put_object_acl(oss_key, PUBLIC_READ)            │
│    → 得到公网 URL                                     │
├──────────────────────────────────────────────────────┤
│ 2. 提交 Fun-ASR 异步任务                               │
│    Transcription.async_call(                          │
│      model='fun-asr',                                │
│      file_urls=[url],                                │
│      diarization_enabled=True,   ← 说话人分离         │
│      speaker_count=4,            ← 预计说话人数       │
│      language_hints=['zh'],      ← 中文优先           │
│      timestamp_alignment_enabled=True, ← 时间戳对齐   │
│    )                                                  │
│    → 得到 task_id                                     │
├──────────────────────────────────────────────────────┤
│ 3. 轮询等待任务完成                                    │
│    Transcription.fetch(task=task_id)                  │
│    状态: PENDING → RUNNING → SUCCEEDED / FAILED      │
├──────────────────────────────────────────────────────┤
│ 4. 下载转写结果                                        │
│    从 result.output.results[0]['transcription_url']   │
│    下载 JSON → 包含 sentences 数组和 full text        │
├──────────────────────────────────────────────────────┤
│ 5. 清理 OSS 临时文件（可选）                           │
│    bucket.delete_object(oss_key)                      │
└──────────────────────────────────────────────────────┘
```

### 3.2 转写结果 JSON 结构

```json
{
  "file_url": "https://bucket.oss-cn-beijing.aliyuncs.com/audio.mp3",
  "properties": {
    "audio_format": "mp3",
    "channels": [0, 1],
    "original_sampling_rate": 44100,
    "original_duration_in_milliseconds": 4123820
  },
  "transcripts": [
    {
      "channel_id": 0,
      "content_duration_in_milliseconds": 994410,
      "text": "嗯。嗯。能。嗯，是。……（完整连续文本）",
      "sentences": [
        {
          "begin_time": 228310,
          "end_time": 228490,
          "text": "嗯。",
          "sentence_id": 1,
          "speaker_id": 0,
          "words": [
            {
              "begin_time": 228310,
              "end_time": 228490,
              "text": "嗯",
              "punctuation": "。"
            }
          ]
        }
      ]
    }
  ]
}
```

**关键字段说明**：

| 字段 | 说明 |
|------|------|
| `transcripts[].text` | 完整连续文本（含标点） |
| `transcripts[].sentences[]` | 逐句切分，含起止时间和说话人 ID |
| `sentences[].words[]` | 词级别的时间戳和标点 |
| `speaker_id` | 说话人编号（需开启 `diarization_enabled`） |
| `content_duration_in_milliseconds` | 有效语音内容时长（不含静音） |
| `original_duration_in_milliseconds` | 原始音频文件总时长 |

---

## 四、已踩过的坑

### 4.1 坑一：DashScope Key ≠ RAM AccessKey

百炼 API Key（`sk-xxx`）只能调用 AI 模型，不能用于 OSS 操作。OSS 上传需要 RAM 用户的 AccessKey（`LTAIxxx`），两者是完全独立的认证体系。

### 4.2 坑二：OSS 文件默认是私有的

上传到 OSS 后，文件默认 ACL 是 `private`。如果不手动设为 `public-read`，Fun-ASR 会返回类似"无法访问文件"的错误。

```python
# 必须执行这一步
bucket.put_object_acl(oss_key, oss2.BUCKET_ACL_PUBLIC_READ)
```

### 4.3 坑三：转写结果不在 API 响应体中

`Transcription.fetch()` 返回的 `result.output.results` 是一个列表，其中**并不直接包含转写文本**，而是包含一个 `transcription_url` 字段，指向一个托管在 OSS 上的 JSON 文件。需要自己用 `requests` 下载这个 URL 才能拿到真正的转写结果。

```python
# 错误的做法：
text = result.output.results[0].text  # ❌ 没有这个属性

# 正确的做法：
transcription_url = result.output.results[0]['transcription_url']
response = requests.get(transcription_url)
data = response.json()
text = data['transcripts'][0]['text']  # ✅
```

### 4.4 坑四：说话人分离可能不生效

在本案例中，虽然开启了 `diarization_enabled=True` 并指定了 `speaker_count=4`，但所有句子的 `speaker_id` 都是 `0`，未能有效区分不同说话人。影响因素可能包括：

- 多人同时发言（相互重叠）
- 录音环境嘈杂
- 不同人声音差异不够大
- 当前版本的 Fun-ASR 对中文多人对话的 diarization 能力有限

### 4.5 坑五：Python 依赖安装时的文件占用问题

在 Windows 环境下，`pip install oss2` 可能因 `pycryptodome` 库文件被占用而失败（WinError 32）。解决方案：

```bash
pip install oss2 --user --force-reinstall
```

---

## 五、完整 Python 脚本

以下脚本将上述所有步骤自动化：上传 → 转写 → 下载结果 → 格式化输出 → 清理。

```python
#!/usr/bin/env python3
"""
全自动会议录音转文字
  1. 上传 MP3 到阿里云 OSS
  2. 调用阿里云百炼 Fun-ASR（说话人分离 + 时间戳）
  3. 下载转写结果（JSON + 格式化文本）
  4. 清理 OSS 临时文件（可选）

用法: python transcribe.py <mp3文件路径> [--speakers 4] [--keep-oss]
"""
import argparse
import json
import os
import sys
import time
import requests
from datetime import datetime
from pathlib import Path

import oss2
from dashscope.audio.asr import Transcription

# ============================================================
# 配置（替换为你的实际值）
# ============================================================
OSS_ACCESS_KEY_ID     = "你的RAM AccessKey ID"
OSS_ACCESS_KEY_SECRET = "你的RAM AccessKey Secret"
OSS_ENDPOINT          = "oss-cn-beijing.aliyuncs.com"   # 改为你的 Bucket 所在地域
OSS_BUCKET_NAME       = "你的Bucket名称"

DASHSCOPE_API_KEY = "你的百炼API Key"


def upload_to_oss(local_path: str, bucket: oss2.Bucket) -> str:
    """上传文件到 OSS，返回公网访问 URL"""
    file_name = Path(local_path).name
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    oss_key = f"asr_input/{ts}_{file_name}"

    print(f"正在上传到 OSS: {file_name}")
    bucket.put_object_from_file(oss_key, local_path)
    bucket.put_object_acl(oss_key, oss2.BUCKET_ACL_PUBLIC_READ)

    url = f"https://{OSS_BUCKET_NAME}.{OSS_ENDPOINT}/{oss_key}"
    print(f"  上传完成: {url}")
    return url, oss_key


def transcribe(file_url: str, speaker_count: int = None) -> dict:
    """提交 Fun-ASR 转写任务，等待完成并返回结果"""
    print(f"\n正在提交 Fun-ASR 转写任务...")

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
    print(f"  任务ID: {task_id}")

    # 轮询等待
    print("  等待转写完成", end="", flush=True)
    transcribe_response = None
    max_wait = 3600
    start = time.time()

    while True:
        if time.time() - start > max_wait:
            print("\n  超时")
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

    # 从 transcription_url 下载实际结果 JSON
    results = transcribe_response.output.results
    if results and len(results) > 0:
        transcription_url = results[0].get('transcription_url', '')
        if transcription_url:
            print(f"  正在下载转写结果...")
            resp = requests.get(transcription_url, timeout=30)
            return resp.json()

    return {}


def format_transcript(data: dict, output_dir: Path):
    """解析 Fun-ASR 结果，保存 JSON 和格式化文本"""
    output_dir.mkdir(parents=True, exist_ok=True)

    # 保存原始 JSON
    json_path = output_dir / "transcript_raw.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"原始JSON已保存: {json_path}")

    if not data or 'transcripts' not in data:
        print("警告: 未找到转录结果")
        return

    trans = data['transcripts'][0]
    full_text = trans['text']
    sentences = trans.get('sentences', [])

    # 完整文本
    txt_path = output_dir / "transcript_full.txt"
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(full_text)
    print(f"完整文本已保存: {txt_path} ({len(full_text)} 字)")

    # 按时间戳分段（过滤纯语气词）
    filler_words = {'嗯', '啊', '呃', '对', '是', '好', '行', '可以',
                    '对呀', '是呀', '嗯嗯', '好的', '是的', '嗯呢', '就是'}

    time_path = output_dir / "transcript_by_time.txt"
    with open(time_path, "w", encoding="utf-8") as f:
        for sent in sentences:
            begin = sent['begin_time']
            end = sent['end_time']
            text = sent['text'].strip()

            stripped = text.rstrip('。，！？、')
            if stripped in filler_words:
                continue

            begin_ts = f'{begin//60000:02d}:{(begin%60000)//1000:02d}:{begin%1000//10:02d}'
            end_ts = f'{end//60000:02d}:{(end%60000)//1000:02d}:{end%1000//10:02d}'
            f.write(f'[{begin_ts} → {end_ts}] {text}\n\n')

    print(f"时间戳文本已保存: {time_path} ({len(sentences)} 句)")


def main():
    parser = argparse.ArgumentParser(description="会议录音转文字")
    parser.add_argument("mp3", help="MP3 文件路径")
    parser.add_argument("--speakers", type=int, default=4, help="预计说话人数")
    parser.add_argument("--keep-oss", action="store_true", help="保留 OSS 文件")
    parser.add_argument("--output", default=None, help="输出目录")
    args = parser.parse_args()

    mp3_path = Path(args.mp3)
    if not mp3_path.exists():
        print(f"错误: 文件不存在: {args.mp3}")
        sys.exit(1)

    print(f"录音文件: {mp3_path.name} ({mp3_path.stat().st_size/1024/1024:.1f} MB)")

    # 输出目录
    output_dir = Path(args.output) if args.output else mp3_path.parent / f"{mp3_path.stem}_transcript"

    # Step 1: 上传 OSS
    auth = oss2.Auth(OSS_ACCESS_KEY_ID, OSS_ACCESS_KEY_SECRET)
    bucket = oss2.Bucket(auth, OSS_ENDPOINT, OSS_BUCKET_NAME)
    file_url, oss_key = upload_to_oss(str(mp3_path), bucket)

    # Step 2: Fun-ASR 转写
    try:
        data = transcribe(file_url, speaker_count=args.speakers)
    except Exception as e:
        print(f"\n转写出错: {e}")
        if not args.keep_oss:
            bucket.delete_object(oss_key)
        sys.exit(1)

    # Step 3: 格式化输出
    format_transcript(data, output_dir)

    # Step 4: 清理
    if not args.keep_oss:
        bucket.delete_object(oss_key)
        print(f"OSS 临时文件已清理")
    else:
        print(f"OSS 文件保留: {file_url}")

    print("\n全部完成!")


if __name__ == "__main__":
    main()
```

---

## 六、本次实际执行案例

### 输入

- **文件**：`20260528_专家对这个试验方案讨论的情况.mp3`
- **大小**：15.7 MB
- **时长**：约 69 分钟（4,123,820 ms）
- **采样率**：44100 Hz，双声道
- **内容**：4 位气象雷达领域专家对相控阵天气雷达观测试验方案的小范围讨论

### 执行命令

```bash
python transcribe.py "录音文件.mp3" --speakers 4
```

### 执行过程

| 步骤 | 耗时 | 说明 |
|------|:---:|------|
| 上传到 OSS | ~8 秒 | 15.7MB 文件 |
| 异步转写等待 | ~3 分钟 | Fun-ASR 处理 69 分钟音频 |
| 下载结果 | ~1 秒 | JSON 文件约 200KB |
| 格式化输出 | <1 秒 | 生成 3 个文件 |

### 输出

```
录音文件_transcript/
├── transcript_raw.json      ← 原始 JSON（完整数据结构）
├── transcript_full.txt      ← 完整连续文本（5659 字）
└── transcript_by_time.txt   ← 按时间戳分段（过滤语气词）
```

### 效果评估

| 维度 | 评价 |
|------|------|
| 识别准确率 | ★★★★ 整体良好，专业术语（如"相控阵""体扫模式"）基本正确 |
| 标点断句 | ★★★★ 自动添加中英文标点，基本合理 |
| 说话人分离 | ★ 未生效，所有句子 speaker_id 均为 0 |
| 语气词识别 | ★★★ 识别了大量"嗯""啊"等，需后处理过滤 |
| 时间戳精度 | ★★★★ 精确到 10ms 级别 |

---

## 七、常见问题排查

### Q1: `ModuleNotFoundError: No module named 'dashscope'`

```bash
pip install dashscope
```

### Q2: OSS 上传后 Fun-ASR 报"无法访问文件"

检查两步：
1. 文件 URL 是否可以通过浏览器直接访问？
2. OSS Bucket 和文件的 ACL 是否都是 public-read？

```python
# 验证文件可访问
import requests
resp = requests.get(file_url)
print(resp.status_code)  # 应为 200
```

### Q3: `InvalidAccessKeyId` 错误

- 百炼 API：检查 DashScope API Key 是否正确（格式 `sk-xxx`）
- OSS 上传：检查 RAM AccessKey ID 是否正确（格式 `LTAIxxx`）
- 确认两套 Key 没有混用

### Q4: `AccessDenied` 在 OSS 操作时

RAM 用户缺少 OSS 权限。在 RAM 控制台给该用户添加 `AliyunOSSFullAccess` 权限。

---

## 八、扩展思路

### 8.1 实时语音识别

如果需要实时转写（如在线会议），可以使用 **Fun-ASR-Realtime**（WebSocket 协议）：

```python
# 实时识别使用 WebSocket 连接，暂不在本文档范围
# 参考: https://help.aliyun.com/zh/model-studio/real-time-speech-recognition
```

### 8.2 大文件处理（>5 小时录音）

Fun-ASR 单文件支持最长 12 小时。如果超过，可以先用 ffmpeg 切分：

```bash
ffmpeg -i long_audio.mp3 -f segment -segment_time 3600 -c copy chunk_%03d.mp3
```

### 8.3 提升说话人分离效果

如果 diarization 效果不佳，可以尝试：
- 使用独立声道录音（不同人用不同麦克风）
- 先用音频编辑工具增强人声
- 尝试其他专门的说话人分离工具（如 pyannote-audio）

### 8.4 专业术语优化

如果录音中包含大量专业术语，可以通过 Fun-ASR 的 `vocabulary_id` 参数设置热词表：

```python
# 先通过百炼控制台上传热词表，获取 vocabulary_id
# 然后在 async_call 中传入
Transcription.async_call(
    ...
    vocabulary_id="your_vocab_id",
)
```
