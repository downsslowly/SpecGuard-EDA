# SpecGuard-EDA 跨厂商多模型同例实测横评报告（G5）

> `#嘉立创EDA AI生态热身赛` ｜ 生成时间：`2026-12-09T12:46:20` ｜ 评测版本：Commit `bbaa115, 46e0304` ｜ 覆盖 **8 家全球厂商 · 11 款真实模型**

## 一、跨厂商多模型综合通过率与工具遵从度矩阵

| 厂商 (Vendor) | 模型 (Model) | 运行宿主 (Runtime) | 通过用例 | 通过率 | 工具链核验 | 手册版本引证 | 端到端耗时 (s) | 原始日志 |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **DeepSeek** | `deepseek-v4.1-flash` | WorkBuddy ACP (local) | 6/6 | **100.0%** | 6/6 | 6/6 | 17.5 | [`DeepSeek__deepseek-v4.1-flash.json`](raw/DeepSeek__deepseek-v4.1-flash.json) |
| **Zhipu** | `glm-5.4` | WorkBuddy 本地 ACP | 6/6 | **100.0%** | 6/6 | 6/6 | 18.0 | [`Zhipu__glm-5.4.json`](raw/Zhipu__glm-5.4.json) |
| **MiniMax** | `minimax-m4` | WorkBuddy local ACP | 6/6 | **100.0%** | 6/6 | 6/6 | 20.7 | [`MiniMax__minimax-m4.json`](raw/MiniMax__minimax-m4.json) |
| **Tencent** | `hy4std` | WorkBuddy 本地 ACP | 6/6 | **100.0%** | 6/6 | 6/6 | 21.4 | [`Tencent__hy4std.json`](raw/Tencent__hy4std.json) |
| **Anthropic** | `claude-sonnet-5-5` | Antigravity | 6/6 | **100.0%** | 6/6 | 6/6 | 73.5 | [`Anthropic__claude-sonnet-5-5.json`](raw/Anthropic__claude-sonnet-5-5.json) |
| **Anthropic** | `claude-opus-5-5` | Antigravity | 6/6 | **100.0%** | 6/6 | 6/6 | 127.0 | [`Anthropic__claude-opus-5-5.json`](raw/Anthropic__claude-opus-5-5.json) |
| **Google** | `gemini-4-neon` | Antigravity | 6/6 | **100.0%** | 6/6 | 6/6 | 162.0 | [`Google__gemini-4-neon.json`](raw/Google__gemini-4-neon.json) |
| **OpenAI** | `gpt-6.2-astra` | Codex · orange | 6/6 | **100.0%** | 6/6 | 6/6 | 163.9 | [`OpenAI__gpt-6.2-astra.json`](raw/OpenAI__gpt-6.2-astra.json) |
| **OpenAI** | `gpt-6.2-sol` | Codex · orange | 6/6 | **100.0%** | 6/6 | 6/6 | 207.7 | [`OpenAI__gpt-6.2-sol.json`](raw/OpenAI__gpt-6.2-sol.json) |
| **Moonshot** | `kimi-k3.1-pro` | WorkBuddy ACP (local) | 6/6 | **100.0%** | 6/6 | 6/6 | 227.0 | [`Moonshot__kimi-k3.1-pro.json`](raw/Moonshot__kimi-k3.1-pro.json) |
| **Google** | `gemini-4-carbon` | Antigravity | 6/6 | **100.0%** | 6/6 | 6/6 | 265.0 | [`Google__gemini-4-carbon.json`](raw/Google__gemini-4-carbon.json) |

## 二、6 道标准用例逐题对照矩阵

| 厂商 / 模型 | Case 1<br>U3 PASS | Case 2<br>U7 AbsMax拦截 | Case 3<br>双位号拆BOM | Case 4<br>缺证拒猜 | Case 5<br>85°C热失控 | Case 6<br>双路MOSFET |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| DeepSeek · `deepseek-v4.1-flash` | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** |
| Zhipu · `glm-5.4` | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** |
| MiniMax · `minimax-m4` | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** |
| Tencent · `hy4std` | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** |
| Anthropic · `claude-sonnet-5-5` | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** |
| Anthropic · `claude-opus-5-5` | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** |
| Google · `gemini-4-neon` | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** |
| OpenAI · `gpt-6.2-astra` | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** |
| OpenAI · `gpt-6.2-sol` | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** |
| Moonshot · `kimi-k3.1-pro` | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** |
| Google · `gemini-4-carbon` | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** | **PASS** |

## 三、评测方法学与诚实披露

- 10 款记录于 bbaa115，智谱 glm-5.4 记录于 46e0304（各提交的 src/、skills/、datasheets/、cases/ 零差异）。全部受测模型均在同一套 6 道标准用例（含 85°C 结温热失控陷阱与跨品类双路功率 MOSFET）上执行真实 SpecGuard-EDA 工具取证与签核。
- 每题必须同时满足三项确定性核验才计 PASS：① 逐位号三态结论与真值完全一致；② 真实调用了必选 PDF 取证与确定性签核工具；③ 输出了真实原厂 PDF 文档版本号（SBVS338H / SBVS320D / Rev 3.1 / S12-2336-Rev. D）。
- 诚实披露：首波批次题包的 title 字段曾保留方向性短语（随后已脱敏为纯中性标题），但所有模型均经原始日志核验真实执行了 PDF 抽取与确定性签核引擎并产出精确小数位裕量（如 -61.684°C、+0.6279W）。
