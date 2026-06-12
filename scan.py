#!/usr/bin/env python3
"""
A500 选股扫描 V9.1 — 纯K线+成交量 + 3L体系 + 支撑位 + 波谷波峰仓位联动 + 数据清洗
简放体系：「逻辑选股·量价择时」

V9.1 修复:
  🔧 成交量数据清洗 — 自动检测并修正成交额→成交量的数据污染
  ✅ 支撑位识别：20日低点、60日低点、前期价格密集区
  ✅ B2 中继买点：缩量回踩**必须在支撑位附近**才有效
  ✅ B4 恐慌买点：急跌后**在支撑位置缩量企稳**才是买点
  ✅ 波谷/波峰识别：根据价位与高低点关系判断
  ✅ 峰谷仓位联动：波谷→重仓，波峰→轻仓

用法: python3 scan_a500_buy.py
"""
import sqlite3, subprocess, sys, statistics, os
from datetime import datetime, date, timedelta
from collections import defaultdict

DB = os.environ.get('A500_DB', os.path.join(os.path.dirname(__file__), 'astock_a500.db'))

def is_trading_day(d):
    return d.weekday() < 5

def latest_trading_day():
    d = date.today()
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d.strftime('%Y-%m-%d')

# ===== Step 1: Verify DB =====
conn = sqlite3.connect(DB)
db_latest = conn.execute('SELECT MAX(date) FROM daily_data').fetchone()[0]
cnt = conn.execute('SELECT COUNT(*) FROM daily_data WHERE date=?', (db_latest,)).fetchone()[0]
target = latest_trading_day()
conn.close()

print(f"DB: {db_latest} ({cnt}/500) | Target: {target}")
if db_latest < target or cnt < 450:
    print("Downloading...")
    subprocess.run(['python3', os.path.join(os.path.dirname(__file__), 'download.py')],
                   capture_output=True, text=True, timeout=120)

# ===== Step 2: Data =====
conn = sqlite3.connect(DB)
latest = conn.execute('SELECT MAX(date) FROM daily_data').fetchone()[0]
codes = [r[0] for r in conn.execute('SELECT DISTINCT code FROM daily_data').fetchall()]
cnt = conn.execute('SELECT COUNT(*) FROM daily_data WHERE date=?', (latest,)).fetchone()[0]
print(f"\n扫描: {latest} ({cnt}/{len(codes)})")

all_data = defaultdict(list)
for row in conn.execute(
    'SELECT code, date, open, high, low, close, volume '
    'FROM daily_data WHERE date IN (SELECT date FROM daily_data '
    'GROUP BY date ORDER BY date DESC LIMIT 100)'):
    all_data[row[0]].append({
        'date': row[1], 'open': row[2], 'high': row[3],
        'low': row[4], 'close': row[5], 'volume': row[6]
    })

# ===== V8.0 主线段落（保留）=====
MAIN_SECTORS = {
    '300308': '中际旭创', '300502': '新易盛', '002281': '光迅科技', '300394': '天孚通信',
    '688498': '源杰科技', '300620': '光库科技',
    '603986': '兆易创新', '688525': '佰维存储', '688008': '澜起科技',
    '002371': '北方华创', '688012': '中微公司', '688072': '拓荆科技',
    '300604': '长川科技', '688120': '华海清科', '603690': '至纯科技',
    '002008': '大族激光',
    '002409': '雅克科技', '688268': '华特气体', '300666': '江丰电子',
    '688126': '沪硅产业',
    '603019': '中科曙光', '000977': '浪潮信息', '688256': '寒武纪',
    '688041': '海光信息', '688981': '中芯国际',
    '002916': '深南电路', '300476': '胜宏科技', '002384': '东山精密',
    '600183': '生益科技',
    '002156': '通富微电', '600584': '长电科技', '002185': '华天科技',
    '000636': '风华高科', '300408': '三环集团',
    '600110': '诺德股份', '688388': '嘉元科技',
}

AVOID_SECTORS = {
    '000651': '格力电器', '002032': '苏泊尔', '603288': '海天味业',
}

# ===== V9.0 工具函数 =====
def clean_volumes(closes, volumes):
    """
    V9.1: 修正成交量数据污染（部分数据源成交量被放大10^n倍）
    检测: 单日量 > 8x 正常中位数 → 尝试 /10, /100, /1000 找最佳匹配
    """
    if len(volumes) < 10:
        return volumes
    
    good = [v for v in volumes if v and 0 < v < 50000000]
    if not good:
        return volumes
    median = statistics.median(good)
    
    def fix_one(v):
        if not v or v <= median * 8:
            return v
        # 尝试 /10, /100, /1000，选最接近中位数的
        best_val, best_dist = v, float('inf')
        for div in [10, 100, 1000, 10000]:
            candidate = v / div
            if candidate <= 0:
                continue
            dist = abs(candidate - median) / median
            if dist < best_dist:
                best_dist = dist
                best_val = candidate
        # 只接受合理范围内(0.3x~3x中位数)的修正
        if 0.3 < best_val / median < 3:
            return best_val
        return v
    
    return [fix_one(v) for v in volumes]

def calc_ma(values, n):
    return sum(values[-n:]) / n if len(values) >= n else None

def trend_type(highs, lows, closes):
    """V9.0 HH+HL 趋势判断（不变）"""
    if len(highs) < 40:
        return 'unknown', 0
    h1, l1 = max(highs[-21:-1]), min(lows[-21:-1])
    h0, l0 = max(highs[-41:-21]), min(lows[-41:-21])
    slope = (closes[-1] - closes[-21]) / closes[-21] * 100 if len(closes) >= 21 else 0
    if h1 > h0 and l1 > l0:
        return '上升 HH+HL', slope
    elif h1 < h0 and l1 < l0:
        return '下降 LH+LL', slope
    else:
        return '震荡', slope

def vol_shrink_days(volumes):
    """连续缩量天数"""
    days = 0
    for i in range(-1, -10, -1):
        if abs(i) <= len(volumes) and volumes[i] < volumes[i-1]:
            days += 1
        else:
            break
    return days

def had_panic_drop(closes):
    """近5日是否有恐慌急跌"""
    for i in range(-5, -1):
        if abs(i+1) < len(closes):
            chg = (closes[i] - closes[i-1]) / closes[i-1] * 100
            if chg < -3:
                return True, chg, i
    if len(closes) >= 5:
        total = (closes[-3] - closes[-6]) / closes[-6] * 100 if len(closes) >= 6 else 0
        if total < -8:
            return True, total, -3
    return False, 0, 0

def had_big_rebound(closes):
    """急跌后是否有 >5% 的大反弹（买点已过）"""
    for i in range(-3, 0):
        if abs(i) < len(closes) and abs(i+1) < len(closes):
            chg = (closes[i] - closes[i+1]) / closes[i+1] * 100
            if chg > 5:
                return True
    return False

def is_accelerating(highs, closes, volumes, avg_vol):
    """检测加速（近5日有放量大阳）"""
    for i in range(-5, 0):
        if abs(i) < len(closes) and abs(i+1) < len(closes):
            chg = (closes[i] - closes[i-1]) / closes[i-1] * 100
            vol_ratio = volumes[i] / avg_vol if avg_vol else 0
            if chg > 3 and vol_ratio > 1.5:
                return True
    return False

# ===== V9.0 新增：支撑位识别 =====
def find_support_levels(lows, closes, volumes):
    """
    V9.0: 识别多个支撑位
    返回 [(支撑价格, 类型, 强度), ...]
    
    支撑类型:
      - 近期低点: 20日最低点
      - 中期低点: 60日最低点  
      - 前期平台: 价格密集区（20日内频率最高的价格区间）
    """
    supports = []
    
    # 1. 20日低点支撑
    low_20 = min(lows[-21:-1]) if len(lows) >= 21 else min(lows[:-1])
    supports.append((low_20, '20日低点', 3))
    
    # 2. 60日低点支撑
    if len(lows) >= 60:
        low_60 = min(lows[-61:-1])
        # 60日低点和20日低点不同才算独立支撑
        if abs(low_60 - low_20) / low_20 > 0.02:
            supports.append((low_60, '60日低点', 2))
    
    # 3. MA60均线支撑（趋势支撑）
    if len(closes) >= 60:
        ma60 = calc_ma(closes, 60)
        supports.append((ma60, 'MA60均线', 2))
    
    # 4. MA20均线支撑
    if len(closes) >= 20:
        ma20 = calc_ma(closes, 20)
        supports.append((ma20, 'MA20均线', 1))
    
    # 按强度排序
    supports.sort(key=lambda x: x[2], reverse=True)
    return supports

def calc_support_proximity(price, supports):
    """
    V9.0: 计算当前价格到最近支撑位的距离（%）
    返回 (最近支撑价格, 支撑类型, 距离%, 强度)
    """
    best = None
    best_dist = float('inf')
    for sup_price, sup_type, strength in supports:
        dist = abs(price - sup_price) / sup_price * 100
        if dist < best_dist:
            best_dist = dist
            best = (sup_price, sup_type, dist, strength)
    return best if best else (0, '无支撑', 99, 0)

# ===== V9.0 新增：波谷/波峰识别 =====
def wave_position(closes, highs, lows, volumes, supports):
    """
    V9.0: 波谷/波峰/波中 识别
    
    波谷条件:
      - 接近支撑位（<3%）
      - 缩量（供应衰竭）
      - 非加速区域
    
    波峰条件:
      - 远离支撑（>10%）或接近前高（<3%）
      - 放量或近期有加速
    
    返回: ('波谷'|'波峰'|'波中', 仓位建议, 详情)
    """
    price = closes[-1]
    
    # 找最近支撑
    nearest_sup_price, sup_type, sup_dist, sup_str = calc_support_proximity(price, supports)
    
    # 找距15日高点的距离
    high_15 = max(highs[-16:-1]) if len(highs) > 15 else max(highs[:-1])
    dist_from_high = (price - high_15) / high_15 * 100  # 负值=低于高点
    
    avg_vol_20 = sum(volumes[-20:]) / 20 if len(volumes) >= 20 else volumes[-1]
    vol_ratio = volumes[-1] / avg_vol_20
    
    accelerating = is_accelerating(highs, closes, volumes, avg_vol_20)
    shrink_days = vol_shrink_days(volumes)
    
    # --- 波谷判断 ---
    # 条件：接近支撑位（<5%）+ 缩量 + 非加速
    near_support = sup_dist < 5
    supply_exhausting = shrink_days >= 2 or vol_ratio < 0.8
    
    if near_support and supply_exhausting and not accelerating:
        pos_advice = '重仓 (波谷+供应衰竭)'
        if sup_dist < 2:
            pos_advice = '重仓 (波谷核心+强支撑)'
        return ('波谷', pos_advice, 
                f'距{sup_type}{sup_dist:.1f}% | 缩量{shrink_days}天 | 量比{vol_ratio:.2f}')
    
    # --- 波峰判断 ---
    # 条件：接近前高（<3%）或 加速中
    near_high = abs(dist_from_high) < 3
    high_vol = vol_ratio > 1.3
    
    if accelerating or (near_high and high_vol):
        pos_advice = '轻仓 (波峰+需求透支)'
        if accelerating:
            pos_advice = '轻仓 (加速中≈波峰)'
        return ('波峰', pos_advice,
                f'距15日高{dist_from_high:+.1f}% | 量比{vol_ratio:.2f}' + (' | ⚡加速中' if accelerating else ''))
    
    if near_high and not high_vol:
        return ('波峰附近', '谨慎 (接近前高但无量)',
                f'距15日高{dist_from_high:+.1f}% | 量比{vol_ratio:.2f} | 无量突破易假')
    
    # --- 波中 ---
    if dist_from_high < -8:
        return ('波中(偏谷)', '适中偏重',
                f'距15日高{dist_from_high:+.1f}% | 接近支撑区域')
    elif dist_from_high > -5:
        return ('波中(偏峰)', '适中偏轻',
                f'距15日高{dist_from_high:+.1f}% | 接近波峰区域')
    else:
        return ('波中', '适中',
                f'距15日高{dist_from_high:+.1f}%')

# ===== Step 3: V9.0 大盘排除法 =====
up_count = down_count = 0
for code, rows in all_data.items():
    rows.sort(key=lambda r: r['date'])
    if len(rows) >= 2:
        up_count += 1 if rows[-1]['close'] > rows[-2]['close'] else 0
        down_count += 1 if rows[-1]['close'] < rows[-2]['close'] else 0

up_ratio = up_count / (up_count + down_count) * 100 if (up_count + down_count) > 0 else 50

if up_ratio < 30:
    market_warning = "⚠️弱势"
elif up_ratio < 50:
    market_warning = "✅正常"
else:
    market_warning = "🔥强势"

print(f"\n大盘: 涨{up_count}/跌{down_count} 涨跌比{up_ratio:.0f}% {market_warning}")

# ===== Step 4: V9.0 扫描 =====
confirmed = []   # (信号类型, code, name, price, 关键参数, 波位, 仓位建议, 详情str)
watch = []       # 观察池
market_stats = {'上升': 0, '下降': 0, '震荡': 0}

for code, rows in all_data.items():
    rows.sort(key=lambda r: r['date'])
    closes = [r['close'] for r in rows]
    opens = [r['open'] for r in rows]
    highs = [r['high'] for r in rows]
    lows = [r['low'] for r in rows]
    volumes_raw = [r['volume'] for r in rows]
    volumes = clean_volumes(closes, volumes_raw)  # V9.1: 修正成交额污染
    
    if len(closes) < 60:  # V9.0: 需要60日数据（支撑位+均线）
        continue
    
    name = MAIN_SECTORS.get(code, code)
    is_mainline = code in MAIN_SECTORS
    
    # V9.0 F9: 碳基通缩过滤
    if code in AVOID_SECTORS:
        continue
    
    avg_vol_20 = sum(volumes[-20:]) / 20
    vol_ratio = volumes[-1] / avg_vol_20
    today_chg = (closes[-1] - opens[-1]) / opens[-1] * 100
    close_chg = (closes[-1] - closes[-2]) / closes[-2] * 100 if len(closes) >= 2 else 0
    
    # --- V9.0 趋势判断 ---
    trend, slope = trend_type(highs, lows, closes)
    market_stats[trend.split()[0]] = market_stats.get(trend.split()[0], 0) + 1
    
    # --- V9.0 支撑位识别 ---
    supports = find_support_levels(lows, closes, volumes)
    nearest_sup_price, sup_type, sup_dist, sup_str = calc_support_proximity(closes[-1], supports)
    
    # --- V9.0 波谷/波峰识别 ---
    wave, pos_advice, wave_detail = wave_position(closes, highs, lows, volumes, supports)
    
    # --- 加速检测 ---
    accelerating = is_accelerating(highs, closes, volumes, avg_vol_20)
    
    # --- 供应衰竭 ---
    shrink_days = vol_shrink_days(volumes)
    is_supply_exhausted = shrink_days >= 2 or vol_ratio < 0.7
    
    # --- 基础参数 ---
    high_15 = max(highs[-16:-1]) if len(highs) > 15 else max(highs[:-1])
    pb_15 = (closes[-1] - high_15) / high_15 * 100
    
    # 非上升趋势 → 只入观察池
    if not trend.startswith('上升'):
        if is_mainline:
            watch.append({
                'code': code, 'name': name, 'price': closes[-1],
                'trend': trend, 'pb_15': pb_15, 'wave': wave,
                'sup_type': sup_type, 'sup_dist': sup_dist,
                'reason': '趋势不符合',
                'detail': f'{trend} | 波位:{wave} | 距{sup_type}{sup_dist:.1f}%'
            })
        continue
    
    # 加速中不买入
    if accelerating:
        if is_mainline:
            watch.append({
                'code': code, 'name': name, 'price': closes[-1],
                'trend': trend, 'pb_15': pb_15, 'wave': '波峰(加速)',
                'sup_type': sup_type, 'sup_dist': sup_dist,
                'reason': '加速中不买',
                'detail': f'加速中 | 距{sup_type}{sup_dist:.1f}% | 等回调'
            })
        continue
    
    # ============================================
    # V9.0 B4 恐慌买点 ★★★ (最高优先级)
    # 改进: 急跌后必须在支撑位置缩量企稳
    # ============================================
    has_panic, panic_chg, panic_idx = had_panic_drop(closes)
    had_rebound = had_big_rebound(closes)
    
    b4_triggered = False
    b4_detail = ''
    
    if has_panic and not had_rebound and not accelerating:
        # V9.0: 必须靠近支撑位（<4%）才算恐慌买点
        if sup_dist < 4 and is_supply_exhausted:
            if closes[-1] > opens[-1]:  # 收阳
                b4_triggered = True
                b4_detail = (
                    f'恐慌跌{panic_chg:+.1f}%→距{sup_type}({nearest_sup_price:.2f}){sup_dist:.1f}%企稳 | '
                    f'缩量{shrink_days}天 | 量比{vol_ratio:.2f}'
                )
                confirmed.append({
                    'sig': 'B4★', 'code': code, 'name': name, 'price': closes[-1],
                    'pb_15': pb_15, 'vol_ratio': vol_ratio,
                    'wave': wave, 'pos_advice': pos_advice,
                    'is_mainline': is_mainline,
                    'detail': f'🔥恐慌企稳阳 | {b4_detail} | 波位:{wave}',
                    'priority': 1
                })
            elif is_mainline and is_supply_exhausted:
                watch.append({
                    'code': code, 'name': name, 'price': closes[-1],
                    'trend': trend, 'pb_15': pb_15, 'wave': wave,
                    'sup_type': sup_type, 'sup_dist': sup_dist,
                    'reason': '恐慌后等阳线',
                    'detail': f'恐慌跌{panic_chg:+.1f}%→距{sup_type}{sup_dist:.1f}%缩量{shrink_days}天 | 等收阳确认'
                })
        elif is_mainline and is_supply_exhausted:
            # 支撑不到但缩量，入观察
            watch.append({
                'code': code, 'name': name, 'price': closes[-1],
                'trend': trend, 'pb_15': pb_15, 'wave': wave,
                'sup_type': sup_type, 'sup_dist': sup_dist,
                'reason': f'恐慌但距支撑{sup_type}{sup_dist:.1f}%偏远',
                'detail': f'恐慌跌{panic_chg:+.1f}% | 缩量{shrink_days}天 | 距支撑{sup_type}{sup_dist:.1f}%'
            })
    
    # ============================================
    # V9.0 B2 中继买点 ★★★
    # 改进: 缩量回踩必须在支撑位附近
    # ============================================
    if not b4_triggered and not has_panic and is_mainline and not accelerating:
        # 核心条件：缩量 + 收阳 + 接近支撑位
        near_support = sup_dist < 5  # V9.0: 距支撑<5%
        pullback_ok = pb_15 < -2  # 至少回撤2%
        ma_ok = False
        ma5 = calc_ma(closes, 5)
        ma20 = calc_ma(closes, 20)
        ma60 = calc_ma(closes, 60)
        if ma5 and ma20 and ma60 and ma5 > ma20 > ma60:
            ma_ok = True
        
        if shrink_days >= 2 and closes[-1] > opens[-1] and pullback_ok and ma_ok and near_support:
            confirmed.append({
                'sig': 'B2★', 'code': code, 'name': name, 'price': closes[-1],
                'pb_15': pb_15, 'vol_ratio': vol_ratio,
                'wave': wave, 'pos_advice': pos_advice,
                'is_mainline': is_mainline,
                'detail': (
                    f'缩量回踩{sup_type}({nearest_sup_price:.2f})仅{sup_dist:.1f}% | '
                    f'回撤{pb_15:+.1f}% | 缩量{shrink_days}天 | 量比{vol_ratio:.2f} | 波位:{wave}'
                ),
                'priority': 2
            })
        elif shrink_days >= 2 and pullback_ok and ma_ok and not near_support:
            # 有缩量有回踩但不靠近支撑位 → 不符合简放原意
            watch.append({
                'code': code, 'name': name, 'price': closes[-1],
                'trend': trend, 'pb_15': pb_15, 'wave': wave,
                'sup_type': sup_type, 'sup_dist': sup_dist,
                'reason': f'缩量回踩但距支撑{sup_type}{sup_dist:.1f}%偏远',
                'detail': f'回撤{pb_15:+.1f}%缩量{shrink_days}天 | 支撑在{sup_type}{nearest_sup_price:.2f}(距{sup_dist:.1f}%)'
            })
    
    # ============================================
    # V9.0 B5 衰竭买点 ★★☆
    # ============================================
    if not b4_triggered and not has_panic and is_mainline and not accelerating:
        # 极度缩量 + 波谷位置 + 波动收窄
        extreme_shrink = shrink_days >= 3 and vol_ratio < 0.5
        range_shrink = (max(highs[-5:]) - min(lows[-5:])) / (max(highs[-10:-5]) - min(lows[-10:-5])) < 0.7 if len(highs) >= 10 else False
        
        if wave.startswith('波谷') and extreme_shrink and range_shrink:
            confirmed.append({
                'sig': 'B5', 'code': code, 'name': name, 'price': closes[-1],
                'pb_15': pb_15, 'vol_ratio': vol_ratio,
                'wave': wave, 'pos_advice': pos_advice,
                'is_mainline': True,
                'detail': (
                    f'波谷地量 | 缩量{shrink_days}天 | 量比{vol_ratio:.2f} | '
                    f'距{sup_type}{sup_dist:.1f}% | 波动收窄'
                ),
                'priority': 3
            })
    
    # ============================================
    # V9.0 B1 突破买点 ★☆☆ (弱势市场不触发)
    # ============================================
    if not b4_triggered and not has_panic and is_mainline and not accelerating and up_ratio >= 30:
        if vol_ratio > 1.5 and closes[-1] > high_15 and ma_ok:
            confirmed.append({
                'sig': 'B1', 'code': code, 'name': name, 'price': closes[-1],
                'pb_15': pb_15, 'vol_ratio': vol_ratio,
                'wave': '突破', 'pos_advice': '轻仓试错 (突破买点)',
                'is_mainline': True,
                'detail': (
                    f'放量突破15日高 | 量比{vol_ratio:.2f} | '
                    f'涨幅{today_chg:+.1f}% | 均线多头'
                ),
                'priority': 4
            })


# ===== Step 5: Output (V9.0 格式) =====
print(f"\n{'='*60}")
print(f"📊 A500 选股 | V9.0 支撑位+波谷波峰 | {latest} 收盘")
print(f"  简放3L体系 | 缩量≠买点 支撑位是前提 | 波谷重仓·波峰轻仓")
print(f"{'='*60}")

print(f"\n🏗️ 结构：↑上升{market_stats.get('上升',0)}只 ↔震荡{market_stats.get('震荡',0)}只 ↓下降{market_stats.get('下降',0)}只")

# 按优先级排序
confirmed.sort(key=lambda x: x['priority'])
main_confirmed = [c for c in confirmed if c['is_mainline']]
other_confirmed = [c for c in confirmed if not c['is_mainline']]

if main_confirmed:
    print(f"\n{'='*60}")
    print(f"🔥 已触发买点（主线，共{len(main_confirmed)}只）")
    print(f"{'='*60}")
    for c in main_confirmed:
        print(f"\n  [{c['sig']}] {c['code']} {c['name']}")
        print(f"  价格: {c['price']:.2f} | 回撤: {c['pb_15']:+.1f}% | 量比: {c['vol_ratio']:.2f}")
        print(f"  波位: {c['wave']} | 仓位: {c['pos_advice']}")
        print(f"  详情: {c['detail']}")
else:
    print(f"\n⚠️ 今日无主线买点触发")

# ===== V9.0 波谷波峰仓位一览 =====
print(f"\n{'='*60}")
print(f"🎯 V9.0 波谷波峰仓位联动（主线个股）")
print(f"{'='*60}")

# 统计主线个股的波位分布
wave_stats = defaultdict(list)
for code, rows in all_data.items():
    if code not in MAIN_SECTORS:
        continue
    rows.sort(key=lambda r: r['date'])
    closes = [r['close'] for r in rows]
    highs = [r['high'] for r in rows]
    lows = [r['low'] for r in rows]
    volumes_raw = [r['volume'] for r in rows]
    volumes = clean_volumes(closes, volumes_raw)  # V9.1: 修正成交额污染
    if len(closes) < 60:
        continue
    supports = find_support_levels(lows, closes, volumes)
    wave, pos_advice, _ = wave_position(closes, highs, lows, volumes, supports)
    wave_stats[wave].append((code, MAIN_SECTORS[code], closes[-1], pos_advice))

for wave_type in ['波谷', '波中(偏谷)', '波中', '波中(偏峰)', '波峰', '波峰附近']:
    if wave_type in wave_stats:
        items = wave_stats[wave_type]
        print(f"\n  📍 {wave_type} ({len(items)}只) — {items[0][3]}")
        for code, name, price, _ in items[:5]:
            print(f"    {code} {name} {price:.2f}")
        if len(items) > 5:
            print(f"    ... 还有{len(items)-5}只")

# ===== V9.0 观察池 =====
if watch:
    # 优先显示主线+有意义的观察
    main_watch = [w for w in watch if w['code'] in MAIN_SECTORS]
    if main_watch:
        print(f"\n{'='*60}")
        print(f"👀 观察池 — 等「需求出现」的放量阳线（共{len(main_watch)}只）")
        print(f"{'='*60}")
        for i, w in enumerate(main_watch[:10]):
            print(f"\n  [{i+1}] {w['code']} {w['name']} 价格:{w['price']:.2f}")
            print(f"  波位:{w['wave']} | {w['detail']}")

print(f"\n{'='*60}")
print("📖 V9.0 核心法则（简放深度学习）：")
print("  ① 缩量回踩支撑位 ← 支撑位是B2/B4的前提")
print("  ② 波谷（支撑+缩量）→ 重仓 | 波峰（加速+放量）→ 轻仓")
print("  ③ 加速不看 | 反弹>5%排除 | 前半小时不操作")
print("  ④ 看得见的利空不是利空 | 碳基通缩回避 | 非主线不追")
print(f"  ⑤ 波段 = 始于缩量(供应衰竭)→终于放量(需求透支)")

if main_confirmed:
    top = main_confirmed[0]
    print(f"\n  ✅ 首选: [{top['sig']}] {top['name']} — {top['pos_advice']}")
else:
    print(f"\n  ⏸️  无买点 ≠ 市场不好")
    print(f"  简放:「不调整就没有好的买点，忍耐是交易的一部分」")

conn.close()
