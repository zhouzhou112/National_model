# 2025 年逐网格 CF 与已有装机交付记录

日期：2026-12-08。用户要求整理 2025 各技术逐网格全年 CF 与已有装机。范围为当前模型风光四技术；不新建求解、不改变生产输入或冻结包。

## 交付

本地包：`outputs/exports/grid_cf_capacity_2025_20261208_v1.zip`，743,363,763 bytes（708.93 MiB），ZIP SHA256 `5eab4f7d7c3af7b1c98bd0a2b4226b35c22bbe3b79963c84f2c4a4632208a7d4`。解压目录同名。包含四份 NetCDF、逐网格/分省装机 CSV、年度 CF、源网格映射、时间索引、源文件 SHA、验证、读取示例、脚本与说明。

- 16,609 模型网格；CF 列数分别 onwind 15,344、offwind 1,310、upv 15,338、dpv 15,421。
- 北京时间 2025 全年 8760h；2024 UTC 末 8h + 2025 UTC 前 8752h。
- 装机 GW：onwind 592.999999971、offwind 46.999999998、upv 669.999999993、dpv 530.000000002。
- 全部 415,337,880 个 CF 数值精确回读与源值比较 PASS，未裁剪或施加 0.01 阈值。
- 10,398 个实际用到的源文件/元数据/代码逐文件 SHA；源文件大小/mtime 前后不变。
- 原生 CF 覆盖 + C/B/O 任一资源情景正存量/技术上限的并集；不因 B 候选筛选漏掉原始有 CF 网格。`in_model_B` 单列候选标记。
- 风电 35/10 个同格 mixed_wind 回退、光伏 29/112 个同省最近陆地 PV 回退，直接复用生产解析函数，逐条披露。

## 输入与口径

装机权威为 `data/vre/optimization_points.csv`，以 `existing_capacity_cohorts_2025.csv` 逐网格交叉核验，最大残差 4.45e-16 GW。上游为 final_pointV2/v3_offwind47；旧技能引用 v2 与当前生产 manifest 不同，采用实际生产来源。GEM/OSM 识别加统计余量分配，不能称全量网格实测；不在本次更新国家统计总量。

CF 取 `data/vre/hourly_cf_index.csv` 指向的本地 ERA5 Zarr。复制生产时间/代理映射，直接读原始 float32，避免生产 reader 的隐式 clip。UPV/DPV 共用 PV CF，容量分别列示。水电 2019 与波浪 2023 不伪装成 2025；火电/核电/储能不适用本气象 CF 定义。

## 可复现命令与验证

源码基准 `9085902e`，新增 `scripts/export_grid_cf_capacity.py`；其 SHA 在交付 manifest 中记录。运行解释器为既有 RL 环境；分块 168h，未全量装入内存。无随机步骤。

```powershell
python scripts/export_grid_cf_capacity.py --cf-root D:/National_model/Data/Gis/Hourly_cf --output-dir outputs/exports/grid_cf_capacity_2025_smoke_20261208_v1 --smoke --zip
python scripts/export_grid_cf_capacity.py --cf-root D:/National_model/Data/Gis/Hourly_cf --output-dir outputs/exports/grid_cf_capacity_2025_20261208_v1 --zip
```

48h/64网格每技术 smoke、跨年边界、代理三种方法、完整所有单元回读、ZIP 各成员流式 SHA、独立 xarray 时区解码与 CSV 容量/年度均值检查全部 PASS。全量导出与数据回读耗时约 108.1s（不含后续 ZIP）。运行 `read_example.py` 已确认可用。无模型/环境/服务器状态变化。

## 同步与未决事项

开始时工作分支领先 GitHub 同名分支 13 个历史提交，且多份交接/论文导航有既存未提交改动。本次不把该历史链或其他窗口的改动一并推送；仅将新导出脚本和本专题记录发布到独立分支 `codex/export-grid-cf-capacity-20261208`，大数据留本机。本地 CODEX_HANDOFF 只新增本任务条目，保留原有修改。

用户尚未对交付格式作验收；数据技术校验已通过。若需 2025 官方最新统计口径、全中国原始 CF 掩膜范围、其他能源技术或逐时 CSV，属于新的数据口径/格式扩展；当前任务不改变已有口径。
