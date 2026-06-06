# Pipeline 测试样例说明

本目录包含 6 个测试样例文件，覆盖 A/B/C 三种整理模式和 大/中/小 三种数据规模。

## 样例列表

| 文件 | 类型 | 来源 | 字数 | 说明 |
|------|------|------|------|------|
| `sample_small_A.txt` | A型 | 20260520_和SSQ讨论福建雷达比对 | 3,606字 | 小文件·技术评审 |
| `sample_medium_A.txt` | A型 | 20260527_保定SPAR_合作创新_谈判文件_讨论会 | 13,203字 | 中文件·项目协调 |
| `sample_large_A.txt` | A型 | 20260530_电子科大校友会_1 | 23,752字 | 大文件·校友分享会 |
| `sample_B.txt` | B型 | 20260521_晚上和理工雷科讨论无人机载标定仪 | 25,458字 | 方案评审会 |
| `sample_C_txt.txt` | C型 | 20260530 体扫模式细化思考 | 1,737字 | txt直接书写·跳过术语校正 |
| `sample_C_mp3.txt` | C型 | 20250529_补充 MP3转录 | 1,324字 | MP3转录·需要术语校正 |

## 运行测试

```bash
# 小文件 A 型
python pipeline.py test_samples/sample_small_A.txt --type A -o test_output

# B 型
python pipeline.py test_samples/sample_B.txt --type B -o test_output

# C 型（txt来源）
python pipeline.py test_samples/sample_C_txt.txt --type C -o test_output

# C 型（MP3来源）
python pipeline.py test_samples/sample_C_mp3.txt --type C -o test_output
```

## 输出

测试结果保存在 `test_output/` 目录下，每个测试生成 `.md` 和 `.html` 两个文件。

## 验证标准

- HTML 文字覆盖率 ≥ 70%（排除术语校正表后）
- MD 章节数 ≥ 7 个 h2
- HTML 文件大小应接近 MD 文件大小（因 HTML 标签，通常略大）
