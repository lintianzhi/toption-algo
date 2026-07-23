import os
import sys

# Clear proxy environment variables to bypass broken system proxy configuration
for var in ['HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy', 'all_proxy', 'ALL_PROXY']:
    if var in os.environ:
        del os.environ[var]

import pandas as pd
import yfinance as yf
import matplotlib.pyplot as plt
import numpy as np

# Set font for macOS to display Chinese properly
plt.rcParams['font.sans-serif'] = ['Arial Unicode MS']
plt.rcParams['axes.unicode_minus'] = False

csv_file = 'QQQ.csv'
df = None

print("尝试从 Yahoo Finance 获取 QQQ 数据...")
try:
    qqq = yf.Ticker("QQQ")
    # Fetch from 2025 to 2026
    df_raw = qqq.history(start="2025-01-01", end="2026-12-31")
    if not df_raw.empty:
        df = df_raw.copy()
        print("成功从 Yahoo Finance 获取数据！")
    else:
        raise Exception("获取到的数据为空")
except Exception as e:
    print(f"\n由于网络或访问限制，无法通过接口获取数据 ({e})。")
    print(f"正在尝试读取本地 {csv_file} 文件...")
    if os.path.exists(csv_file):
        df = pd.read_csv(csv_file, index_col='Date', parse_dates=True)
        print("成功读取本地 CSV 文件！")
    else:
        print("\n❌ 找不到本地数据文件，且在线获取失败。")
        sys.exit(1)

# Ensure data is sorted by date ascending
df = df.sort_index()

# Calculate daily returns in percentage
df['Daily_Return'] = df['Close'].pct_change() * 100

# Separate by year
df_2025 = df[df.index.year == 2025].copy()
df_2026 = df[df.index.year == 2026].copy()

def calculate_continuous_returns(sub_df):
    returns = sub_df['Daily_Return'].dropna()
    if returns.empty:
        return []
    signs = np.sign(returns)
    # Group by consecutive identical signs
    groups = (signs != signs.shift()).cumsum()
    
    continuous_returns = []
    
    for _, group_indices in returns.groupby(groups):
        if len(group_indices) > 0:
            # Compounded return for the continuous run
            frac_returns = group_indices / 100.0
            compounded = (np.prod(1 + frac_returns) - 1) * 100
            continuous_returns.append(compounded)
            
    return continuous_returns

print("正在计算连续涨跌幅...")
cont_2025 = calculate_continuous_returns(df_2025)
cont_2026 = calculate_continuous_returns(df_2026)

print("正在生成图表...")
fig, axes = plt.subplots(2, 2, figsize=(16, 12))

bins_daily = 50
bins_cont = 50

# Daily returns 2025
if not df_2025.empty:
    axes[0, 0].hist(df_2025['Daily_Return'].dropna(), bins=bins_daily, color='skyblue', edgecolor='black', alpha=0.8)
axes[0, 0].set_title('2025年 QQQ 每日涨跌幅分布', fontsize=14)
axes[0, 0].set_xlabel('涨跌幅 (%)', fontsize=12)
axes[0, 0].set_ylabel('天数', fontsize=12)
axes[0, 0].grid(axis='y', alpha=0.5)

# Daily returns 2026
if not df_2026.empty:
    axes[0, 1].hist(df_2026['Daily_Return'].dropna(), bins=bins_daily, color='skyblue', edgecolor='black', alpha=0.8)
axes[0, 1].set_title('2026年 QQQ 每日涨跌幅分布', fontsize=14)
axes[0, 1].set_xlabel('涨跌幅 (%)', fontsize=12)
axes[0, 1].set_ylabel('天数', fontsize=12)
axes[0, 1].grid(axis='y', alpha=0.5)

# Continuous returns 2025
if cont_2025:
    axes[1, 0].hist(cont_2025, bins=bins_cont, color='lightcoral', edgecolor='black', alpha=0.8)
axes[1, 0].set_title('2025年 QQQ 连续涨跌幅分布', fontsize=14)
axes[1, 0].set_xlabel('连续涨跌幅 (%)', fontsize=12)
axes[1, 0].set_ylabel('次数', fontsize=12)
axes[1, 0].grid(axis='y', alpha=0.5)

# Continuous returns 2026
if cont_2026:
    axes[1, 1].hist(cont_2026, bins=bins_cont, color='lightcoral', edgecolor='black', alpha=0.8)
axes[1, 1].set_title('2026年 QQQ 连续涨跌幅分布', fontsize=14)
axes[1, 1].set_xlabel('连续涨跌幅 (%)', fontsize=12)
axes[1, 1].set_ylabel('次数', fontsize=12)
axes[1, 1].grid(axis='y', alpha=0.5)

plt.tight_layout()
output_file = os.path.join(os.getcwd(), 'qqq_analysis.png')
plt.savefig(output_file, dpi=300)
print(f"统计图表已成功保存至: {output_file}")
