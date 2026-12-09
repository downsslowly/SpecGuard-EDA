# SpecGuard-EDA 竞赛演示分镜与口播稿

**片长 03:00 · #嘉立创EDA AI生态热身赛**

片头用 Case 1 的真实原理图，定格在 U3、U7。画中保留位号、候选料号和单位。录制终端时字号设为 22–26，网页缩放到 125%。长耗时的编辑器打开、同步与重开可以剪接，画面分别标出「现场运行」和「本次运行的重开报告」。

## 180 秒分镜

| 时间 | 录屏操作与屏幕停留位置 | 口播 |
| --- | --- | --- |
| 00:00–00:15 | 从 `case1_sch_before.png` 切到工作台「工程拓扑」。选 Case 1，输入 `U3,U7`，点「定位」。在 BOM 分组里框出同一个 `C2862740` 下的两个位号，左上角显示比赛话题。 | “同一块板，两颗一模一样的稳压器，缺货时能一起换吗？左边 U3，右边 U7。物料表把它们合成一行，真正决定能不能换的，是各自接在哪条电源轨上。” |
| 00:15–00:38 | 显示六家原厂手册清单。打开 TI `tlv755p.pdf` 第 4 页，依次框选 5.1 和 5.3；再切微盟 V14 第 4 页，指向五脚分配表。 | “我们核对 TI、Diodes、立锜、万代、威世和南京微盟六家的原厂手册。每个数字都带章节、页码和原句。看 TI 的这一页，上面写绝对最大输入六伏，下面给出的推荐上限是五点五伏。持续工作按下面这一行签核。” |
| 00:38–01:02 | 「交互签核」选「Case 1 · 双 LDO」，并排展开 U3、U7 的推荐输入上限。切到「Case 4 · 缺证复核」展示 `MANUAL_REVIEW`，随后切回 Case 1。 | “候选都是 TLV75533。U3 最高五点二五伏，还剩零点二五伏，放行。U7 最高五点八伏，虽然低于六伏，推荐裕量已经是负零点三伏，拦截。缺少使能阈值或有效电容时，界面列出缺证项，请工程师补证。” |
| 01:02–01:27 | Case 1 的「ECO 沙箱」先点「运行 Dry-Run 预检」。展示计划后切到正式报告的「BOM 变更与同料拆分对比」，再放大改后原理图 U3 的第 4、5 脚。 | “原来同料两颗，现在 U3 单独换成 C404027，U7 继续用 C2862740，BOM 自动拆成一加一。两家库符号的画法有偏差时，第二级策略按引脚号和原网络补线。这里接回了第五脚的输出，第四脚继续明确标记为空脚。” |
| 01:27–01:49 | 选「MOSFET 模式」与 Case 2。点 Q1 的 VDS、导通损耗，再点 Q2 的 VDS。切 Case 2 的 ECO 报告，圈出 `C10488` 和 `C20917`。 | “换成功率管，再看同一个问题。威世候选耐压二十伏，Q1 的十二伏轨剩八伏，Q2 的二十四伏轨超四伏。Q1 的损耗按电流平方乘导通电阻算，约八十二毫瓦。工程副本只换 Q1，Q2 保留万代原件。” |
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

预期 Case 1 为 `U3 PASS +0.25 V`、`U7 REJECT -0.30 V`；Case 4 为 `U3 MANUAL_REVIEW`；Case 2 为 `Q1 PASS +8.00 V`、`Q2 REJECT -4.00 V`。Case 1 档案记录 `geometry_aware_pin_reconnect`，Case 2 档案记录 `native_replace`。Case 1、2 画面均取自各自正式工程。需要现场重做这两笔事务时，依次执行下面两条，工作副本将写入 `reports/tmp`。

```powershell
& $sg eco --yes --project $c1 --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR --cand-pdf datasheets/tlv755p.pdf --cand-part TLV75533PDBVR --conditions cases/conditions/case3_dual_u3_u7.json --candidate-lcsc C404027 --sandbox-root reports/tmp/verify_case1 --out-dir reports/tmp/verify_case1
& $sg mosfet-eco --yes --project $c2 --orig-pdf datasheets/ao3400a.pdf --orig-part AO3400A --cand-pdf datasheets/si2302cds.pdf --cand-part Si2302CDS-T1-GE3 --conditions cases/conditions/case5_dual_mosfet_q1_q2.json --candidate-lcsc C10488 --sandbox-root reports/tmp/verify_case2 --out-dir reports/tmp/verify_case2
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
- Q1 按 Vishay 手册 `57 mΩ @ VGS=4.5 V` 档计算，功耗 / 裕量为 `0.0821 W / +0.6279 W`。按 `2.5 V` 档 `75 mΩ` 估算，功耗为 `0.108 W`，相对 `0.71 W` 仍有 `+0.602 W` 裕量。
- 10 款记录于 `bbaa115`，智谱 `glm-5.4` 记录于 `46e0304`。两提交的 `src/`、`skills/`、`datasheets/`、`cases/` 零差异。11 款模型横评 66 条。消融限于其中 3 款配对模型，闭卷组与工具组各 18 条，可审计签核分别为 0/18 和 18/18。闭卷组 Q1 功耗裕量最高估值（1.15 W）约为最低估值（0.59 W）的 1.95 倍。
- 工作台展示 7/7 核验项（含 4 项重开硬断言）。运行 `python scripts/verify_submission.py`。离线验收解析三套工程和九份原厂 PDF，核对三板已归档的客户端重开结果、Case 3 双态、故障注入前后哈希及 12 张原生图的预期文件名、PNG 头宽度（4800px）和 SHA-256，并从原始日志复算横评与配对消融摘要，检查赛事标签、Skill 与 Git 提交数。
