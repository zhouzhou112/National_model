"""Export existing 2025 wind/PV capacity and a Beijing-natural-year CF bundle.

Read-only source access, bounded time blocks, no optimization or input changes.
Run --help for paths and --smoke for a 48-hour/64-site per technology check.
Requires the existing project data environment (numpy, pandas, zarr, netCDF4).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
import zipfile

import netCDF4
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cispo_model.data import CapacityFactorStore, _resolve_vre_cf_sites

TECHS = {'onwind': '陆上风电', 'offwind': '海上风电', 'upv': '集中式光伏', 'dpv': '分布式光伏'}
METHODS = ['same_grid_primary_technology', 'same_grid_mixed_wind', 'nearest_same_province_land_pv_grid']


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for b in iter(lambda: f.read(8 * 1024 * 1024), b''):
            h.update(b)
    return h.hexdigest()


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')


def write_csv(path, value):
    value.to_csv(path, index=False, encoding='utf-8-sig', float_format='%.17g', lineterminator='\n')


def raw_read(cf, source, grid_ids, hours):
    """Same time/grid mapping as production, without its implicit [0,1] clip."""
    hours = np.asarray(hours, dtype=np.int64)
    out = np.empty((len(hours), len(grid_ids)), dtype=np.float32)
    for year in np.unique(cf.model_source_year[hours]):
        mask = cf.model_source_year[hours] == year
        group = cf._open(source, int(year))
        positions = np.array([cf.positions[(int(year), source)][int(i)] for i in grid_ids])
        source_hours = cf.model_source_hour[hours[mask]]
        if cf.dimensions[(int(year), source)] == ('time', 'grid_id'):
            block = group['cf'].oindex[source_hours, positions]
        else:
            block = group['cf'].oindex[positions, source_hours].T
        if block.dtype != np.dtype('float32'):
            raise ValueError('Source dtype changed; review precision before export')
        out[mask] = block
    if not np.isfinite(out).all() or np.any(out < 0) or np.any(out > 1):
        raise ValueError(f'Invalid raw CF in {source}; values have not been repaired')
    return out


def mapped_read(cf, rows, hours):
    out = np.empty((len(hours), len(rows)), dtype=np.float32)
    for source in rows.cf_source_technology.unique():
        indices = np.flatnonzero(rows.cf_source_technology.to_numpy() == source)
        out[:, indices] = raw_read(cf, source, rows.iloc[indices].cf_grid_id.to_numpy(), hours)
    return out


def source_files(cf, rows, hours):
    """Fingerprint all metadata/coordinates and every CF shard used by export."""
    files = set()
    for source, part in rows.groupby('cf_source_technology'):
        for year in np.unique(cf.model_source_year[hours]):
            group = cf._open(source, int(year))
            store = Path(group.store.path)
            files.update(p for p in store.iterdir() if p.is_file())
            for directory in store.iterdir():
                if directory.is_dir() and directory.name != 'cf':
                    files.update(p for p in directory.rglob('*') if p.is_file())
            files.update(p for p in (store / 'cf').iterdir() if p.name.startswith('.'))
            positions = np.array([cf.positions[(int(year), source)][int(i)] for i in part.cf_grid_id.unique()])
            selected = cf.model_source_hour[hours[cf.model_source_year[hours] == year]]
            arr = group['cf']
            dims = cf.dimensions[(int(year), source)]
            time_chunks = np.unique(selected // arr.chunks[dims.index('time')])
            grid_chunks = np.unique(positions // arr.chunks[dims.index('grid_id')])
            metadata = json.loads((store / 'cf' / '.zarray').read_text())
            sep = metadata.get('dimension_separator', '.')
            for t in time_chunks:
                for g in grid_chunks:
                    pair = (t, g) if dims == ('time', 'grid_id') else (g, t)
                    p = store / 'cf' / sep.join(str(int(i)) for i in pair)
                    if not p.is_file():
                        raise FileNotFoundError(f'Missing required Zarr shard: {p}')
                    files.add(p)
    return sorted(files)


def inventory(paths):
    records = []
    for p in paths:
        before = p.stat()
        sha = digest(p)
        after = p.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise RuntimeError(f'Source changed during fingerprint: {p}')
        records.append(dict(path=str(p.resolve()), bytes=after.st_size, mtime_ns=after.st_mtime_ns, sha256=sha))
    return records


def export_technology(output, cf, rows, hours, block_hours):
    tech = rows.technology.iloc[0]
    path = output / f'cf_{tech}_{cf.weather_year}.nc'
    n = len(rows)
    stats_sum = np.zeros(n, dtype=np.float64)
    source_hash = hashlib.sha256()
    minimum, maximum = 1., 0.
    with netCDF4.Dataset(path, 'w', format='NETCDF4') as nc:
        nc.setncatts(dict(Conventions='CF-1.10', title=f'{tech} hourly capacity factor; Beijing natural year',
                         technology=tech, weather_year=cf.weather_year, capacity_base_year=2025,
                         time_zone='Asia/Shanghai', crs='EPSG:4326', grid_spacing_degrees=0.25,
                         cf_processing='Original float32; no clipping, rounding, smoothing or 0.01 cutoff',
                         source_mapping='Existing production _resolve_vre_cf_sites; see grid_cf_mapping.csv',
                         capacity_interpretation='Model baseline stock; project evidence plus residual statistical allocation',
                         scope='31-province model grids: native CF coverage or positive installed/potential capacity in C/B/O',
                         pv_note='upv and dpv share the same source PV CF where source grid is the same',
                         smoke_test=int(len(hours) != 8760)))
        nc.createDimension('time', len(hours)); nc.createDimension('grid_id', n)
        tv = nc.createVariable('time', 'i4', ('time',))
        tv.units = f'hours since {cf.weather_year - 1}-12-31 16:00:00 +00:00'
        tv.calendar = 'proleptic_gregorian'; tv.standard_name = 'time'; tv[:] = hours
        # UTC epoch above is local Jan 1 00:00. Explicit local strings avoid timezone ambiguity.
        for name, data in [('datetime_bj', cf.model_local_time[hours].strftime('%Y-%m-%d %H:%M:%S').to_numpy()),
                           ('grid_uid', rows.grid_uid.to_numpy()), ('cf_source_technology', rows.cf_source_technology.to_numpy())]:
            dim = 'time' if name == 'datetime_bj' else 'grid_id'
            v = nc.createVariable(name, str, (dim,)); v[:] = np.asarray(data, dtype=object)
        for name, dtype, values in [('grid_id', 'i8', rows.grid_id), ('cf_source_grid_id', 'i8', rows.cf_grid_id),
                                     ('province_code', 'i4', rows.province_code), ('is_land', 'i1', rows.is_land),
                                     ('in_model_B', 'i1', rows.in_model_B),
                                     ('cf_fallback_code', 'i1', rows.cf_fallback_method.map(METHODS.index))]:
            v = nc.createVariable(name, dtype, ('grid_id',)); v[:] = values.to_numpy()
        nc.variables['cf_fallback_code'].flag_values = np.arange(3, dtype=np.int8)
        nc.variables['cf_fallback_code'].flag_meanings = ' '.join(METHODS)
        for name, standard, units in [('lon', 'longitude', 'degrees_east'), ('lat', 'latitude', 'degrees_north')]:
            v = nc.createVariable(name, 'f8', ('grid_id',)); v[:] = rows[name].to_numpy(); v.units = units; v.standard_name = standard
        capacity = nc.createVariable('installed_capacity_mw_2025', 'f8', ('grid_id',))
        capacity.units = 'MW'; capacity[:] = rows.installed_capacity_mw.to_numpy()
        v = nc.createVariable('cf', 'f4', ('time', 'grid_id'), zlib=True, complevel=4, shuffle=True,
                              chunksizes=(min(block_hours, len(hours)), min(256, n)), fill_value=np.float32(np.nan))
        v.units = '1'; v.long_name = 'Hourly available generation divided by nameplate capacity'
        v.coordinates = 'lon lat'; v.valid_min = np.float32(0); v.valid_max = np.float32(1)
        for start in range(0, len(hours), block_hours):
            h = hours[start:start + block_hours]
            values = mapped_read(cf, rows, h)
            source_hash.update(np.ascontiguousarray(values, dtype='<f4').tobytes())
            v[start:start + len(h)] = values
            stats_sum += values.sum(axis=0, dtype=np.float64)
            minimum = min(minimum, float(values.min())); maximum = max(maximum, float(values.max()))
        mean = nc.createVariable('mean_cf', 'f8', ('grid_id',)); mean.units = '1'; mean[:] = stats_sum / len(hours)
    # Independent persisted-file scan versus fresh source reads, all cells, no random sampling.
    read_hash = hashlib.sha256()
    with netCDF4.Dataset(path) as nc:
        nc.set_auto_mask(False)
        if not np.array_equal(nc['grid_id'][:], rows.grid_id.to_numpy()):
            raise AssertionError('NetCDF grid order changed')
        for start in range(0, len(hours), block_hours):
            h = hours[start:start + block_hours]
            values = nc['cf'][start:start + len(h)]
            expected = mapped_read(cf, rows, h)
            if not np.array_equal(values, expected):
                raise AssertionError(f'NetCDF/source mismatch: {tech} block {start}')
            read_hash.update(np.ascontiguousarray(values, dtype='<f4').tobytes())
        if not np.array_equal(nc['installed_capacity_mw_2025'][:], rows.installed_capacity_mw.to_numpy()):
            raise AssertionError('NetCDF installed-capacity mismatch')
    if read_hash.hexdigest() != source_hash.hexdigest():
        raise AssertionError('Data stream checksum differs')
    summary = rows.copy()
    summary['mean_cf'] = stats_sum / len(hours)
    summary['equivalent_full_load_hours'] = stats_sum
    summary['weather_year'] = cf.weather_year
    summary['hours'] = len(hours)
    result = dict(technology=tech, grid_count=n, hours=len(hours), cf_min=minimum, cf_max=maximum,
                  installed_capacity_gw=float(rows.installed_capacity_mw.sum()/1000),
                  positive_capacity_grids=int(rows.installed_capacity_mw.gt(0).sum()),
                  fallback_counts=rows.cf_fallback_method.value_counts().to_dict(),
                  exact_source_readback='PASS', value_stream_sha256=read_hash.hexdigest())
    print(json.dumps(result), flush=True)
    return summary, result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-root', type=Path, default=ROOT / 'data')
    parser.add_argument('--cf-root', type=Path, help='Optional replacement for paths in hourly_cf_index.csv')
    parser.add_argument('--year', type=int, default=2025, choices=[2025])
    parser.add_argument('--output-dir', type=Path, required=True, help='Must not already exist')
    parser.add_argument('--block-hours', type=int, default=168)
    parser.add_argument('--smoke', action='store_true', help='48 hours and up to 64 sites per technology, including all fallback types')
    parser.add_argument('--zip', action='store_true', help='Also create a portable sibling ZIP and verify every member')
    args = parser.parse_args()
    if not 1 <= args.block_hours <= 744:
        parser.error('--block-hours must be between 1 and 744')
    started = time.monotonic()
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=False)
    if args.cf_root:
        import os
        os.environ['CISPO_CF_ROOT'] = str(args.cf_root.resolve())
    points_path = args.data_root / 'vre/optimization_points.csv'
    index_path = args.data_root / 'vre/hourly_cf_index.csv'
    cohorts_path = args.data_root / 'vre/existing_capacity_cohorts_2025.csv'
    points = pd.read_csv(points_path)
    if points.grid_id.duplicated().any() or points.grid_uid.duplicated().any():
        raise ValueError('Duplicate grid identity')
    capacity_cols = [f'existing_{t}_gw' for t in TECHS]
    capacities = points[capacity_cols].to_numpy()
    if not np.isfinite(capacities).all() or np.any(capacities < 0):
        raise ValueError('Invalid installed capacity')
    cohorts = pd.read_csv(cohorts_path)
    cohort_error = {}
    for t in TECHS:
        agg = cohorts.loc[cohorts.technology.eq(t)].groupby('grid_uid').capacity_gw.sum()
        observed = agg.reindex(points.grid_uid, fill_value=0).to_numpy()
        cohort_error[t] = float(np.max(np.abs(observed - points[f'existing_{t}_gw'].to_numpy())))
        if cohort_error[t] > 1e-9:
            raise ValueError(f'2025 cohorts differ from point-table stock: {t}')
    cf = CapacityFactorStore(pd.read_csv(index_path), args.year, 'beijing_natural_year_drop_feb29_v1')
    parts = []
    metadata = ['grid_uid', 'grid_id', 'row_idx', 'col_idx', 'province_code', 'province_name_zh', 'province_name_en', 'lon', 'lat', 'is_land']
    for t, source in cf.STORE_FOR_TECH.items():
        native = points.grid_id.isin(cf.available_grid_ids(source))
        required = points[[f'existing_{t}_gw'] + [f'pmax_{t}_{s}_gw' for s in 'CBO']].max(axis=1).gt(0)
        selected = points.loc[native | required, metadata].copy()
        selected['technology'] = t
        selected['installed_capacity_mw'] = points.loc[selected.index, f'existing_{t}_gw'] * 1000
        selected['in_model_B'] = points.loc[selected.index, f'pmax_{t}_B_gw'].gt(1e-10).astype(int)
        parts.append(selected)
    # Original point order is retained for the production resolver's exact tie behavior.
    rows = _resolve_vre_cf_sites(points, pd.concat(parts, ignore_index=True), cf)
    hours = np.arange(48 if args.smoke else 8760)
    if args.smoke:
        samples = []
        for _, sub in rows.groupby('technology'):
            required = sub.groupby('cf_fallback_method', sort=False).head(2)
            samples.append(pd.concat([required, sub.head(64)]).drop_duplicates(['technology', 'grid_id']).head(64))
        rows = pd.concat(samples, ignore_index=True)
    # Coordinate and time checks cover each opened source, not just filenames.
    used_files = source_files(cf, rows, hours)
    for (year, source), group in cf.groups.items():
        actual = pd.to_datetime(group['time_utc'][:], unit='ns')
        expected = pd.date_range(f'{year}-01-01', f'{year}-12-31 23:00', freq='h')
        if not actual.equals(expected):
            raise ValueError(f'Unexpected source UTC coordinate: {source}/{year}')
        ids = group['grid_id'][:]
        coords = pd.DataFrame(dict(grid_id=ids, source_lon=group['lon'][:], source_lat=group['lat'][:]))
        joined = points.merge(coords, on='grid_id')
        if not np.allclose(joined[['lon','lat']], joined[['source_lon','source_lat']], atol=1e-8, rtol=0):
            raise ValueError(f'Grid coordinates differ: {source}/{year}')
    source_inputs = [points_path, index_path, cohorts_path, ROOT/'cispo_model/data.py', Path(__file__).resolve(),
                     args.data_root/'vre/existing_capacity_cohorts_2025_manifest.json']
    print(f'Fingerprinting {len(used_files)} used source files', flush=True)
    sources = inventory(source_inputs + used_files)
    write_csv(output/'source_files_sha256.csv', pd.DataFrame(sources))
    write_csv(output/'grid_cf_mapping.csv', rows.sort_values(['technology','grid_id']))
    table = points[metadata].copy()
    for t in TECHS:
        table[f'installed_{t}_mw'] = points[f'existing_{t}_gw'] * 1000
    table['installed_wind_total_mw'] = table.installed_onwind_mw + table.installed_offwind_mw
    table['installed_pv_total_mw'] = table.installed_upv_mw + table.installed_dpv_mw
    write_csv(output/'installed_capacity_grid_2025.csv', table.sort_values('grid_id'))
    write_csv(output/'installed_capacity_province_2025.csv', table.groupby(['province_code','province_name_zh','province_name_en'],as_index=False)[list(table.filter(regex='^installed_'))].sum())
    summaries, checks = [], []
    for t in TECHS:
        sub = rows.loc[rows.technology.eq(t)].sort_values('grid_id').reset_index(drop=True)
        summary, check = export_technology(output, cf, sub, hours, args.block_hours)
        summaries.append(summary); checks.append(check)
        if not args.smoke and abs(check['installed_capacity_gw']-points[f'existing_{t}_gw'].sum()) > 1e-9:
            raise AssertionError(f'Export lost installed capacity: {t}')
    annual = pd.concat(summaries, ignore_index=True)
    write_csv(output/'annual_cf_by_grid_2025.csv', annual)
    write_csv(output/'time_index_2025.csv', pd.DataFrame(dict(hour_index=hours,datetime_bj=cf.model_local_time[hours],
        datetime_utc=cf.model_local_time[hours]-pd.Timedelta(hours=8),source_utc_year=cf.model_source_year[hours],source_hour_index=cf.model_source_hour[hours])))
    # Check unchanged file size/time after export, while hashes document the starting source identity.
    for r in sources:
        st = Path(r['path']).stat()
        if (st.st_size,st.st_mtime_ns) != (r['bytes'],r['mtime_ns']):
            raise RuntimeError(f"Source mutated while exporting: {r['path']}")
    shutil.copy2(Path(__file__), output/'export_grid_cf_capacity.py')
    write_json(output/'verification.json', dict(status='PASS',smoke=args.smoke,technologies=checks,
        grid_count=len(points),cohort_max_error_gw=cohort_error,source_files_unchanged=True,
        source_files_fingerprinted=len(sources),source_bytes_fingerprinted=sum(r['bytes'] for r in sources),
        time_begin_bj=str(cf.model_local_time[hours[0]]),time_end_bj=str(cf.model_local_time[hours[-1]]),
        source_hour_counts={str(int(y)):int(np.sum(cf.model_source_year[hours]==y)) for y in np.unique(cf.model_source_year[hours])},
        exact_all_cell_readback=True,elapsed_seconds=time.monotonic()-started))
    (output/'read_example.py').write_text('''from pathlib import Path
import xarray as xr
import pandas as pd

root = Path(__file__).resolve().parent
capacity = pd.read_csv(root / "installed_capacity_grid_2025.csv")
with xr.open_dataset(root / "cf_onwind_2025.nc") as ds:
    print(ds)
    grid_id = int(ds.grid_id.values[0])
    series = ds.cf.sel(grid_id=grid_id).to_pandas()
    # Decoded NetCDF time is UTC. Explicit datetime_bj is supplied in the file.
    series.index = series.index.tz_localize("UTC").tz_convert("Asia/Shanghai")
    print(series.head())
    print(capacity.loc[capacity.grid_id.eq(grid_id)])
''', encoding='utf-8')
    label = 'SMOKE TEST，非全年交付' if args.smoke else '完整全年交付'
    totals = '\n'.join(f'| {TECHS[t]} | {t} | {points[f"existing_{t}_gw"].sum():.9f} |' for t in TECHS)
    (output/'README_ZH.md').write_text(f'''# 2025 逐网格风光容量因子与已有装机

状态：{label}。生成日期：{datetime.now(timezone.utc).isoformat()}。

## 使用入口

- `cf_onwind_2025.nc`、`cf_offwind_2025.nc`、`cf_upv_2025.nc`、`cf_dpv_2025.nc`：各技术逐小时 CF，维度 `(time, grid_id)`，float32 无损压缩；附坐标、省份、源网格、2025 装机 MW、代理标记。
- `installed_capacity_grid_2025.csv`：16,609 个模型网格，四技术装机分别列示，单位 MW，含零装机网格。
- `annual_cf_by_grid_2025.csv`：各技术各网格年度平均 CF、等效满发小时及装机，包含 CF 来源与代理方法。
- `installed_capacity_province_2025.csv`：分省装机汇总；`grid_cf_mapping.csv`：逐条来源映射；`time_index_2025.csv`：逐小时北京/UTC 时间和源年索引。
- `verification.json`：完整回读验证；`source_files_sha256.csv`：实际使用的 Zarr 块、元数据、坐标和输入脚本 SHA256；`manifest.json`：输出文件 SHA256。
- `read_example.py`：Python 读取示例；NetCDF 可由 Python/xarray、MATLAB/ncread、R/ncdf4 读取。CSV 为 UTF-8 BOM。

## 年份、空间与数据含义

时间采用北京时间 2025-01-01 00:00 至 2025-12-31 23:00，共 8760 小时（smoke 例外）。前 8 小时取 2024 UTC 源，后 8752 小时取 2025 UTC 源；不平移为北京时间 08:00 起点，不缺少年初八小时。NetCDF 标准 time 坐标编码为 UTC，另附 datetime_bj 字符串。

空间为 WGS84/EPSG:4326、0.25° 格网，沿用当前模型 31 省、16,609 个网格及已校正省份归属。每技术包含：有本技术原始 CF 的模型网格，或在当前 C/B/O 任一资源情景有正存量/技术上限的网格。各技术网格集合不必相同；以 grid_id 联接，禁止按行号联接。`in_model_B` 表示是否满足当前模型 B 资源情景的原始候选规则，不是 OPS/框架 B 标识。

CF 来自现存 ERA5 驱动 Zarr，保留原始 float32，不作平滑、量化、再校准或小于 0.01 清零；不代表求解后的发电/弃电。平均 CF 为 8760 值算术平均，满发小时为 CF 之和。

UPV 与 DPV 沿用同一套 PV 气象转换；同来源网格时两者 CF 相同，不额外假设屋顶倾角差异。零装机不等于 CF 为零。混合风电不是第五类可相加技术，只用于现有沿海映射回退。

## 2025 年装机口径

| 技术 | technology | 全国装机 GW |
|---|---|---:|
{totals}

装机直接读取 `data/vre/optimization_points.csv` 的 existing_*_gw，乘 1000 转 MW，并逐网格与 2025 cohort 表闭合。采用模型 2025 边界存量，不使用 2030 优化结果或扣除未来退役量；不在本次更新为其他统计版本。

已有风光上游为 `final_pointV2` 与 `osm_geometry_value_added_capacity_v3_offwind47`。由 GEM 项目、OSM 补充识别与统计剩余量空间分配共同构建；逐格值不能全部称为观测电站容量。统计控制总量及 DPV 分配属于当前模型口径，不是本次对官方统计的独立认证。静态 2025 存量与全年 CF 相乘仅给出该容量整年在位的理论可用电量，不能解释为考虑年中投产及弃电后的实际 2025 发电量。

## 沿海代理与技术边界

直接复用生产 `_resolve_vre_cf_sites`，不新建替代规则：本技术同格 CF 优先；风电缺失时取同格 mixed_wind；光伏缺失时取同省最近陆地 PV 格点（原实现按经纬度欧氏距离查询）。每条映射在 CSV 和 NetCDF 中保留。代理网格的装机坐标仍是目标网格，cf_source_grid_id 才是气象来源网格。

本包覆盖陆风、海风、集中式/分布式光伏四类。当前波浪时序为 2023、水电为 2019，未伪装成 2025 CF；火电、核电与储能也不具有这里的逐网格天气 CF 定义。

## 复现与验证

在 National_model 工程中运行：

```powershell
python scripts/export_grid_cf_capacity.py --output-dir outputs/exports/grid_cf_capacity_2025_NEW --zip
```

可用 `--data-root`、`--cf-root` 指定数据根目录；`--smoke` 先验证跨 UTC 年边界及代理映射。输出目录必须为新目录，禁止覆盖源或旧交付。无随机步骤；未运行优化、改动生产输入或查询服务器。

验证包含：逐网格 cohort 容量闭合、唯一键/坐标、所有源 UTC 时间完整性、每小时 CF 有限且在 [0,1]、逐块所有单元与源数据精确一致、NetCDF 装机精确一致、总容量不丢失、源文件大小/修改时间前后不变、输出 SHA。
''', encoding='utf-8')
    version = subprocess.run(['git','rev-parse','HEAD'],cwd=ROOT,capture_output=True,text=True,check=True).stdout.strip()
    records = [dict(path=str(p.relative_to(output)).replace('\\','/'),bytes=p.stat().st_size,sha256=digest(p)) for p in sorted(output.iterdir()) if p.is_file()]
    write_json(output/'manifest.json',dict(schema_version='grid_cf_capacity_bundle_v1',created_utc=datetime.now(timezone.utc).isoformat(),
        git_head=version,export_script_sha256=digest(Path(__file__)),command=sys.argv,capacity_year=2025,weather_year=args.year,smoke=args.smoke,files=records))
    if args.zip:
        archive = output.with_suffix('.zip')
        with zipfile.ZipFile(archive,'x',compression=zipfile.ZIP_STORED,allowZip64=True) as z:
            for p in sorted(output.iterdir()):
                if p.is_file(): z.write(p, arcname=f'{output.name}/{p.name}')
        with zipfile.ZipFile(archive) as z:
            for member in z.infolist():
                h=hashlib.sha256()
                with z.open(member) as f:
                    for b in iter(lambda:f.read(8*1024*1024),b''): h.update(b)
                if h.hexdigest()!=digest(output/Path(member.filename).name):
                    raise AssertionError('ZIP member mismatch')
        write_json(output.with_name(output.name+'_delivery_receipt.json'),dict(zip_path=str(archive),zip_bytes=archive.stat().st_size,
            zip_sha256=digest(archive),zip_members_verified=True,manifest_sha256=digest(output/'manifest.json')))
    print(f'COMPLETE {output}',flush=True)


if __name__ == '__main__':
    main()
