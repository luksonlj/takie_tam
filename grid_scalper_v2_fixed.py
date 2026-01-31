"""
GRID SCALPER v2 - PURE GRID TRADING + AUTO-REBUILD (FIXED)
===========================================================
Filozofia: "Głupi bot wygrywa statystycznie większością"

NOWE w v2:
- AUTO-REBUILD gdy cena oddali się >2% od gridu
- Automatyczne zamykanie starych pozycji
- Lepsze śledzenie grid center

POPRAWKI:
- Obsługa dzielenia przez zero
- Thread-safe operacje
- Walidacja danych
- Lepsze zarządzanie stanem
- Credentials z env variables
- Retry logic dla API calls

pip install ccxt pandas numpy requests python-dotenv
"""

import ccxt
import pandas as pd
import numpy as np
import time
import json
import threading
import requests
from datetime import datetime, timedelta
from pathlib import Path
from dataclasses import dataclass, asdict, field
from typing import List, Dict, Optional, Tuple
from enum import Enum
import os
from contextlib import contextmanager

# ============================================================================
# CONFIG
# ============================================================================

class Config:
    # API (Bitget) - z env variables dla bezpieczeństwa
    API_KEY = os.getenv('BITGET_API_KEY', '')
    API_SECRET = os.getenv('BITGET_API_SECRET', '')
    API_PASSWORD = os.getenv('BITGET_API_PASSWORD', '')

    # Trading
    PAPER_TRADING = True
    PAPER_BALANCE = 500.0
    SYMBOL = 'ETH/USDT:USDT'
    TIMEFRAME = '5m'
    LEVERAGE = 5

    # Grid settings
    MAX_LONG_ORDERS = 10
    MAX_SHORT_ORDERS = 10
    INITIAL_ORDERS = 5          # Start z 5+5, reszta locked
    POSITION_SIZE_PCT = 0.08    # 8% per order (mniejsze bo więcej zleceń)

    # Grid spacing - odległość między poziomami
    GRID_SPACING_PCT = 0.3      # 0.3% między poziomami
    MIN_CHANNEL_PCT = 2.0       # Minimalny kanał 2%

    # Auto-rebuild settings
    GRID_ESCAPE_PCT = 2.0       # Jeśli cena oddali się >2% od grid center → rebuild
    FORCE_CLOSE_ON_REBUILD = True  # Zamknij stare pozycje przy rebuild
    MAX_LOSS_PCT = 3.0          # Max strata pojedynczej pozycji przed force close

    # Take profit per grid level
    TP_PERCENT = 0.4            # 0.4% TP per trade

    # Channel detection
    BB_PERIOD = 20
    BB_STD = 2.0
    ATR_PERIOD = 14

    # API retry settings
    API_RETRY_COUNT = 3
    API_RETRY_DELAY = 2.0       # seconds, exponential backoff

    # Telegram
    TELEGRAM_ENABLED = True
    TELEGRAM_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')
    TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID', '')

    # Files
    LOG_DIR = 'grid_scalper_log'

    # Price comparison tolerance (for float comparison)
    PRICE_TOLERANCE_PCT = 0.0005  # 0.05%


# ============================================================================
# DATA CLASSES
# ============================================================================

class OrderStatus(Enum):
    PENDING = "PENDING"       # Czeka na fill
    FILLED = "FILLED"         # Kupione/sprzedane, czeka na TP
    CLOSED = "CLOSED"         # Zamknięte z TP
    LOCKED = "LOCKED"         # Zablokowane (powyżej limitu 5)


@dataclass
class GridOrder:
    """Pojedyncze zlecenie w siatce"""
    id: int
    side: str                 # 'long' or 'short'
    level: int                # 1-10
    limit_price: float        # Cena LIMIT (gdzie kupuje/sprzedaje)
    tp_price: float           # Take profit
    status: OrderStatus
    entry_price: float = 0.0  # Aktualna cena wejścia (po FILL)
    entry_time: str = ""
    size: float = 0.0
    pnl: float = 0.0

    def to_dict(self) -> dict:
        d = asdict(self)
        d['status'] = self.status.value
        return d

    @classmethod
    def from_dict(cls, data: dict) -> 'GridOrder':
        data['status'] = OrderStatus(data['status'])
        return cls(**data)

    def reset(self):
        """Reset order to initial pending state (keeping limit/tp prices)"""
        self.status = OrderStatus.PENDING
        self.entry_price = 0.0
        self.entry_time = ""
        self.size = 0.0
        self.pnl = 0.0


@dataclass
class Channel:
    """Kanał cenowy"""
    low: float
    high: float
    auto_detected: bool = True
    last_update: str = ""

    @property
    def range(self) -> float:
        return self.high - self.low

    @property
    def range_pct(self) -> float:
        if self.low <= 0:
            return 0.0
        return (self.range / self.low) * 100

    @property
    def mid(self) -> float:
        return (self.high + self.low) / 2

    def is_valid(self) -> bool:
        """Check if channel is properly configured"""
        return self.low > 0 and self.high > self.low


# ============================================================================
# LOGGING
# ============================================================================

Path(Config.LOG_DIR).mkdir(exist_ok=True)

_log_lock = threading.Lock()

def log(message: str):
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f"{timestamp} │ {message}"
    print(line)

    with _log_lock:
        log_file = Path(Config.LOG_DIR) / f"grid_scalper_{datetime.now().strftime('%Y-%m-%d')}.log"
        try:
            with open(log_file, 'a', encoding='utf-8') as f:
                f.write(line + '\n')
        except IOError as e:
            print(f"Warning: Could not write to log file: {e}")


# ============================================================================
# UTILITY FUNCTIONS
# ============================================================================

def safe_divide(numerator: float, denominator: float, default: float = 0.0) -> float:
    """Safe division that handles zero denominator"""
    if denominator == 0:
        return default
    return numerator / denominator


def prices_equal(price1: float, price2: float, tolerance_pct: float = Config.PRICE_TOLERANCE_PCT) -> bool:
    """Compare two prices with tolerance"""
    if price1 <= 0 or price2 <= 0:
        return False
    diff_pct = abs(price1 - price2) / max(price1, price2)
    return diff_pct < tolerance_pct


def retry_on_failure(max_retries: int = Config.API_RETRY_COUNT,
                     base_delay: float = Config.API_RETRY_DELAY):
    """Decorator for retrying API calls with exponential backoff"""
    def decorator(func):
        def wrapper(*args, **kwargs):
            last_exception = None
            for attempt in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except (ccxt.NetworkError, ccxt.ExchangeNotAvailable,
                        requests.RequestException) as e:
                    last_exception = e
                    delay = base_delay * (2 ** attempt)
                    log(f"⚠️ {func.__name__} failed (attempt {attempt + 1}/{max_retries}): {e}")
                    if attempt < max_retries - 1:
                        time.sleep(delay)
            raise last_exception
        return wrapper
    return decorator


# ============================================================================
# TELEGRAM
# ============================================================================

class TelegramBot:
    def __init__(self, bot_instance):
        self.enabled = Config.TELEGRAM_ENABLED and bool(Config.TELEGRAM_TOKEN)
        self.token = Config.TELEGRAM_TOKEN
        self.chat_id = Config.TELEGRAM_CHAT_ID
        self.bot = bot_instance
        self.last_update_id = 0
        self._lock = threading.Lock()

    def send(self, message: str):
        if not self.enabled:
            return
        try:
            url = f"https://api.telegram.org/bot{self.token}/sendMessage"
            requests.post(url, data={
                'chat_id': self.chat_id,
                'text': message,
                'parse_mode': 'HTML'
            }, timeout=10)
        except requests.RequestException as e:
            log(f"Telegram error: {e}")

    def check_commands(self):
        """Poll for Telegram commands"""
        if not self.enabled:
            return

        try:
            url = f"https://api.telegram.org/bot{self.token}/getUpdates"
            params = {'offset': self.last_update_id + 1, 'timeout': 1}
            response = requests.get(url, params=params, timeout=5)
            data = response.json()

            if not data.get('ok'):
                return

            for update in data.get('result', []):
                self.last_update_id = update['update_id']

                if 'message' not in update:
                    continue

                text = update['message'].get('text', '')
                chat_id = update['message']['chat']['id']

                if str(chat_id) != str(self.chat_id):
                    continue

                self.handle_command(text)

        except requests.RequestException:
            pass  # Silent fail for polling

    def handle_command(self, text: str):
        """Handle incoming commands - thread-safe"""
        text = text.strip().lower()
        parts = text.split()
        cmd = parts[0] if parts else ""

        with self._lock:
            if cmd == '/status':
                self.send(self.bot.get_status_message())

            elif cmd == '/grid':
                self.send(self.bot.get_grid_message())

            elif cmd == '/setchannel':
                if len(parts) >= 3:
                    try:
                        low = float(parts[1])
                        high = float(parts[2])
                        if low >= high:
                            self.send("❌ LOW musi być mniejsze niż HIGH")
                            return
                        if low <= 0:
                            self.send("❌ Ceny muszą być dodatnie")
                            return
                        self.bot.set_manual_channel(low, high)
                        self.send(f"✅ Kanał ustawiony: ${low:.2f} - ${high:.2f}")
                    except ValueError:
                        self.send("❌ Użycie: /setchannel 2880 2924")
                else:
                    self.send("❌ Użycie: /setchannel 2880 2924")

            elif cmd == '/autochannel':
                self.bot.auto_detect_channel()
                ch = self.bot.channel
                if ch.is_valid():
                    self.send(f"🔄 Auto-kanał: ${ch.low:.2f} - ${ch.high:.2f} ({ch.range_pct:.2f}%)")
                else:
                    self.send("❌ Nie udało się wykryć kanału")

            elif cmd == '/unlock':
                self.bot.unlock_orders()
                self.send("🔓 Odblokowano kolejne zlecenia (10+10)")

            elif cmd == '/lock':
                self.bot.lock_orders()
                self.send("🔒 Zablokowano (tylko 5+5 aktywne)")

            elif cmd == '/pause':
                self.bot.paused = True
                self.send("⏸️ Bot PAUSED")

            elif cmd == '/resume':
                self.bot.paused = False
                self.send("▶️ Bot RESUMED")

            elif cmd == '/reset':
                self.bot.force_rebuild_grid()
                self.send("🔄 Grid zresetowany przy aktualnej cenie")

            elif cmd == '/forceclose':
                closed = self.bot.force_close_all_positions()
                self.send(f"💥 Zamknięto {closed} pozycji")

            elif cmd == '/help':
                self.send(
                    "🤖 <b>GRID SCALPER v2</b>\n\n"
                    "/status - Status bota\n"
                    "/grid - Pokaż siatkę zleceń\n"
                    "/setchannel LOW HIGH - Ustaw kanał\n"
                    "/autochannel - Auto-wykryj kanał\n"
                    "/unlock - Odblokuj 10+10\n"
                    "/lock - Zablokuj do 5+5\n"
                    "/pause - Wstrzymaj\n"
                    "/resume - Wznów\n"
                    "/reset - Reset siatki przy aktualnej cenie\n"
                    "/forceclose - Zamknij wszystkie pozycje\n"
                    "/help - Ta pomoc"
                )


# ============================================================================
# GRID SCALPER BOT v2
# ============================================================================

class GridScalperBot:
    def __init__(self, api_key: str, api_secret: str, api_pass: str):
        self.exchange = ccxt.bitget({
            'apiKey': api_key,
            'secret': api_secret,
            'password': api_pass,
            'options': {'defaultType': 'swap'},
            'enableRateLimit': True,
        })

        # State
        self.paper_mode = Config.PAPER_TRADING
        self.balance = Config.PAPER_BALANCE
        self.initial_balance = self.balance

        # Channel
        self.channel = Channel(low=0, high=0)

        # Grid orders
        self.long_orders: List[GridOrder] = []
        self.short_orders: List[GridOrder] = []

        # Grid center tracking
        self.grid_center = 0.0

        # Stats
        self.total_trades = 0
        self.winning_trades = 0
        self.total_pnl = 0.0

        # Control
        self.paused = False
        self.max_active_orders = Config.INITIAL_ORDERS
        self.last_price = 0.0
        self.prev_price = 0.0

        # Thread safety
        self._state_lock = threading.RLock()

        # Telegram
        self.telegram = TelegramBot(self)

        # State file
        self.state_file = Path(Config.LOG_DIR) / "state.json"

    @contextmanager
    def state_lock(self):
        """Context manager for thread-safe state access"""
        self._state_lock.acquire()
        try:
            yield
        finally:
            self._state_lock.release()

    @property
    def win_rate(self) -> float:
        return safe_divide(self.winning_trades * 100, self.total_trades, 0.0)

    # ─────────────────────────────────────────────────────────────────────────
    # STATE PERSISTENCE
    # ─────────────────────────────────────────────────────────────────────────

    def save_state(self):
        with self.state_lock():
            state = {
                'balance': self.balance,
                'initial_balance': self.initial_balance,
                'channel': asdict(self.channel),
                'long_orders': [o.to_dict() for o in self.long_orders],
                'short_orders': [o.to_dict() for o in self.short_orders],
                'total_trades': self.total_trades,
                'winning_trades': self.winning_trades,
                'total_pnl': self.total_pnl,
                'max_active_orders': self.max_active_orders,
                'grid_center': self.grid_center,
                'last_price': self.last_price,
                'prev_price': self.prev_price,
                'updated': datetime.now().isoformat()
            }
            try:
                # Write to temp file first, then rename (atomic operation)
                temp_file = self.state_file.with_suffix('.tmp')
                with open(temp_file, 'w') as f:
                    json.dump(state, f, indent=2)
                temp_file.replace(self.state_file)
            except IOError as e:
                log(f"❌ Save state error: {e}")

    def load_state(self) -> bool:
        if not self.state_file.exists():
            return False
        try:
            with self.state_lock():
                with open(self.state_file, 'r') as f:
                    state = json.load(f)

                self.balance = state.get('balance', Config.PAPER_BALANCE)
                self.initial_balance = state.get('initial_balance', self.balance)

                channel_data = state.get('channel', {'low': 0, 'high': 0})
                self.channel = Channel(**channel_data)

                self.long_orders = [GridOrder.from_dict(o) for o in state.get('long_orders', [])]
                self.short_orders = [GridOrder.from_dict(o) for o in state.get('short_orders', [])]
                self.total_trades = state.get('total_trades', 0)
                self.winning_trades = state.get('winning_trades', 0)
                self.total_pnl = state.get('total_pnl', 0.0)
                self.max_active_orders = state.get('max_active_orders', Config.INITIAL_ORDERS)
                self.grid_center = state.get('grid_center', 0.0)
                self.last_price = state.get('last_price', 0.0)
                self.prev_price = state.get('prev_price', 0.0)

                log(f"📂 Loaded: ${self.balance:.2f}, Grid center: ${self.grid_center:.2f}")
                return True
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            log(f"❌ Load error: {e}")
            return False

    # ─────────────────────────────────────────────────────────────────────────
    # CHANNEL DETECTION
    # ─────────────────────────────────────────────────────────────────────────

    @retry_on_failure()
    def fetch_ohlcv(self) -> Optional[pd.DataFrame]:
        try:
            ohlcv = self.exchange.fetch_ohlcv(Config.SYMBOL, Config.TIMEFRAME, limit=100)
            if not ohlcv:
                log("⚠️ Empty OHLCV data received")
                return None
            df = pd.DataFrame(ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
            return df
        except ccxt.BaseError as e:
            log(f"❌ Fetch error: {e}")
            raise

    def auto_detect_channel(self, df: pd.DataFrame = None):
        """Wykryj kanał automatycznie używając Bollinger Bands"""
        if df is None:
            try:
                df = self.fetch_ohlcv()
            except Exception:
                return

        if df is None or df.empty:
            return

        # Bollinger Bands
        df['sma'] = df['close'].rolling(Config.BB_PERIOD).mean()
        df['std'] = df['close'].rolling(Config.BB_PERIOD).std()
        df['bb_upper'] = df['sma'] + Config.BB_STD * df['std']
        df['bb_lower'] = df['sma'] - Config.BB_STD * df['std']

        last = df.iloc[-1]
        current_price = last['close']

        # Check for NaN values
        if pd.isna(last['bb_lower']) or pd.isna(last['bb_upper']):
            log("⚠️ Not enough data for Bollinger Bands calculation")
            # Fallback: use simple percentage-based channel
            half_range = current_price * (Config.MIN_CHANNEL_PCT / 100) / 2
            bb_low = current_price - half_range
            bb_high = current_price + half_range
        else:
            bb_low = last['bb_lower']
            bb_high = last['bb_upper']

        # Sprawdź czy kanał jest wystarczająco szeroki (min 2%)
        bb_range_pct = safe_divide((bb_high - bb_low) * 100, bb_low, 0)

        if bb_range_pct < Config.MIN_CHANNEL_PCT:
            # Rozszerz kanał do minimum
            half_range = current_price * (Config.MIN_CHANNEL_PCT / 100) / 2
            bb_low = current_price - half_range
            bb_high = current_price + half_range
            log(f"📏 Channel expanded to min {Config.MIN_CHANNEL_PCT}%")

        with self.state_lock():
            self.channel = Channel(
                low=bb_low,
                high=bb_high,
                auto_detected=True,
                last_update=datetime.now().isoformat()
            )

        log(f"📊 Auto-channel: ${self.channel.low:.2f} - ${self.channel.high:.2f} ({self.channel.range_pct:.2f}%)")

    def set_manual_channel(self, low: float, high: float):
        """Ustaw kanał ręcznie"""
        if low >= high:
            log("❌ Invalid channel: low must be less than high")
            return
        if low <= 0:
            log("❌ Invalid channel: prices must be positive")
            return

        with self.state_lock():
            self.channel = Channel(
                low=low,
                high=high,
                auto_detected=False,
                last_update=datetime.now().isoformat()
            )
        log(f"📏 Manual channel: ${low:.2f} - ${high:.2f}")
        self.force_rebuild_grid()

    # ─────────────────────────────────────────────────────────────────────────
    # GRID MANAGEMENT
    # ─────────────────────────────────────────────────────────────────────────

    def build_grid(self, current_price: float = None):
        """Zbuduj siatkę zleceń OD AKTUALNEJ CENY"""
        if not self.channel.is_valid():
            log("⚠️ Channel not set, detecting...")
            self.auto_detect_channel()

        # Użyj aktualnej ceny jako punktu startowego
        if current_price is None or current_price <= 0:
            current_price = self.last_price if self.last_price > 0 else self.channel.mid

        if current_price <= 0:
            log("❌ Cannot build grid: no valid price available")
            return

        with self.state_lock():
            # Zapisz grid center
            self.grid_center = current_price

            # Reset prev_price to avoid stale comparisons
            self.prev_price = current_price

            self.long_orders.clear()
            self.short_orders.clear()

            # Spacing jako % od ceny
            grid_spacing_pct = Config.GRID_SPACING_PCT / 100

            # === LONG ORDERS (BUY PONIŻEJ aktualnej ceny) ===
            for i in range(1, Config.MAX_LONG_ORDERS + 1):
                limit_price = current_price * (1 - grid_spacing_pct * i)
                tp_price = limit_price * (1 + Config.TP_PERCENT / 100)

                # Clamp to channel bounds
                limit_price = max(limit_price, self.channel.low)

                status = OrderStatus.PENDING if i <= self.max_active_orders else OrderStatus.LOCKED

                order = GridOrder(
                    id=i,
                    side='long',
                    level=i,
                    limit_price=limit_price,
                    tp_price=tp_price,
                    status=status
                )
                self.long_orders.append(order)

            # === SHORT ORDERS (SELL POWYŻEJ aktualnej ceny) ===
            for i in range(1, Config.MAX_SHORT_ORDERS + 1):
                limit_price = current_price * (1 + grid_spacing_pct * i)
                tp_price = limit_price * (1 - Config.TP_PERCENT / 100)

                # Clamp to channel bounds
                limit_price = min(limit_price, self.channel.high)

                status = OrderStatus.PENDING if i <= self.max_active_orders else OrderStatus.LOCKED

                order = GridOrder(
                    id=i + 100,
                    side='short',
                    level=i,
                    limit_price=limit_price,
                    tp_price=tp_price,
                    status=status
                )
                self.short_orders.append(order)

        log(f"📐 Grid built @ ${current_price:.2f}: {len(self.long_orders)} LONG + {len(self.short_orders)} SHORT")

    def rebuild_grid(self, current_price: float = None):
        """Przebuduj siatkę zachowując FILLED pozycje"""
        with self.state_lock():
            filled_longs = [o for o in self.long_orders if o.status == OrderStatus.FILLED]
            filled_shorts = [o for o in self.short_orders if o.status == OrderStatus.FILLED]

        self.build_grid(current_price)

        with self.state_lock():
            # Przywróć FILLED
            for filled in filled_longs:
                for order in self.long_orders:
                    if order.level == filled.level:
                        order.status = OrderStatus.FILLED
                        order.entry_price = filled.entry_price
                        order.entry_time = filled.entry_time
                        order.size = filled.size

            for filled in filled_shorts:
                for order in self.short_orders:
                    if order.level == filled.level:
                        order.status = OrderStatus.FILLED
                        order.entry_price = filled.entry_price
                        order.entry_time = filled.entry_time
                        order.size = filled.size

    # ═══════════════════════════════════════════════════════════════════════
    # AUTO-REBUILD WHEN PRICE ESCAPES
    # ═══════════════════════════════════════════════════════════════════════

    def check_grid_escape(self, current_price: float) -> bool:
        """
        Sprawdź czy cena oddaliła się za bardzo od grid center.
        Jeśli tak - zwróć True (trzeba rebuild).
        """
        if self.grid_center <= 0 or current_price <= 0:
            return False

        escape_pct = abs(current_price - self.grid_center) / self.grid_center * 100

        if escape_pct >= Config.GRID_ESCAPE_PCT:
            log(f"🚨 GRID ESCAPE! Cena ${current_price:.2f} oddaliła się {escape_pct:.2f}% od grid center ${self.grid_center:.2f}")
            return True

        return False

    def force_close_all_positions(self) -> int:
        """
        Zamknij WSZYSTKIE filled pozycje (nawet ze stratą).
        Zwraca liczbę zamkniętych pozycji.
        """
        closed_count = 0
        current_price = self.last_price

        if current_price <= 0:
            log("❌ Cannot close positions: no valid price")
            return 0

        with self.state_lock():
            # Close all filled LONG
            for order in self.long_orders:
                if order.status == OrderStatus.FILLED:
                    self._close_order_internal(order, current_price, "FORCE")
                    closed_count += 1

            # Close all filled SHORT
            for order in self.short_orders:
                if order.status == OrderStatus.FILLED:
                    self._close_order_internal(order, current_price, "FORCE")
                    closed_count += 1

        return closed_count

    def force_rebuild_grid(self):
        """
        Force rebuild: zamknij wszystkie pozycje i zbuduj nowy grid.
        Używane gdy cena uciekła za daleko.
        """
        log("🔄 FORCE REBUILD: Zamykam stare pozycje i buduję nowy grid...")

        with self.state_lock():
            filled_count = sum(1 for o in self.long_orders + self.short_orders
                             if o.status == OrderStatus.FILLED)

        if filled_count > 0 and Config.FORCE_CLOSE_ON_REBUILD:
            log(f"💥 Zamykam {filled_count} otwartych pozycji...")
            closed = self.force_close_all_positions()
            log(f"✅ Zamknięto {closed} pozycji")

            self.telegram.send(
                f"🔄 <b>GRID REBUILD</b>\n\n"
                f"Cena uciekła od gridu!\n"
                f"Zamknięto {closed} pozycji\n"
                f"Nowy grid @ ${self.last_price:.2f}"
            )

        # Wykryj nowy kanał
        self.auto_detect_channel()

        # Zbuduj nowy grid przy aktualnej cenie
        self.build_grid(self.last_price)

        self.save_state()
        log(f"✅ Nowy grid zbudowany @ ${self.grid_center:.2f}")

    def check_position_max_loss(self, current_price: float):
        """
        Sprawdź czy któraś pozycja przekroczyła MAX_LOSS_PCT.
        Jeśli tak - zamknij ją.
        """
        if current_price <= 0:
            return

        with self.state_lock():
            orders_to_close = []

            for order in self.long_orders + self.short_orders:
                if order.status != OrderStatus.FILLED:
                    continue

                if order.entry_price <= 0:
                    continue

                # Oblicz unrealized P/L
                if order.side == 'long':
                    pnl_pct = (current_price - order.entry_price) / order.entry_price * 100
                else:
                    pnl_pct = (order.entry_price - current_price) / order.entry_price * 100

                # Jeśli strata > MAX_LOSS_PCT → zamknij
                if pnl_pct < -Config.MAX_LOSS_PCT:
                    orders_to_close.append((order, pnl_pct))

            for order, pnl_pct in orders_to_close:
                log(f"⚠️ {order.side.upper()} L{order.level} przekroczył MAX_LOSS ({pnl_pct:.2f}%), zamykam...")
                self._close_order_internal(order, current_price, "MAX_LOSS")

    # ═══════════════════════════════════════════════════════════════════════

    def reset_grid(self):
        """Reset całej siatki"""
        self.build_grid(self.last_price if self.last_price > 0 else None)
        log("🔄 Grid reset")

    def unlock_orders(self):
        """Odblokuj wszystkie zlecenia (10+10)"""
        with self.state_lock():
            self.max_active_orders = 10
            for order in self.long_orders + self.short_orders:
                if order.status == OrderStatus.LOCKED:
                    order.status = OrderStatus.PENDING
        log("🔓 All orders unlocked (10+10)")

    def lock_orders(self):
        """Zablokuj do 5+5"""
        with self.state_lock():
            self.max_active_orders = 5
            for order in self.long_orders:
                if order.level > 5 and order.status == OrderStatus.PENDING:
                    order.status = OrderStatus.LOCKED
            for order in self.short_orders:
                if order.level > 5 and order.status == OrderStatus.PENDING:
                    order.status = OrderStatus.LOCKED
        log("🔒 Orders locked (5+5)")

    # ─────────────────────────────────────────────────────────────────────────
    # TRADING LOGIC
    # ─────────────────────────────────────────────────────────────────────────

    def check_fills(self, current_price: float):
        """Sprawdź czy cena dotknęła LIMIT orders"""
        if self.paused or current_price <= 0:
            return

        with self.state_lock():
            # Potrzebujemy poprzedniej ceny żeby wykryć PRZEJŚCIE przez level
            if self.prev_price <= 0:
                self.prev_price = current_price
                return

            # === CHECK LONG FILLS (cena SPADŁA przez LIMIT) ===
            for order in self.long_orders:
                if order.status != OrderStatus.PENDING:
                    continue

                # LONG: kupuje gdy cena PRZESZŁA w dół przez limit_price
                crossed_down = self.prev_price > order.limit_price >= current_price
                touched = prices_equal(current_price, order.limit_price) and current_price <= order.limit_price

                if crossed_down or touched:
                    self._fill_order_internal(order, order.limit_price)

            # === CHECK SHORT FILLS (cena WZROSŁA przez LIMIT) ===
            for order in self.short_orders:
                if order.status != OrderStatus.PENDING:
                    continue

                # SHORT: sprzedaje gdy cena PRZESZŁA w górę przez limit_price
                crossed_up = self.prev_price < order.limit_price <= current_price
                touched = prices_equal(current_price, order.limit_price) and current_price >= order.limit_price

                if crossed_up or touched:
                    self._fill_order_internal(order, order.limit_price)

            # Zapisz cenę dla następnej iteracji
            self.prev_price = current_price

    def _fill_order_internal(self, order: GridOrder, price: float):
        """Fill LIMIT order - internal version (called with lock held)"""
        if self.balance <= 0:
            log(f"⚠️ Cannot fill order: zero balance")
            return

        position_value = self.balance * Config.POSITION_SIZE_PCT
        size = (position_value * Config.LEVERAGE) / price

        order.status = OrderStatus.FILLED
        order.entry_price = price
        order.entry_time = datetime.now().isoformat()
        order.size = size

        emoji = '🟢' if order.side == 'long' else '🔴'
        log(f"{emoji} FILLED {order.side.upper()} L{order.level} @ ${price:.2f} │ TP: ${order.tp_price:.2f}")

        # Send telegram notification outside of lock would be better,
        # but for simplicity we keep it here
        self.telegram.send(
            f"{emoji} <b>GRID FILL</b>\n\n"
            f"Side: {order.side.upper()} L{order.level}\n"
            f"Entry: ${price:.2f}\n"
            f"TP: ${order.tp_price:.2f} ({Config.TP_PERCENT}%)"
        )

    def fill_order(self, order: GridOrder, price: float):
        """Fill LIMIT order - public version with locking"""
        with self.state_lock():
            self._fill_order_internal(order, price)
        self.save_state()

    def check_take_profits(self, current_price: float):
        """Sprawdź TP dla FILLED orders"""
        if current_price <= 0:
            return

        with self.state_lock():
            # === CHECK LONG TP ===
            for order in self.long_orders:
                if order.status != OrderStatus.FILLED:
                    continue

                # LONG TP: cena >= tp_price
                if current_price >= order.tp_price:
                    self._close_order_internal(order, current_price, "TP")

            # === CHECK SHORT TP ===
            for order in self.short_orders:
                if order.status != OrderStatus.FILLED:
                    continue

                # SHORT TP: cena <= tp_price
                if current_price <= order.tp_price:
                    self._close_order_internal(order, current_price, "TP")

    def _close_order_internal(self, order: GridOrder, price: float, reason: str):
        """Zamknij FILLED order - internal version (called with lock held)"""
        if order.entry_price <= 0:
            log(f"⚠️ Cannot close order: invalid entry price")
            order.reset()
            return

        # Calculate P/L
        if order.side == 'long':
            pnl_pct = (price - order.entry_price) / order.entry_price * 100
        else:
            pnl_pct = (order.entry_price - price) / order.entry_price * 100

        pnl_usdt = pnl_pct / 100 * order.size * order.entry_price / Config.LEVERAGE

        # Update balance
        self.balance += pnl_usdt
        self.total_pnl += pnl_usdt
        self.total_trades += 1
        if pnl_usdt > 0:
            self.winning_trades += 1

        emoji = '✅' if pnl_usdt > 0 else '❌'
        log(f"{emoji} CLOSED {order.side.upper()} L{order.level} │ {pnl_pct:+.2f}% (${pnl_usdt:+.2f}) │ {reason}")

        self.telegram.send(
            f"{emoji} <b>GRID CLOSE</b>\n\n"
            f"Side: {order.side.upper()} L{order.level}\n"
            f"P/L: {pnl_pct:+.2f}% (${pnl_usdt:+.2f})\n"
            f"Reason: {reason}\n"
            f"Balance: ${self.balance:.2f}"
        )

        # Reset order to PENDING (ready for next fill)
        order.reset()

    def close_order(self, order: GridOrder, price: float, reason: str):
        """Zamknij FILLED order - public version with locking"""
        with self.state_lock():
            self._close_order_internal(order, price, reason)
        self.save_state()

    # ─────────────────────────────────────────────────────────────────────────
    # DISPLAY
    # ─────────────────────────────────────────────────────────────────────────

    def get_status_message(self) -> str:
        """Status message for Telegram"""
        with self.state_lock():
            pnl = self.balance - self.initial_balance
            pnl_pct = safe_divide(pnl * 100, self.initial_balance, 0.0)

            filled_longs = sum(1 for o in self.long_orders if o.status == OrderStatus.FILLED)
            filled_shorts = sum(1 for o in self.short_orders if o.status == OrderStatus.FILLED)
            pending_longs = sum(1 for o in self.long_orders if o.status == OrderStatus.PENDING)
            pending_shorts = sum(1 for o in self.short_orders if o.status == OrderStatus.PENDING)

            # Grid escape info
            escape_pct = 0.0
            if self.grid_center > 0 and self.last_price > 0:
                escape_pct = abs(self.last_price - self.grid_center) / self.grid_center * 100

            return (
                f"📊 <b>GRID SCALPER v2</b>\n\n"
                f"💰 Balance: ${self.balance:.2f} ({pnl_pct:+.2f}%)\n"
                f"📈 Trades: {self.total_trades} │ WR: {self.win_rate:.1f}%\n"
                f"💵 Total P/L: ${self.total_pnl:+.2f}\n\n"
                f"📊 <b>GRID</b>\n"
                f"🎯 Center: ${self.grid_center:.2f}\n"
                f"💲 Price: ${self.last_price:.2f}\n"
                f"📏 Escape: {escape_pct:.2f}% (max {Config.GRID_ESCAPE_PCT}%)\n\n"
                f"📋 <b>ORDERS</b>\n"
                f"🟢 LONG: {filled_longs} filled │ {pending_longs} pending\n"
                f"🔴 SHORT: {filled_shorts} filled │ {pending_shorts} pending\n\n"
                f"⏸️ Paused: {'Yes' if self.paused else 'No'}"
            )

    def get_grid_message(self) -> str:
        """Visual grid message"""
        with self.state_lock():
            lines = ["📊 <b>GRID ORDERS</b>\n"]

            # Calculate safe range for proximity check
            channel_range = self.channel.range if self.channel.is_valid() else 100
            proximity_threshold = channel_range * 0.05 if channel_range > 0 else 10

            # SHORT orders (góra do dołu)
            lines.append("📕 <b>SHORT LIMITS:</b>")
            for order in reversed(self.short_orders):
                if order.status == OrderStatus.LOCKED:
                    status = "🔒"
                elif order.status == OrderStatus.FILLED:
                    status = "💰"
                else:
                    status = "⏳"

                marker = "←" if abs(self.last_price - order.limit_price) < proximity_threshold else ""
                lines.append(f"   S{order.level}: ${order.limit_price:.2f} {status} {marker}")

            lines.append(f"\n💲 <b>CENA: ${self.last_price:.2f}</b>")
            lines.append(f"🎯 <b>GRID CENTER: ${self.grid_center:.2f}</b>\n")

            # LONG orders (góra do dołu)
            lines.append("📗 <b>BUY LIMITS:</b>")
            for order in self.long_orders:
                if order.status == OrderStatus.LOCKED:
                    status = "🔒"
                elif order.status == OrderStatus.FILLED:
                    status = "💰"
                else:
                    status = "⏳"

                marker = "←" if abs(self.last_price - order.limit_price) < proximity_threshold else ""
                lines.append(f"   L{order.level}: ${order.limit_price:.2f} {status} {marker}")

            return "\n".join(lines)

    def print_grid_visual(self):
        """Print visual grid to console"""
        with self.state_lock():
            print("\n" + "═" * 60)
            print(f"  📊 GRID SCALPER v2 │ {datetime.now().strftime('%H:%M:%S')}")
            print("═" * 60)

            # Grid escape status
            escape_pct = 0.0
            if self.grid_center > 0:
                escape_pct = abs(self.last_price - self.grid_center) / self.grid_center * 100
            escape_status = "✅" if escape_pct < Config.GRID_ESCAPE_PCT else "⚠️ REBUILDING..."

            print(f"  🎯 GRID CENTER: ${self.grid_center:.2f}")
            print(f"  💲 CURRENT PRICE: ${self.last_price:.2f}")
            print(f"  📏 ESCAPE: {escape_pct:.2f}% / {Config.GRID_ESCAPE_PCT}% {escape_status}")
            print("─" * 60)

            # SHORT orders
            print("  📕 SHORT LIMITS (sell high):")
            for order in reversed(self.short_orders):
                status_icon = self._get_status_icon(order)
                marker = " ← PRICE" if abs(self.last_price - order.limit_price) < 10 else ""
                print(f"     S{order.level:2d}: ${order.limit_price:,.2f} {status_icon}{marker}")

            print(f"\n  💲 CURRENT PRICE: ${self.last_price:,.2f}\n")

            # LONG orders
            print("  📗 BUY LIMITS (buy low):")
            for order in self.long_orders:
                status_icon = self._get_status_icon(order)
                marker = " ← PRICE" if abs(self.last_price - order.limit_price) < 10 else ""
                print(f"     L{order.level:2d}: ${order.limit_price:,.2f} {status_icon}{marker}")

            print("─" * 60)

            # Stats
            filled_l = sum(1 for o in self.long_orders if o.status == OrderStatus.FILLED)
            filled_s = sum(1 for o in self.short_orders if o.status == OrderStatus.FILLED)
            pnl = self.balance - self.initial_balance
            pnl_pct = safe_divide(pnl * 100, self.initial_balance, 0.0)

            print(f"  💰 Balance: ${self.balance:.2f} ({pnl_pct:+.2f}%)")
            print(f"  📊 Filled: 🟢{filled_l} LONG │ 🔴{filled_s} SHORT")
            print(f"  📈 Trades: {self.total_trades} │ WR: {self.win_rate:.1f}%")
            print(f"  💵 Total P/L: ${self.total_pnl:+.2f}")
            print("═" * 60)

    def _get_status_icon(self, order: GridOrder) -> str:
        if order.status == OrderStatus.LOCKED:
            return "🔒 LOCKED"
        elif order.status == OrderStatus.FILLED:
            return "💰 FILLED"
        else:
            return "⏳ PENDING"

    # ─────────────────────────────────────────────────────────────────────────
    # MAIN LOOP
    # ─────────────────────────────────────────────────────────────────────────

    def connect(self) -> bool:
        try:
            self.exchange.load_markets()
            log("✅ Connected to Bitget")
            return True
        except ccxt.BaseError as e:
            log(f"❌ Connection failed: {e}")
            return False

    def run(self):
        if not self.connect():
            return

        # Najpierw pobierz aktualną cenę
        try:
            df = self.fetch_ohlcv()
        except Exception:
            df = None

        if df is not None and not df.empty:
            self.last_price = df.iloc[-1]['close']
            self.prev_price = self.last_price

        # Load state or build new grid
        if not self.load_state():
            if df is not None:
                self.auto_detect_channel(df)
                self.build_grid(self.last_price)

        # Jeśli grid_center nie był zapisany, ustaw na aktualną cenę
        if self.grid_center <= 0 and self.last_price > 0:
            self.grid_center = self.last_price

        log("")
        log("═" * 60)
        log("  🤖 GRID SCALPER v2 - AUTO-REBUILD")
        log("═" * 60)
        log(f"  Symbol: {Config.SYMBOL}")
        log(f"  Mode: {'PAPER' if self.paper_mode else 'LIVE'}")
        log(f"  Balance: ${self.balance:.2f}")
        log(f"  Current Price: ${self.last_price:.2f}")
        log(f"  Grid Center: ${self.grid_center:.2f}")
        log(f"  Grid Escape: {Config.GRID_ESCAPE_PCT}% triggers rebuild")
        log(f"  Orders: {self.max_active_orders}+{self.max_active_orders}")
        log(f"  TP: {Config.TP_PERCENT}%")
        log("═" * 60)

        self.telegram.send(
            f"🚀 <b>GRID SCALPER v2 STARTED</b>\n\n"
            f"Mode: {'PAPER' if self.paper_mode else 'LIVE'}\n"
            f"Balance: ${self.balance:.2f}\n"
            f"Grid Center: ${self.grid_center:.2f}\n"
            f"Auto-rebuild @ {Config.GRID_ESCAPE_PCT}% escape"
        )

        iteration = 0
        consecutive_errors = 0
        max_consecutive_errors = 5

        while True:
            try:
                iteration += 1

                # Check Telegram commands
                self.telegram.check_commands()

                # Fetch current price
                try:
                    df = self.fetch_ohlcv()
                except Exception as e:
                    consecutive_errors += 1
                    log(f"❌ Fetch failed ({consecutive_errors}/{max_consecutive_errors}): {e}")
                    if consecutive_errors >= max_consecutive_errors:
                        log("🔄 Attempting to reconnect...")
                        if self.connect():
                            consecutive_errors = 0
                    time.sleep(30)
                    continue

                if df is None or df.empty:
                    time.sleep(30)
                    continue

                consecutive_errors = 0  # Reset on success
                self.last_price = df.iloc[-1]['close']

                # ═══════════════════════════════════════════════════════
                # SPRAWDŹ CZY CENA UCIEKŁA OD GRIDU
                # ═══════════════════════════════════════════════════════
                if self.check_grid_escape(self.last_price):
                    self.force_rebuild_grid()

                # Sprawdź max loss na pozycjach
                self.check_position_max_loss(self.last_price)
                # ═══════════════════════════════════════════════════════

                # Update channel every 30 iterations (auto mode)
                if self.channel.auto_detected and iteration % 30 == 0:
                    self.auto_detect_channel(df)

                # Trading logic
                self.check_fills(self.last_price)
                self.check_take_profits(self.last_price)

                # Print status every 4 iterations (~2 min)
                if iteration % 4 == 0:
                    self.print_grid_visual()
                    self.save_state()

                time.sleep(30)  # 30 seconds between checks

            except KeyboardInterrupt:
                log("⏹️ Stopped by user")
                break
            except Exception as e:
                log(f"❌ Unexpected error: {e}")
                import traceback
                traceback.print_exc()
                time.sleep(30)

        self.save_state()
        log("💾 State saved. Goodbye!")


# ============================================================================
# MAIN
# ============================================================================

def get_input_with_env_fallback(prompt: str, env_var: str, secret: bool = False) -> str:
    """Get input from user or fall back to environment variable"""
    env_value = os.getenv(env_var, '')
    if env_value:
        masked = '*' * len(env_value) if secret else env_value
        print(f"{prompt} [from env: {masked}]")
        return env_value
    return input(prompt).strip()


def main():
    print("\n" + "═" * 60)
    print("  🤖 GRID SCALPER v2 - AUTO-REBUILD (FIXED)")
    print("  'Głupi bot wygrywa statystycznie większością'")
    print("═" * 60 + "\n")

    # Get credentials (prefer env variables)
    api_key = get_input_with_env_fallback(
        "Bitget API Key: ", "BITGET_API_KEY", secret=True)
    api_secret = get_input_with_env_fallback(
        "Bitget API Secret: ", "BITGET_API_SECRET", secret=True)
    api_pass = get_input_with_env_fallback(
        "Bitget Passphrase: ", "BITGET_API_PASSWORD", secret=True)

    if not all([api_key, api_secret, api_pass]):
        print("❌ All credentials required!")
        print("   Set env variables: BITGET_API_KEY, BITGET_API_SECRET, BITGET_API_PASSWORD")
        return

    # Telegram setup
    tg_token = os.getenv('TELEGRAM_BOT_TOKEN', '')
    tg_chat = os.getenv('TELEGRAM_CHAT_ID', '')

    if tg_token and tg_chat:
        Config.TELEGRAM_TOKEN = tg_token
        Config.TELEGRAM_CHAT_ID = tg_chat
        Config.TELEGRAM_ENABLED = True
        print("Telegram: Enabled (from env)")
    else:
        tg = input("\nEnable Telegram? (y/n): ").strip().lower()
        if tg == 'y':
            Config.TELEGRAM_TOKEN = input("Bot Token: ").strip()
            Config.TELEGRAM_CHAT_ID = input("Chat ID: ").strip()
            Config.TELEGRAM_ENABLED = bool(Config.TELEGRAM_TOKEN and Config.TELEGRAM_CHAT_ID)
        else:
            Config.TELEGRAM_ENABLED = False

    # Manual channel?
    manual = input("\nSet manual channel? (y/n): ").strip().lower()

    print(f"\nMode: {'PAPER' if Config.PAPER_TRADING else 'LIVE'}")
    print(f"Symbol: {Config.SYMBOL}")
    print(f"TP: {Config.TP_PERCENT}%")
    print(f"Grid Escape: {Config.GRID_ESCAPE_PCT}% triggers auto-rebuild")
    print(f"Orders: 5+5 (use /unlock for 10+10)")

    print("\nStarting in 3 seconds...")
    time.sleep(3)

    bot = GridScalperBot(api_key, api_secret, api_pass)

    if manual == 'y':
        try:
            low = float(input("Channel LOW: "))
            high = float(input("Channel HIGH: "))
            if low >= high:
                print("Invalid: LOW must be less than HIGH. Using auto-detect.")
            elif low <= 0:
                print("Invalid: prices must be positive. Using auto-detect.")
            else:
                bot.set_manual_channel(low, high)
        except ValueError:
            print("Invalid input, using auto-detect")

    bot.run()


if __name__ == "__main__":
    main()
