# Residential Unit Extraction System 开发交接

## 接手基线

- 仓库为 [lllIKIlll/Residential-Unit-Extraction-System](https://github.com/lllIKIlll/Residential-Unit-Extraction-System)。编写交接时，`main` 的代码基线为 `3646b51ad92c21b2c9fbb017a130116f578ac6f6`，上次代码变更通过 229 项自动测试。
- 项目面向有原生文本层的建筑 PDF。批量提取住宅号与房型，保留每项结果的图纸、页码、原文及依据，通过 Excel 完成人工复核。
- 开工先读 `AGENTS.md`、`SPECIFICATION.md`、`DEVELOPMENT_PLAN.md` 和 `PROGRESS.md`。`README.md` 有命令与操作说明，`CHANGELOG.md` 有历史变更。规格描述目标能力，真实案例验证与验收状态以实际记录为准。

## 本地跑通

在仓库根目录运行。以下为 Windows PowerShell，Linux 把 Python 路径替换为 `.venv/bin/python`，创建环境用 `python3 -m venv .venv`。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe main.py match --input "D:\图纸\样本.pdf" --project "样本" --output ".\output\sample" --db ".\database\sample.sqlite3" --logs ".\logs\sample"
```

`--input` 也接受图纸目录。同项目多张图纸一起处理时使用同一输入目录。排查时用新的数据库和输出目录，方便区分不同版本的结果。单查楼层和文本层用 `inspect`。Windows 桌面入口是 `start_gui.bat` 和 `gui.py`。需要走批处理恢复或 Excel 回写时，按 README 中对应流程操作。

## 从输入到输出

| 环节 | 代码入口 | 接手时关注 |
|---|---|---|
| 批次和存储 | `main.py`、`src/pipeline.py`、`src/database_manager.py`、`src/schema.sql` | 文件哈希、页级错误隔离、原始文字和候选证据 |
| 原生解析和楼层 | `src/text_extractor.py`、`src/pdf_validator.py`、`src/floor_detector.py` | 可见文字、旋转坐标换算、有效图片覆盖率、图签优先级、楼层范围 |
| 候选与噪声 | `src/candidate_detector.py`、`src/noise_filter.py`、`src/dimension_analyzer.py` | 面积与尺寸干扰、图例和门窗编号、前导零及房型前缀 |
| 配对与置信度 | `src/native_room_tags.py`、`src/apartment_legend.py`、`src/spatial.py`、`src/unit_matcher.py`、`src/confidence.py` | 原生标签排版、楼层前缀、图例填色、空间归属及相互冲突的证据 |
| 导出与复核 | `src/pair_export.py`、`src/simple_excel.py`、`src/excel_exporter.py`、`src/review.py` | 修订图去重、典型层规则、详细证据和人工决定 |

常用配置在 `config/`。新增识别格式时，优先复用现有规则和证据字段。

- `excel/Match_<批次ID>.xlsx` 的 **Pair_Review** 是配对详表。**Page_Report / Floor_Index** 用来查楼层和页面状态，候选及排除工作表用来追查漏项。
- `excel/Match_<批次ID>_简易版.xlsx` 包含住宅号、房型编号、备注和楼层。合理疑点进入人工复核。能识别房号但缺少房型证据时，可保留房号并留空。
- `reports/Inspection_<批次ID>.json` 记录逐页状态、原始与有效图片覆盖率、楼层来源和范围。数据库及候选 JSONL 可用于追踪来源。CLI 显示 `COMPLETED` 只说明流程跑完，配对是否成功要看实际表格。

## 已验证样本

以下是各次实际复测的结果，属于回归参照。样本 PDF 来自用户附件，接手环境需要获得原文件。

| 图纸 | 结果与边界 |
|---|---|
| Adelaide City Gardens | 32 页，31 页识别为混合图纸。简易表 563 条待核配对。第 12 页的 `528` 与第 8 层图签冲突，留详表复核。 |
| Y-Suites Waymouth Street | 38 页，618 条去重后的待核配对。可将同一行的 `03` 和 `02` 拼成 `0302`，并复核旁边对齐的房型。 |
| Moore St A03.13 Level 03 | 46 条。可合并 `TWIN SHARE ENSUITE`、`DELUXE STUDIO (ADAPTABLE)` 等分行标签。 |
| A02.12 Level 12–13 / A02.26 Level 26 | 分别 14 条和 16 条。前者识别两层覆盖，输出原图实印的 `12xx`。后者排除公共休息区 `2615`。 |
| DA-110 Levels 01–02 | 65 个唯一住宅号，64 条待核配对。`131` 缺可靠房型证据，房型留空。 |
| AJC A2012 Level 02 | 58 条。识别 `PLAN -LEVEL 02`，按同块对齐的面积、房型和带楼栋前缀的房号配对，例如 `A2.05 → 2 BED APT`。 |

## 新案例排查顺序

1. 核对原 PDF、用户提供的旧详表和本次代码版本。用新批次复现，记录修改前的页数、楼层来源、配对状态和简易表行数。
2. 找到出错页的原生文本对象和坐标。区分图签未识别、房号或房型未成候选、噪声筛查排除、配对未解决，以及导出时的去重或范围规则。
3. 用明确的图签、原生标签组合、图例或空间证据缩小修复范围。给实际失败形式加合成回归，保留容易混淆的门窗、公共区或错误楼层反例。
4. 跑自动测试和用户本次指定的真实样本。逐项核对房号和房型、前导零、重复项、未决记录及 Excel 列。把结果记入进度文档。历史真实样本按用户要求再跑，常规修复只复测本次指定的图纸。

## 继续开发时的约束

- PDF 本地只读处理。保留原文、哈希、页码、坐标和证据。扫描页无原生文字时记为不可提取，疑点交人工复核。
- 楼层覆盖范围、实际房号和人工确认是独立的。图签覆盖 12–13 层时，连续数字型 `12xx` 标签仍按实印编号输出。范围展开遵循现有、有明确证据的规则，并标记派生结果供复核。
- 房号楼层前缀有冲突、同号房型冲突或缺少房型证据时保留原始信息，不猜补。现有样本结果为待核配对，正式准确率与召回率仍需独立人工标注验收。
- 保留用户确认记录。Git 仅提交源码、配置、测试和文档。用户 PDF、数据库、日志和导出表留在本地或授权工作区。
