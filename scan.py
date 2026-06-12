#!/usr/bin/env python3
"""
A500 选股扫描 V9.2 — 结构优先：走势形态 > 百分比数字
简放体系：「逻辑选股·量价择时」

V9.2 重构:
  🔧 波位判断：结构波谷(有序回撤+缩量反转) > 支撑波谷 > 波中
  🔧 加速检测：波段涨幅+角度变陡+暴拉+量能，区分加速vs突破
  🔧 底部质量：评估波段低点(缩量企稳/放量反转)
  🔧 回撤性格：有序缩量下跌 vs 混乱放量砸盘
  🔧 成交量清洗：自动检测并修正数据污染

用法: python3 scan_a500_buy.py
"""
import sqlite3, subprocess, sys, statistics
from datetime import datetime, date, timedelta
from collections import defaultdict

DB = '/home/zhfuyi/astock_a500.db'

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
    subprocess.run(['python3', '-u', '/home/zhfuyi/download_a500.py'],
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

# ===== V9.2 新增：结构分析 =====
def swing_low_quality(lows, closes, volumes, lookback=15):
    """
    V9.2: 评估最近一个波段低点的质量
    返回: (质量评分, 低点价格, 低点日期索引)
      3 = 缩量企稳+放量反转(最优)
      2 = 缩量企稳
      1 = 放量砸出的低点
      0 = 无明确低点
    """
    if len(lows) < lookback:
        return 0, lows[-1], -1
    
    # 找近lookback日最低点
    low_idx = -1
    low_price = float('inf')
    for i in range(-lookback, -1):
        if lows[i] < low_price:
            low_price = lows[i]
            low_idx = i
    
    if low_idx == -1:
        return 0, low_price, -1
    
    # 评分
    score = 1  # 至少有一个低点
    
    # 加分1: 低点处缩量（供应衰竭）
    low_vol = volumes[low_idx]
    avg_vol_before = sum(volumes[low_idx-5:low_idx]) / 5 if abs(low_idx) >= 5 else low_vol
    if low_vol < avg_vol_before * 0.8:
        score += 1  # 缩量企稳
    
    # 加分2: 低点后有放量阳线（需求出现）
    if abs(low_idx) >= 3:
        post_vols = volumes[low_idx+1:min(low_idx+5, 0) or None]
        post_closes = closes[low_idx+1:min(low_idx+5, 0) or None]
        if post_vols and post_closes:
            if max(post_vols) > avg_vol_before * 1.3 and post_closes[-1] > closes[low_idx]:
                score += 1  # 放量反转
    
    return min(score, 3), low_price, low_idx

def pullback_character(highs, lows, closes, volumes):
    """
    V9.2: 评估从最高点回撤的"性格"
    返回: 'orderly'(有序缩量下跌) | 'chaotic'(混乱放量砸) | 'neutral'
    """
    if len(highs) < 20:
        return 'neutral', 0
    
    # 找近20日最高点
    peak_idx = -1
    peak_price = 0
    for i in range(-20, -1):
        if highs[i] > peak_price:
            peak_price = highs[i]
            peak_idx = i
    
    if peak_idx == -1:
        return 'neutral', 0
    
    # 从高点到现在的下跌段
    decline_volumes = volumes[peak_idx+1:] if peak_idx < -1 else volumes[-5:]
    pre_peak_volumes = volumes[peak_idx-5:peak_idx] if abs(peak_idx) >= 5 else volumes[:peak_idx]
    
    avg_decline = sum(decline_volumes) / len(decline_volumes) if decline_volumes else volumes[-1]
    avg_pre = sum(pre_peak_volumes) / len(pre_peak_volumes) if pre_peak_volumes else avg_decline
    vol_ratio = avg_decline / avg_pre if avg_pre else 1
    
    # 波幅判断
    peak_to_now = (closes[-1] - peak_price) / peak_price * 100
    recent_range = max(highs[-5:]) - min(lows[-5:])
    avg_range = sum(highs[i] - lows[i] for i in range(-10, -1)) / 9 if len(highs) >= 10 else recent_range
    
    is_chaotic = recent_range > avg_range * 1.8  # 近期波动显著放大
    is_orderly = vol_ratio < 0.9 and not is_chaotic  # 缩量且不乱跳
    
    if is_chaotic:
        return 'chaotic', vol_ratio
    elif is_orderly:
        return 'orderly', vol_ratio
    else:
        return 'neutral', vol_ratio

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
    """
    V9.2: 区分加速 vs 突破 — 看波段位置而非单日涨幅
    
    加速 = 一波上升末期（卖点）:
      - 波段已累计大涨(>25%)
      - K线角度变陡(近5日涨幅远超前期)
      - 出现连续大阳或单日暴拉(>8%)
      - 量能见顶或递减
    
    突破 = 一波上升初期（可买）:
      - 前期横盘或微跌
      - 首次放量突破关键位
      - 累计涨幅不大
    """
    if len(closes) < 20:
        return False, 'insufficient_data'
    
    # 1. 波段累计涨幅（从近20日低点到高点）
    slice_lows = lows[-21:-1] if len(lows) >= 21 else lows[:-1]
    low_20_price = min(slice_lows)
    high_20 = max(highs[-21:-1]) if len(highs) >= 21 else highs[-1]
    total_run = (high_20 - low_20_price) / low_20_price * 100
    
    # 2. K线角度（近5日平均涨速 vs 前期5日）
    recent_5_chg = sum(abs((closes[i]-closes[i-1])/closes[i-1]*100) for i in range(-5, 0)) / 5
    prior_5_chg = sum(abs((closes[i]-closes[i-1])/closes[i-1]*100) for i in range(-10, -5)) / 5
    steepening = recent_5_chg > prior_5_chg * 1.5 and recent_5_chg > 2.5
    
    # 3. 暴拉检测（单日>8%或连续3日累计>15%）
    has_surge = False
    for i in range(-5, 0):
        if abs(i+1) < len(closes):
            chg = (closes[i] - closes[i-1]) / closes[i-1] * 100
            if chg > 8:
                has_surge = True
                break
    if not has_surge:
        surge_3d = (closes[-1] - closes[-4]) / closes[-4] * 100 if len(closes) >= 4 else 0
        if surge_3d > 15:
            has_surge = True
    
    # 4. 量能状态
    vol_trend = volumes[-1] / (sum(volumes[-6:-1])/5) if len(volumes) >= 6 else 1
    
    # 综合判断
    accel_score = 0
    if total_run > 25: accel_score += 2  # 波段涨幅大
    elif total_run > 15: accel_score += 1
    if steepening: accel_score += 2      # K线角度在变陡
    if has_surge: accel_score += 2       # 出现暴拉
    if vol_trend > 2: accel_score += 1   # 量能暴增（高潮）
    if vol_trend < 0.7: accel_score += 1 # 量能萎缩（跟不上）
    
    is_accel = accel_score >= 4
    
    return is_accel, {
        'total_run': f'{total_run:.0f}%',
        'steepening': steepening,
        'has_surge': has_surge,
        'vol_trend': f'{vol_trend:.1f}x',
        'score': accel_score
    }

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

# ===== V9.2 重构：波谷/波峰识别（结构优先，数字辅助）=====
def wave_position(closes, highs, lows, volumes, supports):
    """
    V9.2: 波位识别 — 走势结构 > 百分比距离
    
    波谷判断（三个层次）:
      🥇 结构波谷 = 有序缩量回踩 + 波段低点质量≥2 + 非加速
      🥈 支撑波谷 = 接近支撑(<5%) + 缩量 + 非加速
      🥉 数字波中 = 距前高距离分档（V9.0 保留）
    
    波峰判断:
      - 加速中 或 接近前高+放量
    """
    price = closes[-1]
    
    # 基础数据
    nearest_sup_price, sup_type, sup_dist, sup_str = calc_support_proximity(price, supports)
    high_15 = max(highs[-16:-1]) if len(highs) > 15 else max(highs[:-1])
    dist_from_high = (price - high_15) / high_15 * 100
    
    avg_vol_20 = sum(volumes[-20:]) / 20 if len(volumes) >= 20 else volumes[-1]
    vol_ratio = volumes[-1] / avg_vol_20
    accelerating, accel_info = is_accelerating(highs, closes, volumes, avg_vol_20)
    shrink_days = vol_shrink_days(volumes)
    
    # --- V9.2: 结构质量评估 ---
    sw_quality, sw_price, sw_idx = swing_low_quality(lows, closes, volumes)
    pullback_type, pb_vol_ratio = pullback_character(highs, lows, closes, volumes)
    
    # --- 波峰判断（不可买区域）---
    near_high = abs(dist_from_high) < 3
    high_vol = vol_ratio > 1.3
    
    if accelerating or (near_high and high_vol):
        advice = '轻仓 (加速中≈波峰)' if accelerating else '轻仓 (波峰+需求透支)'
        detail = f'距15日高{dist_from_high:+.1f}% | 量比{vol_ratio:.2f}'
        if accelerating:
            detail += ' | ⚡加速中'
        return ('波峰', advice, detail)
    
    if near_high and not high_vol:
        return ('波峰附近', '谨慎 (接近前高但无量)',
                f'距15日高{dist_from_high:+.1f}% | 量比{vol_ratio:.2f} | 无量突破易假')
    
    # --- V9.2: 结构波谷（最高优先级）---
    # 条件：有序回撤 + 缩量企稳 + 供应衰竭
    if (pullback_type == 'orderly' and sw_quality >= 2 and not accelerating
        and shrink_days >= 2 and vol_ratio < 1.0):
        quality_label = ['', '放量低点', '缩量企稳', '缩量企稳+放量反转'][sw_quality]
        advice = '重仓 (结构波谷+供应衰竭)' if sw_quality >= 3 else '重仓 (结构波谷)'
        detail = (f'{pullback_type}回撤 | {quality_label}@{sw_price:.1f} | '
                  f'缩量{shrink_days}天 | 量比{vol_ratio:.2f}')
        return ('波谷', advice, detail)
    
    # --- 支撑波谷（次优先级）---
    if sup_dist < 5 and shrink_days >= 2 and vol_ratio < 0.8 and not accelerating:
        return ('波谷', '重仓 (支撑波谷)',
                f'距{sup_type}{sup_dist:.1f}% | 缩量{shrink_days}天 | 量比{vol_ratio:.2f}')
    
    # --- 波中（结构辅助分级）---
    if dist_from_high < -12:
        # 深回撤区
        if pullback_type == 'orderly' and sw_quality >= 2:
            return ('波中(偏谷)', '适中偏重 (有序回撤)',
                    f'距高{dist_from_high:+.1f}% | {pullback_type} | {["","放量","缩量企稳","缩量反转"][sw_quality]}')
        else:
            return ('波中(偏谷)', '适中偏重',
                    f'距高{dist_from_high:+.1f}%')
    elif dist_from_high < -5:
        if pullback_type == 'chaotic':
            return ('波中', '谨慎 (波动剧烈)',
                    f'距高{dist_from_high:+.1f}% | ⚠️混乱波动')
        return ('波中', '适中', f'距高{dist_from_high:+.1f}%')
    else:
        return ('波中(偏峰)', '适中偏轻',
                f'距高{dist_from_high:+.1f}% | 接近波峰区域')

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
    accelerating, accel_info = is_accelerating(highs, closes, volumes, avg_vol_20)
    
    # --- 供应衰竭 ---
    shrink_days = vol_shrink_days(volumes)
    is_supply_exhausted = shrink_days >= 2 and vol_ratio < 0.7  # V9.2
    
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
    # V9.2 B4 恐慌买点 ★★★ (结构优先)
    # 条件: 恐慌急跌 + 有序回撤 + 低点质量≥2 + 近支撑 + 收阳/缩量企稳
    # 不再用机械"反弹>5%排除"——看的是结构而非百分比
    # ============================================
    has_panic, panic_chg, panic_idx = had_panic_drop(closes)
    
    # V9.2: 计算结构质量（用于B4判断）
    _sw_quality, _sw_price, _ = swing_low_quality(lows, closes, volumes)
    _pullback_type, _ = pullback_character(highs, lows, closes, volumes)
    
    b4_triggered = False
    b4_detail = ''
    
    # V9.2: 取消 had_big_rebound 机械排除
    # 改为看回撤性格和底部质量
    pullback_ok = _pullback_type in ('orderly', 'neutral')
    swing_ok = _sw_quality >= 2
    structure_ok = pullback_ok and swing_ok
    
    if has_panic and not accelerating and structure_ok:
        # V9.2: 靠近支撑位或波段低点质量高
        if sup_dist < 4 and is_supply_exhausted:
            if closes[-1] > opens[-1]:  # 收阳确认
                b4_triggered = True
                quality_label = ['','放量','缩量企稳','缩量反转'][_sw_quality]
                b4_detail = (
                    f'恐慌跌{panic_chg:+.1f}%→{_pullback_type}回撤→{quality_label}@{_sw_price:.1f} | '
                    f'距{sup_type}{sup_dist:.1f}% | 缩量{shrink_days}天 | 量比{vol_ratio:.2f}'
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
                    'detail': (f'{_pullback_type}回撤 | 恐慌跌{panic_chg:+.1f}% | '
                              f'距{sup_type}{sup_dist:.1f}%缩量{shrink_days}天 | 等收阳确认')
                })
        elif is_mainline and is_supply_exhausted and _sw_quality >= 2:
            ql = ['','放量','缩量企稳','缩量反转']
            watch.append({
                'code': code, 'name': name, 'price': closes[-1],
                'trend': trend, 'pb_15': pb_15, 'wave': wave,
                'sup_type': sup_type, 'sup_dist': sup_dist,
                'reason': f'{_pullback_type}回撤+{ql[_sw_quality]}(距支撑{sup_dist:.1f}%)',
                'detail': f'恐慌跌{panic_chg:+.1f}% | {_pullback_type} | 缩量{shrink_days}天 | 距{sup_type}{sup_dist:.1f}%'
            })
    elif has_panic and _pullback_type == 'chaotic' and is_mainline:
        watch.append({
            'code': code, 'name': name, 'price': closes[-1],
            'trend': trend, 'pb_15': pb_15, 'wave': wave,
            'sup_type': sup_type, 'sup_dist': sup_dist,
            'reason': '混乱波动不适合B4',
            'detail': f'恐慌跌{panic_chg:+.1f}% | ⚠️混乱波动({_pullback_type}) | 等企稳'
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
        
        if shrink_days >= 3 and closes[-1] > opens[-1] and pullback_ok and ma_ok and near_support:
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
        elif shrink_days >= 3 and pullback_ok and ma_ok and not near_support:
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
print(f"📊 A500 选股 | V9.2 结构优先 | {latest} 收盘")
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
print("📖 V9.2 核心法则（简放深度学习·结构优先）：")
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
