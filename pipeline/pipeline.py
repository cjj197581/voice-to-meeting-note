#!/usr/bin/env python3
"""
自动化纪要整理流水线 v2：transcript → AI整理(MD) → pandoc(HTML/DOCX) → 验证

用法:
  python pipeline.py <transcript.txt> --type A                    # 手动指定类型
  python pipeline.py <transcript.txt> --auto                      # 自动检测类型
  python pipeline.py <transcript.txt> --type C --source txt       # C型+txt来源
  python pipeline.py <transcript.txt> --type A --source mp3       # A型+MP3来源
  python pipeline.py <transcript.txt> --by-speaker speaker.txt    # 双文件输入
  python pipeline.py <transcript.txt> --from-mp3 meeting.mp3      # MP3→纪要全链路
  python pipeline.py <transcript.txt> --split-topics              # C型分主题HTML
  python pipeline.py <transcript.txt> --docx                      # 额外输出DOCX

前置:
  pip install openai
  tools/.env 中配置 DEEPSEEK_API_KEY
  pandoc 已安装
"""
import argparse, json, os, re, subprocess, sys, time
from datetime import datetime
from pathlib import Path


# ============================================================
# 配置加载
# ============================================================
def load_api_key() -> str:
    script_dir = Path(__file__).resolve().parent
    tools_env = script_dir.parent / "tools" / ".env"
    if tools_env.exists():
        for line in tools_env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DEEPSEEK_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError("未找到 DEEPSEEK_API_KEY。请在 voice-to-meeting-note/tools/.env 中添加")


# ============================================================
# Prompt 构建
# ============================================================
def build_system_prompt(meeting_type: str, source: str = "mp3") -> str:
    """构建 system prompt。source 影响术语校正表要求。"""

    # --- 术语校正规则（根据来源不同） ---
    if source == "txt" and meeting_type == "C":
        term_rule = "**此输入为直接书写的txt文本，无ASR转写环节。不要生成术语校正表。跳过'语音识别术语校正表'章节。**"
    elif source == "txt" and meeting_type in ("A", "B"):
        term_rule = "此输入为人工整理的txt文本（非ASR转录），术语错误较少。术语校正表适度即可（ >=15条），无需达到通常MP3转录的 >=30条标准。"
    elif source == "mp3" and meeting_type == "C":
        term_rule = "**此输入为MP3语音转录文本，存在ASR识别错误。必须建立术语校正表， >=15条。**不涉及人名推断。"
    else:  # mp3 + A/B
        term_rule = "**此输入为MP3语音转录文本，存在大量ASR识别错误。必须建立术语校正表， >=30条。**含人名、产品名、领域术语、单位量纲等。"

    common = f"""
## 核心原则

1. **完整覆盖**：原文中所有技术讨论、观点交流、经验分享都必须整理进纪要。仅纯闲聊可省略。
2. {term_rule}
3. **AI推测标注**：凡原文未讨论、由你推测补充的内容，必须在标题或列标题标注"AI推测，仅供参考"。
4. **保留数值和引用**：dB值、毫秒数、价格、论文名、章节号、文件名等必须保留。
5. **行动项可验证**：每条必须是以动词开头的可执行动作。
6. **输出为Markdown**：不要用代码块包裹，直接输出纯Markdown正文。
"""

    type_rules = {
        "A": """
## A型（专家问答/咨询会）输出模板
- 术语校正表  >=30条（MP3来源）或适度（txt来源）
- 结论8-12条，行动项 >=15条，风险 >=5条
- 详细讨论用 Q&A 格式（问题→专家意见→结论）
- 章节：术语校正表→会议概况→结论→详细讨论→专家意见归纳→行动项→风险→推进计划→附录
""",
        "B": """
## B型（方案评审会）输出模板 — 要求非常详细

B型会议通常有大量技术细节（方案汇报、专家质询、指标讨论），输出必须充分展开。

- 术语校正表：见上文来源规则（mp3>=30条 / txt适度）
- **方案汇报纪要**：按汇报方的原始陈述，分主题完整记录（不少于4个子主题，每个>=200字）
- **专家意见速览**：7-10条，每条<=1行，30秒可读完的快速索引
- **专家质询意见**：按技术主题归纳（非时间顺序），每个主题含"问题背景→意见→结论"三层，>=5个主题
- **总体结论**：8-12条，每条是可独立引用的判断，含具体数值
- **行动项** >=15条，**风险项** >=5条
- **附录B**：需复核的关键数值清单 >=10项
- **附录C**：建议纳入正式方案的图表/报告清单

**CRITICAL：B型必须极其详细。不要缩略专家的任何技术意见。数值/公式/引用必须完整保留。**
""",
        "C": """
## C型（个人思考整理）输出模板
- 标题用"思考记录"非"会议纪要"，无参与角色
- 按主题分章，各主题独立可读
- 行动项 >=8条（含"所属主题"列），风险 >=3条（不加等级列），结论6-10条
- txt来源：无术语校正表。MP3来源：术语校正表 >=15条
"""
    }

    type_header = {"A": "A型（专家问答/咨询会）", "B": "B型（方案评审会）", "C": "C型（个人思考整理）"}

    return f"""你是一位专业的技术会议纪要整理专家。将原始文本整理为结构化的正式纪要。

当前会议类型：**{type_header.get(meeting_type, type_header['A'])}**
输入来源：**{'直接书写的txt' if source == 'txt' else 'MP3语音转录'}**

{common}
{type_rules.get(meeting_type, type_rules['A'])}

请现在开始整理。直接输出Markdown正文，不要用```markdown```代码块包裹。
"""


# ============================================================
# 自动类型检测
# ============================================================
def detect_type(transcript: str, api_key: str, max_chars: int = 2000) -> str:
    """自动检测会议类型：A（问答会）/ B（评审会）/ C（思考笔记）"""
    sample = transcript[:max_chars]

    detect_prompt = f"""分析以下文本片段，判断它属于哪种类型。只回答一个字母：A、B 或 C。

A型 = 多人对话的会议（专家问答、技术讨论、项目协调）
B型 = 有汇报+评审流程的正式评审会（方案汇报→专家质询→评审结论）
C型 = 单人思考笔记（自由书写、无多方对话）

文本片段：
---
{sample}
---

类型（只回答 A/B/C）："""

    from openai import OpenAI
    client = OpenAI(api_key=api_key, base_url="https://api.deepseek.com")

    try:
        resp = client.chat.completions.create(
            model="deepseek-chat", max_tokens=10, temperature=0,
            messages=[{"role": "user", "content": detect_prompt}]
        )
        result = resp.choices[0].message.content.strip().upper()
        for ch in result:
            if ch in "ABC":
                print(f"  [auto] 检测到类型: {ch}型")
                return ch
    except Exception as e:
        print(f"  [auto] 检测失败: {e}")
    return "A"  # fallback


# ============================================================
# DeepSeek API 调用（含自动降级重试）
# ============================================================
def call_deepseek(system_prompt: str, user_prompt: str, api_key: str,
                  model: str = "deepseek-chat", max_tokens: int = 131072,
                  temperature: float = 0.1, max_retries: int = 3) -> str:
    from openai import OpenAI
    client = OpenAI(api_key=api_key, base_url="https://api.deepseek.com")

    # 降级序列：如果 max_tokens 超限，依次尝试更小值
    fallback_sequence = [131072, 65536, 32768, 16384]
    # 确保当前 max_tokens 在序列中
    if max_tokens not in fallback_sequence:
        fallback_sequence = sorted(set([max_tokens] + fallback_sequence), reverse=True)
    current_max = max_tokens

    for attempt in range(max_retries):
        try:
            print(f"  调用 DeepSeek API (model={model}, max_tokens={current_max}, attempt={attempt+1})...",
                  flush=True)
            start = time.time()

            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=current_max,
                temperature=temperature,
            )

            elapsed = time.time() - start
            content = response.choices[0].message.content
            usage = response.usage

            # 检查是否被截断（finish_reason == 'length'）
            finish = response.choices[0].finish_reason
            if finish == "length" and current_max < 131072:
                # 尝试更大的值重试
                idx = fallback_sequence.index(current_max) if current_max in fallback_sequence else -1
                next_bigger = fallback_sequence[idx - 1] if idx > 0 else None
                if next_bigger and next_bigger > current_max:
                    print(f"  输出被截断，自动提升 max_tokens: {current_max} → {next_bigger}")
                    current_max = next_bigger
                    continue

            print(f"  完成! 耗时{elapsed:.0f}s, "
                  f"输入{usage.prompt_tokens:,}tokens, "
                  f"输出{usage.completion_tokens:,}tokens, "
                  f"总计{usage.total_tokens:,}tokens"
                  + (f" [截断!]" if finish == "length" else ""))
            return content

        except Exception as e:
            err_str = str(e)
            print(f"  第{attempt+1}次调用失败: {err_str[:200]}")

            # 如果错误是关于 max_tokens 的，降级重试
            if "max_tokens" in err_str.lower() or "too large" in err_str.lower() or "exceeds" in err_str.lower():
                idx = fallback_sequence.index(current_max) if current_max in fallback_sequence else -1
                if idx >= 0 and idx < len(fallback_sequence) - 1:
                    current_max = fallback_sequence[idx + 1]
                    print(f"  max_tokens 超限，自动降级到 {current_max}")
                    continue

            if attempt < max_retries - 1:
                wait = 2 ** attempt
                print(f"  等待{wait}秒后重试...")
                time.sleep(wait)
            else:
                raise RuntimeError(f"DeepSeek API 调用失败（已重试{max_retries}次）: {err_str[:200]}")


# ============================================================
# 输出质量检查
# ============================================================
def check_quality(md_text: str, meeting_type: str, source: str) -> list:
    """检查 MD 输出是否达到质量阈值。兼容多种LLM输出格式。"""
    warnings = []

    # 统计术语校正表行数
    term_lines = len(re.findall(r'^\|.*\|.*\|.*\|', md_text, re.MULTILINE))

    if meeting_type == "C" and source == "txt":
        if "术语校正表" in md_text and "语音识别术语校正表" in md_text:
            warnings.append("C型txt来源不应包含术语校正表，但输出中出现了")
    elif meeting_type == "C" and source == "mp3":
        if term_lines < 15:
            warnings.append(f"术语校正表行数不足: {term_lines} < 15 (C型MP3要求 >=15)")
    elif meeting_type in ("A", "B"):
        threshold = 15 if source == "txt" else 30
        if term_lines < threshold:
            warnings.append(f"术语校正表行数不足: {term_lines} < {threshold} ({meeting_type}型{source}来源要求 >= {threshold})")

    # ---- 行动项统计（兼容3种格式） ----
    action_section = ""
    for marker in ["行动项", "## 行动"]:
        idx = md_text.find(marker)
        if idx >= 0:
            # 取行动项章节之后的内容，直到下一个 ## 标题
            rest = md_text[idx:]
            next_h2 = re.search(r'\n## ', rest[10:])
            action_section = rest[:10 + next_h2.start()] if next_h2 else rest[:3000]
            break

    if action_section:
        # 格式1: | A01 | ... | (表格式)
        table_actions = len(re.findall(r'^\| *A\d{2} *\|', action_section, re.MULTILINE))
        # 格式2: | 1 | ... | (C型编号表格式)
        num_table = len(re.findall(r'^\| *\d+ *\|', action_section, re.MULTILINE))
        # 格式3: 编号列表 (如 "1. **负责人**：...")
        list_items = len(re.findall(r'^\d+\.\s+\*\*', action_section, re.MULTILINE))
        # 格式4: A01/A02 出现在任何地方
        any_a = len(re.findall(r'A\d{2}', action_section))
        action_items = max(table_actions, num_table, list_items, any_a)
    else:
        action_items = 0

    if meeting_type in ("A", "B"):
        if action_items < 15:
            warnings.append(f"行动项不足: 检测到{action_items}条 < 15 ({meeting_type}型要求 >=15)")
    else:
        if action_items < 8:
            warnings.append(f"行动项不足: 检测到{action_items}条 < 8 (C型要求 >=8)")

    # ---- 风险项统计（兼容3种格式） ----
    risk_section = ""
    for marker in ["风险提示", "## 风险", "待确认", "## 待确认"]:
        idx = md_text.find(marker)
        if idx >= 0:
            rest = md_text[idx:]
            next_h2 = re.search(r'\n## ', rest[10:])
            risk_section = rest[:10 + next_h2.start()] if next_h2 else rest[:2000]
            break

    if risk_section:
        r_table = len(re.findall(r'^\| *R\d{2} *\|', risk_section, re.MULTILINE))
        r_numtable = len(re.findall(r'^\| *\d+ *\|', risk_section, re.MULTILINE))
        r_list = len(re.findall(r'^\d+\.\s+\*\*', risk_section, re.MULTILINE))
        r_any = len(re.findall(r'R\d{2}', risk_section))
        risk_items = max(r_table, r_numtable, r_list, r_any)
    else:
        # Fallback: count risks anywhere in doc
        risk_items = len(re.findall(r'^\| *R\d{2} *\|', md_text, re.MULTILINE))
        if risk_items == 0:
            risk_items = len(re.findall(r'R\d{2}', md_text))

    if meeting_type in ("A", "B"):
        if risk_items < 5:
            warnings.append(f"风险项不足: 检测到{risk_items}条 < 5 ({meeting_type}型要求 >=5)")
    else:
        if risk_items < 3:
            warnings.append(f"风险项不足: 检测到{risk_items}条 < 3 (C型要求 >=3)")

    # B型特有检查
    if meeting_type == "B":
        if "附录B" not in md_text and "附录 B" not in md_text:
            warnings.append("B型缺少附录B（需复核的关键数值清单）")
        if "附录C" not in md_text and "附录 C" not in md_text:
            warnings.append("B型缺少附录C（建议纳入正式方案的图表/报告清单）")

    return warnings


# ============================================================
# C型分主题HTML生成
# ============================================================
TOPIC_COLORS = [
    ("#0c4a6e", "#0369a1", "#e0f2fe"),   # 蓝色系
    ("#4c1d95", "#7c3aed", "#ede9fe"),   # 紫色系
    ("#14532d", "#16a34a", "#dcfce7"),   # 绿色系
    ("#7c2d12", "#ea580c", "#fff7ed"),   # 橙色系
    ("#831843", "#db2777", "#fce7f3"),   # 粉色系
]


def split_topics_html(md_path: str, output_dir: str, source_name: str = "") -> list:
    """将C型MD按主题拆分为独立HTML，每个主题不同配色。返回生成的文件路径列表。"""
    md_text = Path(md_path).read_text(encoding="utf-8")

    # 找到所有主题标题（## 三、主题一 / ## 四、主题二 ...）
    topic_pattern = re.compile(r'^## ([三四五六七八九十])、(.+)$', re.MULTILINE)
    topics = list(topic_pattern.finditer(md_text))

    if len(topics) < 2:
        print("  未找到多个主题，跳过分主题HTML生成")
        return []

    files = []
    date_str = datetime.now().strftime("%Y%m%d")

    for i, match in enumerate(topics):
        topic_title = match.group(2).strip()
        start = match.start()

        # 下一个主题的起始位置（或文件末尾）
        if i + 1 < len(topics):
            end = topics[i + 1].start()
        else:
            end = len(md_text)

        topic_md = md_text[start:end].strip()

        # 获取配色
        color_idx = i % len(TOPIC_COLORS)
        bg_dark, bg_mid, bg_light = TOPIC_COLORS[color_idx]

        # pandoc 转换主题MD为HTML
        import tempfile
        with tempfile.NamedTemporaryFile(suffix='.md', delete=False, mode='w', encoding='utf-8') as tmp:
            tmp.write(topic_md)
            tmp_path = tmp.name

        try:
            result = subprocess.run(
                ["pandoc", tmp_path, "-o", "-", "--from", "markdown",
                 "--to", "html5", "--standalone=false", "--wrap=none"],
                capture_output=True, encoding='utf-8', timeout=30
            )
            body = result.stdout if result.returncode == 0 else f"<pre>{topic_md}</pre>"
        finally:
            os.unlink(tmp_path)

        # 简短的HTML包装
        safe_name = re.sub(r'[\\/:*?"<>|]', '', topic_title)[:30]
        filename = f"{date_str}_{safe_name}_CJJ思考记录.html"
        filepath = Path(output_dir) / filename

        html_content = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{topic_title} — CJJ思考记录</title>
<style>
*,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:"PingFang SC","Microsoft YaHei",sans-serif;background:#f0f2f5;color:#1e293b;line-height:1.85;font-size:15px}}
.shell{{max-width:860px;margin:40px auto;background:#fff;border-radius:12px;box-shadow:0 4px 24px rgba(0,0,0,.08);overflow:hidden}}
.header{{background:linear-gradient(135deg,{bg_dark} 0%,{bg_mid} 100%);color:#fff;padding:40px 48px 32px}}
.header .badge{{display:inline-block;background:rgba(255,255,255,.18);padding:4px 14px;border-radius:20px;font-size:12px;margin-bottom:14px}}
.header h1{{font-size:22px;font-weight:700}}
.header .meta{{color:{bg_light};font-size:13px;margin-top:10px}}
.content{{padding:36px 48px 48px}}
h2{{font-size:19px;font-weight:700;color:{bg_dark};margin:32px 0 12px;padding-bottom:6px;border-bottom:2px solid {bg_light}}}
h3{{font-size:16px;font-weight:700;color:{bg_mid};margin:20px 0 8px}}
table{{width:100%;border-collapse:collapse;margin:10px 0 18px;font-size:13px;border-radius:8px;overflow:hidden;border:1px solid #e2e8f0}}
thead th{{background:{bg_dark};color:#fff;padding:8px 12px;text-align:left;font-weight:600;font-size:11px}}
tbody td{{padding:8px 12px;border-bottom:1px solid #eef2f6}}
tbody tr:nth-child(even){{background:#f8fafc}}
p{{margin-bottom:10px}}li{{line-height:2}}blockquote{{background:{bg_light};border-left:5px solid {bg_mid};padding:12px 18px;margin:10px 0;border-radius:0 8px 8px 0;font-style:italic;color:#334155;font-size:14px}}
.footer{{margin-top:30px;padding-top:14px;border-top:1px solid #e2e8f0;color:#94a3b8;font-size:11px}}
@media(max-width:768px){{.shell{{margin:0;border-radius:0}}.header{{padding:24px 20px}}.header h1{{font-size:17px}}.content{{padding:20px 24px}}}}
@media print{{body{{background:#fff}}.shell{{box-shadow:none;margin:0}}}}
</style>
</head>
<body>
<div class="shell">
<div class="header">
<div class="badge">CJJ 思考记录</div>
<h1>{topic_title}</h1>
<div class="meta">📅 {date_str} · 分主题独立输出</div>
</div>
<div class="content">
{body}
</div>
<div class="footer">思考记录 · {date_str} · 原始来源：{source_name}</div>
</div>
</body>
</html>"""

        filepath.write_text(html_content, encoding='utf-8')
        files.append(str(filepath))
        print(f"  分主题HTML: {filepath} ({len(html_content):,} bytes)")

    return files


# ============================================================
# MD → HTML 转换（pandoc + CSS 注入）
# ============================================================
CSS_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title}</title>
<style>
*,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:"PingFang SC","Microsoft YaHei","Segoe UI",sans-serif;background:#eef1f5;color:#1e293b;line-height:1.85;font-size:15px}}
.shell{{max-width:980px;margin:0 auto;padding:24px 0 60px}}
.cover{{background:#fff;border-radius:16px;box-shadow:0 2px 24px rgba(0,0,0,.07);overflow:hidden;margin-bottom:28px}}
.cover-top{{background:linear-gradient(135deg,#0f2b4a 0%,#1a4b78 30%,#1d5e96 60%,#2174b6 100%);color:#fff;padding:44px 52px 36px}}
.cover-badge{{display:inline-block;background:rgba(255,255,255,.16);padding:4px 16px;border-radius:20px;font-size:12px;letter-spacing:1px;margin-bottom:16px}}
.cover-top h1{{font-size:24px;font-weight:700;margin-bottom:6px}}
.cover-desc{{color:#b2cfe6;font-size:14px}}
.cover-meta{{display:flex;flex-wrap:wrap;gap:12px;margin-top:16px}}
.cover-meta span{{font-size:12px;color:#d4e4f5;background:rgba(255,255,255,.1);padding:4px 12px;border-radius:14px}}
.cover-bar{{background:#f8fafc;padding:18px 52px;display:flex;flex-wrap:wrap;gap:20px;font-size:12px;color:#64748b}}
.content-card{{background:#fff;border-radius:16px;box-shadow:0 2px 20px rgba(0,0,0,.05);padding:44px 52px;margin-bottom:16px}}
h2{{font-size:20px;font-weight:700;color:#0f2b4a;margin:40px 0 14px;padding-bottom:8px;border-bottom:3px solid #e8edf3}}
h3{{font-size:16px;font-weight:700;color:#1d5e96;margin:24px 0 8px}}
h4{{font-size:14px;font-weight:700;color:#334155;margin:16px 0 6px}}
table{{width:100%;border-collapse:collapse;margin:10px 0 18px;font-size:13px;border-radius:10px;overflow:hidden;border:1px solid #e8edf3}}
thead th{{background:#0f2b4a;color:#fff;padding:8px 12px;text-align:left;font-weight:600;font-size:11px}}
tbody td{{padding:8px 12px;border-bottom:1px solid #eef2f6;line-height:1.7}}
tbody tr:nth-child(even){{background:#f8fafc}}
ol li,ul li{{line-height:2;margin-bottom:2px}}
ol{{margin-bottom:10px;padding-left:20px}}
ul{{margin-bottom:10px;padding-left:20px}}
p{{margin-bottom:10px}}
strong{{color:#1e3a5f}}
em{{color:#475569}}
blockquote{{background:linear-gradient(135deg,#fffdf5 0%,#fef9e7 100%);border-left:5px solid #eab308;padding:12px 18px;margin:10px 0;border-radius:0 10px 10px 0;font-style:italic;color:#854d0e;font-size:14px;line-height:1.8}}
hr{{border:none;border-top:1px solid #e8edf3;margin:24px 0}}
.footer-bar{{background:#fff;border-radius:16px;box-shadow:0 2px 20px rgba(0,0,0,.05);padding:20px 52px;font-size:11px;color:#94a3b8;display:flex;justify-content:space-between;flex-wrap:wrap}}
@media(max-width:768px){{.shell{{padding:0}}.cover,.content-card,.footer-bar{{border-radius:0;margin-bottom:0}}.cover-top{{padding:24px 20px}}.cover-top h1{{font-size:17px}}.cover-bar{{padding:14px 20px}}.content-card{{padding:22px 20px 28px}}h2{{font-size:17px}}h3{{font-size:14px}}table{{font-size:11px}}thead th,tbody td{{padding:5px 7px}}}}
@media print{{body{{background:#fff;font-size:12px}}.shell{{padding:0}}.cover,.content-card,.footer-bar{{box-shadow:none;margin-bottom:0;border-radius:0;border:1px solid #ddd}}.cover-top{{background:#0f2b4a!important;-webkit-print-color-adjust:exact;padding:20px 28px}}}}
</style>
</head>
<body>
<div class="shell">
<div class="cover">
<div class="cover-top">
<div class="cover-badge">{badge}</div>
<h1>{title}</h1>
<p class="cover-desc">{subtitle}</p>
<div class="cover-meta">
<span>📅 {date}</span>{meta_extra}
</div>
</div>
<div class="cover-bar">{cover_bar}</div>
</div>
<div class="content-card">
"""

CSS_FOOTER = """</div>
<div class="footer-bar">
<span>整理日期：{date}</span><span>数据来源：{source}</span><span>pipeline.py v2 自动生成</span>
</div>
</div>
</body>
</html>"""


def md_to_html(md_path: str, html_path: str, title: str = "会议纪要",
               badge: str = "会议纪要", subtitle: str = "",
               date: str = "", meta_extra: str = "",
               cover_bar: str = "", source: str = "") -> bool:
    try:
        result = subprocess.run(
            ["pandoc", str(md_path), "-o", "-", "--from", "markdown",
             "--to", "html5", "--standalone=false", "--wrap=none"],
            capture_output=True, encoding='utf-8', timeout=60
        )
        if result.returncode != 0:
            print(f"  pandoc 错误: {result.stderr}")
            return False
        body_html = result.stdout
    except FileNotFoundError:
        print("  pandoc 未安装，跳过 HTML 生成"); return False

    # 跳过术语校正表（如果存在）
    with open(md_path, encoding='utf-8') as f:
        md_content = f.read()
    if "术语校正表" in md_content[:min(5000, len(md_content))]:
        first_h2 = body_html.find("<h2 ")
        if first_h2 > 0:
            second_h2 = body_html.find("<h2 ", first_h2 + 1)
            if second_h2 > 0:
                body_html = body_html[second_h2:]
                print("  已跳过术语校正表章节")

    css_header = CSS_TEMPLATE.format(title=title, badge=badge, subtitle=subtitle, date=date, meta_extra=meta_extra, cover_bar=cover_bar)
    full_html = css_header + body_html + CSS_FOOTER.format(date=date, source=source)
    Path(html_path).write_text(full_html, encoding='utf-8')
    print(f"  HTML已保存: {html_path} ({len(full_html):,} bytes)")
    return True


# ============================================================
# 验证
# ============================================================
def verify_output(md_path: str, html_path: str) -> dict:
    md_text = Path(md_path).read_text(encoding='utf-8')
    if not Path(html_path).exists():
        return {"error": "HTML文件不存在", "status": "FAIL"}

    html_text = Path(html_path).read_text(encoding='utf-8')
    md_s = re.sub(r'\s+', ' ', md_text).strip()
    html_s = re.sub(r'<style>.*?</style>', '', html_text, flags=re.DOTALL)
    html_s = re.sub(r'<[^>]+>', '', html_s)
    html_s = re.sub(r'\s+', ' ', html_s).strip()

    # 排除术语校正表
    md_core = md_s
    if "一、语音识别术语校正表" in md_text:
        after = md_s.find("二、")
        if after > 0:
            before_term = md_s[:md_s.find("一、语音识别术语校正表")]
            md_core = re.sub(r'\s+', ' ', (before_term + md_s[after:])).strip()

    ratio = len(html_s) / len(md_core) * 100 if md_core else 0
    return {
        "md_size": len(md_text), "html_size": len(html_text),
        "md_h2": len(re.findall(r'^## ', md_text, re.MULTILINE)),
        "html_h2": len(re.findall(r'<h2 ', html_text)),
        "text_ratio": round(ratio, 1),
        "status": "PASS" if ratio >= 70 else "WARN"
    }


# ============================================================
# 主流程
# ============================================================
def main():
    parser = argparse.ArgumentParser(description="自动化纪要整理流水线 v2")
    parser.add_argument("transcript", help="转录文本文件路径")
    parser.add_argument("--type", choices=["A", "B", "C"], default=None,
                        help="会议类型 (默认与--auto互斥)")
    parser.add_argument("--auto", action="store_true", help="自动检测会议类型")
    parser.add_argument("--source", choices=["txt", "mp3"], default=None,
                        help="输入来源: txt=直接书写, mp3=语音转录 (默认: A/B→mp3, C→txt)")
    parser.add_argument("--output", "-o", default=None, help="输出目录")
    parser.add_argument("--title", default=None, help="纪要标题")
    parser.add_argument("--model", default="deepseek-chat", help="模型名")
    parser.add_argument("--max-tokens", type=int, default=131072,
                        help="最大输出token数 (默认131072=128K)")
    parser.add_argument("--skip-html", action="store_true", help="跳过HTML")
    parser.add_argument("--docx", action="store_true", help="额外输出DOCX")
    parser.add_argument("--split-topics", action="store_true", help="C型分主题生成独立HTML")
    parser.add_argument("--by-speaker", default=None, help="说话人分离文本（自动查找或手动指定）")
    parser.add_argument("--from-mp3", default=None, help="从MP3开始全链路处理")
    args = parser.parse_args()

    # === 处理 --from-mp3 ===
    if args.from_mp3:
        mp3_path = Path(args.from_mp3)
        if not mp3_path.exists():
            print(f"错误: MP3文件不存在: {mp3_path}"); sys.exit(1)
        print(f"[MP3→纪要] 全链路处理: {mp3_path.name}")
        # 调用 transcribe.py
        transcribe_script = Path(__file__).resolve().parent.parent / "tools" / "run_transcribe.py"
        # 不直接用 run_transcribe（它需要目录），直接用 transcribe.py
        transcribe_main = Path(__file__).resolve().parent.parent / "tools" / "transcribe.py"
        print(f"  步骤1: 语音转文字...")
        import importlib.util
        spec = importlib.util.spec_from_file_location("transcribe", transcribe_main)
        transcribe_mod = importlib.util.module_from_spec(spec)
        sys.modules["transcribe"] = transcribe_mod
        # 保存原 argv
        old_argv = sys.argv
        sys.argv = ["transcribe.py", str(mp3_path.resolve()), "--speakers", "4"]
        spec.loader.exec_module(transcribe_mod)
        sys.argv = old_argv

        # 找到生成的 transcript
        transcript_dir = mp3_path.parent / f"{mp3_path.stem}_transcript"
        full_txt = transcript_dir / "transcript_full.txt"
        by_speaker_txt = transcript_dir / "transcript_by_speaker.txt"
        if not full_txt.exists():
            print(f"错误: 转写未生成 transcript_full.txt"); sys.exit(1)
        args.transcript = str(full_txt)
        if not args.by_speaker and by_speaker_txt.exists():
            args.by_speaker = str(by_speaker_txt)
        print(f"  步骤2: 整理纪要...")

    # === 准备路径 ===
    txt_path = Path(args.transcript)
    if not txt_path.exists():
        print(f"错误: 文件不存在: {txt_path}"); sys.exit(1)

    # === 确定类型 ===
    api_key = load_api_key()
    transcript_text = txt_path.read_text(encoding='utf-8')

    if args.auto:
        print("[auto] 自动检测会议类型...")
        meeting_type = detect_type(transcript_text, api_key)
    elif args.type:
        meeting_type = args.type
    else:
        meeting_type = "A"  # 默认

    # === 确定来源 ===
    if args.source:
        source = args.source
    else:
        source = "txt" if meeting_type == "C" else "mp3"

    print(f"类型: {meeting_type}型 | 来源: {source} | 输入: {len(transcript_text):,}字")

    # === 输出路径 ===
    out_dir = Path(args.output) if args.output else txt_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    stem = txt_path.stem
    for sfx in ["_transcript_full", "_transcript_by_speaker", "_full", "_by_speaker",
                "transcript_full", "transcript_by_speaker"]:
        if stem.endswith(sfx): stem = stem[:-len(sfx)]; break
    stem = stem.rstrip("_")
    if len(stem) < 3: stem = txt_path.parent.name.replace("_transcript", "")

    title = args.title or stem
    md_path = out_dir / f"{stem}_Claude整理纪要.md"
    html_path = out_dir / f"{stem}_Claude整理纪要.html"

    print(f"输出: {md_path}")
    if not args.skip_html: print(f"      {html_path}")
    print()

    # === 准备输入文本 ===
    full_text = transcript_text
    if args.by_speaker:
        sp_path = Path(args.by_speaker)
    else:
        # 自动查找
        sp_path = txt_path.parent / "transcript_by_speaker.txt"
    if sp_path.exists():
        sp_text = sp_path.read_text(encoding='utf-8')
        # 把 speaker 文本附在 full 文本后面供参考
        full_text = full_text + "\n\n---\n以下为带时间戳和说话人ID的版本，供核实说话人身份参考：\n\n" + sp_text
        print(f"  已加载说话人分离文本: {sp_path} ({len(sp_text):,}字)")

    # === 调用 API ===
    print(f"\n[1/3] 调用 DeepSeek API ({args.model}, max_tokens={args.max_tokens})...")
    system_prompt = build_system_prompt(meeting_type, source)
    label = "会议纪要" if meeting_type != "C" else "思考记录"
    user_prompt = f"以下是{'会议的语音转文字记录' if source == 'mp3' else '思考笔记文本'}。请根据上述规则，整理为正式的{label}。\n\n---\n\n{full_text}"

    md_content = call_deepseek(system_prompt, user_prompt, api_key,
                               model=args.model, max_tokens=args.max_tokens)

    # === 保存 MD ===
    print(f"\n[2/3] 保存Markdown...")
    md_path.write_text(md_content, encoding='utf-8')
    print(f"  MD: {md_path} ({len(md_content):,} 字符)")

    # === 质量检查 ===
    print(f"\n[2/3] 质量检查...")
    warnings = check_quality(md_content, meeting_type, source)
    if warnings:
        for w in warnings:
            print(f"  WARNING: {w}")
        print(f"  建议: 增大 --max-tokens 重试（当前={args.max_tokens})")
    else:
        print(f"  [PASS] 所有质量指标达标")

    # === 生成 HTML ===
    if not args.skip_html:
        print(f"\n[3/3] 生成HTML...")
        today = datetime.now().strftime("%Y-%m-%d")
        type_names = {"A": "A型 · 会议纪要", "B": "B型 · 方案评审", "C": "C型 · 思考记录"}

        success = md_to_html(
            str(md_path), str(html_path), title=title,
            badge=type_names.get(meeting_type, "会议纪要"),
            subtitle=f"pipeline.py v2 自动生成 · {meeting_type}型 · {source}来源",
            date=today,
            meta_extra=f"<span>{meeting_type}型</span><span>{source}来源</span>",
            cover_bar=f"<span><b>类型：</b>{meeting_type}型</span><span><b>来源：</b>{source}</span><span><b>模型：</b>{args.model}</span>",
            source=txt_path.name
        )

        if success:
            result = verify_output(str(md_path), str(html_path))
            print(f"  覆盖率: {result['text_ratio']}% | MD={result['md_h2']}h2 HTML={result['html_h2']}h2 | {result['status']}")

    # === DOCX ===
    if args.docx:
        docx_path = out_dir / f"{stem}_Claude整理纪要.docx"
        subprocess.run(["pandoc", str(md_path), "-o", str(docx_path), "--from", "markdown", "--to", "docx"],
                       capture_output=True, timeout=30)
        print(f"  DOCX: {docx_path} ({docx_path.stat().st_size:,} bytes)")

    # === C型分主题HTML ===
    if args.split_topics and meeting_type == "C":
        print(f"\n  生成分主题HTML...")
        split_topics_html(str(md_path), str(out_dir), txt_path.name)

    print(f"\n{'='*60}")
    print(f"[OK] 完成!")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
