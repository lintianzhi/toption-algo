import logging
import asyncio
import time
import html
import re
from contextlib import suppress
from telegram import Update
from telegram.error import BadRequest
from telegram.ext import Application, CommandHandler, ContextTypes, ApplicationBuilder
from telegram.request import HTTPXRequest

logger = logging.getLogger(__name__)
logging.getLogger('httpx').setLevel(logging.WARNING)


class PollingRequest(HTTPXRequest):
    """Track successful responses, not just Updater.running's boolean flag."""
    def __init__(self):
        super().__init__(connection_pool_size=1, connect_timeout=10,
                         read_timeout=20, write_timeout=10, pool_timeout=5)
        self.last_success = time.monotonic()

    async def do_request(self, *args, **kwargs):
        result = await super().do_request(*args, **kwargs)
        if result[0] == 200:
            self.last_success = time.monotonic()
        return result

class TelegramBot:
    def __init__(self, token, allowed_users):
        self.token = token
        # Ensure allowed_users is a set of integers
        self.allowed_users = set(int(uid) for uid in allowed_users if str(uid).strip())
        self.application = None
        self.running = False
        self.poll_request = PollingRequest()
        self.watchdog_task = None
        self.positions_timeout = 20
        
        # Callbacks for external control (set these from main.py)
        self.get_health_callback = None      # async () -> str
        self.get_positions_callback = None   # async () -> str
        self.stop_logic_callback = None      # async () -> void
        self.resume_logic_callback = None    # async () -> void
        self.flatten_logic_callback = None   # async () -> str
        self.atr_status_callback = None
        self.atr_adopt_callback = None

    async def _error_handler(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Log the error and send a telegram message to notify the developer."""
        logger.error(f"Exception while handling an update: {context.error}")

    async def initialize(self):
        """Initializes the bot application."""
        if not self.token:
            logger.warning("Telegram token not provided. Bot disabled.")
            return

        # 确保 ApplicationBuilder 只构建一次，避免重复创建 application 实例
        if self.application is None:
            # 增加 connect/read timeout 防止频繁超时报错
            # Explicitly use HTTPXRequest for better control if needed, but the builder methods work too.
            # Using defaults + builder methods for now as verified they exist.
            self.application = (ApplicationBuilder().token(self.token)
                                .get_updates_request(self.poll_request)
                                .connect_timeout(10.0).read_timeout(20.0).build())
            
            # Add error handler
            self.application.add_error_handler(self._error_handler)

            # Add handlers
            self.application.add_handler(CommandHandler("start", self._cmd_start))

            self.application.add_handler(CommandHandler("help", self._cmd_help))
            self.application.add_handler(CommandHandler("health", self._cmd_health))
            self.application.add_handler(CommandHandler("positions", self._cmd_positions))
            self.application.add_handler(CommandHandler("stop", self._cmd_stop))
            self.application.add_handler(CommandHandler("pause", self._cmd_stop))
            self.application.add_handler(CommandHandler("resume", self._cmd_resume))
            self.application.add_handler(CommandHandler("flatten", self._cmd_flatten))
            self.application.add_handler(CommandHandler("atr", self._cmd_atr))
            self.application.add_handler(CommandHandler("atr_adopt", self._cmd_atr_adopt))
            
            # Only initialize once
            await self.application.initialize()

        # Check if already polling
        if self.application.updater and self.application.updater.running:
            logger.info("Telegram Bot is already running. Skipping initialization.")
            return

        # 显式 start
        if not self.application.running:
             await self.application.start()
        
        # Start polling for updates (non-blocking way for async loop integration)
        # drop_pending_updates=True 可以清除积压的消息，避免启动时的洪水攻击
        try:
             # 先尝试删除 webhook，以防之前的运行残留导致 Conflict
             await self.application.bot.delete_webhook(drop_pending_updates=True)

             # 如果之前有未完全关闭的连接，这里可能会报错。
             # 尝试先 stop 一次 updater 确保状态清理（虽未必有效解决 server 端的 conflict）
             if self.application.updater.running:
                 await self.application.updater.stop()
             
             # allowed_updates=Update.ALL_TYPES 可以明确指定接收所有更新
             await self.application.updater.start_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)
             logger.info("Telegram polling started successfully.")
        except Exception as e:
             logger.error(f"Failed to start polling: {e}")
             await self.shutdown()
             raise
        
        self.running = True
        self.watchdog_task = asyncio.create_task(self._watch_polling())
        logger.info("Telegram Bot started.")

    async def recover_polling(self):
        """Never start a second consumer until the old one has fully stopped."""
        updater = self.application.updater
        if updater.running:
            await asyncio.wait_for(updater.stop(), timeout=40)
        await asyncio.wait_for(self.poll_request.shutdown(), timeout=10)
        await self.poll_request.initialize()
        await asyncio.wait_for(updater.start_polling(
            timeout=10, drop_pending_updates=False, allowed_updates=Update.ALL_TYPES), timeout=40)
        self.poll_request.last_success = time.monotonic()
        logger.info('Telegram polling recovered; pending commands preserved.')

    async def _watch_polling(self):
        while self.running:
            await asyncio.sleep(30)
            if not self.is_running() or time.monotonic() - self.poll_request.last_success > 180:
                logger.warning('Telegram polling stalled; restarting inbound transport.')
                try:
                    await self.recover_polling()
                except Exception as exc:
                    logger.error('Telegram polling recovery failed (%s); retrying later.', type(exc).__name__)
                    await asyncio.sleep(30)

    async def shutdown(self):
        """Stops the bot."""
        self.running = False
        if self.watchdog_task:
            self.watchdog_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.watchdog_task
            self.watchdog_task = None
        if self.application:
            if self.application.updater.running:
                await self.application.updater.stop()
            if self.application.running:
                await self.application.stop()
            await self.application.shutdown()
            self.running = False
            logger.info("Telegram Bot stopped.")

    async def _check_auth(self, update: Update) -> bool:
        if not update.effective_user:
            return False
        user_id = update.effective_user.id
        if user_id not in self.allowed_users:
            logger.warning(f"Unauthorized access attempt from user {user_id} ({update.effective_user.username})")
            return False
        return True

    async def send_message(self, text, level='INFO', parse_mode=None, size_fallback=None):
        """Sends a message to all allowed users."""
        if not self.running or not self.application:
            return

        prefix = "ℹ️"
        if level == 'ALERT':
            prefix = "🚨 【ALERT】"
        elif level == 'WARNING':
            prefix = "⚠️"
        elif level == 'SUCCESS':
            prefix = "✅"

        formatted_text = f"{prefix} {text}"
        fallback = f'{prefix} {size_fallback}' if size_fallback is not None else None
        if fallback:
            visible = (html.unescape(re.sub(r'<[^>]+>', '', formatted_text))
                       if parse_mode == 'HTML' else formatted_text)
            if len(visible) > 4096:
                formatted_text = fallback
        
        # Broadcast to all allowed users
        for user_id in self.allowed_users:
            try:
                try:
                    await self.application.bot.send_message(
                        chat_id=user_id, text=formatted_text, parse_mode=parse_mode
                    )
                except BadRequest as exc:
                    if not fallback or formatted_text == fallback or 'message is too long' not in str(exc).lower():
                        raise
                    await self.application.bot.send_message(chat_id=user_id, text=fallback, parse_mode=parse_mode)
            except Exception as e:
                logger.error(f"Failed to send Telegram message to {user_id}: {e}")

    def is_running(self):
        """Check if the updater is actually polling."""
        if self.application and self.application.updater:
            return self.application.updater.running
        return False

    # --- Command Handlers ---

    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._check_auth(update): return
        await update.message.reply_text("🤖 AlgoBot Online. Use /help for commands.")

    async def _cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._check_auth(update): return
        help_text = (
            "/health - Check system status\n"
            "/positions - View current positions\n"
            "/atr - ATR reference, stops and order state\n"
            "/atr_adopt <conId> CONFIRM - Reset ATR reference after review\n"
            "/pause or /stop - Pause trading logic\n"
            "/resume - Resume trading logic\n"
            "/flatten - Emergency close all open options positions\n"
        )
        await update.message.reply_text(help_text)

    async def _cmd_health(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._check_auth(update): return
        if self.get_health_callback:
            try:
                status = await self.get_health_callback()
                await update.message.reply_text(f"🏥 System Health:\n{status}")
            except Exception as e:
                await update.message.reply_text(f"Error checking health: {e}")
        else:
            await update.message.reply_text("Health check unavailable.")

    async def _cmd_positions(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._check_auth(update): return
        logger.info('Received /positions command.')
        if self.get_positions_callback:
            try:
                positions = await asyncio.wait_for(self.get_positions_callback(), self.positions_timeout)
                # Split message if too long (Telegram limit ~4096 chars)
                if len(positions) > 4000:
                    positions = positions[:4000] + "\n...(truncated)"
                reply = f"📊 Positions:\n{positions}"
            except asyncio.TimeoutError:
                logger.warning('/positions query timed out after %ss.', self.positions_timeout)
                reply = f'持仓查询超时（{self.positions_timeout:g} 秒），请稍后重试。'
            except Exception as e:
                logger.exception('/positions query failed.')
                reply = f"Error fetching positions: {e}"
        else:
            reply = 'Position data unavailable: strategy session is not ready.'
        # A delivery error is not an IBKR error. Do not send a second message
        # if Telegram times out: the first reply may already be delivered.
        try:
            await update.message.reply_text(reply)
            logger.info('/positions reply sent.')
        except Exception as exc:
            logger.warning('/positions reply delivery failed (%s).', type(exc).__name__)

    async def _cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._check_auth(update): return
        if self.stop_logic_callback:
            await self.stop_logic_callback()
            await update.message.reply_text("🛑 TRADING LOGIC STOPPED / PAUSED.")
        else:
            await update.message.reply_text("Stop command not linked.")

    async def _cmd_atr(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._check_auth(update): return
        try:
            text = await self.atr_status_callback() if self.atr_status_callback else 'ATR not available.'
            for start in range(0, len(text), 3500):
                await update.message.reply_text(text[start:start + 3500])
        except Exception as e:
            await update.message.reply_text(f'ATR status failed: {e}')

    async def _cmd_atr_adopt(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._check_auth(update): return
        # Explicit confirmation protects against accidentally resetting a tightened stop.
        if len(context.args) != 2 or context.args[1].upper() != 'CONFIRM':
            await update.message.reply_text('Reset ATR reference/stop: /atr_adopt <conId> CONFIRM. This may loosen your stop.')
            return
        try:
            result = await self.atr_adopt_callback(int(context.args[0])) if self.atr_adopt_callback else 'ATR not available.'
            await update.message.reply_text(result)
        except Exception as e:
            await update.message.reply_text(f'ATR re-adoption failed: {e}')

    async def _cmd_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._check_auth(update): return
        if self.resume_logic_callback:
            await self.resume_logic_callback()
            await update.message.reply_text("▶️ Trading logic RESUMED.")
        else:
            await update.message.reply_text("Resume command not linked.")

    async def _cmd_flatten(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._check_auth(update): return
        if self.flatten_logic_callback:
            await update.message.reply_text("🚨 Executing EMERGENCY FLATTEN (closing options positions)...")
            try:
                res = await self.flatten_logic_callback()
                await update.message.reply_text(f"✅ Flatten Result:\n{res}")
            except Exception as e:
                await update.message.reply_text(f"❌ Flatten Error: {e}")
        else:
            await update.message.reply_text("Flatten command not linked.")
