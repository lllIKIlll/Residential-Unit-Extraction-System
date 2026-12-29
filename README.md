# Residential Unit Extraction System

V1.0 开发版 · Phase 0–8。程序在本机处理原生 PDF，导出标注、几何边界、配对候选和来源证据。登记与 TEMP 生成以人工确认的空间和标注为依据。复核决定可通过 Excel 或 JSON 导入。

## Windows 桌面界面

安装下方依赖后，双击 `start_gui.bat`，也可以在项目目录运行 `python gui.py`。启动器优先使用项目的 `.venv`。桌面界面使用 Python 自带的 Tkinter，安装 Python 时保留 Tcl/Tk 组件。

1. 在「提取住宅」中选择单份 PDF 或整个文件夹，填写项目名称和输出目录，再点「运行提取」。
2. 处理时可查看批次 ID、已处理的文件和页数。完成后，在结果列表双击「住宅配对简易表」或「详细分析表」即可打开。
3. 在「批次与复核」中，可使用当前批次继续运行、重新导出或生成复核表。在 Excel 填写复核决定后，点「导入复核表」回写。也可以选择保存旧批次的数据库，填入其批次 ID 后重新导出。继续中断的批次使用该批次原有的输出目录。

## 自定义识别样式

在「提取住宅」的「识别样式」一栏点击「新建或编辑」，选择「住宅号和房型编号」「仅有住宅号」或「仅有房型编号」，填写启用的示例，多个示例用逗号分隔。保存为 JSON 文件后，该文件会用于当前提取。以后可以点「选择」重新加载，或点「停用」使用默认规则。

样式会保存图纸标注范围。选择「仅有住宅号」或「仅有房型编号」后，只复核和导出所选类别，另一类文字仍可作为排查上下文，简易表中未提供的字段留空。单类模式不生成房号与房型配对。旧样式会根据示例是否为空确定模式。

住宅号示例 `101` 匹配三位数字，包括 `102`、`001`。分段示例 `L1-A.01` 可匹配 `L12-B.09`，保留固定开头、分隔结构及 `01` 所代表的两位长度，允许楼层数字和独立段的字母变化。匹配时忽略分隔符旁的空格及常见横线差异，输出保留原文。房型按完整词组或编号匹配，忽略大小写和空白差异。

```json
{
  "mode": "both",
  "unit_numbers": ["101", "L1-A.01"],
  "unit_types": ["TWIN DORM", "COURTYARD SUITE"]
}
```

单类 JSON 使用 `unit_number_only` 或 `unit_type_only`，另一类示例写为 `[]`。命令行可用 `--recognition-style "公司样式.json"`。例如 `python main.py match --input "图纸.pdf" --project "项目甲" --recognition-style "公司样式.json"`。运行后在 Excel 的 `Candidate_Review` 查看样式命中证据，在 `Pair_Review` 核对配对。数字形状或词组命中只提供候选证据，尺寸、图例、墙线和冲突仍参与判断。

内置房型词汇包含 `TWIN DORM`、`QUEEN STUDIO`、`TWIN STUDIO`、`QUEEN DORM`。同一文字块内明确对齐的相邻行可以组合成这些词组。候选筛查无最大字符数限制，`UNIT TYPE A1 / B1` 保留完整编号。孤立的单字母仍排除，带显式语义的 `TYPE A` 仍可复核。

对于 `RM 12 (S)` 一类房号，若显式房型紧贴在下方且对齐，即使 PDF 将两者分到不同文字块，也可给出人工复核建议。原房号后缀保留。

配对详表的 `Pair_Review` 含「检测楼层」，无法确定单层时留空。简易表的「楼层」也显示已有的人工确认楼层或典型层展开的目标楼层，派生记录仍标记为待核。检测到不同楼层的同号配对会分行保留。

## Windows 快速开始

安装 64 位 Python 3.11 或 3.12，解压后在含 main.py 的目录打开 PowerShell。以下以 Python 3.12 为例，如使用 3.11 请把第一行的 -3.12 改成 -3.11。直接调用虚拟环境解释器，无需更改 PowerShell 执行策略。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -q
```

将开发商的原始 PDF 放入 **input_pdfs/** 或其子目录。支持中文路径、空格和大小写不同的 PDF 扩展名。建议先抽取少量有代表性的正常页、异常页和多楼层文件，人工核对文字、标题和页码后再处理整批。完整批处理使用 `run`，并传入 `--project`。每个命令独立执行。

```powershell
.\.venv\Scripts\python.exe main.py run --input .\input_pdfs --project "项目甲" --output .\output --debug
.\.venv\Scripts\python.exe main.py extract --input .\input_pdfs --output .\output --debug
```

| 命令 | 输出位置相对于 --output |
|---|---|
| `run` | `Batch_<批次ID>/Run_Report.json`，索引指向 Excel、候选、几何和复核工作簿 |
| `analyze` | `excel/Analysis_<批次ID>.xlsx`、`reports/Inspection_<批次ID>.json`、`json/Candidates_<批次ID>.jsonl` |
| `match` | `excel/Match_<批次ID>.xlsx` 以及相关分析和几何数据 |
| `review-export` | `<复核包ID>/Residential_Extraction_<状态>.xlsx`，使用带项目标识的已完成 match 或 run 批次 |

`--output "."` 指 PowerShell 当前目录。用 `--output ".\output"` 可将结果放入 `output` 子目录。请将各条示例作为一行执行。阶段分析可按需选择 `inspect`、`extract`、`candidates` 或 `analyze`。

### 一个项目有多份图纸时

建议为每个项目建一个文件夹，把该项目所有分层 PDF 和图册放在一起。一次命令处理一个项目，可选 --project 为整个批次指定项目标识。例如：

```powershell
.\.venv\Scripts\python.exe main.py analyze --input ".\input_pdfs\项目甲" --project "项目甲" --output ".\output\项目甲"
.\.venv\Scripts\python.exe main.py analyze --input ".\input_pdfs\项目乙" --project "项目乙" --output ".\output\项目乙"
```

项目标识在 SQLite 的 batch_projects 中按批次关联，在 Excel、JSON 与字符调试记录中显示。旧库可继续使用，旧批次不补填项目。楼层仍按页确定，楼栋单独判断。程序不会根据图号前缀、父目录或其他文件推测项目、补楼层或分配楼栋。同一项目可包含多份同层图，批内只合并 SHA-256 完全相同的文件，简易版按可比较的同图号修订合并重复住宅号。相同项目标识的多次复跑保留不同批次，导出仅包含当前批次。

本地 PDF 无 32 MiB 文件大小限制，无需把单份大 PDF 拆页。聊天附件传入运行环境的限制不影响本地程序。读取期间请勿编辑原件。程序流式计算哈希，由 PyMuPDF 从路径打开并按页提取，完成后再次流式核对哈希。文件发生变动时回滚该文件的页面和文字记录并报错。

单文件复跑时将 --input 改为实际文件路径，例如 `--input "D:\图纸\项目 A\第九层.pdf"`。可指定 `--db`、`--logs` 和 `--config`。默认目录相对于项目根，显式相对路径相对于命令所在目录。运行 `python main.py --help` 查看参数。Excel 回写使用 `review-import`，输出状态由复核进度决定。

云环境或 Linux 在根目录执行以下命令。已安装依赖时可从测试开始。

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest -q
.venv/bin/python main.py run --input ./input_pdfs --project example --output ./output --debug
```

## 如何检查结果

每次运行创建独立的批次 ID。所有命令都写 SQLite、检查报告和日志。批内按 SHA-256 合并字节完全相同的文件，保留重复路径。不同版本即使同名也独立保存。跨批保留快照，统计时应限定 batch_id，避免重复计算。输入 PDF 只读。报表和数据库可能含敏感内容，请本地妥善保管。

|位置|用途|
|---|---|
|output/excel/Inspection_批次ID.xlsx|inspect 的 File_Report 和 Page_Report，按文件查看重复路径和错误，按页核对标题、楼栋、楼层冲突、指标和坐标系|
|output/excel/Raw_Text_批次ID.xlsx|extract 的上述两表加 Raw_Text，每行一个原生 span。表格对外部文字使用字符串格式，长文本截短有提示，控制字符转义。超过 Excel 行数上限自动续表|
|output/reports/Inspection_批次ID.json|每批文件和页面检查报告，含可用性证据、文件名和标题信息。楼层复核原因与文本层状态独立|
|database/inspection.sqlite3|processing_batches、batch_projects、pdf_files、file_aliases、pdf_pages、pdf_text_objects、processing_logs。保存原文、规范化副本、字符、字体、页内分组、方向、矩阵、配置快照和日志|
|logs/批次ID.jsonl|逐页和逐文件事件，UTF-8，每行一个 JSON 对象|
|output/debug/Characters_批次ID.jsonl|仅指定 --debug 时输出。按文字对象查看文件哈希、页码、字符来源、原点、边界和方向|

先在 File_Report 检查失败与重复文件，再在 Page_Report 筛查红色、黄色状态和楼层复核原因。用页面 ID 在 Raw_Text 中定位文字，必要时以文字 ID 查询 pdf_text_objects.character_sources。不要在 Excel 内修正后当成数据库结果。

- PDF 页码从 1 开始，块、行、span、字符序号从 0 开始。字符来源唯一键为页面 ID 和字符 id（块、行、span、字符的组合）。原文来自 PyMuPDF rawdict，规范化采用 NFKC 和空白折叠，不拼接跨行标注。
- 页面宽高、文字和字符坐标为未旋转的 MuPDF 页坐标，单位 pt，左上为原点，向右、向下为正。方向为行基线向量。显示位置用 `fitz.Point(x, y) * fitz.Matrix(*rotation_matrix)` 求得。另存阅读器提供的 PDF 到页面变换矩阵。原始文件与页面旋转属性不会改动。
- 楼层只从可见标题或有明确语义的文件名初判。例有 LEVEL 09 FLOOR PLAN、9/F、NINTH FLOOR PLAN、GROUND FLOOR PLAN、BASEMENT 1、9楼平面图。普通数字去前导零，地面层记 G，地下 1 层记 B1。文件名冲突保留标题、两方证据与复核原因。原图楼层元数据不展开。符合明确编号模式的典型层可在简易表产生待核展开行。无法判断时留空。同一原生块的 PLAN 标题下一行若仅注明 BASEMENT，则记录为待复核，不推断 B1。多字母楼栋词保留为待核对信息。尚不支持图纸区域划分、通用跨行标题组合或全部语言格式。

## 文本层状态与配置

|状态|含义|
|---|---|
|VECTOR_TEXT_USABLE|可见正文和矢量路径达到初筛条件，仍需人工核对实际标注完整性|
|TEXT_LAYER_UNAVAILABLE|无可见原生文字或只检出标题、图签。无法区分扫描、转轮廓等成因时不推断|
|TEXT_LAYER_CORRUPTED|异常编码或替换字符比例达到阈值，文本层不可用|
|NEEDS_REVIEW|正文稀少、只有数字、图片占比高、不可见文字、字体异常、路径过密或过少、文件经修复等情况|
|PARTIALLY_USABLE|文件有可用页且有其他状态的页，逐页查看报告|
|PROCESSING_ERROR|文件或页面处理异常，见错误信息及日志|

在 config/settings.json 调整初筛参数。min_body_lines 和 min_vector_paths 为最低正文行数和路径数，max_image_coverage 用于标记高图片覆盖及提示复核，max_bad_char_fraction 为整体或正文的异常字符比例上限，max_paths_per_body_line 检查路径过密。header_terms、typical_terms 供图签和典型层检查。title_confidence、filename_confidence 仅为初始证据分，未经校准，不能解释为概率。所有文字对象均保存，标题筛查只用于评估可用性。

## 故障排查与验证边界

- 退出码 0 表示流程执行完成，可能仍有不可用或待复核页。1 表示存在处理异常，其他文件照常处理并生成报告。2 表示输入为空、配置错误或数据库、导出等批次错误。PowerShell 用 `$LASTEXITCODE` 查看。
- 找不到依赖时确认使用 .venv 内的解释器，重新运行安装命令。请勿单独安装名为 fitz 的包。若路径不可写，选择有写权限的输出、日志与数据库位置。若 SQLite 锁定，先关闭占用连接再重试。
- 不支持输入密码。遇到加密、损坏、文字转轮廓或无可用文字的页面，应请求提供可读取且带原生文字的矢量原稿。不要凭空补全。
- 只检查原生对象，不渲染判断可见性。有效 Unicode 错映射、遮挡、特殊图签、部分轮廓化或极复杂裁剪仍可能误判。文字按页处理，Excel 流式写入。矢量路径极多的单页或大图像仍可能占用较多内存。大型图纸需留足内存、数据库及临时文件空间。
- 自动化测试为合成样本。另已在 Linux 上验证 4 份真实 PDF（25 页）及一份由它们组成的 32.96 MiB 测试副本。Windows 实机、更大规模的复杂文件与最终验收指标尚未验证。详见 PROGRESS.md 和 SPECIFICATION.md。

## Phase 3 干扰与尺寸分析

```powershell
.\.venv\Scripts\python.exe main.py analyze --input ".\input_pdfs\项目甲" --project "项目甲" --output ".\output\项目甲" --debug
```

打开 output/excel/Analysis_批次ID.xlsx。按以下顺序复核。

1. File_Report 和 Page_Report 检查错误、楼层范围、页码与文本层。页面质量和候选状态独立。
2. Candidate_Review 分别显示住宅号与房型的证据分、参与评分的因素和限制原因。“候选最高等级”取该行适用角色中的最高等级，复核状态独立保存。默认 MEDIUM 从 65 分开始，HIGH 从 85 分开始。先按复核分组筛选显式前缀、前缀邻接和描述邻接，再检查语义冲突、尺寸链和其他待核。带数字和无数字标注都可能有意义。BED、面积和相邻 TYPE 只说明上下文。
3. Exclusion_Log 记录按明确语义、图例字段或尺寸链排除的文字。排除是规则判断，可能有误，仍需抽查。同文其他位置独立判定。Context 保存其余上下文，Raw_Text 保留所有原始对象。
4. Dimension_Risk 展示风险或附近有候选线段的标注，包含角度、端点、共线、平行、粗线距离、字距样式和可用时的反算结果。这张表与待核和排除表有重叠。Scale_Check 说明每页比例、单位、冲突及未启用原因。
5. 用同批次候选 ID 回查 output/json/Candidates_批次ID.jsonl。用来源文字 ID 在 Raw_Text 查看未旋转页坐标和字体。--debug 额外导出字符级 JSONL。SQLite 的 processing_batches.settings 保存参数快照，pdf_pages.scale_source 保存校准证据。批次 ID、项目分组和页码应同时保留，不要跨数据库直接合并候选 ID。

**尺寸保护条件**：只读取原生矢量直线和矩形边。数字邻近粗线、未确认页面、显式住宅语义、邻接标注或多个几何解释均会限制排除。几何自动排除需要双端延长线与斜标、相接的尺寸链、单一比例、明确的页内单位和至少两段独立校准。反算使用线长 pt × 25.4 / 72 × 比例分母 / 每单位毫米数。比例一致性是必要条件之一。多比例、坡度比值混入、缺失单位或强几何段反算冲突时禁用此类排除。单独附明确长度单位的完整文字可以按语义排除。样式相似、斜线、近圆曲线和门窗字母前缀仅给出风险提示。

**配置**：--rules 指向完整识别规则 JSON，默认 config/recognition_rules.json。unit_prefixes / type_prefixes 扩充显式前缀。join_* / baseline_em 控制拆分标注。legend_* 控制图例邻域和多字段对齐，line_* / endpoint_em / tick_* / extension_min_em 控制尺寸线几何。wall_min_* 仅用于粗长线风险提示。scale_error_fraction 默认 0.04，calibration_min_matches 默认 2。规则针对标注文字和矢量证据，无法判定完整墙体、跨墙关系或真实住宅数量。请用有人工标注的样本验证参数变更。

## Phase 2 候选识别

```powershell
.\.venv\Scripts\python.exe main.py candidates --input ".\input_pdfs\项目甲" --project "项目甲" --debug
```

candidates 包含原始提取。新增 Candidate_Review（低置信待核）和 Context（上下文）表、output/json/Candidates_批次ID.jsonl，以及 SQLite 的 text_candidates、candidate_sources。待核值是规范化假设。原始片段用竖线分隔，完整字符 ID、来源文字 ID、起止下标（含起点、不含终点）和每段原文见 JSONL。切分和重组不会改写原始文字。一个标注可以有多种可能类别。邻接证据中的 ID 指同页原生文字，不能当作配对。未校准数值置信度留空。

--rules 默认读取 config/recognition_rules.json。距离按字号倍数 em、页面点 pt 和角度 deg 配置。方向、基线、间距和唯一邻接共同约束多对象前缀重组。仅对初筛可用和待复核页的可见原生文字生成假设，后者保留页面风险。损坏、不可用及错误页可查原始报告。当前表格不能导入人工修改。

## Phase 4–5 空间、配对与编号

在安装新版 requirements.txt 后运行以下命令。geometry 生成空间候选和文字归属。analyze 和 match 同时生成 Pair_Review，包含空间归属、墙线阻隔、同块或语义邻接，以及竞争关系。

```powershell
.\.venv\Scripts\python.exe main.py match --input ".\input_pdfs\项目甲" --project "项目甲" --db ".\database\inspection.sqlite3" --output ".\output\项目甲"
```

在 Match_批次ID.xlsx 查看 Geometry_Pages、Space_Candidates、Spatial_Labels、Pair_Review。Geometry_批次ID.jsonl 保存矢量墙候选端点、路径序号、开口线、区域和关系。坐标为未旋转页面点。每页的区域 ID 由规范化多边形决定。核对编号时同时保留批次 ID、页面 ID 及候选 ID。

墙候选依据线宽、线长、尺寸链证据和配置网格去重，再构建平面拓扑。曲线交叉框提供疑似门扇证据。带曲线的缺口可以产生半闭合候选。无曲线的开口保持待定。区域含完整文字框时记录归属。疑似墙线穿越或明确分区不同的配对标为 BLOCKED。同一闭合空间和语义支持下可保留 PROVISIONAL，竞争组合留待复核。命令支持大图纸，但上限保护和线宽规则可能遗漏墙线。封闭单元可能为房间、走廊、墙体本身或非住宅区域。玻璃窗、虚线及 CAD 图层语义仍需人工核对。相同楼层的不同图纸会提示潜在重复。

### 确认实际住宅

从同一个 match 批次挑选 PDF 页面、区域及标注，核对真实空间边界、用途、楼栋、楼层及其他图纸的重叠。一个住宅可由多个区域共同组成。JSON 示例中的 ID 为占位值，请替换为报告实值。space_key 是同一项目、楼栋和楼层内持续使用的人工空间键。新住宅 revision 为 0，后续提交使用登记表上的当前版本。

```json
{
  "decision_id": "review-2026-01",
  "reviewer": "复核人员姓名",
  "decisions": [
    {
      "action": "confirm",
      "space_key": "east-flat",
      "revision": 0,
      "building": "A",
      "floor": "9",
      "page_id": 7,
      "regions": ["报告中的区域 UUID"],
      "occupancy_verified": true,
      "overlap_checked": true,
      "type_candidate": 101,
      "number_absent": true,
      "dismissed_number_candidates": {},
      "note": "检查原图、入口和重复图后确认布局及标注"
    }
  ]
}
```

```powershell
.\.venv\Scripts\python.exe main.py resolve --batch "match 批次 ID" --decisions ".\decisions.json" --db ".\database\inspection.sqlite3" --output ".\output\项目甲"
```

若存在真实号，用 number_candidate 指向原文候选并省略 number_absent。只有真实号时，填写 type_absent 为 true 并省略 type_candidate。相同区域存在合理号候选时，需明确给出各候选 ID 到排除原因的映射。其他归属待定的空间可留待下次确认。来源批次须执行成功且带项目标识。典型层图要使用有具体楼层证据的原始图纸。

Dwellings_*.xlsx 包含登记表、按房型确认统计和历史。默认普通楼层格式为 TEMP + 楼层 + 两位流水。同楼栋同层跨房型共用流水，已发编号保留历史。特殊楼层在 config/spatial_rules.json 的 special_floor_codes 指定，超过两位的楼层在 sequence_width_by_floor 配置。跨楼栋出现同名编号时会阻止提交，可显式启用 namespace_building 并复核展示格式。重跑同一决定会复用记录。发现真实号后，以同一空间键提交新版本保留历史。拆分或合并时在一份文档内先 retire 旧空间再 confirm 新空间，旧版本和旧 TEMP 均可查阅。跨图纸版本的空间同一性取决于复核人员归并，同页重叠和同楼栋同楼层重复住宅号由程序校验。

## Phase 6 Excel 复核

使用带项目标识的成功 match 批次和生成该批次的同一 SQLite 文件。批次 ID 可从 Match_*.xlsx 文件名获取。

```powershell
.\.venv\Scripts\python.exe main.py review-export --batch "match 批次 ID" --db ".\database\inspection.sqlite3" --output ".\output\review"
.\.venv\Scripts\python.exe main.py review-import --review-file ".\已填复核.xlsx" --db ".\database\inspection.sqlite3" --output ".\output\review"
```

Evidence_Scores 给出住宅号、房型、配对、楼层和空间计数五项分数与等级，附加减分和限制。可用 --confidence-rules 指定规则文件，默认 config/confidence_rules.json，HIGH ≥ 85，MEDIUM ≥ 65。分数是规则证据分。多项证据可以帮助排序。硬限制把相关得分限制在 LOW 档。当前阈值未经独立标注校准。等级与人工决定独立。

- 打开工作簿时先显示 `Manual_Review`。对照文件名、PDF 页码和原文，在最左列选择「确认住宅号」「确认房型」「排除」或「待核」。暂不处理可留空。工作簿保存后，从桌面「批次与复核」导入，右上角「?」可查看操作步骤。
- Page_Review 填写 CONFIRM 或 MODIFY，注明楼栋、楼层和已确认的住宅数量。数量须与该批次的住宅登记一致。非目标页使用 EXCLUDE，无法核实的页面使用 UNSURE。楼栋或楼层与机器标题冲突时用 MODIFY。
- Dwelling_Decisions 使用 CONFIRM、RETIRE 或 UNSURE。版本、区域 ID 和候选 ID 的含义与 Phase 5 相同。多个区域 ID 用英文逗号隔开。用途、重叠检查及缺失字段使用 YES/NO。保留号候选 ID 可追到 PDF。若填写无原文链接的人工住宅号，状态为 MANUAL_UNVERIFIED。合并和拆分应先写 RETIRE 行再写 CONFIRM 行。
- 行序可调整，保留复核包 ID、机器行 ID 和表头。新版工作簿无需填写复核人员或理由。旧版工作簿仍可导入。任一行无效时整次回滚。相同文件可重试。继续复核使用每次导入后导出的新工作簿。项目有更新时旧包会被拒绝。
- INITIAL 为初始工作簿。PARTIALLY_REVIEWED 表示还有未决候选、空间或页面。候选和页面完成复核、计数吻合并且无未决空间时生成 FINAL。机读值、人工结果、来源及历史在 SQLite 和记载表中分别保留。未确认数量显示为未确定。

## Phase 7 单命令批处理与恢复

每个项目分别运行。run 依次执行文本检查、干扰分析、空间与配对、评分和初始复核表生成。

```powershell
.\.venv\Scripts\python.exe main.py run --project "项目甲" --input ".\input_pdfs\项目甲" --db ".\database\inspection.sqlite3" --output ".\output\项目甲" --debug
.\.venv\Scripts\python.exe main.py resume --batch "终端显示的批次ID" --db ".\database\inspection.sqlite3"
.\.venv\Scripts\python.exe main.py batch-export --batch "同一批次ID" --db ".\database\inspection.sqlite3" --output ".\output\项目甲"
```

Run_Report.json 是发布目录的索引，可找到 JSON、几何、候选和 Excel。输入路径、内容哈希及配置保存在 SQLite。进程中断时，使用 resume 继续尚未提交的文件。相同字节的 PDF 只处理一次，其他路径作为副本记录。恢复前会检查快照所列文件。输入已修改时，新建批次或还原原件。单文件解析失败仍会生成报告，已失败文件需要在修复文件后新建批次。若只是导出失败，可以使用 resume 或 batch-export，已入库的解析结果可复用。异常进程可能留下 .staging-* 临时目录，可供排查。退出码 0 为处理完成，1 为存在文件级处理错误，2 为参数、恢复条件或导出错误。人工回写后可用 batch-export 生成含最新复核进度的完整报告。存在文件错误会阻止 Phase 7 结果标记为 FINAL。

## Phase 8 独立验证

11145 与 Approved 图纸已用于此前开发和回归，归入 development。独立验收需要未用于调参的新项目和人工完整标注。应先冻结参数，独立项目一旦用于调参就归入开发集。

```powershell
.\.venv\Scripts\python.exe main.py annotation-template --batch "批次ID" --db ".\database\inspection.sqlite3" --output ".\output\assessment"
.\.venv\Scripts\python.exe main.py evaluate --batch "批次ID" --db ".\database\inspection.sqlite3" --annotations ".\annotations.json" --output ".\output\assessment"
```

标注模板按 PDF 哈希和页码定位图纸，未填写机器预测。标注人员只保留已完整检查的页面，填写 floor、building、units 和 labels，将 complete 设为 true。已完整检查且无住宅的页面可填空数组。缺失楼栋、楼层、住宅号或房型用 JSON null。编号请写成字符串以保留前导零。单页示例字段如下。

```json
{
  "floor": "2",
  "building": "A",
  "complete": true,
  "units": [{"space": "east-1", "number": "0201", "type": "A1"}],
  "labels": [
    {"kind": "UNIT_ID", "value": "0201", "bbox": [100, 120, 158, 135], "requires_review": true},
    {"kind": "UNIT_TYPE", "value": "A1", "bbox": [100, 138, 145, 151], "requires_review": true}
  ]
}
```

bbox 标注原始 PDF 未旋转坐标下的完整标注框，含 UNIT、TYPE 等前缀。value 填编号或房型值。对于范围层、跨页引用及图册里的重复标注，依据实际图纸选定一套规范的页面归属，避免重复登记同一住宅。独立集用 split=independent，另填 dataset_id、annotator、development_projects 和 development_hashes，记录所有用于规则开发的项目与文件。程序检查已知项目与哈希重叠。独立性、标注完整性和最终验收仍须人工审计。

评估 JSON 包含待核候选的文字及位置保留率、来源追溯、楼层识别、登记结果的 P/R 与配对指标、已签核页面的数量和 TEMP 结果、复核量、处理耗时和失败案例。TEMP 和 MANUAL_UNVERIFIED 均不计入原生真实号 P/R。缺少分母显示 null，登记为空时如有真值会产生 FN。当前不自动签发独立验收结论，孤立数字的自动误确认与人工历史保留需要单独对照日志或复核记录。

若先前的 `analyze` 或 `match` 已执行完成，且仍保有原 SQLite 数据库，可以按原报告中的批次 ID 重新导出 Excel、候选 JSONL 和检查报告。重新导出的文件放在新的批次目录，终端显示完整路径。

```powershell
.\.venv\Scripts\python.exe main.py batch-export --batch "<原批次ID>" --db ".\database\inspection.sqlite3" --output ".\output\recovered"
```

## 简易 Excel 和批次收尾

分析、配对及复核导出同目录的 `*_简易版.xlsx`，其中「住宅配对核对」只含住宅号、房型编号和备注。备注显示配对状态及来源页。同层存在多个版本时会标记待核。仍可使用详细复核表的绿色输入栏提交决定。

```powershell
python .\main.py status --batch "<批次ID>" --db ".\database\inspection.sqlite3"
python .\main.py reprocess --batch "<原批次ID>" --input ".\input_pdfs\单份.pdf" --db ".\database\inspection.sqlite3" --output ".\output\retry"
python .\main.py finalize --batch "<批次ID>" --db ".\database\inspection.sqlite3" --output ".\output\review"
python .\main.py debug-pdf --batch "<批次ID>" --db ".\database\inspection.sqlite3" --output ".\output\audit"
```

status 输出批次处理状态、已落库文件数及发布索引。reprocess 继承原批次项目并为指定 PDF 创建新批次。finalize 重新生成当前工作簿，有待决项时返回 1 并保留当前复核状态。export 是 batch-export 的别名，import-review --file 等同 review-import --review-file。

debug-pdf 读取已入库的证据，仅保存带批注的副本。红色为排除文字，黄色为待核，蓝色为房型，绿色为高分住宅号候选，青色线为边界，紫色为已登记 TEMP 区域。文件路径或哈希变更时请恢复原 PDF 后再生成。评分和批注用于查阅。

evaluate 的 review_trail 提供导入记录与事件历史的核对，并报告缺少复核依据的孤立数字登记。没有对应样本时返回 null。独立真实验收仍需人工标注和核对。


**如何核对重复楼层**　详细分析表的 `Floor_Index`按批次、楼栋和图示楼层合并列出来源。例如同一页上写有 `LEVEL 6 - 30` 和 `LEVEL 06-30 - TYPICAL`，每个图示楼层只引用该页一次。另有第 8 层修订图时，索引中第 8 层会列出两个来源。楼栋为空表示归属待核。图示覆盖仅供核对，登记实际住宅和生成 TEMP 仍需确认。重新运行 `analyze` 或 `run` 会从 PDF 提取范围；旧批次的 `batch-export` 依据原批次保存的楼层证据导出。

运行 `analyze` 或 `run` 后，可在 Candidate_Review 的“复核分组”中筛掉以“疑似干扰·”开头的组。覆盖尺寸、轴号、门窗、详图、楼梯、走廊、面积、标高和比例尺。证据明确的排除记录见 Exclusion_Log，页面文字质量不足或编码多义时保留待核记录。

运行新版 `analyze`、`match` 或 `run` 重新分析 PDF。图片覆盖率按页计算。至少 24 条原生矢量路径、12 行可见正文，并且至少 20 个可见文字片段或 16 行可见文字的页面，在文本编码正常且正文具备文字上下文时，可识别为高证据混合图纸。即使有效图片覆盖率超过 80%，这类页面也保留正常住宅候选分析。

有效覆盖率使用页内图片外接矩形的并集。全白、全透明和蒙版 alpha 全为 0 的图片不计入。高证据混合图纸中，最先绘制且覆盖至少 95% 页面的单张图片或拼接图块视为背景。报告保留 `raw_image_coverage`、`image_coverage`、`page_kind`、`image_filter_applied` 与各类排除数量。正文证据不足且有效覆盖率严格大于 80% 的页面排除一般住宅候选，并保留原始文字供审计。明确楼层图若反复出现对齐的原生房号与房型标注，已验证这些布局的配对进入人工核对。

候选规范标注长度须为 2–16 字符（含前缀与空格），文字方向与水平轴的夹角须不超过 15°。TOILET、MUSIC 等已知普通标注按词表排除。跨页出现频率不参与候选排除。已使用旧规则处理的批次需从原 PDF 重新分析。

`match` 可从具有明确数字楼层图签的平面图读取重复出现的双行房间标签。程序检查原生文字块、字符基线、字距、两行对齐和编号前缀；同一行分成两段的房号保留原有数字与前导零。STUDIO、DDA STUDIO、TWIN SHARE 和 ENSUITE 在这种标签中按图纸原文导出为待核房型。典型层备注下也可核对图中实际印出的房号；这种标签不会按备注自动补号。房号楼层不符或同号多房型时，详表保留原文供复核。

总布置图有原生楼层图签和反复出现的房间标签时，`match` 也能把 `03.45` 与同一原生文字块中对齐的 `TWIN SHARE`、`ENSUITE` 配对为 `TWIN SHARE ENSUITE`。组内最多读取三行房型，保留原有字母、括号和各行来源。字符上限在这种经验证的跨行房型中逐行应用。

`match` 支持分行排版的 `LEVEL 12-13 GENERAL ARRANGEMENT PLAN` 和 `LEVEL 26 WITH COMMUNAL GENERAL ARRANGEMENT PLAN` 图签。无其他明确楼层图签冲突时，完整图签优先于说明文字里的层数与楼层引用。相邻且对齐的原生房间标签可导出 `STUDIO A2-M`、`TWIN B`、`7B CLUSTER` 等完整房型。连续数字房号按图上实印编号输出，楼层范围单独记在逐页报告中。

页边默认 8% 与超过 20 pt 的字号降权，其余位置及字号加权。符合地址模式的标注降权。PENTHOUSE、PENTHHOUSE、ENSUITE 等给房型角色加分，仍需人工确认。页边和最大长度可在 config/recognition_rules.json 调整。

旋转页按 PDF 显示方向应用 15° 筛选，原生坐标和方向仍保留以便回查。复核、简易版及新确认的住宅登记保留图纸明示的 TYPE 房型前缀。

`analyze`、`match` 和 `run` 会把有独立文字证据且对齐的住宅号与房型标注组送入配对复核。详细表的 Pair_Review 显示来源、原文、决定与证据，简易表的「住宅配对核对」显示推荐配对。LABEL_GROUP 表示可复核的标注组，即使住宅边界尚未闭合也可列出。跨不同区域、穿过墙线或存在强候选竞争的配对不进入推荐。仅对与户号等宽、居中且平行的单条卧室数标注分隔线记录例外。建议配对需人工确认，保留原图 TYPE 前缀。

详细 Excel 的 `Typical_Floor_Review`列出范围图覆盖的各层及可用的单层图。来源页配对建议数仅描述该 PDF 页。同一批次中，楼层、楼栋与文件名图号相符的多份修订可在 `Revision_Review`对照。支持形如 `11145-A-1002 (E) V1.pdf` 的文件名。较新仅是按文件名修订排序给出的复核建议，需人工确认生效版。同楼栋、同楼层的真实住宅号在登记时只接受一次。

`finalize --batch <批次ID>` 导出当前复核结果。简易表在备注中标出已确认、自动配对待确认和已登记但缺证据等状态。详细复核表保留原图坐标、页面待核和审计记录。未满足整批复核条件时，命令返回 1 并保留当前报表，完成后文件名带 FINAL。

`evaluate` 在已有登记指标之外报告配对建议的精确率和召回率，以及每标注页平均候选数和平均配对建议数。11145 与 Approved 为开发样例，正式验收使用独立完整的原图标注。

已有旧版 Analysis 工作簿时，用新版 analyze 从原 PDF 重新处理。旧批次的 batch-export 只导出已有配对记录。同楼栋、同楼层、同图号的可比较修订中，重复户号保留较新修订提供的配对。仅旧版有配对的户号及不同版房型冲突会在备注中提示，详细表保存各版来源。

住宅号支持 DWELLING、RESIDENCE、UNIT ID 等附加前缀，以及有住宅上下文的 B2-0803、N-301、L08.03 等格式。房型词可识别 STUDIO、DUPLEX、TRIPLEX、LOFT、MAISONETTE、PENTHOUSE 及顶层公寓等。ENSUITE 保留为室内特征候选。配对两端任一角色为 LOW，或缺少两者同属一个闭合区域的证据时，详细表标为 MANUAL_REVIEW，简易表备注显示「人工审核」及理由。此类配对从自动建议指标中分离，仍可逐条复核。

典型层标题给出明确范围，且来源页至少两条配对都以首层号加点号和独立尾号表示时，简易表可按该编号模式逐层列出待核记录。例如 6–30 层的 6.01 会列出 7.01 到 30.01，沿用原图房型。已有单层图或范围重叠时保留原图并跳过覆盖不明确的展开。展开行记录来源页和原始户号，登记住宅继续使用可核实的本层原始证据。

简易表会合并同一 PDF 多页重复出现的相同住宅号与房型，优先展示证据较强的来源，备注列明所有重复页。原始逐页配对仍在详细表；已明确属于不同楼栋或楼层的记录分别保留。

主楼层平面图有明确 UNIT 等编号、未匹配到房型时，简易版仍输出住宅号，并将房型留空，备注标记「房型待核」。同层同号来自单层图和合订图时在备注合列来源。INT/EXT 面积和 TYPE SIGN/TAG/PLAN 等图纸标识不会作为房型。完整楼层平面图标题优先于同一页孤立的 LEVEL 字样，其他楼层字样保留于楼层证据中。

典型层住宅标签也支持范围和列表。运行 `python main.py match --input <图纸目录> --output <输出目录>` 后，详细表保留原图编号，简易表按 PDF 图名楼层与编号前缀的交集展开。例如图名为 LEVEL 9, 16 时，9,16.02 对应 9.02 和 16.02。备注保留来源编号和待核状态。同一原生文字块内与编号对齐的 ENSUITE、DDA 可作为原图房型描述供复核。

住宅配对会排除带明确面积单位的完整标注，例如 `A: 23,73 m²`。同一原生文字行中使用独立上标绘制的平方单位与前面的面积数值一起排除，来源片段和排除原因保留在详细表。更新后请对原 PDF 重新运行 `match` 或 GUI 的分析流程，以刷新已有结果。

`match` 和 GUI 也能从图纸正文中的家具布置平面图标题识别楼层，例如 `FFE PLAN - L1 - PART ZONE C`、`FFE FLOOR PLAN - GL - OVERALL`。在这类图纸上，楼层前缀一致且对齐的 `GUEST ROOM`、房号和带引号的 `TYPE` 可作为三行原生文字配对供人工核对。同一 PDF 的总览和分区图重复出现同一配对时，简易表合并记录并保留页码。

总布置图上的 `STUDIO APT. 2`、`LOFT APT. 1` 等完整文字保留为房型。它们与同一原生文字块内相邻的住宅号配对后进入复核表。图签中跨行的 `LEVEL GROUND - GENERAL ARRANGEMENT PLAN` 等完整标题可用作楼层证据。

简易表会将立面、详图和家具搬运图上的重复标注归并到唯一对应的正式楼层配对。归并要求住宅号、房型和楼层一致，且楼栋证据兼容。备注列保留辅助图文件和页码，详细表保留原始配对证据。有房型冲突或对应多个楼栋的记录仍供复核。

可用 `python main.py inspect --input <图纸目录> --output <报表目录>` 单独检查楼层识别。用 JSON 逐页查看楼层、来源、典型层成员和复核原因，也可在运行 `match` 后查看详细 Excel 的 `Page_Report` 与 `Floor_Index`。楼层识别区分图签、图例缩写、地址、标高和客房明细表分组。支持 Lower Ground、Upper Ground、Basement Level、Roof Level、夹层及中文数字等标题。多楼层覆盖范围与真实住宅号的确认是独立步骤。

对于 DA-110 一类以图例色块标注房型的平面图，`match` 会用楼层和同一文字块的面积标注核对住宅号，再检查原生填色边界、图例色块和该户内的卧室编号。确认有唯一候选时，保留图例上的完整房型描述与复核状态。面积和房间编号作为证据保存在详细表。证据不足的住宅保留原号，房型留空。

对于 `81 m2`、`2 BED APT`、`A2.05` 这类三行标签，`match` 使用面积作为排版证据，并核对图签楼层与房号中的楼层编号。简易表保留房型原文和住宅号。
