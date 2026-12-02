#!/usr/bin/env python3
"""
Telegram Config Bot - 独立配置管理工具
通过 Telegram Inline Keyboard 可视化编辑 config/config.yaml
独立于交易主程序运行，需要单独的 Bot Token
"""

import os
import sys
import yaml
import shutil
import glob
import fcntl
import logging
import shlex
import re
from datetime import datetime

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import Conflict
from telegram.ext import (
    ApplicationBuilder, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)

# ─── Paths ───
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
CONFIG_PATH = os.path.join(BASE_DIR, 'config', 'config.yaml')
BACKUP_DIR = os.path.join(BASE_DIR, 'config', 'backups')
TOKEN_FILE = os.path.join(BASE_DIR, '.tokens.env')
LOCK_FILE = os.path.join(BASE_DIR, 'data', 'config_bot.lock')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('ConfigBot')
# httpx logs Telegram request URLs, which contain the bot token.
logging.getLogger('httpx').setLevel(logging.WARNING)


def load_local_environment(path=TOKEN_FILE):
    """Load TOPTION_* values from the local env file without executing it."""
    if not os.path.exists(path):
        return False

    with open(path, 'r', encoding='utf-8') as env_file:
        for line_number, raw_line in enumerate(env_file, start=1):
            line = raw_line.strip()
            if not line or line.startswith('#'):
                continue
            if '=' not in line:
                logger.warning(f"Ignoring invalid env line {line_number} in {path}")
                continue

            key, raw_value = line.split('=', 1)
            key = key.strip()
            if not key.startswith('TOPTION_'):
                continue

            try:
                parts = shlex.split(raw_value, comments=True, posix=True)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid value for {key} on line {line_number} of {path}: {exc}"
                ) from exc

            value = ' '.join(parts) if parts else ''
            os.environ.setdefault(key, value)

    return True


def acquire_instance_lock(path=LOCK_FILE):
    """Prevent two config bot pollers from running in the same deployment."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lock_file = open(path, 'w', encoding='utf-8')
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        lock_file.close()
        raise RuntimeError(
            f"另一个 Config Bot 实例正在运行（锁文件：{path}）"
        ) from exc

    lock_file.write(str(os.getpid()))
    lock_file.flush()
    return lock_file


async def error_handler(update, context):
    """Report polling conflicts clearly instead of an unhandled traceback."""
    if isinstance(context.error, Conflict):
        logger.critical(
            "Telegram polling conflict: this bot token is already being used "
            "by another Config Bot instance. Stop the other process/server."
        )
        return
    logger.error(
        "Unhandled Config Bot error",
        exc_info=(type(context.error), context.error, context.error.__traceback__),
    )


# ══════════════════════════════════════════
#  YAML Helpers
# ══════════════════════════════════════════

def load_config():
    with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
        cfg = yaml.safe_load(f)
    # Older server configs can be edited without manually migrating each tier.
    strategy = cfg.get('strategy', {})
    strategy.setdefault('entry', {}).setdefault('rise_reduction', {
        'enabled': False,
        'rules': [{'rise_pct': 0.5, 'reduce_qty': 1},
                  {'rise_pct': 1.0, 'reduce_qty': 2},
                  {'rise_pct': 1.5, 'reduce_qty': 3},
                  {'rise_pct': 2.0, 'reduce_qty': 4}],
    })
    strategy.setdefault('assignment', {}).setdefault('hold_instead_of_roll_itm_pct', 0.02)
    from strategy.entry_policy import DEFAULT_DIP_RULES
    strategy['entry'].setdefault('dip_increase', {
        'enabled': False, 'rules': [dict(r) for r in DEFAULT_DIP_RULES]})
    for tier in strategy.get('entry', {}).get('tiers', []):
        tier.setdefault('max_sp_qty', tier['qty'])
    strategy['entry'].setdefault('min_interval_minutes', 5)
    prot = strategy['entry'].setdefault('protection', {})
    prot.setdefault('enabled', False)
    prot.setdefault('lookback_trading_days', 3)
    prot.setdefault('daily_drop_pct', 2.0)
    from strategy.atr_policy import DEFAULTS
    atr = cfg.setdefault('atr_management', {})
    for key, value in DEFAULTS.items():
        atr.setdefault(key, list(value) if isinstance(value, list) else value)
    return cfg


def save_config(data):
    """Save config with auto-backup before write."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    backup = os.path.join(BACKUP_DIR, f'config_{ts}.yaml')
    shutil.copy2(CONFIG_PATH, backup)
    with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
    logger.info(f"Config saved (auto-backup: {os.path.basename(backup)})")


def get_val(data, path):
    """Get nested value by dot-path, e.g. 'strategy.entry.dte'"""
    for k in path.split('.'):
        data = data[int(k)] if isinstance(data, list) else data[k]
    return data


def set_val(data, path, value):
    """Set nested value by dot-path."""
    keys = path.split('.')
    for k in keys[:-1]:
        data = data[int(k)] if isinstance(data, list) else data[k]
    last = keys[-1]
    if isinstance(data, list):
        data[int(last)] = value
    else:
        data[last] = value


def parse_value(text, vtype):
    """Parse and validate user input by expected type."""
    text = text.strip()
    if vtype == 'symbols':
        return list(dict.fromkeys(s.upper() for s in text.replace(',', ' ').split())) if text not in ('[]', '-') else []
    if vtype == 'positive_int':
        value = int(text)
        if value < 1:
            raise ValueError('Must be a positive integer')
        return value
    if vtype == 'positive_float':
        value = float(text)
        if not 0 < value < float('inf'):
            raise ValueError('Must be positive and finite')
        return value
    if vtype == 'nonnegative_float':
        value = float(text)
        if not 0 <= value < float('inf'):
            raise ValueError('Must be finite and non-negative')
        return value
    if vtype == 'int':
        return int(text)
    elif vtype == 'float':
        return float(text)
    elif vtype == 'bool':
        return text.lower() in ('true', '1', 'yes', 'on', '是')
    return text


# ══════════════════════════════════════════
#  Field Definitions (Editable Registry)
# ══════════════════════════════════════════

CATS = {
    'atr': {
        'icon': '📐', 'name': 'ATR 独立持仓管理',
        'fields': [
            ('atr_management.enabled', '启用 ATR', 'bool'),
            ('atr_management.symbols', '白名单（QQQ, QQQ.CALL, TSM.PUT）', 'symbols'),
            ('atr_management.min_dte', '期权 DTE 必须大于', 'positive_int'),
            ('atr_management.atr_period', 'ATR 周期', 'positive_int'),
            ('atr_management.initial_stop_atr', '初始止损 ATR 倍数', 'positive_float'),
            ('atr_management.trailing_exit_atr', '跟踪退出 ATR 倍数', 'positive_float'),
            ('atr_management.max_spread_pct', '最大买卖价差 (%)', 'positive_float'),
            ('atr_management.order_timeout_seconds', '平仓挂单超时秒数', 'positive_float'),
        ],
    },
    'rise': {
        'icon': '📉', 'name': '上涨扣减 Entry',
        'fields': [('strategy.entry.rise_reduction.enabled', '启用上涨扣减', 'bool')],
        'array': (
            'strategy.entry.rise_reduction.rules', '上涨扣减阶梯',
            [('rise_pct', '涨幅阈值%(0.5=0.5%)', 'float'),
             ('reduce_qty', '扣减张数', 'int')],
            lambda i, r: f"#{i+1} 涨幅≥{r['rise_pct']}% → 目标减少{r['reduce_qty']}张",
        ),
    },
    'dip_capacity': {
        'icon': '📊', 'name': '下跌增加额度',
        'fields': [('strategy.entry.dip_increase.enabled', '启用下跌增加额度', 'bool')],
        'array': (
            'strategy.entry.dip_increase.rules', '下跌额度阶梯（不累加）',
            [('drop_pct', '跌幅阈值%', 'float'), ('increase_qty', '增加额度张数', 'int')],
            lambda i, r: f"#{i+1} 跌幅≥{r['drop_pct']}% → 额度增加{r['increase_qty']}张",
        ),
    },
    'entry': {
        'icon': '📈', 'name': '开仓 Entry',
        'fields': [
            ('strategy.entry.dte',                         'DTE 到期天数',    'int'),
            ('strategy.entry.min_interval_minutes', '开仓间隔（分钟，0关闭）', 'nonnegative_float'),
            ('strategy.entry.protection.enabled', '急跌暂停新增 SP（不影响 Roll）', 'bool'),
            ('strategy.entry.protection.lookback_trading_days', '回看交易日数', 'int'),
            ('strategy.entry.protection.daily_drop_pct', '单日急跌阈值 (%)', 'float'),
        ],
        'array': (
            'strategy.entry.tiers', 'VXN 分档',
            [('vxn_min', '下限', 'float'), ('vxn_max', '上限', 'float'),
             ('qty', '手数', 'int'), ('otm_pct', 'OTM%', 'float'),
             ('max_sp_qty', '该VXN档最终总额度上限', 'int')],
            lambda i, t: f"#{i+1} VXN {t['vxn_min']}~{t['vxn_max']} → {t['qty']}手, OTM {t['otm_pct']}, 总额度上限 {t.get('max_sp_qty', '规则上限')}",
        ),
    },
    'roll': {
        'icon': '🔄', 'name': '移仓 Roll',
        'fields': [
            ('strategy.roll.enabled',          '启用移仓',       'bool'),
            ('strategy.roll.stop_before_close_minutes', '收盘前停止分钟', 'int'),
            ('strategy.roll.trigger_itm_pct',  'ITM 触发%',     'float'),
            ('strategy.roll.max_itm_pct',      'Roll允许ITM%',  'float'),
            ('strategy.roll.max_days_out',     '最远天数',       'int'),
            ('strategy.roll.target_credit',    '目标净权利金',   'float'),
            ('strategy.roll.allow_debit',      '最大净支出',     'float'),
        ],
    },
    'close': {
        'icon': '💰', 'name': '平仓 Close',
        'fields': [
            ('strategy.close.take_profit.enabled',              '止盈',           'bool'),
            ('strategy.close.take_profit.outside_rth',          '盘前盘后仅止盈', 'bool'),
            ('strategy.close.take_profit.min_profit_pct',       '止盈收益率',     'float'),
            ('strategy.close.take_profit.max_price',            '止盈价格上限',   'float'),
            ('strategy.close.stop_loss.enabled',                '止损',           'bool'),
            ('strategy.close.stop_loss.max_delta',              '止损 Delta',     'float'),
            ('strategy.close.time_exit.enabled',                '时间退出',       'bool'),
            ('strategy.close.time_exit.minutes_before_close',   '收盘前N分钟',   'int'),
        ],
    },
    'assign': {
        'icon': '🛡️', 'name': '行权 Assignment',
        'fields': [
            ('strategy.assignment.max_held_stock_lots',     '最大持股手数',   'int'),
            ('strategy.assignment.always_roll_within_dte',  '强制Roll天数',   'int'),
            ('strategy.assignment.hold_instead_of_roll_itm_pct', '期限内免Roll实值比例(0.02=2%)', 'float'),
        ],
    },
    'exec': {
        'icon': '⚡', 'name': '执行 Execution',
        'fields': [
            ('strategy.execution.algo_wait_seconds',    '追单等待(秒)',   'int'),
            ('strategy.execution.max_chase_attempts',   '最大追单次数',   'int'),
            ('strategy.execution.max_bid_ask_spread',   '最大价差($)',    'float'),
        ],
    },
}


def find_field_type(path):
    """Find the expected type for a field path."""
    for cat in CATS.values():
        for p, _, ft in cat.get('fields', []):
            if p == path:
                return ft
        if 'array' in cat:
            arr_path, _, item_fields, _ = cat['array']
            for f, _, ft in item_fields:
                if path.startswith(arr_path + '.') and path.endswith('.' + f):
                    return ft
    return 'str'


# ══════════════════════════════════════════
#  Auth
# ══════════════════════════════════════════

def get_allowed_users():
    try:
        raw = os.environ.get('TOPTION_TELEGRAM_ALLOWED_USERS', '')
        return set(
            int(uid)
            for uid in raw.replace(',', ' ').split()
            if uid
        )
    except ValueError:
        logger.error("TOPTION_TELEGRAM_ALLOWED_USERS contains a non-numeric UID.")
        return set()


async def check_auth(update: Update) -> bool:
    user = update.effective_user
    if not user or user.id not in get_allowed_users():
        msg = "⛔ 未授权"
        if update.callback_query:
            await update.callback_query.answer(msg, show_alert=True)
        elif update.message:
            await update.message.reply_text(msg)
        return False
    return True


# ══════════════════════════════════════════
#  Menu Builders
# ══════════════════════════════════════════

def build_main_menu():
    buttons = []
    for key, cat in CATS.items():
        buttons.append([InlineKeyboardButton(f"{cat['icon']} {cat['name']}", callback_data=f'c:{key}')])
    buttons.append([
        InlineKeyboardButton('📋 查看配置', callback_data='show'),
        InlineKeyboardButton('💾 备份', callback_data='bak'),
    ])
    buttons.append([InlineKeyboardButton('⏪ 恢复备份', callback_data='rst')])
    return '⚙️ *配置管理*\n选择要编辑的模块：', InlineKeyboardMarkup(buttons)


def build_category_menu(cat_key):
    cfg = load_config()
    cat = CATS[cat_key]
    lines = [f"{cat['icon']} *{cat['name']}*\n"]
    buttons = []

    for path, name, ftype in cat['fields']:
        try:
            val = get_val(cfg, path)
        except (KeyError, IndexError, TypeError):
            val = '⚠️ N/A'
        display_path = path.replace('.', '/')
        if path == 'atr_management.symbols':
            lines.append(f"• 白名单: `{', '.join(val) or '(empty)'}`")
            buttons.append([
                InlineKeyboardButton('➕ 增加白名单', callback_data='atr_symbols:add'),
                InlineKeyboardButton('➖ 移除白名单', callback_data='atr_symbols:remove'),
            ])
        elif ftype == 'bool':
            icon = '✅' if val else '❌'
            lines.append(f"{icon} {name}\n  └ `{display_path}`")
            action_text = f"🔴 关闭 {name}" if val else f"🟢 开启 {name}"
            buttons.append([InlineKeyboardButton(action_text, callback_data=f't:{path}')])
        else:
            lines.append(f"• {name}: `{val}`\n  └ `{display_path}`")
            buttons.append([InlineKeyboardButton(f"✏️ {name}: {val}", callback_data=f'e:{path}')])

    if 'array' in cat:
        arr_path, arr_label, _, _ = cat['array']
        buttons.append([InlineKeyboardButton(f"📊 {arr_label} →", callback_data=f'al:{cat_key}')])

    buttons.append([InlineKeyboardButton('⬅️ 返回', callback_data='m')])
    return '\n'.join(lines), InlineKeyboardMarkup(buttons)


def build_array_list(cat_key):
    cfg = load_config()
    cat = CATS[cat_key]
    arr_path, arr_label, _, fmt = cat['array']
    items = get_val(cfg, arr_path)

    lines = [f"📊 *{arr_label}* ({len(items)} 条)\n"]
    buttons = []

    for i, item in enumerate(items):
        lines.append(fmt(i, item))
        buttons.append([InlineKeyboardButton(f"✏️ #{i+1}", callback_data=f'ai:{cat_key}:{i}')])

    buttons.append([
        InlineKeyboardButton('➕ 添加', callback_data=f'aa:{cat_key}'),
        InlineKeyboardButton('⬅️ 返回', callback_data=f'c:{cat_key}'),
    ])
    return '\n'.join(lines), InlineKeyboardMarkup(buttons)


def build_array_item(cat_key, idx):
    cfg = load_config()
    cat = CATS[cat_key]
    arr_path, arr_label, item_fields, _ = cat['array']
    items = get_val(cfg, arr_path)

    if idx >= len(items):
        return "❌ 索引越界", InlineKeyboardMarkup([[InlineKeyboardButton('⬅️ 返回', callback_data=f'al:{cat_key}')]])

    item = items[idx]
    lines = [f"📊 *{arr_label} #{idx+1}*\n"]
    buttons = []

    for field, name, ftype in item_fields:
        val = item.get(field, 'N/A')
        full_path = f"{arr_path}.{idx}.{field}"
        display_path = full_path.replace('.', '/')
        lines.append(f"• {name}: `{val}`\n  └ `{display_path}`")
        cb = f'ae:{cat_key}:{idx}:{field}'
        buttons.append([InlineKeyboardButton(f"✏️ {name}: {val}", callback_data=cb)])

    buttons.append([
        InlineKeyboardButton('🗑️ 删除', callback_data=f'ax:{cat_key}:{idx}'),
        InlineKeyboardButton('⬅️ 返回', callback_data=f'al:{cat_key}'),
    ])
    return '\n'.join(lines), InlineKeyboardMarkup(buttons)


def build_show_config():
    """Build a human-readable config summary (sensitive fields masked)."""
    cfg = load_config()
    s = cfg.get('strategy', {})
    e = s.get('entry', {})
    prot = e.get('protection', {})

    lines = ['📋 *当前配置概览*\n']
    atr = cfg['atr_management']
    lines.append(f"📐 ATR {'✅' if atr['enabled'] else '❌'} | {', '.join(atr['symbols']) or '(empty)'} | ATR({atr['atr_period']}) | SL {atr['initial_stop_atr']}x / Trail {atr['trailing_exit_atr']}x | DTE > {atr['min_dte']}")

    # Entry
    p_icon = '✅' if prot.get('enabled') else '❌'
    lines.append(f"📈 *Entry*  DTE={e.get('dte', '?')}")
    lines.append(f"  急跌暂停新增 SP: {p_icon}  最近{prot['lookback_trading_days']}个交易日，跌幅≥{prot['daily_drop_pct']}%（Roll 不受影响）")
    lines.append(f"  开仓间隔: {e['min_interval_minutes']} 分钟（普通/Dip共用）")
    for i, t in enumerate(e.get('tiers', [])):
        lines.append(f"  #{i+1} VXN {t['vxn_min']}~{t['vxn_max']} → {t['qty']}手, OTM {t['otm_pct']}, 总额度上限 {t.get('max_sp_qty', '规则上限')}")

    # Dip
    rise = e.get('rise_reduction', {})
    lines.append(f"\n📉 *上涨扣减* {'✅' if rise.get('enabled') else '❌'}（按当前涨幅实时计算）")
    for rule in rise.get('rules', []):
        lines.append(f"  涨幅≥{rule['rise_pct']}% → 减少{rule['reduce_qty']}张")

    lines.append(f"\n📊 *下跌增加额度* {'✅' if e.get('dip_increase', {}).get('enabled') else '❌'}（按剩余额度一次补齐）")
    for rule in e.get('dip_increase', {}).get('rules', []):
        lines.append(f"  跌幅≥{rule['drop_pct']}% → 额度增加{rule['increase_qty']}张（不累加）")

    # Roll
    roll = s.get('roll', {})
    r_icon = '✅' if roll.get('enabled') else '❌'
    lines.append(f"\n🔄 *Roll*  {r_icon}  ITM>{roll.get('trigger_itm_pct', '?')}%  max {roll.get('max_days_out', '?')}天")
    lines.append(f"  目标Credit≥{roll.get('target_credit', '?')}  允许Debit≤{roll.get('allow_debit', '?')}")
    lines.append(f"  收盘前{roll.get('stop_before_close_minutes', 30)}分钟停止Roll")

    # Close
    c = s.get('close', {})
    tp = c.get('take_profit', {})
    sl = c.get('stop_loss', {})
    te = c.get('time_exit', {})
    lines.append(f"\n💰 *Close*")
    pct = tp.get('min_profit_pct', 0)
    lines.append(f"  止盈: {'✅' if tp.get('enabled') else '❌'}  ≥{pct}  <${tp.get('max_price', '?')}")
    lines.append(f"  止损: {'✅' if sl.get('enabled') else '❌'}  Δ>{sl.get('max_delta', '?')}")
    lines.append(f"  时间: {'✅' if te.get('enabled') else '❌'}  收盘前{te.get('minutes_before_close', '?')}分钟")

    # Assignment
    a = s.get('assignment', {})
    lines.append(f"  期限内实值≥{a.get('hold_instead_of_roll_itm_pct', 0.02):.1%}，接股额度内免强制Roll")
    lines.append(f"\n🛡️ *Assignment*  持股≤{a.get('max_held_stock_lots', '?')}手  强制Roll≤{a.get('always_roll_within_dte', '?')}天")

    # Execution
    ex = s.get('execution', {})
    lines.append(f"\n⚡ *Execution*  {ex.get('algo_wait_seconds', '?')}秒×{ex.get('max_chase_attempts', '?')}次  价差≤${ex.get('max_bid_ask_spread', '?')}")

    # IBKR (sanitized)
    ibkr = cfg.get('ibkr', {})
    ibkr_port = os.environ.get('TOPTION_IBKR_PORT', '7497')
    lines.append(f"\n🔌 *IBKR*  {ibkr.get('host', '?')}:{ibkr_port}")

    return '\n'.join(lines)


# ══════════════════════════════════════════
#  Command Handlers
# ══════════════════════════════════════════

async def cmd_config(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    for key in ('_atr_symbol_action', 'editing', 'editing_name', '_arr_cat', '_arr_idx'):
        context.user_data.pop(key, None)
    text, kb = build_main_menu()
    await update.message.reply_text(text, reply_markup=kb, parse_mode='Markdown')


async def cmd_show(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    try:
        text = build_show_config()
        await update.message.reply_text(text, parse_mode='Markdown')
    except Exception as e:
        await update.message.reply_text(f"❌ 读取配置失败: {e}")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    await update.message.reply_text(
        "🤖 *Config Bot*\n\n"
        "/config — 配置菜单 (Inline Keyboard)\n"
        "/show — 查看完整配置\n"
        "/backup — 手动备份配置\n"
        "/restore — 恢复历史备份\n"
        "/cancel — 取消当前编辑\n",
        parse_mode='Markdown'
    )


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    dst = os.path.join(BACKUP_DIR, f'config_{ts}.yaml')
    shutil.copy2(CONFIG_PATH, dst)
    await update.message.reply_text(f"💾 备份完成: `config_{ts}.yaml`", parse_mode='Markdown')


async def cmd_restore(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    if not os.path.exists(BACKUP_DIR):
        await update.message.reply_text("没有找到备份文件。")
        return
    backups = sorted(glob.glob(os.path.join(BACKUP_DIR, 'config_*.yaml')), reverse=True)[:5]
    if not backups:
        await update.message.reply_text("没有找到备份文件。")
        return
    buttons = []
    for bp in backups:
        name = os.path.basename(bp)
        # Shorten display: config_20260724_163000.yaml → 2026-07-24 16:30:00
        try:
            ts_str = name.replace('config_', '').replace('.yaml', '').split('_pre_')[0]
            dt = datetime.strptime(ts_str, '%Y%m%d_%H%M%S')
            display = dt.strftime('%Y-%m-%d %H:%M:%S')
        except ValueError:
            display = name
        buttons.append([InlineKeyboardButton(f"📄 {display}", callback_data=f'rc:{name}')])
    buttons.append([InlineKeyboardButton('⬅️ 取消', callback_data='m')])
    await update.message.reply_text("选择要恢复的备份：", reply_markup=InlineKeyboardMarkup(buttons))


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop('_atr_symbol_action', None)
    context.user_data.pop('editing', None)
    context.user_data.pop('editing_name', None)
    await update.message.reply_text("❌ 已取消编辑。 /config 返回菜单")


# ══════════════════════════════════════════
#  Callback Query Handler (Inline Keyboard)
# ══════════════════════════════════════════

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await check_auth(update):
        return
    await query.answer()
    data = query.data
    context.user_data.pop('_atr_symbol_action', None)
    if data.startswith(('e:', 't:')) and not _find_cat_for_path(data.split(':', 1)[1]):
        await query.edit_message_text('菜单已更新，请重新发送 /config。')
        return

    try:
        # ── Main Menu ──
        if data in ('atr_symbols:add', 'atr_symbols:remove'):
            for key in ('editing', 'editing_name', '_arr_cat', '_arr_idx'):
                context.user_data.pop(key, None)
            action = data.split(':')[1]
            context.user_data['_atr_symbol_action'] = action
            current = load_config()['atr_management']['symbols']
            verb = '增加' if action == 'add' else '移除'
            await query.edit_message_text(
                f"当前白名单: {', '.join(current) or '(empty)'}\n\n请输入要{verb}的一个条目，例如 QQQ 或 TSM.CALL。\n/cancel 取消。",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('⬅️ 返回 ATR', callback_data='c:atr')]]))
        elif data == 'e:atr_management.symbols':
            # Old messages must not reopen the whole-list replacement editor.
            context.user_data.pop('editing', None)
            text, kb = build_category_menu('atr')
            await query.edit_message_text(text, reply_markup=kb, parse_mode='Markdown')
        elif data == 'm':
            text, kb = build_main_menu()
            await query.edit_message_text(text, reply_markup=kb, parse_mode='Markdown')

        # ── Category ──
        elif data.startswith('c:'):
            cat_key = data[2:]
            text, kb = build_category_menu(cat_key)
            await query.edit_message_text(text, reply_markup=kb, parse_mode='Markdown')

        # ── Toggle Boolean ──
        elif data.startswith('t:'):
            path = data[2:]
            cfg = load_config()
            old = get_val(cfg, path)
            set_val(cfg, path, not old)
            save_config(cfg)
            # Find category to refresh menu
            cat_key = _find_cat_for_path(path)
            if cat_key:
                text, kb = build_category_menu(cat_key)
                name = _find_field_name(path)
                action_result = f"✅ 已开启 {name}" if not old else f"❌ 已关闭 {name}"
                await query.edit_message_text(text + f"\n\n{action_result} → 重启主程序生效", reply_markup=kb, parse_mode='Markdown')

        # ── Edit Scalar Field ──
        elif data.startswith('e:'):
            path = data[2:]
            cfg = load_config()
            val = get_val(cfg, path)
            name = _find_field_name(path)
            context.user_data['editing'] = path
            context.user_data['editing_name'] = name
            await query.edit_message_text(
                f"✏️ *编辑: {name}*\n\n当前值: `{val}`\n\n请输入新值 (发送 /cancel 取消):",
                parse_mode='Markdown'
            )

        # ── Array List ──
        elif data.startswith('al:'):
            cat_key = data[3:]
            text, kb = build_array_list(cat_key)
            await query.edit_message_text(text, reply_markup=kb, parse_mode='Markdown')

        # ── Array Item Detail ──
        elif data.startswith('ai:'):
            parts = data[3:].split(':')
            cat_key, idx = parts[0], int(parts[1])
            text, kb = build_array_item(cat_key, idx)
            await query.edit_message_text(text, reply_markup=kb, parse_mode='Markdown')

        # ── Array Item Field Edit ──
        elif data.startswith('ae:'):
            parts = data[3:].split(':')
            cat_key, idx, field = parts[0], int(parts[1]), parts[2]
            cat = CATS[cat_key]
            arr_path = cat['array'][0]
            full_path = f"{arr_path}.{idx}.{field}"
            cfg = load_config()
            val = get_val(cfg, full_path)
            # Find field display name
            name = field
            for f, n, _ in cat['array'][2]:
                if f == field:
                    name = n
                    break
            context.user_data['editing'] = full_path
            context.user_data['editing_name'] = name
            context.user_data['_arr_cat'] = cat_key
            context.user_data['_arr_idx'] = idx
            await query.edit_message_text(
                f"✏️ *编辑: {name}*\n\n当前值: `{val}`\n\n请输入新值:",
                parse_mode='Markdown'
            )

        # ── Array Item Delete ──
        elif data.startswith('ax:'):
            parts = data[3:].split(':')
            cat_key, idx = parts[0], int(parts[1])
            cfg = load_config()
            arr_path = CATS[cat_key]['array'][0]
            items = get_val(cfg, arr_path)
            if len(items) <= 1:
                await query.answer("⚠️ 至少保留一条记录", show_alert=True)
                return
            removed = items.pop(idx)
            save_config(cfg)
            text, kb = build_array_list(cat_key)
            await query.edit_message_text(text + f"\n\n✅ 已删除 #{idx+1}", reply_markup=kb, parse_mode='Markdown')

        # ── Array Item Add ──
        elif data.startswith('aa:'):
            cat_key = data[3:]
            cfg = load_config()
            cat = CATS[cat_key]
            arr_path = cat['array'][0]
            items = get_val(cfg, arr_path)
            new_item = dict(items[-1]) if items else {}
            items.append(new_item)
            save_config(cfg)
            text, kb = build_array_list(cat_key)
            await query.edit_message_text(text + "\n\n✅ 已添加 (复制自最后一条)", reply_markup=kb, parse_mode='Markdown')

        # ── Show Config ──
        elif data == 'show':
            text = build_show_config()
            kb = InlineKeyboardMarkup([[InlineKeyboardButton('⬅️ 返回', callback_data='m')]])
            await query.edit_message_text(text, reply_markup=kb, parse_mode='Markdown')

        # ── Manual Backup ──
        elif data == 'bak':
            os.makedirs(BACKUP_DIR, exist_ok=True)
            ts = datetime.now().strftime('%Y%m%d_%H%M%S')
            shutil.copy2(CONFIG_PATH, os.path.join(BACKUP_DIR, f'config_{ts}.yaml'))
            await query.answer(f"💾 已备份 config_{ts}.yaml", show_alert=True)

        # ── Restore List ──
        elif data == 'rst':
            if not os.path.exists(BACKUP_DIR):
                await query.answer("没有备份", show_alert=True)
                return
            backups = sorted(glob.glob(os.path.join(BACKUP_DIR, 'config_*.yaml')), reverse=True)[:5]
            if not backups:
                await query.answer("没有备份", show_alert=True)
                return
            buttons = []
            for bp in backups:
                name = os.path.basename(bp)
                try:
                    ts_str = name.replace('config_', '').replace('.yaml', '').split('_pre_')[0]
                    dt = datetime.strptime(ts_str, '%Y%m%d_%H%M%S')
                    display = dt.strftime('%m-%d %H:%M:%S')
                except ValueError:
                    display = name
                buttons.append([InlineKeyboardButton(f"📄 {display}", callback_data=f'rc:{name}')])
            buttons.append([InlineKeyboardButton('⬅️ 取消', callback_data='m')])
            await query.edit_message_text("选择要恢复的备份：", reply_markup=InlineKeyboardMarkup(buttons))

        # ── Restore Confirm ──
        elif data.startswith('rc:'):
            name = data[3:]
            src = os.path.join(BACKUP_DIR, name)
            if not os.path.exists(src):
                await query.answer("备份文件不存在", show_alert=True)
                return
            # Save current as pre-restore backup
            os.makedirs(BACKUP_DIR, exist_ok=True)
            ts = datetime.now().strftime('%Y%m%d_%H%M%S')
            shutil.copy2(CONFIG_PATH, os.path.join(BACKUP_DIR, f'config_{ts}_pre_restore.yaml'))
            shutil.copy2(src, CONFIG_PATH)
            text, kb = build_main_menu()
            await query.edit_message_text(
                f"✅ 已恢复: {name}\n⚠️ 请重启主程序生效。\n\n{text}",
                reply_markup=kb, parse_mode='Markdown'
            )

    except Exception as e:
        logger.error(f"Callback error: {e}", exc_info=True)
        try:
            await query.edit_message_text(f"❌ 操作失败: {e}\n\n/config 返回菜单")
        except Exception:
            pass


# ── Helpers ──

def _find_cat_for_path(path):
    """Find which category a field path belongs to."""
    for key, cat in CATS.items():
        for p, _, _ in cat.get('fields', []):
            if p == path:
                return key
    return None


def _find_field_name(path):
    """Find display name for a field path."""
    for cat in CATS.values():
        for p, n, _ in cat.get('fields', []):
            if p == path:
                return n
    return path.split('.')[-1]


# ══════════════════════════════════════════
#  Message Handler (Text Input for Editing)
# ══════════════════════════════════════════

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return

    action = context.user_data.get('_atr_symbol_action')
    if action in ('add', 'remove'):
        symbol = update.message.text.strip().upper()
        if not re.fullmatch(r'[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*', symbol):
            await update.message.reply_text('每次请输入一个条目，例如 QQQ、QQQ.CALL 或 TSM.PUT；不要输入列表。/cancel 取消。')
            return
        try:
            # Reload on submission: retain changes made since the menu was opened.
            cfg = load_config()
            values = cfg['atr_management']['symbols']
            present = any(s.upper() == symbol for s in values)
            if action == 'add' and not present:
                values.append(symbol)
                save_config(cfg)
                result = f'✅ 已增加 {symbol}。重启主程序生效。'
            elif action == 'remove' and present:
                cfg['atr_management']['symbols'] = [s for s in values if s.upper() != symbol]
                save_config(cfg)
                result = f'✅ 已移除 {symbol}。重启主程序生效。'
            else:
                result = f'{symbol} 已在白名单中，无需重复增加。' if action == 'add' else f'{symbol} 不在白名单中，未修改。'
            context.user_data.pop('_atr_symbol_action', None)
            _, kb = build_category_menu('atr')
            current = cfg['atr_management']['symbols']
            await update.message.reply_text(result + '\n当前白名单: ' + (', '.join(current) or '(empty)'), reply_markup=kb)
        except Exception as e:
            await update.message.reply_text(f'❌ 保存失败: {e}。可重试或 /cancel 取消。')
        return

    if 'editing' not in context.user_data:
        # Not in editing mode, ignore stray messages
        return

    path = context.user_data.pop('editing')
    if path == 'atr_management.symbols':
        await update.message.reply_text('请通过 /config → ATR → 增加或移除白名单操作。')
        return
    name = context.user_data.pop('editing_name', path)
    arr_cat = context.user_data.pop('_arr_cat', None)
    arr_idx = context.user_data.pop('_arr_idx', None)

    vtype = find_field_type(path)

    # Parse & validate
    try:
        new_val = parse_value(update.message.text, vtype)
    except (ValueError, TypeError) as e:
        await update.message.reply_text(
            f"❌ 输入无效 (需要 {vtype} 类型)\n\n/config 返回菜单"
        )
        return

    # Load → Update → Save
    try:
        cfg = load_config()
        old_val = get_val(cfg, path)
        set_val(cfg, path, new_val)
        save_config(cfg)
    except Exception as e:
        await update.message.reply_text(f"❌ 保存失败: {e}\n\n/config 返回菜单")
        return

    await update.message.reply_text(
        f"✅ *{name}* 已更新\n"
        f"`{old_val}` → `{new_val}`\n\n"
        f"⚠️ 请重启主程序生效\n"
        f"/config 返回菜单",
        parse_mode='Markdown'
    )


# ══════════════════════════════════════════
#  Main Entry Point
# ══════════════════════════════════════════

def main():
    # Also load the ignored local file so direct/system-service launches have
    # the same authorization settings as manage.sh. Existing process
    # environment variables take precedence.
    try:
        load_local_environment()
    except ValueError as exc:
        print(f"❌ 无法读取 {TOKEN_FILE}: {exc}")
        sys.exit(1)

    token = os.environ.get('TOPTION_CONFIG_BOT_TOKEN', '')
    if not token:
        print(f"❌ 请在 {TOKEN_FILE} 中设置 TOPTION_CONFIG_BOT_TOKEN")
        sys.exit(1)

    allowed_users = get_allowed_users()
    if not allowed_users:
        print(f"❌ 请在 {TOKEN_FILE} 中设置 TOPTION_TELEGRAM_ALLOWED_USERS")
        sys.exit(1)

    try:
        instance_lock = acquire_instance_lock()
    except RuntimeError as exc:
        print(f"❌ {exc}")
        sys.exit(1)

    # Verify main config is readable
    try:
        load_config()
    except Exception as e:
        print(f"❌ 无法读取主配置文件 {CONFIG_PATH}: {e}")
        sys.exit(1)

    logger.info(f"Allowed users: {allowed_users}")
    logger.info(f"Config path: {CONFIG_PATH}")

    app = ApplicationBuilder().token(token).connect_timeout(30).read_timeout(30).build()
    app.add_error_handler(error_handler)

    # Register handlers
    app.add_handler(CommandHandler('start', cmd_help))
    app.add_handler(CommandHandler('help', cmd_help))
    app.add_handler(CommandHandler('config', cmd_config))
    app.add_handler(CommandHandler('show', cmd_show))
    app.add_handler(CommandHandler('backup', cmd_backup))
    app.add_handler(CommandHandler('restore', cmd_restore))
    app.add_handler(CommandHandler('cancel', cmd_cancel))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Config Bot starting...")
    try:
        app.run_polling(drop_pending_updates=True)
    finally:
        fcntl.flock(instance_lock.fileno(), fcntl.LOCK_UN)
        instance_lock.close()


if __name__ == '__main__':
    main()
