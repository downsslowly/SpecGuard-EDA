# SpecGuard-EDA 竞赛演示分镜与口播稿

**v1.1.0 竞赛正式演示片 `03:09`（9 幕全景实拍，含 `U3+C2` 联合真机 ECO、`#frontier` 联合求解、4-Arm 匿名盲测与免 SDK MCP）｜ 历史基线 v1.0.0 扩展片 `03:21` · #嘉立创EDA AI生态热身赛**

- 🎬 **v1.1.0 演示视频直链**：https://github.com/downsslowly/SpecGuard-EDA/releases/download/v1.1.0/SpecGuard-EDA_Demo_v1.1_1080p.mp4 （1920×1080 @ 30fps，H.264/AAC，`188.97 s`）
- 🖼️ **v1.1.0 真实素材归档**：[`docs/assets_v2/`](assets_v2/)（4800px 联合 ECO 改后原理图/PCB + 7 张 1080p Chrome 工作台实拍）与 [`reports/showcase_joint_eco/`](../reports/showcase_joint_eco/)

## v1.1.0 正式竞赛片 9 幕分镜（03:09）

| 幕次 / 时间 | 画面素材（全部为本机真实产物） | 核心口播要点 |
| :--- | :--- | :--- |
| **01 · 00:00–00:20** | Case 1 改前 4800px 原理图（左 `U3=5.25V` vs 右 `U7=5.80V`）与痛点对比卡 | 同料两颗 3.3V 稳压器 `U3`/`U7` 在 BOM 合并成一行，SpecGuard-EDA 直读 `.eprj3` 与原厂 PDF，按位号把关换料并自动改板复验。 |
| **02 · 00:20–00:42** | `ui_inspect_radar.png` + `ui_lab_dual_ldo.png` | 全板风险雷达折叠 6 组无源件直指 `U3/U7`；翻开 TI 手册第 4 页严分 6.0V 极限与 5.5V 推荐上限，判 `U3 PASS`（`+0.25V`，环温警示 `25.85°C`）、`U7 REJECT`（`-0.30V`）。 |
| **03 · 00:42–01:06** | `ui_lab_thermal_85c.png` + `ui_lab_compare.png` | Case 5 的 `85°C / 200mA` 工况下稳态结温飙至 `175.1°C`（裕量 `-50.1°C`）红灯拦截；4 厂 5 款横评离线参考单价 `¥0.24` 绝不覆盖安全排序。 |
| **04 · 01:06–01:26** | `ui_frontier_branch_solve.png` + 支路联动流图 | 主芯片本征全过但输出电容 `C2` 偏压降额至 `0.30 µF`；支路求解器沿同地网在 0603 同封装内联算 `U3→C404027 + C2→C15849`（`0.76 µF`）并二次签核 `PASS`。 |
| **05 · 01:26–01:47** | `case1_sch_before.png` ↔ `case1_joint_sch_after_eco.png` + `case1_joint_pcb_after_eco.png` + 拆分 CSV 实录 | 真实 JLCEDA Pro `v4.1.126` 隔离副本一次性替换 `U3+C2`（`U7` 不动、NC 保留），全新重开 SCH `0/0`、PCB `passed / 0 违规 / 0 飞线`、原工程逐字节零改动。 |
| **06 · 01:47–02:09** | `ui_frontier_kitting.png` + `ui_frontier_prune.png` | 原件 100 + 替代料 100 缺料齐套从 `50` 套挽救至 `100` 套（单板 IC 降本 `25%`，`¥3.70→¥2.77`）；确定性追问剪枝从 `24` 问减至 `13` 问（剪枝率 `45.83%`）。 |
| **07 · 02:09–02:31** | 4-Arm 匿名盲测 + 3 厂 A/B 消融 + 8 厂 11 模型 `66/66` 实测对照图 | 闭卷裸模型版本号 `0/18`、热阻低估 `-17.8%`；严格匿名开卷盲测仍 `20/24` 且 `0` 次安全改板；挂载工具后 8 厂 11 模型全部 `6/6`（`66/66`）。 |
| **08 · 02:31–02:51** | 免 SDK Stdio MCP 配置卡 + 故障注入/同名异厂拦截 + 3 板 4800px 改后 PCB 画廊 | 一条命令接入 20 项 MCP 工具（默认 `allow_write_eco=False` 宿主闸门）；同步中断故障注入 5/5 文件 SHA-256 零改动，华朔 `C700953` 冒充拦截与国产微盟留出泛化复测。 |
| **09 · 02:51–03:09** | 封箱定版 4 大硬指标卡 + 评委 60 秒本地复现命令 | `762 passed / 0 failed / 0 skipped`、`G1–G5 ALL PASS`、`4-Arm LF` 逐字节一致，MIT 开源，60 秒本地零 API Key 一键复现。 |

---

## v1.0.0 历史基础分镜（180 秒，完整保留）

| 时间 | 录屏操作与屏幕停留位置 | 口播 |
| --- | --- | --- |
| 00:00–00:15 | 从 `case1_sch_before.png` 切到工作台「工程拓扑」。选 Case 1，输入 `U3,U7`，点「定位」。在 BOM 分组里框出同一个 `C2862740` 下的两个位号，左上角显示比赛话题。 | “同一块板，两颗一模一样的稳压器，缺货时能一起换吗？左边 U3，右边 U7。物料表把它们合成一行，真正决定能不能换的，是各自接在哪条电源轨上。” |
| 00:15–00:38 | 显示六家原厂手册清单。打开 TI `tlv755p.pdf` 第 4 页，依次框选 5.1 和 5.3；再切微盟 V14 第 4 页，指向五脚分配表。 | “我们核对 TI、Diodes、立锜、万代、威世和南京微盟六家的原厂手册。每个数字都带章节、页码和原句。看 TI 的这一页，上面写绝对最大输入六伏，下面给出的推荐上限是五点五伏。持续工作按下面这一行签核。” |
| 00:38–01:02 | 「交互签核」选「Case 1 · 双 LDO」，并排展开 U3、U7 的推荐输入上限。圈出 U3 顶部黄色环温提示，勾选严格热核验展示 `MANUAL_REVIEW`。 | “候选都是 TLV75533。U3 输入还有零点二五伏裕量，九项电气通过。按两百二十毫安反推，最高环温只有二十五点八五度。严格模式要求补板级环温。U7 输入超过推荐值零点三伏，拒绝替换。” |
| 01:02–01:27 | Case 1 的「ECO 沙箱」先点「运行 Dry-Run 预检」。展示计划后切到正式报告的「BOM 变更与同料拆分对比」，再放大改后原理图 U3 的第 4、5 脚。 | “原来同料两颗，现在 U3 单独换成 C404027，U7 继续用 C2862740，BOM 自动拆成一加一。两家库符号的画法有偏差时，第二级策略按引脚号和原网络补线。这里接回了第五脚的输出，第四脚继续明确标记为空脚。” |
| 01:27–01:49 | 选「MOSFET 模式」与 Case 2。点 Q1 的 VDS、导通损耗，再点 Q2 的 VDS。展开 Q1 的缺证项，历史 ECO 报告加「历史归档」字幕。 | “换成功率管，再看同一个问题。Q1 最低驱动三点三伏，取威世二点五伏保证档，七十五毫欧，损耗一百零八毫瓦。原件手册没标脚号，Q1 待复核。Q2 耐压超限四伏。右侧是早期只换 Q1 的真机记录。” |
| 01:49–02:18 | 播放 Case 3 的真实命令和编辑器同步片段。在改前、改后 PNG 相同位置放大 U1，按报告显示四条重连网络、NC 和候选封装放置角。画面角落保留工况 `4.60–5.20 V / 3.3 V / 200 mA / EN 1.80、0.15 V / Ceff 1.4 µF`。 | “第三块板用此前留出的国产微盟。U1 输入最高五点二伏，推荐裕量正零点三伏。换用 TI 后，软件逐个接回输入、地、使能、输出四条线。两个库封装的基准轴相差九十度，我们保持板上中心，按一脚方向校正目标封装，在原走线接点逐脚复核。” |
| 02:18–02:43 | 展示 Case 3 JSON 中的原生重开快照、原始事务状态和位号旋角，再切到布线指纹与逐文件比对。保留两种验收口径的屏幕文字。 | “关闭副本，再开一个编辑器会话。原理图零错、零警告，PCB 通过，违规和飞线都是零。十五个已接网焊盘全部对上，走线指纹相同。通用事务因 U1 270°→180° 安全回滚。预指定旋角专项复验确认 5 个旧接点均落在同编号新铜焊盘内，客户端重开全 0。” |
| 02:43–03:00 | 运行故障注入测试，展示归档的 `rolled_back` 和五组 SHA-256；最后停在三块板的证据画廊和话题标签。 | “最后在测试桥接层模拟 PCB 同步断连。事务回滚，原工程五个文件逐个校验，哈希全部相同。三套板的改前、改后图和原始审计记录都可以打开复查。” |

## 录制准备

在仓库根目录开两个 PowerShell。A 窗口运行本地工作台；B 窗口执行取证与查询。以下路径是本次录制机器的实际路径。

```powershell
# A 窗口
Set-Location 'D:\JLC-AI-Competition\SpecGuard-EDA'
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\specguard.exe ui --repo-root . --host 127.0.0.1 --port 8765 --open-browser
```

工作台输出 `SpecGuard-EDA  http://127.0.0.1:8765/  (Ctrl+C)`。B 窗口保留下列变量。

```powershell
Set-Location 'D:\JLC-AI-Competition\SpecGuard-EDA'
$env:PYTHONUTF8 = '1'
$py = '.\.venv\Scripts\python.exe'
$sg = '.\.venv\Scripts\specguard.exe'
$eda = 'D:\LCEDA-Pro\lceda-pro.exe'
$ui = 'http://127.0.0.1:8765'
$c1 = 'cases/Case1_Industrial_DualLDO_Board'
$c2 = 'cases/Case2_Dual_MOSFET_LoadSwitch_Board'
$c3 = 'cases/Case3_HeldOut_Domestic_LDO_Board'
$archive = 'reports/showcase'
$case3 = "$archive/case3_heldout_domestic_ldo"
(& $eda doctor | Out-String | ConvertFrom-Json).value | Select-Object connected,bridgeVersion
```

本机输出 `connected = True`，`bridgeVersion = 4.1.126.e878aa07`。

## 按镜头复现

**00:00–00:38 · 工程与手册。** 第一条返回 U3、U7 的拓扑。打开两个原厂 PDF，页码为 PDF 文件页序号。表格里的六家都有本地原始手册。

```powershell
& $sg inspect $c1 --refdes U3 U7
Start-Process "$ui/datasheets/tlv755p.pdf#page=4"
Start-Process "$ui/datasheets/me6211.pdf#page=4"
```

| 原厂 | 本地 PDF | 镜头中可核查的依据 |
| --- | --- | --- |
| Texas Instruments | [TLV755P](../datasheets/tlv755p.pdf) | SBVS320D，第 4 页列有绝对最大值和推荐工作条件 |
| Diodes Incorporated | [AP2112](../datasheets/ap2112.pdf) | 3.3 V 固定输出候选的输入边界和引脚表 |
| Richtek 立锜 | [RT9193](../datasheets/rt9193.pdf) | 五脚封装的第 4 脚为 BP，需核对旁路网络 |
| Alpha & Omega Semiconductor 万代 | [AO3400A](../datasheets/ao3400a.pdf) | Case 2 原件对应 `C20917` |
| Vishay 威世 | [Si2302CDS](../datasheets/si2302cds.pdf) | Case 2 候选 VDS 为 20 V |
| MICRONE 南京微盟 | [ME6211](../datasheets/me6211.pdf) | V14，第 3 页列 3.3 V 型号，第 4 页列 VIN、VSS、CE、NC、VOUT |

**00:38–01:49 · 同板双位号与 MOSFET。** 以下调用与工作台共用签核接口。包括 Case 4 缺证在内，每行会显示位号、三态结论和实测裕量。

```powershell
foreach ($preset in 'case1','case4','case2') {
    $body = @{preset=$preset} | ConvertTo-Json
    $res = Invoke-RestMethod "$ui/api/signoff" -Method Post -ContentType 'application/json' -Body $body
    foreach ($item in $res.results) {
        $limit = $item.checks | Where-Object { $_.check_id -in 'vin_rec_max','vds_max' }
        '{0} {1} {2}' -f $item.refdes,$item.status,$limit.formula
    }
}
Start-Process "$ui/showcase/case1_dual_ldo_eco/eco_audit_report.html"
Start-Process "$ui/showcase/case2_dual_mosfet_eco/eco_audit_report.html"
```

Case 1 默认得到 `U3 PASS`（9 项电气，输入 `+0.25 V`）、`U7 REJECT`（`−0.30 V`）。Case 4 的 U3 为 `MANUAL_REVIEW`。当前 Case 2 的 Q1 为 `MANUAL_REVIEW`（耐压 `+8 V`，缺原件编号脚序），Q2 为 `REJECT`（`−4 V`）。演示命令在 `reports/tmp` 中执行 Case 1 沙箱 ECO，并为 Case 2 输出保留两个原件的预检结果。历史 Case 2 报告中 Q1 的 `native_replace` 及重开数据来自当时的客户端会话。

```powershell
& $sg eco --yes --project $c1 --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR --cand-pdf datasheets/tlv755p.pdf --cand-part TLV75533PDBVR --conditions cases/conditions/case3_dual_u3_u7.json --candidate-lcsc C404027 --sandbox-root reports/tmp/verify_case1 --out-dir reports/tmp/verify_case1
& $sg mosfet-eco --dry-run --project $c2 --orig-pdf datasheets/ao3400a.pdf --orig-part AO3400A --cand-pdf datasheets/si2302cds.pdf --cand-part Si2302CDS-T1-GE3 --conditions cases/conditions/case5_dual_mosfet_q1_q2.json --candidate-lcsc C10488 --sandbox-root reports/tmp/verify_case2 --out-dir reports/tmp/verify_case2
```

**01:49–02:43 · 留出板与真实重开。** 先录命令，再录其实际返回。若需刷新三套工程的全部图像，运行 `images`。原理图取当前页 PDF，PCB 取顶层装配 PDF；PNG 由同一原生矢量图渲染。

```powershell
& $py -B scripts/export_visual_evidence.py case3-eco
$eco = Get-Content -Raw -Encoding UTF8 "$case3/eco_audit_report.json" | ConvertFrom-Json
$eco.diffs.reopen_native_audit | Format-List
$eco.diffs.placement_order | Format-List
$eco.diffs.stock_transaction | Select-Object success,rolled_back,zero_collateral_drift
$eco.diffs.case3_evidence | Select-Object connected_pads,physical_pads,tracks,vias,all_files_byte_identical
& $py -B scripts/export_visual_evidence.py images
```

屏幕实测为 `U1 PASS`、`5.5 - 5.2 = +0.30 V`，重开 `schDrcErrors=0`、`schDrcWarnings=0`、`pcbState=passed`、`pcbTotalCount=0`、`pcbFailedItems=0`、`ratlinesTotal=0`。U1 从 `ME6211C33M5G-N (C82942)` 换成 `TLV75533PDBVR (C404027)`。Case 3 共有 16 个实物焊盘，15 个接网，另一个是 U1.4 NC。两套目录的 PCB 布线 SHA-256 都以 `a2f2266d5ba0` 开头。通用事务因 U1 `270°→180°` 安全回滚。预指定旋角专项复验确认 5 个旧接点均落在同编号新铜焊盘内，客户端重开全 0。[Case 3 ECO 变更单](../reports/showcase/case3_heldout_domestic_ldo/eco_audit_report.html) · [独立三态签核报告](../reports/showcase/case3_heldout_domestic_ldo/case3_signoff_report.html) · [12 张 PNG 的来源与校验](assets/visual_evidence.json)

**02:43–03:00 · 故障拦截。** 运行一个有名称的同步中断测试。再按路径逐项比较归档中的哈希，保留对比结果和比赛话题同框。模拟故障与前三块板的实机操作在画面上分别标注。

```powershell
& $py -B -m pytest -q -p no:cacheprovider tests/test_eprj3_and_eco.py::test_eco_mid_sync_abort_preserves_original_per_file_sha256
$fault = Get-Content -Raw -Encoding UTF8 "$archive/fault_injection_mid_sync_abort.json" | ConvertFrom-Json
$fault | Select-Object success,rolled_back,all_files_byte_identical
$fault.per_file_sha256_before.PSObject.Properties | ForEach-Object {
    [pscustomobject]@{File=$_.Name; Same=($_.Value -eq $fault.per_file_sha256_after.PSObject.Properties[$_.Name].Value)}
}
```

预期 `1 passed`，故障记录为 `False / True / True`，五行 `Same` 均为 `True`。片尾停在工作台「归档与证据」，显示 **#嘉立创EDA AI生态热身赛**。[同步中断原始归档](../reports/showcase/fault_injection_mid_sync_abort.json)

### 备查字幕与评委复核

- 比选范围为 **4 家厂商 5 款 LDO 候选、2 家厂商 2 款 MOSFET 候选**。U7 换 `AP2112K-3.3TRG1` 的推荐输入裕量为 `+0.20 V`。缺少 `candidate.cout_min_uf`、`candidate.tj_min`、`candidate.tj_max`，结论为 `MANUAL_REVIEW`，保留 U7 原件待补证。
- 当前 v1.0.0 在 Q1 的 `3.3 V / 1.2 A` 工况下匹配 `2.5 V` 保证档。Vishay `Si2302CDS` 为 `75 mΩ / 0.108 W / +0.602 W`，Diodes `DMG2302U` 为 `120 mΩ / 0.1728 W / +0.6272 W`。两者均缺原件 AO3400A 的编号脚序，Q1 为 `MANUAL_REVIEW`。历史 `bbaa115` 同引擎模型日志按 Vishay `57 mΩ @ VGS=4.5 V` 计 `0.0821 W / +0.6279 W`。
- 10 款记录于 `bbaa115`，智谱 `glm-5.4` 记录于 `46e0304`。两提交的 `src/`、`skills/`、`datasheets/`、`cases/` 零差异。11 款模型横评 66 条。消融限于其中 3 款配对模型，闭卷组与工具组各 18 条，可审计签核分别为 0/18 和 18/18。闭卷组 Q1 功耗裕量最高估值（1.15 W）约为最低估值（0.59 W）的 1.95 倍。
- 工作台展示 7/7 核验项（含 4 项重开硬断言）。运行 `python scripts/verify_submission.py`。离线验收解析三套工程和九份原厂 PDF，核对三板已归档的客户端重开结果、Case 3 双态、故障注入前后哈希及 12 张原生图的预期文件名、PNG 头宽度（4800px）和 SHA-256，并从原始日志复算横评与配对消融摘要，检查赛事标签、Skill 与 Git 提交数。
