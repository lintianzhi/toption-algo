import logging
import asyncio
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, ApplicationBuilder

logger = logging.getLogger(__name__)

class TelegramBot:
    def __init__(self, token, allowed_users):
        self.token = token
        # Ensure allowed_users is a set of integers
        self.allowed_users = set(int(uid) for uid in allowed_users if str(uid).strip())
        self.application = None
        self.running = False
        
        # Callbacks for external control (set these from main.py)
        self.get_health_callback = None      # async () -> str
        self.get_positions_callback = None   # async () -> str
        self.stop_logic_callback = None      # async () -> void
        self.resume_logic_callback = None    # async () -> void

    async def initialize(self):
        """Initializes the bot application."""
        if not self.token:
            logger.warning("Telegram token not provided. Bot disabled.")
            return

        self.application = ApplicationBuilder().token(self.token).build()

        # Add handlers
        self.application.add_handler(CommandHandler("start", self._cmd_start))
        self.application.add_handler(CommandHandler("help", self._cmd_help))
        self.application.add_handler(CommandHandler("health", self._cmd_health))
        self.application.add_handler(CommandHandler("positions", self._cmd_positions))
        self.application.add_handler(CommandHandler("stop", self._cmd_stop))
        self.application.add_handler(CommandHandler("resume", self._cmd_resume))

        await self.application.initialize()
        await self.application.start()
        
        # Start polling for updates (non-blocking way for async loop integration)
        await self.application.updater.start_polling()
        
        self.running = True
        logger.info("Telegram Bot started.")

    async def shutdown(self):
        """Stops the bot."""
        if self.application:
            await self.application.updater.stop()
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

    async def send_message(self, text, level='INFO'):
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
        
        # Broadcast to all allowed users
        for user_id in self.allowed_users:
            try:
                await self.application.bot.send_message(chat_id=user_id, text=formatted_text)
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
            "/stop - EMERGENCY STOP logic\n"
            "/resume - Resume logic\n"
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
        if self.get_positions_callback:
            try:
                positions = await self.get_positions_callback()
                # Split message if too long (Telegram limit ~4096 chars)
                if len(positions) > 4000:
                    positions = positions[:4000] + "\n...(truncated)"
                await update.message.reply_text(f"📊 Positions:\n{positions}")
            except Exception as e:
                await update.message.reply_text(f"Error fetching positions: {e}")
        else:
            await update.message.reply_text("Position data unavailable.")

    async def _cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._check_auth(update): return
        if self.stop_logic_callback:
            await self.stop_logic_callback()
            await update.message.reply_text("🛑 TRADING LOGIC STOPPED.")
        else:
            await update.message.reply_text("Stop command not linked.")

    async def _cmd_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._check_auth(update): return
        if self.resume_logic_callback:
            await self.resume_logic_callback()
            await update.message.reply_text("▶️ Trading logic RESUMED.")
        else:
            await update.message.reply_text("Resume command not linked.")
